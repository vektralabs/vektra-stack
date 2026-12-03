"""BUG-032: ``POST /sessions/{sid}/token`` renews the session token during a discussion.

A session token lives at most ``VEKTRA_ASSESS_SESSION_TOKEN_TTL_S`` (900 s), a discussion up to
120 minutes: the UI renews the token before it expires, with the token itself. The renewed token
is bound to the same session and epoch and never outlives the deadline plus the reply grace.
"""

from __future__ import annotations

import jwt
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from support.sessions import seed_session
from support.world import err, world

pytestmark = pytest.mark.integration


@pytest.fixture
async def worker(pg):  # type: ignore[no-untyped-def]
    from integration.test_session_preflight import _reset

    await _reset(pg)
    engine = create_async_engine(pg.url("worker"))
    yield engine
    await engine.dispose()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def claims_of(token: str) -> dict:  # type: ignore[type-arg]
    return dict(jwt.decode(token, options={"verify_signature": False}))


async def deadline_and_grace(pg, sid) -> tuple[float, int]:  # type: ignore[no-untyped-def]
    rows = await pg.run(
        "super",
        "SELECT extract(epoch FROM deadline_at) FROM assess_sessions WHERE id = :s",
        {"s": sid},
    )
    return float(rows[0][0]), 60  # VEKTRA_ASSESS_REPLY_GRACE_S default


async def test_a_live_session_renews_its_token_bound_to_the_same_session(
    pg, worker
) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE", cap_minutes=20)
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        body = r.json()
        assert set(body) == {"token", "expires_at"}
        old, new = claims_of(s.session_token), claims_of(body["token"])
        for name in ("sub", "site", "cmid", "sid", "seq", "epoch", "stage"):
            assert new[name] == old[name], name
        assert new["jti"] != old["jti"] and new["loginas"] is False
        deadline, grace = await deadline_and_grace(pg, s.session_id)
        assert new["exp"] <= deadline + grace
        # the renewed token works on the routes a discussion uses; the old one too, until it
        # expires (same epoch: two tabs stay valid, as on resume)
        for tok in (body["token"], s.session_token):
            got = await w.client.get(
                f"/api/v1/assess/sessions/{s.session_id}", headers=bearer(tok)
            )
            assert got.status_code == 200, got.text


