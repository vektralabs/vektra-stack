"""Integration tests for vektra-admin: full API key lifecycle, audit log, health.

Requires Docker (testcontainers PostgreSQL with pgvector extension).
Automatically skipped when Docker is unavailable.

Coverage:
- Full API key lifecycle: create (bootstrap), list, use, revoke, verify rejected
- Bootstrap key: single-use enforcement (REQ-036)
- Deep health check: returns component array when authenticated (REQ-025)
- GET /admin: returns valid HTML (REQ-006)
- Audit log completeness (NFR-007): N authenticated requests → N audit_log rows

Event loop strategy:
  `asyncio_default_test_loop_scope = "function"` (from pyproject.toml) gives each
  test its own event loop. asyncpg connection pools are bound to the loop that
  first uses them — sharing a pool across loops causes RuntimeError.
  Solution: each test creates a *fresh* AsyncEngine (per-test), matching the
  pattern used in vektra-index integration tests.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.base import BaseHTTPMiddleware

from vektra_shared.http_errors import register_error_handlers
from vektra_shared.registry import ProviderRegistry

# ---------------------------------------------------------------------------
# Docker availability guard
# ---------------------------------------------------------------------------


def _docker_available() -> bool:
    try:
        import docker

        client = docker.from_env()
        client.ping()
        return True
    except Exception:
        return False


# Use module-level event loop for all integration tests to avoid asyncpg
# "attached to a different loop" errors. async fixtures use the module loop
# (asyncio_default_fixture_loop_scope=module in pyproject.toml); forcing tests
# to the same loop keeps asyncpg connections consistent across setup/test/teardown.
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _docker_available(),
        reason="Docker not available - skipping integration tests",
    ),
    pytest.mark.asyncio(loop_scope="module"),
]


# ---------------------------------------------------------------------------
# Module-scoped fixture: one PostgreSQL container for the entire module
# ---------------------------------------------------------------------------


#: both migration layouts (ADR-0033 D7): assess on (both branches) and off (the platform only)
BRANCHES = {"assess-on": "heads", "assess-off": "platform@head"}


@pytest.fixture(scope="module", params=sorted(BRANCHES))
def layout(request) -> str:
    return request.param


@pytest.fixture(scope="module")
def db_url(layout):
    """Start a PostgreSQL container, apply migrations, yield the async URL."""
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:0.8.7-pg16") as postgres:
        raw_url = postgres.get_connection_url()
        async_url = raw_url.replace("postgresql://", "postgresql+asyncpg://").replace(
            "psycopg2", "asyncpg"
        )

        project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        env = os.environ.copy()
        env["VEKTRA_DATABASE_URL"] = async_url

        result = subprocess.run(
            ["uv", "run", "alembic", "upgrade", BRANCHES[layout]],
            capture_output=True,
            text=True,
            cwd=project_root,
            env=env,
        )
        if result.returncode != 0:
            pytest.fail(f"Alembic migration failed:\n{result.stderr}\n{result.stdout}")

        yield async_url


# ---------------------------------------------------------------------------
# Per-test fixtures: fresh engine per test to avoid asyncpg loop contamination
# (same pattern as vektra-index/tests/test_integration.py)
# ---------------------------------------------------------------------------


@pytest.fixture
async def fresh_engine(db_url):
    """Create a fresh AsyncEngine for this test, bound to the test's event loop.

    Overrides vektra_shared.db module-level globals so that get_session()
    FastAPI dependency uses this engine. Disposes the engine after the test.
    """
    import vektra_shared.db as db_mod

    engine = create_async_engine(db_url, pool_size=2, max_overflow=0)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    # Save and replace module-level engine/factory
    old_engine = db_mod._engine
    old_factory = db_mod._session_factory
    db_mod._engine = engine
    db_mod._session_factory = factory

    yield factory

    # Restore original state and dispose the per-test engine
    db_mod._engine = old_engine
    db_mod._session_factory = old_factory
    await engine.dispose()


@pytest.fixture
async def session(fresh_engine):
    """Per-test AsyncSession from the fresh engine."""
    async with fresh_engine() as s:
        yield s


@pytest.fixture
def registry(fresh_engine):
    """Per-test ProviderRegistry with InMemoryKeyStore (fresh per test)."""
    from vektra_admin.keystore import InMemoryKeyStore

    reg = ProviderRegistry()
    store = InMemoryKeyStore()
    reg.register("key_store", "default", store)
    return reg


@pytest.fixture
def assess_on(layout) -> bool:
    return layout == "assess-on"


@pytest.fixture
def app(registry, assess_on):
    """Per-test FastAPI app with admin router, UI router, AuditMiddleware, RequestIdMiddleware."""
    from vektra_admin.api import router
    from vektra_admin.middleware import AuditMiddleware
    from vektra_admin.ui import (
        get_static_files,
        register_ui_exception_handlers,
        ui_router,
    )

    class RequestIdMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            request.state.request_id = uuid4()
            return await call_next(request)

    _app = FastAPI()
    _app.state.registry = registry
    _app.state.version = "test-0.1.0"
    # what the app's assess startup step sets (vektra_app.assess_wiring)
    _app.state.assess_enabled = assess_on
    _app.add_middleware(AuditMiddleware)
    _app.add_middleware(RequestIdMiddleware)
    _app.mount("/admin/static", get_static_files(), name="admin-static")
    _app.include_router(ui_router)
    register_ui_exception_handlers(_app)
    register_error_handlers(_app)
    _app.include_router(router)
    return _app


@pytest.fixture
async def client(app):
    """Per-test AsyncClient backed by the test app."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


