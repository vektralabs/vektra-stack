"""``GET /api/v1/assess/sessions/{sid}``: state, deadline, server time and turns, owner only.

With a SESSION token: the gate (steps 1-6) then, for a live session, the turns decrypted through
``get_session_material``. A STARTING session has no turns yet; a CLOSED one is 409 and nothing is
returned (the transcript is delivered by email, plan 10).

With a PRE-SESSION token: the RESUME path (REQ-069). One transaction consumes the jti, runs the
same gate (owner, site, activity; any open state) and re-mints a session token bound to the row's
current epoch and capped at its deadline plus grace. A CLOSED session is 409 and is never
re-minted (and the jti stays unconsumed, the transaction rolls back). Resume does NOT bump the
epoch: a second tab of the same owner keeps working and is serialized by the pending-reply rule.

``server_now`` is the database clock; the client's clock is never read.

``POST /api/v1/assess/sessions/{sid}/token`` (BUG-032): RENEWAL with the session token itself.
A session token lives at most ``VEKTRA_ASSESS_SESSION_TOKEN_TTL_S`` while a discussion lasts up
to its cap (120 minutes), so the UI renews it before it expires. Same gate as a read (owner,
site, activity, epoch, any open state, a fresh enrolment); the new token is bound to the row's
current epoch and capped at its CURRENT deadline plus grace (in OUTAGE: plus what is left of the
outage cap, the most the credit can add), so an outage credit or extra time is followed and a
token never outlives the session. At most ``RENEW_RPM`` renewals a minute per session (429). Nothing is consumed and the epoch is not bumped:
the old token stays valid until its own expiry. A session past deadline plus grace gets no token.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from vektra_assess.api.common import engine_of, fail
from vektra_assess.api.deps import (
    dek_cache_of,
    handoff_private_of,
    settings_of,
    tokens_of,
)
from vektra_assess.api.gate import (
    verify_assess_token_any,
    verify_assess_token_session,
)
from vektra_assess.api.material import Material, MaterialUnavailable, load_material
from vektra_assess.api.session_gate import (
    ANY_OPEN,
    LIVE,
    GateRejected,
    SessionRow,
    audit_rejection,
    enforce_clock,
    gate,
    on_session_closed,
    session_tx,
)
from vektra_assess.api.start import CONSUME_JTI
from vektra_assess.api.state import limiter_of
from vektra_assess.errors import rate_limited, state_conflict, token_invalid
from vektra_assess.provider_alerts import outage_reason
from vektra_assess.timing import outage_cap_s, remaining_s
from vektra_assess.tokens import PreClaims, SessionClaims, TokenError

router = APIRouter()

#: renewals per minute per session (BUG-032): the UI renews every few minutes, at most once a
#: minute near the deadline; a loop is refused with 429 before it reaches the token code
RENEW_RPM = 6


def token_deadline(row: SessionRow) -> datetime | None:
    """The deadline a session token is capped at. In OUTAGE the stored deadline is the one
    before the outage: the credit moves it only when the outage ends, by at most what is left
    of the outage cap C. A token minted during the outage is capped at that upper bound, so it
    outlives neither the session nor its longest possible credit, and does not die in the
    middle of an outage the session survives."""
    if row.deadline_at is None or row.state != "OUTAGE":
        return row.deadline_at
    left = max(0, outage_cap_s(row.duration_s) - (row.credited_outage_s or 0))
    return row.deadline_at + timedelta(seconds=left)


_RATINGS = text(
    "SELECT turn_no, rating, reason_turn_no FROM assess_turn_flags WHERE session_id = :s"
)
_OUTAGE_OPEN = text(
    "SELECT started_at, reason_code FROM assess_outage_incidents "
    "WHERE session_id = :s AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def view(
    row: SessionRow,
    material: Material | None,
    paused_at: Any = None,
    ratings: Mapping[int, tuple[str, int | None]] | None = None,
    outage_code: Any = None,
) -> dict[str, Any]:
    """``paused_at``: the open outage's start while the session is in OUTAGE: the timer is
    paused there, so the time left is measured against it. ``outage_code``: that interval's
    ``reason_code``, served as the closed ``outage_reason`` (OUTAGE only, optional)."""
    turns = []
    ratings = ratings or {}
    # FEAT-034: the student turn that carries a thumbs-down reason -> the reply it contests
    contests = {
        reason: no for no, (_r, reason) in ratings.items() if reason is not None
    }
    if material is not None:
        turns = [
            {
                "turn_no": t.turn_no,
                "role": t.role,
                "kind": t.kind,
                "text": material.text_of(t),
                # REQ-103 / FEAT-034, served back on reload and resume: the reply's rating
                # ("up", "down" or None); ``flagged`` is a "down", as before the thumbs
                "rating": ratings[t.turn_no][0] if t.turn_no in ratings else None,
                "flagged": ratings.get(t.turn_no, ("", None))[0] == "down",
                "contests_turn": contests.get(t.turn_no),
            }
            for t in material.turns
        ]
    pending = bool(
        material is not None and material.turns and material.turns[-1].role == "student"
    )
    body: dict[str, Any] = {
        "session_id": str(row.id),
        "state": row.state,
        "close_reason": row.close_reason,
        "session_no": row.session_no,
        "deadline_at": _iso(row.deadline_at),
        "server_now": _iso(row.server_now),
        # on the server's clock only (REQ-069): the client never sends a time
        "remaining_s": (
            remaining_s(row.deadline_at, paused_at or row.server_now)
            if row.deadline_at is not None
            else None
        ),
        "committed_at": _iso(row.committed_at),
        "reply_pending": pending,
        "turns": turns,
    }
    if row.state == "OUTAGE":
        body["outage_reason"] = outage_reason(outage_code)
    return body


@router.get("/sessions/{sid}")
async def get_session(
    sid: UUID,
    request: Request,
    claims: SessionClaims | PreClaims = Depends(verify_assess_token_any),
) -> JSONResponse:
    resume = isinstance(claims, PreClaims)
    route = "resume_session" if resume else "get_session"
    start_t_s = settings_of(request).start_t_s
    await enforce_clock(request, claims, sid, start_t_s)  # gate step 5: the lazy close
    try:
        async with engine_of(request).begin() as conn:
            if resume:
                consumed = (
                    await conn.execute(
                        CONSUME_JTI,
                        {
                            "jti": claims.jti,
                            "site": claims.site,
                            "sub": claims.sub,
                            "cmid": claims.cmid,
                        },
                    )
                ).first()
                if consumed is None:
                    raise GateRejected(token_invalid(), "jti")
            row = await gate(
                conn,
                claims,
                sid,
                allowed=ANY_OPEN,
                lock=resume,
                start_t_s=start_t_s,
                token_budget=settings_of(request).session_token_budget,
                # gate step 6 here too: the history is decrypted and a
                # resume token minted only for a freshly confirmed enrolment (fail closed)
                enrolment_fresh_s=settings_of(request).enrolment_freshness_s,
            )
            material = None
            if row.state in LIVE:
                try:
                    material = await load_material(
                        conn,
                        sid,
                        row.epoch,
                        handoff_private_of(request),
                        dek_cache_of(request),
                    )
                except MaterialUnavailable:
                    raise GateRejected(state_conflict(row.state), "material") from None
            outage = (
                (await conn.execute(_OUTAGE_OPEN, {"s": sid})).first()
                if row.state == "OUTAGE"
                else None
            )
            paused_at = outage.started_at if outage is not None else None
            ratings = (
                {
                    int(r.turn_no): (
                        str(r.rating),
                        int(r.reason_turn_no) if r.reason_turn_no is not None else None,
                    )
                    for r in await conn.execute(_RATINGS, {"s": sid})
                }
                if material is not None
                else {}
            )
            body = view(
                row,
                material,
                paused_at,
                ratings,
                outage.reason_code if outage is not None else None,
            )
            if resume:
                # minted INSIDE the transaction: a refusal (past deadline + grace) rolls the jti
                # consumption back, so the pre-session token is not burnt for nothing
                try:
                    minted = tokens_of(request).mint_session(
                        sub=row.student_userid,
                        site=row.site_id,
                        cmid=row.cmid,
                        sid=row.id,
                        seq=row.session_no,
                        epoch=row.epoch,
                        deadline=token_deadline(row),
                    )
                except TokenError:
                    raise GateRejected(token_invalid(), "past_deadline") from None
                body["token"] = minted.token
    except GateRejected as rejected:
        if rejected.step in ("closed", "epoch", "material"):
            on_session_closed(request.app, sid)
        await audit_rejection(
            request, rejected, route=route, site_id=claims.site, session_id=sid
        )
        raise fail(rejected.err) from None
    return JSONResponse(content=body, headers={"Cache-Control": "no-store"})


@router.post("/sessions/{sid}/token")
async def renew_session_token(
    sid: UUID,
    request: Request,
    claims: SessionClaims = Depends(verify_assess_token_session),
) -> JSONResponse:
    async with session_tx(
        request,
        claims,
        sid,
        route="renew_session_token",
        allowed=ANY_OPEN,
        lock=False,
        # gate step 6, as resume: a renewal extends the access, so the enrolment must be fresh
        require_enrolment=True,
    ) as (_conn, row):
        # counted once the gate passed: a foreign or stale token never uses up the owner's limit
        allowed, _headers = limiter_of(request, "renew").check(str(sid), RENEW_RPM)
        if not allowed:
            raise fail(rate_limited(60, "renew_rate"))
        try:
            minted = tokens_of(request).mint_session(
                sub=row.student_userid,
                site=row.site_id,
                cmid=row.cmid,
                sid=row.id,
                seq=row.session_no,
                epoch=row.epoch,
                deadline=token_deadline(row),
            )
        except TokenError:
            raise GateRejected(token_invalid(), "past_deadline") from None
    return JSONResponse(
        content={"token": minted.token, "expires_at": minted.expires_at.isoformat()},
        headers={"Cache-Control": "no-store"},
    )