async def test_a_short_session_gets_a_token_capped_at_its_deadline(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE", cap_minutes=5)
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        assert r.status_code == 200, r.text
        new = claims_of(r.json()["token"])
        deadline, grace = await deadline_and_grace(pg, s.session_id)
        # 5 min + 60 s grace, never the 900 s TTL
        assert new["exp"] <= deadline + grace
        assert new["exp"] - new["iat"] <= 5 * 60 + 60 + 2


async def test_a_renewal_follows_the_current_deadline(pg, worker) -> None:  # type: ignore[no-untyped-def]
    """An outage credit or extra time moves the deadline: a renewal is capped at the current
    deadline plus grace, never at the one an earlier token saw."""
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE")

        async def renew_after(sql: str) -> tuple[dict, float]:  # type: ignore[type-arg]
            await pg.run("super", sql, {"s": s.session_id})
            r = await w.client.post(
                f"/api/v1/assess/sessions/{s.session_id}/token",
                headers=bearer(s.session_token),
            )
            assert r.status_code == 200, r.text
            deadline, grace = await deadline_and_grace(pg, s.session_id)
            return claims_of(r.json()["token"]), deadline + grace

        # two minutes left: the renewal ends at deadline + grace, well before the TTL
        near, bound = await renew_after(
            "UPDATE assess_sessions SET deadline_at = now() + interval '2 minutes' "
            "WHERE id = :s"
        )
        assert near["exp"] <= bound and near["exp"] - near["iat"] <= 2 * 60 + 60 + 2
        # extended by 20 minutes: the next renewal follows it, up to the TTL
        far, bound = await renew_after(
            "UPDATE assess_sessions SET deadline_at = deadline_at + interval '20 minutes' "
            "WHERE id = :s"
        )
        assert far["exp"] <= bound
        assert (
            far["exp"] - far["iat"] >= 900 - 2
        )  # the session TTL, no longer the deadline
        assert far["exp"] > near["exp"] + 10 * 60


async def test_a_closed_session_renews_nothing(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "CLOSED")
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        # the close bumped the epoch: the token itself is revoked
        assert r.status_code in (401, 409), r.text
        assert "token" not in r.text.replace('"code"', "")


async def test_an_epoch_bump_revokes_the_renewal(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE")
        await pg.run(
            "super",
            "UPDATE assess_sessions SET epoch = epoch + 1 WHERE id = :s",
            {"s": s.session_id},
        )
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        assert r.status_code == 401
        rows = await pg.run(
            "super",
            "SELECT count(*) FROM assess_audit_events WHERE session_id = :s "
            "AND event = 'assess_in_session_gate_rejected' AND reason_code = 'epoch'",
            {"s": s.session_id},
        )
        assert int(rows[0][0]) == 1


async def test_past_the_deadline_and_grace_no_token_is_renewed(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE")
        await pg.run(
            "super",
            "UPDATE assess_sessions SET deadline_at = now() - interval '10 minutes' "
            "WHERE id = :s",
            {"s": s.session_id},
        )
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        assert r.status_code in (401, 409), r.text
        assert "expires_at" not in r.text


async def test_a_presession_token_cannot_renew(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE")
        pre = await w.presession(sub=s.sub, cmid=s.cmid)
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token", headers=bearer(pre)
        )
        assert r.status_code == 401


async def test_another_students_session_is_404(pg, worker) -> None:  # type: ignore[no-untyped-def]
    async with world(pg) as w:
        a = await seed_session(w, worker, "ACTIVE", user="stu1")
        b = await seed_session(w, worker, "ACTIVE", user="stu2")
        r = await w.client.post(
            f"/api/v1/assess/sessions/{a.session_id}/token",
            headers=bearer(b.session_token),
        )
        assert r.status_code == 404 and err(r)["code"] == "ERR-ASSESS-008"
        assert "expires_at" not in r.text


async def test_in_an_outage_the_token_reaches_past_the_old_deadline(pg, worker) -> None:  # type: ignore[no-untyped-def]
    """Review: in OUTAGE the stored deadline is the pre-outage one (the credit lands when the
    outage ends). A renewal there is capped at that deadline plus what is left of the outage
    cap C, so the token survives an outage the session survives, and no further."""
    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE", cap_minutes=20)  # C = 600 s
        await pg.run(
            "super",
            "UPDATE assess_sessions SET state = 'OUTAGE', credited_outage_s = 100, "
            "deadline_at = now() + interval '30 seconds' WHERE id = :s",
            {"s": s.session_id},
        )
        r = await w.client.post(
            f"/api/v1/assess/sessions/{s.session_id}/token",
            headers=bearer(s.session_token),
        )
        assert r.status_code == 200, r.text
        new = claims_of(r.json()["token"])
        deadline, grace = await deadline_and_grace(pg, s.session_id)
        assert new["exp"] > deadline + grace  # past the pre-outage deadline
        assert (
            new["exp"] <= deadline + (600 - 100) + grace
        )  # never past the longest credit


async def test_renewals_are_rate_limited_per_session(pg, worker) -> None:  # type: ignore[no-untyped-def]
    from vektra_assess.api.sessions import RENEW_RPM

    async with world(pg) as w:
        s = await seed_session(w, worker, "ACTIVE")
        codes = []
        for _ in range(RENEW_RPM + 1):
            r = await w.client.post(
                f"/api/v1/assess/sessions/{s.session_id}/token",
                headers=bearer(s.session_token),
            )
            codes.append(r.status_code)
        assert codes[:RENEW_RPM] == [200] * RENEW_RPM
        assert codes[-1] == 429 and "token" not in r.json()