@pytest.fixture
async def bootstrap_key(monkeypatch, session, registry):
    """Configure bootstrap key, reset system_state, reload key store, yield key."""
    monkeypatch.setenv("VEKTRA_ADMIN_BOOTSTRAP_KEY", "test-bootstrap-secret-key")

    await session.execute(
        text("UPDATE system_state SET value='false' WHERE key='bootstrap_consumed'")
    )
    await session.commit()

    key_store = registry.get("key_store", "default")
    key_store._by_hash.clear()
    key_store._by_preview.clear()
    await key_store.load_from_db(session)

    yield "test-bootstrap-secret-key"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_admin_key(client, bootstrap_key: str) -> str:
    """Create an admin key via bootstrap and return the plaintext key."""
    resp = await client.post(
        "/api/v1/api-keys",
        json={"label": "test-admin"},
        headers={"Authorization": f"Bearer {bootstrap_key}"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["key"]


# ---------------------------------------------------------------------------
# Integration tests
# ---------------------------------------------------------------------------


async def test_create_key_with_bootstrap(client, bootstrap_key):
    """POST /api/v1/api-keys with bootstrap key returns plaintext key once (REQ-020)."""
    resp = await client.post(
        "/api/v1/api-keys",
        json={"label": "first-key", "scopes": ["admin"]},
        headers={"Authorization": f"Bearer {bootstrap_key}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert "key" in body
    assert len(body["key"]) > 20
    assert body["key_preview"] == body["key"][-4:]
    assert body["label"] == "first-key"
    assert body["scopes"] == ["admin"]


async def test_bootstrap_key_single_use(client, bootstrap_key):
    """Second request with bootstrap key must return 401 (REQ-036)."""
    resp1 = await client.post(
        "/api/v1/api-keys",
        json={"label": "bootstrap-test"},
        headers={"Authorization": f"Bearer {bootstrap_key}"},
    )
    assert resp1.status_code == 201, resp1.text

    resp2 = await client.post(
        "/api/v1/api-keys",
        json={"label": "second-attempt"},
        headers={"Authorization": f"Bearer {bootstrap_key}"},
    )
    assert resp2.status_code == 401, (
        f"Bootstrap key should be rejected on second use; got {resp2.status_code}: {resp2.text}"
    )


async def test_list_keys_requires_admin(client, bootstrap_key):
    """GET /api/v1/api-keys returns key list. Requires admin scope."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    resp = await client.get(
        "/api/v1/api-keys",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    keys = resp.json()
    assert isinstance(keys, list)
    assert len(keys) >= 1
    # Plaintext key must NOT appear (only preview of 4 chars)
    for k in keys:
        assert len(k.get("key_preview", "")) == 4


async def test_revoke_key(client, bootstrap_key, session):
    """DELETE /api/v1/api-keys/{id} marks the key revoked; revoked key gets 401."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    # Create a second key to revoke
    resp_create = await client.post(
        "/api/v1/api-keys",
        json={"label": "to-revoke"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp_create.status_code == 201, resp_create.text
    target_key = resp_create.json()["key"]
    target_id = resp_create.json()["id"]

    # Revoke it
    resp_revoke = await client.delete(
        f"/api/v1/api-keys/{target_id}",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp_revoke.status_code == 204, resp_revoke.text

    # Revoked key must be rejected on next use
    resp_use = await client.get(
        "/api/v1/api-keys",
        headers={"Authorization": f"Bearer {target_key}"},
    )
    assert resp_use.status_code == 401, (
        f"Revoked key should return 401; got {resp_use.status_code}: {resp_use.text}"
    )


async def test_revoke_same_key_twice_returns_409(client, bootstrap_key):
    """Revoking an already-revoked key returns 409."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    resp_create = await client.post(
        "/api/v1/api-keys",
        json={"label": "double-revoke"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp_create.status_code == 201
    target_id = resp_create.json()["id"]

    await client.delete(
        f"/api/v1/api-keys/{target_id}",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    resp2 = await client.delete(
        f"/api/v1/api-keys/{target_id}",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp2.status_code == 409


async def test_health_shallow_unauthenticated(client):
    """GET /health returns {status, timestamp} without Bearer token (REQ-025)."""
    resp = await client.get("/health")
    assert resp.status_code in (200, 503)
    body = resp.json()
    assert "status" in body
    assert "timestamp" in body
    # Shallow: must NOT expose component names or internal details
    assert "components" not in body
    assert "version" not in body


async def test_health_deep_requires_token(client, bootstrap_key):
    """GET /health?detail=full returns component breakdown when authenticated (REQ-025)."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    resp = await client.get(
        "/health?detail=full",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code in (200, 503)
    body = resp.json()
    assert "status" in body
    assert "timestamp" in body
    assert "version" in body
    assert "components" in body
    assert isinstance(body["components"], list)


async def test_health_deep_without_token_returns_401(client, registry):
    """GET /health?detail=full without token must return 401, and run no check before it
    (CodeRabbit 4524508921: an anonymous full request reached every component)."""
    from vektra_shared.types import HealthStatus

    calls: list[str] = []

    async def spy():
        calls.append("deep_only")
        return HealthStatus(status="healthy")

    registry.register("health", "llm", spy)
    resp = await client.get("/health?detail=full")
    assert resp.status_code == 401
    assert calls == []


async def test_admin_dashboard_redirects(client, bootstrap_key):
    """GET /admin redirects to /admin/ (new HTMX dashboard, ADR-0024)."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    resp = await client.get(
        "/admin",
        headers={"Authorization": f"Bearer {admin_key}"},
        follow_redirects=False,
    )
    assert resp.status_code == 308
    assert resp.headers["location"] == "/admin/"


async def test_audit_log_completeness(client, bootstrap_key, session):
    """N authenticated requests produce N audit_log rows (NFR-007)."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    result = await session.execute(text("SELECT COUNT(*) FROM audit_log"))
    before = result.scalar()

    n = 3
    for _ in range(n):
        resp = await client.get(
            "/api/v1/api-keys",
            headers={"Authorization": f"Bearer {admin_key}"},
        )
        assert resp.status_code == 200

    # Allow fire-and-forget audit tasks to complete
    await asyncio.sleep(0.2)

    result = await session.execute(text("SELECT COUNT(*) FROM audit_log"))
    after = result.scalar()

    assert after - before >= n, (
        f"Expected at least {n} new audit_log rows; got {after - before}"
    )


async def test_no_auth_returns_error_envelope(client):
    """Unauthenticated requests return REQ-010 error envelope with ERR-AUTH-001."""
    resp = await client.get("/api/v1/api-keys")
    assert resp.status_code == 401
    body = resp.json()
    assert "error" in body
    assert body["error"]["code"] == "ERR-AUTH-001"


# ---------------------------------------------------------------------------
# UI integration tests (ADR-0024)
# ---------------------------------------------------------------------------

_COOKIE = "vektra_admin_token"


async def _login_cookie(client, bootstrap_key: str) -> str:
    """Create an admin key and login via the UI, returning the plaintext key."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    resp = await client.post(
        "/admin/login",
        data={"token": admin_key},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return admin_key


async def test_assess_scopes_are_refused_with_422_while_assess_is_off(
    client, bootstrap_key, session, assess_on
):
    """Assess off (platform branch only): an assess:* scope is a 422 before the insert, never
    a 500 from the platform's ck_api_keys_scopes, and the keys page offers no assess scope
    (review of #206)."""
    from sqlalchemy import text

    if assess_on:
        pytest.skip("assess on: the scopes are accepted (the next test)")
    admin_key = await _create_admin_key(client, bootstrap_key)
    auth = {"Authorization": f"Bearer {admin_key}"}
    before = (await session.execute(text("SELECT count(*) FROM api_keys"))).scalar()
    resp = await client.post(
        "/api/v1/api-keys",
        json={"label": "site", "scopes": ["assess:mint"]},
        headers=auth,
    )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["error"]["code"] == "ERR-ADMIN-001"
    assert "VEKTRA_ASSESS_ENABLED" in body["error"]["message"]
    assert "assess:mint" not in body["error"]["remediation"]

    client.cookies.set(_COOKIE, admin_key)
    page = await client.get("/admin/keys")
    assert page.status_code == 200
    assert 'value="admin"' in page.text and "assess:mint" not in page.text
    resp = await client.post(
        "/admin/keys/create", data={"label": "ui-site", "scopes": ["assess:mint"]}
    )
    assert resp.status_code == 200
    assert "flash-error" in resp.text and "Key created" not in resp.text
    after = (await session.execute(text("SELECT count(*) FROM api_keys"))).scalar()
    assert after == before, "a refused request must not create a key"


async def test_assess_scopes_create_and_exclusivity(
    client, bootstrap_key, session, assess_on
):
    """assess:* keys can be created alone; mixing with admin/ingest/query is refused
    with ERR-ADMIN-001 before the insert, by the API and by the UI (plan
    assess-foundations 4.4, ARCH-067)."""
    from sqlalchemy import text

    if not assess_on:
        pytest.skip("assess off: the scopes are refused (the previous test)")
    admin_key = await _create_admin_key(client, bootstrap_key)
    auth = {"Authorization": f"Bearer {admin_key}"}
    client.cookies.set(_COOKIE, admin_key)
    page = await client.get("/admin/keys")
    assert "assess:mint" in page.text  # offered only with assess on

    resp = await client.post(
        "/api/v1/api-keys",
        json={"label": "moodle-site", "scopes": ["assess:mint", "assess:teacher"]},
        headers=auth,
    )
    assert resp.status_code == 201, resp.text
    assert sorted(resp.json()["scopes"]) == ["assess:mint", "assess:teacher"]

    before = (await session.execute(text("SELECT count(*) FROM api_keys"))).scalar()
    for mixed in (["admin", "assess:mint"], ["query", "assess:privacy-erase"]):
        resp = await client.post(
            "/api/v1/api-keys", json={"label": "mixed", "scopes": mixed}, headers=auth
        )
        assert resp.status_code == 422, resp.text
        body = resp.json()
        assert body["error"]["code"] == "ERR-ADMIN-001"
        assert "ck_api_keys_assess_scope_exclusive" in body["error"]["message"]

    resp = await client.post(
        "/admin/login", data={"token": admin_key}, follow_redirects=False
    )
    client.cookies.set(_COOKIE, admin_key)
    resp = await client.post(
        "/admin/keys/create",
        data={"label": "ui-mixed", "scopes": ["admin", "assess:mint"]},
    )
    assert resp.status_code == 200
    assert "flash-error" in resp.text and "Key created" not in resp.text
    after = (await session.execute(text("SELECT count(*) FROM api_keys"))).scalar()
    assert after == before, "a refused request must not create a key"


async def test_ui_health_page(client, bootstrap_key):
    """GET /admin/ renders health dashboard with auto-refresh markup."""
    admin_key = await _login_cookie(client, bootstrap_key)
    client.cookies.set(_COOKIE, admin_key)
    resp = await client.get("/admin/")
    assert resp.status_code == 200
    assert "Health dashboard" in resp.text
    assert "every 30s" in resp.text


async def test_ui_keys_crud(client, bootstrap_key, session):
    """Keys page: create shows plaintext once, list shows preview, revoke updates status."""
    admin_key = await _login_cookie(client, bootstrap_key)
    client.cookies.set(_COOKIE, admin_key)

    # List keys page
    resp = await client.get("/admin/keys")
    assert resp.status_code == 200
    assert "API keys" in resp.text

    # Create a key
    resp = await client.post(
        "/admin/keys/create",
        data={"label": "ui-test-key", "scopes": ["query"]},
    )
    assert resp.status_code == 200
    assert "Key created" in resp.text
    # Plaintext key shown once in the flash
    assert "Save this now:" in resp.text

    # Get key list and find the new key
    resp = await client.get("/admin/keys")
    assert "ui-test-key" in resp.text

    # Find the key ID to revoke (parse from the HTML)
    import re

    key_ids = re.findall(r'hx-delete="/admin/keys/([^"]+)"', resp.text)
    assert len(key_ids) >= 1
    target_id = key_ids[-1]  # last created

    # Revoke
    resp = await client.request("DELETE", f"/admin/keys/{target_id}")
    assert resp.status_code == 200
    assert "Key revoked" in resp.text


async def test_ui_namespaces_crud(client, bootstrap_key, session, assess_on):
    """Namespaces page: create, list with doc count, delete."""
    admin_key = await _login_cookie(client, bootstrap_key)
    client.cookies.set(_COOKIE, admin_key)

    # Create namespace
    resp = await client.post(
        "/admin/namespaces/create",
        data={"name": "test-ns", "display_name": "Test namespace"},
    )
    assert resp.status_code == 200
    assert "test-ns" in resp.text

    # List namespaces
    resp = await client.get("/admin/namespaces")
    assert resp.status_code == 200
    assert "test-ns" in resp.text

    # Delete namespace
    resp = await client.request("DELETE", "/admin/namespaces/test-ns")
    assert resp.status_code == 200
    assert "deleted" in resp.text.lower()

    # The reserved assess namespace cannot be created nor deleted (its row anchors the assess
    # traces' FK; plan assess-llm-runner)
    resp = await client.post(
        "/admin/namespaces/create", data={"name": "assess-discussion"}
    )
    assert resp.status_code == 403
    resp = await client.request("DELETE", "/admin/namespaces/assess-discussion")
    assert resp.status_code == 403
    resp = await client.get("/admin/namespaces")
    # the reserved row exists only where the assess branch ran; the refusals above hold either way
    assert ("assess-discussion" in resp.text) == assess_on


async def test_ui_audit_page(client, bootstrap_key, session):
    """Audit page renders with entries and pagination markup."""
    admin_key = await _login_cookie(client, bootstrap_key)
    client.cookies.set(_COOKIE, admin_key)

    # Generate some audit entries by making API calls
    for _ in range(3):
        await client.get(
            "/api/v1/api-keys",
            headers={"Authorization": f"Bearer {admin_key}"},
        )
    await asyncio.sleep(0.2)

    resp = await client.get("/admin/audit")
    assert resp.status_code == 200
    assert "Audit log" in resp.text
    assert "api-keys" in resp.text  # should see the endpoint in the table


async def test_ui_config_page(client, bootstrap_key):
    """Config page renders with masked secrets."""
    admin_key = await _login_cookie(client, bootstrap_key)
    client.cookies.set(_COOKIE, admin_key)

    resp = await client.get("/admin/config")
    assert resp.status_code == 200
    assert "System configuration" in resp.text
    assert "Active providers" in resp.text


# ---------------------------------------------------------------------------
# Namespace config PATCH (WI-3)
# ---------------------------------------------------------------------------
#
# These tests use short-lived sessions (via ``fresh_engine`` factory) for DB
# setup and verification instead of the long-lived ``session`` fixture. The
# test engine has ``pool_size=2, max_overflow=0``; holding the session while
# the HTTP request path also needs a connection (plus the audit background
# task scheduled inside the PATCH handler) can exhaust the pool and time out.


async def _seed_namespace(fresh_engine, ns_id: str, config: dict | None = None) -> None:
    """Insert (or replace) a namespace with the given config, releasing the
    connection immediately after commit."""
    import json

    cfg_json = json.dumps(config or {})
    async with fresh_engine() as s:
        await s.execute(text("DELETE FROM namespaces WHERE id = :ns"), {"ns": ns_id})
        await s.execute(
            text(
                "INSERT INTO namespaces (id, display_name, config) "
                "VALUES (:ns, :name, CAST(:cfg AS jsonb))"
            ),
            {"ns": ns_id, "name": f"Test {ns_id}", "cfg": cfg_json},
        )
        await s.commit()


async def _read_namespace_config(fresh_engine, ns_id: str) -> dict | None:
    """The row's config; None when the namespace has no row (the reserved one with assess off)."""
    async with fresh_engine() as s:
        result = await s.execute(
            text("SELECT config FROM namespaces WHERE id = :ns"), {"ns": ns_id}
        )
        return result.scalar_one_or_none()


async def test_namespace_config_patch_sets_grounding_mode(
    client, bootstrap_key, fresh_engine
):
    """PATCH with grounding_mode=hybrid persists in namespaces.config JSONB."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-set-grounding"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["namespace_id"] == ns_id
    assert body["config"] == {"grounding_mode": "hybrid"}

    # Allow the audit background task to complete before reading the DB
    await asyncio.sleep(0.2)
    stored = await _read_namespace_config(fresh_engine, ns_id)
    assert stored == {"grounding_mode": "hybrid"}


async def test_namespace_config_patch_rejects_unknown_key(
    client, bootstrap_key, fresh_engine
):
    """PATCH with unknown key returns 400 + ERR-ADMIN-006, includes key in message."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-unknown-key"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"not_a_real_key": "whatever"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 400, resp.text
    err = resp.json()["error"]
    assert err["code"] == "ERR-ADMIN-006"
    assert "not_a_real_key" in err["message"]


async def test_namespace_config_patch_rejects_invalid_value(
    client, bootstrap_key, fresh_engine
):
    """PATCH with grounding_mode='banana' returns 400 + ERR-ADMIN-007."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-invalid-value"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "banana"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 400, resp.text
    err = resp.json()["error"]
    assert err["code"] == "ERR-ADMIN-007"
    assert "banana" in err["message"]


async def test_namespace_config_patch_rejects_non_string_value(
    client, bootstrap_key, fresh_engine
):
    """Guard against clients (e.g. Moodle plugin) sending the wrong JSON type.

    42 is not in the allowed enum; the whitelist check rejects it regardless
    of runtime type. Without this test the behaviour would silently work
    today but could regress to a permissive type-coercing check.
    """
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-nonstring-value"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": 42},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 400, resp.text
    err = resp.json()["error"]
    assert err["code"] == "ERR-ADMIN-007"


async def test_namespace_config_patch_null_removes_key(
    client, bootstrap_key, fresh_engine
):
    """PATCH with null value removes the key from config (falls back to env default)."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-null-removes"
    await _seed_namespace(fresh_engine, ns_id)

    r1 = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "strict"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r1.status_code == 200
    assert r1.json()["config"] == {"grounding_mode": "strict"}

    r2 = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": None},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["config"] == {}

    await asyncio.sleep(0.2)
    stored = await _read_namespace_config(fresh_engine, ns_id)
    assert stored == {}


async def test_namespace_config_patch_is_partial(client, bootstrap_key, fresh_engine):
    """PATCH merges: existing keys not in the body are preserved.

    Seed with a "legacy" key that the whitelist does not recognise; it must
    survive the PATCH even though it is not writable via the API.
    """
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-partial-merge"
    await _seed_namespace(
        fresh_engine,
        ns_id,
        config={"grounding_mode": "strict", "legacy_field": "keep"},
    )

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"]["grounding_mode"] == "hybrid"
    assert body["config"]["legacy_field"] == "keep"


async def test_namespace_config_patch_not_found(client, bootstrap_key):
    """PATCH on non-existent namespace returns 404 + ERR-ADMIN-005."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    resp = await client.patch(
        "/api/v1/admin/namespaces/does-not-exist/config",
        json={"grounding_mode": "strict"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "ERR-ADMIN-005"


async def test_namespace_config_patch_requires_admin_scope(
    client, bootstrap_key, fresh_engine
):
    """PATCH with a non-admin (query-only) key returns 403."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-scope-check"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.post(
        "/api/v1/api-keys",
        json={"label": "query-only", "scopes": ["query"]},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 201
    query_key = resp.json()["key"]

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid"},
        headers={"Authorization": f"Bearer {query_key}"},
    )
    assert resp.status_code == 403, resp.text


async def test_namespace_config_patch_resolves_via_shared_helper(
    client, bootstrap_key, fresh_engine
):
    """End-to-end: PATCH → resolve_grounding_mode returns the persisted value.

    Proves WI-3 write path is read by FEAT-020's resolver with no cache in between.
    """
    from vektra_shared.namespace import resolve_grounding_mode

    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "wi3-end-to-end"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200
    await asyncio.sleep(0.2)  # let audit background task complete before re-using pool

    mode = await resolve_grounding_mode(ns_id, fresh_engine, default_mode="strict")
    assert mode == "hybrid"


# ---------------------------------------------------------------------------
# FEAT-014: show_sources per-namespace override
# ---------------------------------------------------------------------------


async def test_namespace_config_patch_sets_show_sources_false(
    client, bootstrap_key, fresh_engine
):
    """PATCH with show_sources=false persists as a bool in namespaces.config."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-show-sources-false"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"show_sources": False},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"] == {"show_sources": False}

    await asyncio.sleep(0.2)
    stored = await _read_namespace_config(fresh_engine, ns_id)
    assert stored == {"show_sources": False}


async def test_namespace_config_patch_sets_show_sources_true(
    client, bootstrap_key, fresh_engine
):
    """PATCH with show_sources=true persists the explicit override."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-show-sources-true"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"show_sources": True},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["config"] == {"show_sources": True}


async def test_namespace_config_patch_rejects_show_sources_non_bool(
    client, bootstrap_key, fresh_engine
):
    """show_sources is strictly bool: strings and ints are rejected with ERR-ADMIN-007."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-show-sources-nonbool"
    await _seed_namespace(fresh_engine, ns_id)

    for bad_value in ["true", 1, "yes"]:
        resp = await client.patch(
            f"/api/v1/admin/namespaces/{ns_id}/config",
            json={"show_sources": bad_value},
            headers={"Authorization": f"Bearer {admin_key}"},
        )
        assert resp.status_code == 400, (bad_value, resp.text)
        err = resp.json()["error"]
        assert err["code"] == "ERR-ADMIN-007"


async def test_namespace_config_patch_show_sources_partial_with_grounding(
    client, bootstrap_key, fresh_engine
):
    """show_sources and grounding_mode coexist; PATCH is partial across both keys."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-mixed-keys"
    await _seed_namespace(fresh_engine, ns_id)

    r1 = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid", "show_sources": False},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["config"] == {"grounding_mode": "hybrid", "show_sources": False}

    # Update only show_sources: grounding_mode must survive
    r2 = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"show_sources": True},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["config"] == {"grounding_mode": "hybrid", "show_sources": True}


async def test_namespace_config_patch_resolves_show_sources_via_shared_helper(
    client, bootstrap_key, fresh_engine
):
    """End-to-end: PATCH show_sources=False → resolve_show_sources returns False.

    Mirrors test_namespace_config_patch_resolves_via_shared_helper for the
    grounding_mode path. Proves the FEAT-014 write/read loop works with no
    cache or stale resolver in between.
    """
    from vektra_shared.namespace import resolve_show_sources

    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-resolver-end-to-end"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"show_sources": False},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    await asyncio.sleep(0.2)  # let audit background task complete before re-using pool

    # default_value=True would be the env-var fallback; the namespace override
    # must take precedence and force False.
    value = await resolve_show_sources(ns_id, fresh_engine, default_value=True)
    assert value is False


# ---------------------------------------------------------------------------
# GET /admin/namespaces/{id}/config (read-side symmetric to PATCH)
# ---------------------------------------------------------------------------


async def test_namespace_config_get_returns_empty_with_resolved_defaults(
    client, bootstrap_key, fresh_engine
):
    """Fresh namespace: config={} and resolved exposes hardcoded defaults."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-get-empty"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.get(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["namespace_id"] == ns_id
    assert body["config"] == {}
    # Hardcoded resolver defaults: grounding_mode="strict", show_sources=True.
    # In CI the env vars may shift these; assert the keys are present and bool/string-typed
    # rather than a fixed value, so the test stays independent of test env config.
    assert set(body["resolved"]) == {
        "grounding_mode",
        "show_sources",
        "citations_enabled",
    }
    assert body["resolved"]["grounding_mode"] in {"strict", "hybrid"}
    assert isinstance(body["resolved"]["show_sources"], bool)
    assert body["resolved"]["citations_enabled"] is False  # FEAT-021 default


async def test_namespace_config_get_reflects_stored_overrides(
    client, bootstrap_key, fresh_engine
):
    """After PATCH, GET returns the stored values in config and they win in resolved."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-get-overrides"
    await _seed_namespace(fresh_engine, ns_id)

    # Store both keys
    patch = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"grounding_mode": "hybrid", "show_sources": False},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert patch.status_code == 200, patch.text
    await asyncio.sleep(0.2)

    resp = await client.get(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["config"] == {"grounding_mode": "hybrid", "show_sources": False}
    # Resolver must mirror the stored value (no env fallback when key is set)
    assert body["resolved"]["grounding_mode"] == "hybrid"
    assert body["resolved"]["show_sources"] is False


async def test_namespace_config_get_404_on_missing(client, bootstrap_key):
    """Missing namespace → 404 ERR-ADMIN-005, mirroring the PATCH error."""
    admin_key = await _create_admin_key(client, bootstrap_key)

    resp = await client.get(
        "/api/v1/admin/namespaces/does-not-exist/config",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 404, resp.text
    err = resp.json()["error"]
    assert err["code"] == "ERR-ADMIN-005"


async def test_namespace_config_get_requires_admin_scope(
    client, bootstrap_key, fresh_engine
):
    """A non-admin (query-only) key must not be able to read the config."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat14-get-scope"
    await _seed_namespace(fresh_engine, ns_id)

    # Create a query-only key and attempt the GET with it
    create = await client.post(
        "/api/v1/api-keys",
        json={"label": "query-only", "scopes": ["query"]},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert create.status_code == 201, create.text
    query_key = create.json()["key"]

    resp = await client.get(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        headers={"Authorization": f"Bearer {query_key}"},
    )
    assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# FEAT-021: citations_enabled per-namespace setting
# ---------------------------------------------------------------------------


async def test_namespace_config_patch_sets_citations_enabled(
    client, bootstrap_key, fresh_engine
):
    """PATCH with citations_enabled=true persists as a bool in namespaces.config."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat21-citations-true"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"citations_enabled": True},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["config"] == {"citations_enabled": True}

    await asyncio.sleep(0.2)
    stored = await _read_namespace_config(fresh_engine, ns_id)
    assert stored == {"citations_enabled": True}


async def test_namespace_config_patch_rejects_citations_enabled_non_bool(
    client, bootstrap_key, fresh_engine
):
    """citations_enabled is strictly bool: strings are rejected with ERR-ADMIN-007."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    ns_id = "feat21-citations-nonbool"
    await _seed_namespace(fresh_engine, ns_id)

    resp = await client.patch(
        f"/api/v1/admin/namespaces/{ns_id}/config",
        json={"citations_enabled": "yes"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 400, resp.text
    err = resp.json()["error"]
    assert err["code"] == "ERR-ADMIN-007"


async def test_namespace_config_patch_refuses_the_reserved_assess_namespace(
    client, bootstrap_key, fresh_engine, assess_on
):
    """assess-discussion (the assess branch's reserved row) holds assess traces only: its config
    is not writable. The refusal is the platform's, by id: it holds with assess off too, where
    the row does not exist (and the PATCH must not create it)."""
    admin_key = await _create_admin_key(client, bootstrap_key)
    before = await _read_namespace_config(fresh_engine, "assess-discussion")
    assert (before is not None) == assess_on
    resp = await client.patch(
        "/api/v1/admin/namespaces/assess-discussion/config",
        json={"grounding_mode": "hybrid"},
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "ERR-NAMESPACE-001"
    await asyncio.sleep(0.2)
    assert await _read_namespace_config(fresh_engine, "assess-discussion") == before
