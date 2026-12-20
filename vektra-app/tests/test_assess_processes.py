"""Assess worker and parser entrypoints (plan assess-foundations 6.1b, 6.2, 6.3, 6.5).

The entrypoints are run as real subprocesses where the claim is about the process
(exit codes when disabled); the checks are driven into refusal with real files.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from vektra_app import assess_parser, assess_worker
from vektra_shared.startup import StartupValidationError

_TESTS = str(Path(__file__).resolve().parent)
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)
import lms_stub  # noqa: E402


@pytest.fixture(autouse=True)
def _lms_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker loads its LMS provider at startup (ADR-0033 D2). The platform installs none
    (ADR-0033 D6), so the stub of ``lms_stub`` is offered as the installed group and named here,
    and every check below reaches the step it is about. Tests of the provider step unset it."""
    lms_stub.install(monkeypatch.setattr)
    monkeypatch.setenv("VEKTRA_ASSESS_LMS_PROVIDER", lms_stub.NAME)


def _run_module(module: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("VEKTRA_")}
    return subprocess.run(
        [sys.executable, "-m", module],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def _worker_keys(d: Path, extra: set[str] = frozenset()) -> Path:  # type: ignore[assignment]
    from vektra_assess.keys import KEY_MATRIX, Need, generate

    full = d.parent / f"full-{d.name}"
    generate(full)
    d.mkdir()
    for name, spec in KEY_MATRIX.items():
        if spec.worker is Need.REQUIRED or name in extra:
            (d / name).write_bytes((full / name).read_bytes())
            os.chmod(d / name, 0o400)
    lms_stub.write_secret(d)  # the secret the worker's provider declares (2a-4b.13)
    return d


# --- disabled: both entrypoints refuse to run (6.1b) --------------------------


@pytest.mark.parametrize(
    "module", ["vektra_app.assess_worker", "vektra_app.assess_parser"]
)
def test_entrypoint_exits_nonzero_when_disabled(module: str) -> None:
    res = _run_module(module, {})
    assert res.returncode == 2, res.stderr
    assert "VEKTRA_ASSESS_ENABLED is not true" in res.stderr


def test_worker_entry_does_not_import_the_api() -> None:
    code = (
        "import sys, vektra_app.assess_worker, vektra_app.assess_parser; "
        "bad=[m for m in ('vektra_app.main','vektra_index','vektra_ingest','torch') if m in sys.modules]; "
        "print(bad)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.stdout.strip() == "[]", out.stderr


# --- worker checks (6.2, 6.5) -------------------------------------------------


def test_worker_refuses_with_torch_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "torch", object())
    with pytest.raises(
        StartupValidationError, match=r"forbidden modules loaded .*'torch'"
    ):
        assess_worker.assert_import_ceiling()


async def test_worker_run_checks_hits_ceiling_before_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv(
        "VEKTRA_ASSESS_WORKER_DATABASE_URL", "postgresql+asyncpg://w@127.0.0.1:1/db"
    )
    monkeypatch.setitem(sys.modules, "torch", object())
    with pytest.raises(StartupValidationError, match="torch"):
        await assess_worker.run_checks()


@pytest.mark.parametrize("flag", ["VEKTRA_ASSESS_RESET_NOTICE_ENABLED"])
async def test_worker_refuses_the_flags_not_in_this_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """CodeRabbit nitpick (PR #179): the worker, not only the API, refuses to start with the
    REQ-092 reset-notice flag on (the RAG flag is the FEAT-028 operator flag, accepted)."""
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv(flag, "true")
    with pytest.raises(StartupValidationError, match="not available in this release"):
        await assess_worker.run_checks()


async def test_worker_reports_an_out_of_bounds_setting_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 12b: a rejected setting is a StartupValidationError naming the variable, and the
    rejected value (a DSN can carry a password) is not echoed."""
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv("VEKTRA_ASSESS_WORKER_POOL_SIZE", "4242")
    with pytest.raises(StartupValidationError) as exc:
        await assess_worker.run_checks()
    assert "VEKTRA_ASSESS_WORKER_POOL_SIZE" in exc.value.detail
    assert "4242" not in exc.value.detail
    assert "VEKTRA_ASSESS_WORKER_POOL_SIZE" in exc.value.remediation


async def test_worker_refuses_api_only_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w", {"assess_token_signing"})
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    with pytest.raises(
        StartupValidationError, match="assess_token_signing: forbidden for worker"
    ):
        await assess_worker.run_checks()


async def test_worker_refuses_main_dsn_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv("VEKTRA_DATABASE_URL", "postgresql+asyncpg://vektra:a@db/vektra")
    monkeypatch.setenv(
        "VEKTRA_ASSESS_WORKER_DATABASE_URL", "postgresql+asyncpg://vektra@db/vektra"
    )
    with pytest.raises(StartupValidationError, match="same user"):
        await assess_worker.run_checks()


# --- parser (6.3) --------------------------------------------------------------


def test_parser_refuses_secrets_and_dsn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    d = tmp_path / "s"
    d.mkdir()
    (d / "assess_kek").write_text("{}")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    with pytest.raises(
        StartupValidationError, match="assess_kek: forbidden for parser"
    ):
        assess_parser.check_environment()
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("VEKTRA_ASSESS_WORKER_DATABASE_URL", "postgresql://x")
    with pytest.raises(
        StartupValidationError,
        match="VEKTRA_ASSESS_WORKER_DATABASE_URL must not be set",
    ):
        assess_parser.check_environment()


def test_parser_import_ceiling_in_a_fresh_process() -> None:
    """What the parser process really holds after importing its serving code."""
    code = (
        "import sys; from vektra_app import assess_parser; "
        "from vektra_assess.parser_sidecar import server; "
        "assess_parser.assert_import_ceiling(); print('ceiling ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.stdout.strip() == "ceiling ok", out.stderr


def test_a_parsing_child_holds_no_shared_kernel_and_no_structlog() -> None:
    """Review of #203: the forkserver preloads ``vektra_assess.parser_sidecar.child`` and every
    parsing child inherits what that import loaded, package ``__init__`` included. A child
    holds the parser and the stdlib, never ``vektra_shared`` or ``structlog``."""
    code = (
        "import sys; import vektra_assess.parser_sidecar.child; "
        "loaded = list(sys.modules); "  # what the forkserver preload leaves to a child
        "from vektra_app import assess_parser; "
        "assess_parser.assert_child_import_ceiling(loaded); print('child ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.stdout.strip() == "child ok", out.stderr[-2000:]


def test_the_api_logging_setup_registers_the_assess_prefix() -> None:
    """The registration moved out of ``vektra_assess/__init__`` (review of #203) into the
    composition roots that configure logging: the API's ``configure_structlog``..."""
    code = (
        "import vektra_app.main as m; from vektra_shared import log_safety as s; "
        "before = s.strict_logger_prefixes(); m.configure_structlog(); "
        "print(before, s.strict_logger_prefixes())"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.stdout.strip() == "() ('vektra_assess',)", out.stderr[-2000:]


def test_the_worker_registers_the_assess_prefix_before_configuring_logging() -> None:
    """... and the worker's ``main`` (checked on the source: running it starts the job loop)."""
    import inspect

    src = inspect.getsource(assess_worker.main)
    assert src.index("register_strict_logger_prefix(LOGGER_PREFIX)") < src.index(
        "configure_assess_worker_logging()"
    )


def test_the_child_ceiling_refuses_the_shared_kernel_and_structlog() -> None:
    for bad in ("vektra_shared", "vektra_shared.log_safety", "structlog", "httpx"):
        with pytest.raises(StartupValidationError, match="parsing child"):
            assess_parser.assert_child_import_ceiling(["vektra_assess", bad])
    assess_parser.assert_child_import_ceiling(
        ["vektra_assess", "vektra_assess.parser_sidecar.child", "json"]
    )


def test_parser_ceiling_refuses_forbidden_and_stray_modules() -> None:
    for bad in ("sqlalchemy", "httpx", "torch", "vektra_shared.db", "vektra_index.x"):
        with pytest.raises(StartupValidationError, match="forbidden modules"):
            assess_parser.assert_import_ceiling(["vektra_assess.parser_protocol", bad])
    for stray in (
        "vektra_assess.worker",
        "vektra_lms_moodle.client",
        "vektra_assess.crypto",
    ):
        with pytest.raises(StartupValidationError, match="forbidden modules"):
            assess_parser.assert_import_ceiling([stray])
    assess_parser.assert_import_ceiling(
        [
            "vektra_assess",
            "vektra_assess.config",
            "vektra_assess.keys",
            "vektra_assess.parser_sidecar.server",
            "vektra_assess.parser_protocol",
        ]
    )


def test_server_config_has_one_source_the_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from vektra_assess.config import VektraAssessSettings

    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_POOL", "5")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_TIMEOUT_S", "7.5")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_MAX_CHARS", "5000")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_MAX_PAGES", "10")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_MAX_FILE_BYTES", "2048")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_RLIMIT_AS_MB", "300")
    monkeypatch.setenv("VEKTRA_ASSESS_PARSER_SOCKET", str(tmp_path / "s.sock"))
    cfg = assess_parser.build_server_config(VektraAssessSettings())
    assert (cfg.pool, cfg.timeout_s, cfg.max_chars, cfg.max_pages) == (5, 7.5, 5000, 10)
    assert (cfg.max_file_bytes, cfg.rlimit_as) == (2048, 300 * 1024 * 1024)
    assert cfg.socket_path == tmp_path / "s.sock"


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("VEKTRA_ASSESS_PARSER_POOL", "abc"),
        ("VEKTRA_ASSESS_PARSER_POOL", "99"),
        ("VEKTRA_ASSESS_PARSER_TIMEOUT_S", "fast"),
        ("VEKTRA_ASSESS_PARSER_MAX_PAGES", "0"),
    ],
)
def test_malformed_parser_settings_exit_cleanly_not_with_a_traceback(
    var: str, value: str
) -> None:
    res = _run_module(
        "vektra_app.assess_parser", {"VEKTRA_ASSESS_ENABLED": "true", var: value}
    )
    assert res.returncode == 2, res.stderr
    assert var in res.stderr and "Traceback" not in res.stderr


def test_api_entry_does_not_import_the_parser_entry() -> None:
    code = (
        "import sys, vektra_app.main; "
        "print([m for m in sys.modules if m.startswith(('vektra_app.assess_parser', "
        "'vektra_assess.parser_sidecar'))])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=300
    )
    assert out.stdout.strip() == "[]", out.stdout + out.stderr


# --- worker positive path against a real Postgres (integration) ---------------


@pytest.mark.integration
async def test_worker_checks_against_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = pytest.importorskip("docker", reason="docker SDK not installed")
    try:
        docker.from_env().ping()
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"Docker not available: {exc}")
    from sqlalchemy import text
    from sqlalchemy.engine import URL, make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("pgvector/pgvector:0.8.7-pg16") as c:
        admin = c.get_connection_url().replace(
            "postgresql+psycopg2://", "postgresql+asyncpg://"
        )
        d = _worker_keys(tmp_path / "w")
        pw = (d / "assess_db_worker_password").read_text().strip()
        eng = create_async_engine(admin, isolation_level="AUTOCOMMIT")
        async with eng.connect() as conn:
            await conn.execute(
                text(
                    f"CREATE ROLE vektra_assess_worker LOGIN PASSWORD '{pw}' NOSUPERUSER NOINHERIT"
                )
            )
        await eng.dispose()
        u = make_url(admin)
        worker_url = URL.create(
            u.drivername, "vektra_assess_worker", None, u.host, u.port, u.database
        )
        monkeypatch.setenv(
            "VEKTRA_ASSESS_WORKER_DATABASE_URL",
            worker_url.render_as_string(hide_password=False),
        )
        # In a fresh process: the import ceiling is process-wide, and this pytest
        # session has long since imported vektra_index through other tests.
        code = (
            "import asyncio, sys\n"
            f"sys.path.insert(0, {_TESTS!r})\n"
            "import lms_stub\n"
            "lms_stub.install()\n"
            "from sqlalchemy import text\n"
            "import vektra_app.assess_worker as w\n"
            "async def m():\n"
            "    e = await w.run_checks()\n"
            "    async with e.connect() as c:\n"
            "        print((await c.execute(text('SELECT current_user'))).scalar())\n"
            "    await e.dispose()\n"
            "asyncio.run(m())\n"
        )
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("VEKTRA_")},
            "VEKTRA_ASSESS_ENABLED": "true",
            "VEKTRA_ASSESS_LMS_PROVIDER": lms_stub.NAME,  # loaded at startup (ADR-0033 D2)
            "VEKTRA_ASSESS_SECRETS_DIR": str(d),
            "VEKTRA_DATABASE_URL": admin,
            "VEKTRA_ASSESS_WORKER_DATABASE_URL": worker_url.render_as_string(
                hide_password=False
            ),
            # plan 10b: a production worker needs its relay (checked before the database)
            "VEKTRA_ASSESS_SMTP_HOST": "relay.example.org",
            "VEKTRA_ASSESS_SMTP_FROM": "vektra@example.org",
            "VEKTRA_ASSESS_OPERATOR_EMAIL": "ops@example.org",
        }
        res = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "vektra_assess_worker"


# --- docker/entrypoint.sh targets (6.4) ----------------------------------------

ENTRYPOINT = Path(__file__).resolve().parents[2] / "docker" / "entrypoint.sh"


def _entry(tmp_path: Path, target: str, assess: str | None = None) -> tuple[int, str]:
    """Run the entrypoint with stub python/alembic that log their argv.

    ``python -m vektra_app.assess_switch`` is NOT stubbed: the entrypoint asks the same
    helper as the API which branches to migrate, so these tests prove both agree."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.unlink(missing_ok=True)
    for tool in ("python", "alembic"):
        stub = bindir / tool
        real = (
            f'if [ "$1 $2" = "-m vektra_app.assess_switch" ]; then exec "{sys.executable}" "$@"; fi\n'
            if tool == "python"
            else ""
        )
        stub.write_text(f'#!/bin/sh\n{real}echo "{tool} $*" >> "{log}"\n')
        stub.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin"}
    if assess is not None:
        env["VEKTRA_ASSESS_ENABLED"] = assess
    res = subprocess.run(
        ["sh", str(ENTRYPOINT), target], env=env, capture_output=True, text=True
    )
    return res.returncode, (log.read_text() if log.exists() else "") + res.stderr


@pytest.mark.parametrize("assess", [None, "false", "0", "no", "off", "maybe"])
@pytest.mark.parametrize("target", ["server", "migrate"])
def test_disabled_assess_migrates_the_platform_branch_only(
    tmp_path: Path, target: str, assess: str | None
) -> None:
    """ADR-0033 D7: with assess off, no assess revision runs (no table, role or function, and
    no CREATEROLE needed); the server then starts as before."""
    code, calls = _entry(tmp_path, target, assess)
    assert code == 0
    lines = [line for line in calls.splitlines() if line.startswith("alembic")]
    assert lines == ["alembic upgrade platform@head"]
    assert "assess@head" not in calls
    assert ("python -m vektra_app.main" in calls) == (target == "server")


@pytest.mark.parametrize("assess", ["true", "TRUE", "1", "yes", "on"])
@pytest.mark.parametrize("target", ["server", "migrate"])
def test_enabled_assess_migrates_its_branch_after_the_platform(
    tmp_path: Path, target: str, assess: str
) -> None:
    code, calls = _entry(tmp_path, target, assess)
    assert code == 0
    lines = [line for line in calls.splitlines() if line.startswith("alembic")]
    assert lines == ["alembic upgrade platform@head", "alembic upgrade assess@head"]
    if target == "server":  # migrations first, then the server
        assert calls.splitlines()[-1] == "python -m vektra_app.main"


@pytest.mark.parametrize(
    "assess",
    [None, "", "false", "0", "no", "off", "maybe", "true", "TRUE", "1", "yes", "on"],
)
def test_the_entrypoint_and_the_api_read_the_switch_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, assess: str | None
) -> None:
    """Review of #206: one helper decides (``assess_switch.assess_enabled``): the branches
    the entrypoint migrates are exactly the ones the API's schema step requires."""
    from vektra_app import assess_switch

    if assess is None:
        monkeypatch.delenv("VEKTRA_ASSESS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", assess)
    want = assess_switch.migration_branches()
    _, calls = _entry(tmp_path, "migrate", assess)
    migrated = tuple(
        line.split()[-1].removesuffix("@head")
        for line in calls.splitlines()
        if line.startswith("alembic upgrade")
    )
    assert migrated == want


@pytest.mark.parametrize(
    ("target", "module"),
    [
        ("assess-worker", "vektra_app.assess_worker"),
        ("assess-parser", "vektra_app.assess_parser"),
    ],
)
def test_assess_targets_exec_their_module_without_migrations(
    tmp_path: Path, target: str, module: str
) -> None:
    code, calls = _entry(tmp_path, target)
    assert code == 0
    assert calls.strip() == f"python -m {module}"
    assert "alembic" not in calls


def test_no_generic_worker_target(tmp_path: Path) -> None:
    code, out = _entry(tmp_path, "worker")
    assert code == 1
    assert "assess-worker, assess-parser" in out


# --- job loop composition (plan assess-job-loop, group C) ---------------------


def _checked(monkeypatch: pytest.MonkeyPatch, **env: str):  # type: ignore[no-untyped-def]
    """A ``Checked`` over a lazy engine: composition never connects until it is started."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from vektra_assess.config import VektraAssessSettings

    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    url = "postgresql+asyncpg://vektra_assess_worker:x@127.0.0.1:1/db"
    settings = VektraAssessSettings()
    # the provider the startup checks load (ADR-0033 D2): built, never connected here
    return assess_worker.Checked(
        create_async_engine(url),
        settings,
        url,
        lms=asyncio.run(assess_worker._load_lms(settings)),
    )


def test_unbound_slots_refuse_to_compose_with_the_owner_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = _checked(monkeypatch)
    with pytest.raises(StartupValidationError) as exc:
        assess_worker._compose(checked)
    text = exc.value.to_plain_text()
    assert "job:transcript_generate" in text and "job:setup_check" in text
    assert "VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND" in text


def test_development_override_composes_with_only_framework_slots_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked = _checked(monkeypatch, VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true")
    _runtime, scheduler, heartbeat, control, _acquire, _audit = assess_worker._compose(
        checked
    )
    assert heartbeat.state == "starting"
    assert not control.connected
    # the heartbeat and the cleanup are the only bodies this plan writes
    unbound = {t.name for t in scheduler._ticks if not t.bound}
    assert not ({"heartbeat", "job_cleanup", "lease_reaper"} & unbound)
    assert {"setup_check"} <= unbound  # the session ticks are bound (plan 8)
    assert "purge" not in unbound  # plan 12: the purge needs nothing but the database
    assert "sweeper" not in unbound
    assert "outage_probe" not in unbound  # M4.2


async def test_unbound_override_is_refused_outside_development(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv("VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND", "true")
    monkeypatch.setenv("VEKTRA_ENV", "production")
    with pytest.raises(
        StartupValidationError, match="ALLOW_UNBOUND=true is only honoured"
    ):
        await assess_worker.run_checks()


def test_the_worker_keys_bind_the_preflight_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plan assess-session-lifecycle M1.5: with the worker's keys the preflight slot is bound;
    without them (no key matrix passed) it stays unbound and startup refuses."""
    import os

    from vektra_assess.jobs import JobKind
    from vektra_assess.keys import AssessKeyring, Credentials

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_LLM_MODEL="openai/test-model",
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    # the session keys AND every secret the provider declares (#205 review 2, finding 4)
    provider_secrets = {
        name: Credentials(name, {}) for name in checked.lms.required_secrets
    }
    keyed = assess_worker.Checked(
        checked.engine,
        checked.settings,
        checked.worker_url,
        {**{name: ring for name in assess_worker.SESSION_KEYS}, **provider_secrets},
        lms=checked.lms,
    )
    runtime, *_ = assess_worker._compose(keyed)
    bound = {k for k, spec in runtime._handlers.items() if spec.bound}
    assert JobKind.PREFLIGHT in bound
    runtime, *_ = assess_worker._compose(checked)
    assert JobKind.PREFLIGHT not in {
        k for k, spec in runtime._handlers.items() if spec.bound
    }


async def test_privacy_override_is_refused_outside_development(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.setenv("VEKTRA_ASSESS_PRIVACY_ALLOW_UNSET", "true")
    monkeypatch.setenv("VEKTRA_ENV", "production")
    with pytest.raises(
        StartupValidationError, match="PRIVACY_ALLOW_UNSET=true is only"
    ):
        await assess_worker.run_checks()


def test_invalid_job_policy_refuses_to_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_JOB_PURGE_BUDGET_S="60",
        VEKTRA_ASSESS_JOB_PURGE_LEASE_S="100",
    )
    with pytest.raises(StartupValidationError, match="at least 2 x budget_s"):
        assess_worker._compose(checked)


def test_one_pool_serves_the_worker_within_the_connection_budget() -> None:
    engine = assess_worker.make_engine(
        "postgresql+asyncpg://vektra_assess_worker:x@127.0.0.1:1/db", 5
    )
    pool = engine.pool
    assert (pool.size(), pool._max_overflow) == (5, 0)
    assert pool._timeout == 15


def test_asyncpg_dsn_drops_the_sqlalchemy_driver() -> None:
    assert (
        assess_worker._asyncpg_dsn("postgresql+asyncpg://u:p@h:5432/d")
        == "postgresql://u:p@h:5432/d"
    )


def test_check_imports_flag_loads_the_whole_composition_under_the_ceiling() -> None:
    """The plan's ``--check-imports``: the worker's real import set, in a fresh process."""
    out = subprocess.run(
        [sys.executable, "-m", "vektra_app.assess_worker", "--check-imports"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ceiling ok"


def test_the_ceiling_also_forbids_the_vektra_api_stack() -> None:
    for module in ("uvicorn", "vektra_learn"):
        with pytest.raises(StartupValidationError, match=module):
            assess_worker.assert_import_ceiling([module])
    # fastapi arrives with litellm (a third-party import), so it cannot be forbidden
    assess_worker.assert_import_ceiling(["fastapi", "starlette"])


async def test_notify_self_test_failure_refuses_to_start_naming_the_pooler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance: the worker refuses to start when the NOTIFY self-test fails."""
    import asyncio
    from types import SimpleNamespace

    from vektra_assess.config import VektraAssessSettings
    from vektra_assess.worker.listener import ControlConnectionError

    class Control:
        async def start(self) -> None:
            raise ControlConnectionError(
                "LISTEN/NOTIFY self-test failed: is the worker DSN behind a transaction-mode pooler?"
            )

    parts = (None, None, None, Control(), None, None)
    monkeypatch.setattr(assess_worker, "_compose", lambda checked, bindings=None: parts)
    with pytest.raises(StartupValidationError, match="transaction-mode pooler"):
        await assess_worker._serve(  # type: ignore[arg-type]
            SimpleNamespace(settings=VektraAssessSettings()), asyncio.Event()
        )


async def test_startup_that_never_finishes_is_refused_with_a_structured_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding: a stuck statement before 'ready' must not hang the process."""
    import asyncio
    from types import SimpleNamespace

    from vektra_assess.config import VektraAssessSettings

    class Control:
        async def start(self) -> None:
            await asyncio.sleep(3600)

        async def stop(self) -> None:
            return None

    parts = (None, None, None, Control(), None, None)
    monkeypatch.setattr(assess_worker, "_compose", lambda checked, bindings=None: parts)
    settings = SimpleNamespace(
        worker_wedge_exit_s=0.2, worker_drain_s=1.0
    )  # a short window for the test
    _ = VektraAssessSettings  # the real settings class validates the minimum of 10 s
    with pytest.raises(StartupValidationError, match="startup did not complete within"):
        await assess_worker._serve(  # type: ignore[arg-type]
            SimpleNamespace(settings=settings), asyncio.Event()
        )


def test_the_provider_secret_binds_the_setup_check_handler_and_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web-service plan, task F4 (carried over to assess-job-loop): kind ``setup_check`` in
    its own pool with the 120 s hard timeout, plus the daily tick that also runs on startup; the
    parser's ``parser_sidecar_running`` item is part of the registry the handler runs."""
    from vektra_assess.jobs import JobKind
    from vektra_assess.keys import Credentials
    from vektra_assess.worker import setup_items

    # the setup-check module of vektra-assess, reached through the worker's own items module
    check_mod = sys.modules[setup_items.builtin_registry.__module__]
    pluggable_items = check_mod.PLUGGABLE_ITEMS

    checked = _checked(monkeypatch, VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true")
    keyed = assess_worker.Checked(
        checked.engine,
        checked.settings,
        checked.worker_url,
        {lms_stub.STUB_SECRET: Credentials(lms_stub.STUB_SECRET, {})},
        lms=checked.lms,
    )
    runtime, scheduler, *_ = assess_worker._compose(keyed)
    spec = runtime._handlers[JobKind.SETUP_CHECK]
    assert spec.bound and spec.pool == "setup" and spec.budget_s == 120
    assert spec.lease_s >= 2 * spec.budget_s
    assert "setup" in runtime._pools
    tick = next(t for t in scheduler._ticks if t.name == "setup_check")
    assert tick.bound and tick.run_on_startup and tick.interval_s == 86_400
    parts = assess_worker._setup_check_parts(keyed)
    # every pluggable item has its contributor (none is MISSING as not_registered)
    assert set(pluggable_items) <= set(parts.registry.names())
    # two compositions do not register into one shared registry (it would raise)
    assess_worker._setup_check_parts(keyed)
    # without the key matrix nothing of the setup check is bound
    runtime, scheduler, *_ = assess_worker._compose(checked)
    assert not runtime._handlers[JobKind.SETUP_CHECK].bound
    assert not next(t for t in scheduler._ticks if t.name == "setup_check").bound


def test_one_lms_provider_serves_every_lms_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding 3, on the Protocol (ADR-0033 D2): the session handlers and the setup check
    share the ONE provider the startup checks loaded, so one rate cap, one breaker registry and
    one connection pool; the composition never loads or builds a second one."""
    import os

    from vektra_assess.keys import AssessKeyring, Credentials
    from vektra_assess.worker import setup_check, start_source

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_LLM_MODEL="openai/test-model",
    )
    used: list[object] = []
    loads: list[object] = []
    real_source = start_source.LmsStartSource.__init__
    real_handler = setup_check.make_setup_check_handler

    def source_init(self: object, provider: object, *a: object, **k: object) -> None:
        used.append(provider)
        real_source(self, provider, *a, **k)  # type: ignore[arg-type]

    def handler(engine: object, provider: object, *a: object, **k: object) -> object:
        used.append(provider)
        return real_handler(engine, provider, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(start_source.LmsStartSource, "__init__", source_init)
    monkeypatch.setattr(setup_check, "make_setup_check_handler", handler)
    monkeypatch.setattr(assess_worker, "_load_lms", lambda *a, **k: loads.append(a))
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {name: ring for name in assess_worker.SESSION_KEYS}
    keys[lms_stub.STUB_SECRET] = Credentials(lms_stub.STUB_SECRET, {})
    full = assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )
    assess_worker._compose(full)
    assert len(used) == 2 and all(p is checked.lms for p in used)
    assert loads == []


def test_the_smtp_item_gets_the_probe_tick_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review finding 1: the setup-check item ``smtp_probe`` can run the same bounded probe the
    tick runs, so a missing or stale row is probed instead of failing for a day."""
    import os

    from vektra_assess.keys import AssessKeyring, Credentials
    from vektra_assess.worker import setup_items

    got: dict[str, object] = {}
    real = setup_items.register_worker_items

    def spy(*a: object, **k: object) -> None:
        got.update(k)
        real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(setup_items, "register_worker_items", spy)
    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_SMTP_HOST="relay.uni.example",
        VEKTRA_ASSESS_SMTP_FROM="vektra@uni.example",
        VEKTRA_ASSESS_RECIPIENT_DOMAINS="uni.example",
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {
        "assess_transcript_kek": ring,
        "assess_teacher_config_private": ring,
        "assess_smtp": Credentials("assess_smtp", {}),
        lms_stub.STUB_SECRET: Credentials(lms_stub.STUB_SECRET, {}),
    }
    full = assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )
    _runtime, scheduler, *_ = assess_worker._compose(full)
    tick = next(t for t in scheduler._ticks if t.name == "smtp_probe")
    assert got["smtp_configured"] is True
    assert got["smtp_probe"] is tick.body is not None


def _plan_statuses() -> dict[str, str]:
    """plan file stem -> status cell, from the plan table of .s2s/plans/INDEX-ASSESS.md."""
    import re

    index = Path(__file__).resolve().parents[2] / ".s2s" / "plans" / "INDEX-ASSESS.md"
    out: dict[str, str] = {}
    for line in index.read_text().splitlines():
        m = re.match(
            r"\|[^|]*\|\s*\[[^\]]*\]\(([^)]*?)\.md\)\s*\|.*\|\s*([^|]*?)\s*\|$", line
        )
        if m:
            out[Path(m.group(1)).name] = m.group(2)
    return out


def _fully_keyed(monkeypatch: pytest.MonkeyPatch, **env: str) -> assess_worker.Checked:
    """The production worker's composition input with every worker key and a relay."""
    import os

    from vektra_assess.keys import AssessKeyring, Credentials

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_LLM_MODEL="openai/test-model",
        VEKTRA_ASSESS_SMTP_HOST="relay.uni.example",
        VEKTRA_ASSESS_SMTP_FROM="vektra@uni.example",
        VEKTRA_ASSESS_RECIPIENT_DOMAINS="uni.example",
        VEKTRA_ASSESS_OPERATOR_EMAIL="ops@uni.example",
        **env,
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {name: ring for name in assess_worker.SESSION_KEYS}
    keys |= {
        "assess_smtp": Credentials("assess_smtp", {}),
        lms_stub.STUB_SECRET: Credentials(lms_stub.STUB_SECRET, {}),
    }
    return assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )


def test_a_fully_keyed_production_worker_composes_with_no_unbound_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release blocker (2026-11-10): ``rotate_keys`` had no handler, so with assess enabled and
    no development override ``assert_all_bound`` refused every production start. Key rotation is
    the operator CLI (``python -m vektra_assess.keys rewrap``); the job kind is gone (0044), and a
    fully keyed production composition must now bind every slot."""
    from vektra_assess.worker import slots

    full = _fully_keyed(monkeypatch)
    assert full.settings.worker_allow_unbound is False
    runtime, scheduler, *_ = assess_worker._compose(full)  # no StartupValidationError
    assert all(s.bound for s in runtime._handlers.values())
    assert all(t.bound for t in scheduler._ticks)
    assert slots.expected_unbound() == set()
    assert slots.PENDING_OWNER_PLANS == frozenset()


def test_the_unbound_production_slots_are_exactly_the_documented_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard (2026-11-08): the setup_check binding was "carried over" between two completed plans
    and bound by neither, so the production worker could not start. The real composition, with
    every worker key and a relay, may leave unbound only the slots of plans still pending in
    INDEX-ASSESS and the open decisions recorded in ``slots.OPEN_DECISIONS``."""
    from vektra_assess.worker import slots

    full = _fully_keyed(monkeypatch, VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true")
    runtime, scheduler, *_ = assess_worker._compose(full)
    unbound = {f"job:{k.value}" for k, s in runtime._handlers.items() if not s.bound}
    unbound |= {f"tick:{t.name}" for t in scheduler._ticks if not t.bound}
    assert unbound == slots.expected_unbound(), (
        f"unbound but not allowlisted: {sorted(unbound - slots.expected_unbound())}; "
        f"allowlisted but bound: {sorted(slots.expected_unbound() - unbound)}"
    )

    statuses = _plan_statuses()
    for plan in slots.PENDING_OWNER_PLANS:
        assert plan in statuses, plan
        assert not statuses[plan].startswith("completed"), (
            f"{plan} is completed: its slots must be bound, not allowlisted"
        )
    owners = {f"job:{k.value}": o for k, o in slots.HANDLER_OWNERS.items()}
    owners |= {f"tick:{n}": o for n, o in slots.TICK_OWNERS.items()}
    for slot in slots.OPEN_DECISIONS:
        # an open decision is only for a slot whose owner is done; otherwise it is just pending
        assert statuses[owners[slot]].startswith("completed"), slot


# --- transcript delivery (plan assess-transcript-delivery 10b) ----------------------------


def test_the_worker_refuses_to_run_without_a_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vektra_assess.config import VektraAssessSettings

    with pytest.raises(StartupValidationError, match="VEKTRA_ASSESS_SMTP_HOST"):
        assess_worker.assert_smtp_configured(VektraAssessSettings())
    relay = {
        "VEKTRA_ASSESS_SMTP_HOST": "relay.uni.example",
        "VEKTRA_ASSESS_SMTP_FROM": "vektra@uni.example",
    }
    # the operator alerts (REQ-071) need their address: refused by name, before the database
    with pytest.raises(StartupValidationError, match="VEKTRA_ASSESS_OPERATOR_EMAIL"):
        assess_worker.assert_smtp_configured(VektraAssessSettings.model_validate(relay))
    assess_worker.assert_smtp_configured(
        VektraAssessSettings.model_validate(
            {**relay, "VEKTRA_ASSESS_OPERATOR_EMAIL": "ops@uni.example"}
        )
    )
    # development override: the delivery slots stay unbound instead
    assess_worker.assert_smtp_configured(
        VektraAssessSettings.model_validate(
            {"VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND": True}
        )
    )


@pytest.mark.parametrize(
    "data",
    [
        {"username": "u"},
        {"password": "p"},
        {"username": "", "password": "p"},
        {"username": 1, "password": "p"},
    ],
)
def test_the_smtp_account_is_both_fields_or_none(data: dict[str, object]) -> None:
    from vektra_assess.config import VektraAssessSettings
    from vektra_assess.keys import Credentials

    settings = VektraAssessSettings.model_validate(
        {"VEKTRA_ASSESS_SMTP_HOST": "relay", "VEKTRA_ASSESS_SMTP_FROM": "v@uni.example"}
    )
    with pytest.raises(StartupValidationError, match="assess_smtp"):
        assess_worker.smtp_config(settings, Credentials("assess_smtp", data))
    none = assess_worker.smtp_config(settings, Credentials("assess_smtp", {}))
    assert none.username is None and none.port == 587 and none.tls_mode == "starttls"
    both = assess_worker.smtp_config(
        settings,
        Credentials("assess_smtp", {"username": "u", "password": "s3cr3t-relay-pw"}),
    )
    assert (both.username, both.password) == ("u", "s3cr3t-relay-pw")
    assert "s3cr3t-relay-pw" not in repr(both)


def test_a_configured_relay_binds_the_delivery_handler_and_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from vektra_assess.jobs import JobKind
    from vektra_assess.keys import AssessKeyring, Credentials

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_SMTP_HOST="relay.uni.example",
        VEKTRA_ASSESS_SMTP_FROM="vektra@uni.example",
        VEKTRA_ASSESS_RECIPIENT_DOMAINS="uni.example",
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {
        "assess_transcript_kek": ring,
        "assess_teacher_config_private": ring,
        "assess_smtp": Credentials("assess_smtp", {}),
    }
    keyed = assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )
    runtime, scheduler, *_ = assess_worker._compose(keyed)
    assert runtime._handlers[JobKind.TRANSCRIPT_DELIVER].bound
    bound = {t.name for t in scheduler._ticks if t.bound}
    assert {"delivery_retry", "smtp_probe"} <= bound
    # the teacher notification rides the same relay; the operator one needs its address
    assert runtime._handlers[JobKind.TEACHER_NOTIFY].bound
    assert not runtime._handlers[JobKind.OPERATOR_NOTIFY].bound
    with_ops = _checked(monkeypatch, VEKTRA_ASSESS_OPERATOR_EMAIL="ops@uni.example")
    runtime, *_ = assess_worker._compose(
        assess_worker.Checked(
            with_ops.engine,
            with_ops.settings,
            with_ops.worker_url,
            keys,
            lms=with_ops.lms,
        )
    )
    assert runtime._handlers[JobKind.OPERATOR_NOTIFY].bound
    assert runtime._handlers[JobKind.TEACHER_NOTIFY].bound
    # no relay configured: nothing of the delivery is bound
    runtime, scheduler, *_ = assess_worker._compose(checked)
    assert not runtime._handlers[JobKind.TRANSCRIPT_DELIVER].bound
    assert not runtime._handlers[JobKind.TEACHER_NOTIFY].bound
    assert not {"delivery_retry", "smtp_probe"} & {
        t.name for t in scheduler._ticks if t.bound
    }


def test_the_delivery_budget_must_cover_the_worst_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review #5: bounded slot wait + send timeout + QUIT bound + a DB margin must fit the
    transcript_deliver budget, or the worker refuses to compose."""
    import os

    from vektra_assess.keys import AssessKeyring, Credentials

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_SMTP_HOST="relay.uni.example",
        VEKTRA_ASSESS_SMTP_FROM="vektra@uni.example",
        VEKTRA_ASSESS_SMTP_TIMEOUT_S="30",
        VEKTRA_ASSESS_JOB_TRANSCRIPT_DELIVER_BUDGET_S="60",
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {
        "assess_transcript_kek": ring,
        "assess_teacher_config_private": ring,
        "assess_smtp": Credentials("assess_smtp", {}),
    }
    keyed = assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )
    with pytest.raises(StartupValidationError, match="transcript_deliver budget 60 s"):
        assess_worker._compose(keyed)


@pytest.mark.parametrize(
    "kind", ["teacher_notify", "operator_notify", "smtp_test_send"]
)
def test_the_notify_budget_must_cover_the_worst_send(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The notification emails share the relay's worst case: a budget shorter than one send
    would cut every attempt off mid-session, so the worker refuses to compose."""
    import os

    from vektra_assess.keys import AssessKeyring, Credentials

    checked = _checked(
        monkeypatch,
        VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true",
        VEKTRA_ASSESS_SMTP_HOST="relay.uni.example",
        VEKTRA_ASSESS_SMTP_FROM="vektra@uni.example",
        VEKTRA_ASSESS_OPERATOR_EMAIL="ops@uni.example",
        **{f"VEKTRA_ASSESS_JOB_{kind.upper()}_BUDGET_S": "30"},
    )
    ring = AssessKeyring("k", "k1", {"k1": os.urandom(32)})
    keys: dict[str, object] = {
        "assess_transcript_kek": ring,
        "assess_teacher_config_private": ring,
        "assess_smtp": Credentials("assess_smtp", {}),
    }
    keyed = assess_worker.Checked(
        checked.engine, checked.settings, checked.worker_url, keys, lms=checked.lms
    )
    with pytest.raises(StartupValidationError, match=f"{kind} budget 30 s"):
        assess_worker._compose(keyed)


@pytest.mark.parametrize(
    "extra",
    [{}, {"VEKTRA_ASSESS_SMTP_FROM": "vektra@uni.example"}],
    ids=["defaults", "smtp-from-set"],
)
def test_the_parser_loads_its_settings_under_the_ceiling(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    """CodeRabbit round 2 (config.py): validating the settings must not import a module the
    parser's ceiling refuses (the delivery schedule and address rules)."""
    code = (
        "from vektra_app import assess_parser as p; p.check_environment(); "
        "from vektra_assess.parser_sidecar import server; "
        "p.assert_import_ceiling(); print('ceiling ok')"
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("VEKTRA_")},
        "VEKTRA_ASSESS_ENABLED": "true",
        "VEKTRA_ASSESS_SECRETS_DIR": str(tmp_path / "absent"),
        **extra,
    }
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert out.stdout.strip() == "ceiling ok", out.stderr[-600:]


async def test_the_worker_entrypoint_reports_a_bad_setting_without_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CodeRabbit 4525094921: the heartbeat-file cleanup built the settings before the guarded
    checks, so a rejected value escaped as a raw traceback."""
    hb = tmp_path / "hb"
    hb.write_text("old")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_WORKER_HEARTBEAT_FILE", str(hb))
    monkeypatch.setenv("VEKTRA_ASSESS_HEARTBEAT_MAX_AGE_S", "60123")
    assert await assess_worker._amain() == 1
    err = capsys.readouterr().err
    assert "VEKTRA_ASSESS_HEARTBEAT_MAX_AGE_S" in err and "60123" not in err
    assert not hb.exists()  # the stale heartbeat is still removed


# --- development-only switches need VEKTRA_ENV=development set EXPLICITLY ------------------
# The platform default of VEKTRA_ENV is "development" (vektra_shared, out of scope here), so a
# production .env that forgets it would otherwise honour every dev switch. The worker's ones:

_WORKER_DEV_SWITCHES = (
    "VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND",
    "VEKTRA_ASSESS_PRIVACY_ALLOW_UNSET",
)


async def _worker_checks_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str, env: str | None
) -> StartupValidationError:
    d = _worker_keys(tmp_path / "w")
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.delenv("VEKTRA_ASSESS_WORKER_DATABASE_URL", raising=False)
    monkeypatch.setenv(switch, "true")
    if env is None:
        monkeypatch.delenv("VEKTRA_ENV", raising=False)
    else:
        monkeypatch.setenv("VEKTRA_ENV", env)
    with pytest.raises(StartupValidationError) as e:
        await assess_worker.run_checks()
    return e.value


@pytest.mark.parametrize("switch", _WORKER_DEV_SWITCHES)
async def test_a_worker_dev_switch_with_vektra_env_unset_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    err = await _worker_checks_with(tmp_path, monkeypatch, switch, None)
    assert switch in err.detail and "VEKTRA_ENV unset" in err.detail
    assert "set VEKTRA_ENV=development explicitly" in err.detail


@pytest.mark.parametrize("switch", _WORKER_DEV_SWITCHES)
async def test_a_worker_dev_switch_with_explicit_development_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    err = await _worker_checks_with(tmp_path, monkeypatch, switch, "development")
    # past every dev-switch check: the next refusal is the missing worker DSN
    assert "VEKTRA_ASSESS_WORKER_DATABASE_URL is unset" in err.detail, err.detail


@pytest.mark.parametrize("switch", _WORKER_DEV_SWITCHES)
async def test_a_worker_dev_switch_with_explicit_production_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    err = await _worker_checks_with(tmp_path, monkeypatch, switch, "production")
    assert switch in err.detail and "VEKTRA_ENV=production" in err.detail


# --- review of #207 ----------------------------------------------------------------------------


async def test_the_key_matrix_runs_before_the_provider_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 7: a forbidden secret mounted for the worker refuses the start before any
    provider is built, and the report names it."""
    d = _worker_keys(tmp_path / "w")
    (d / "assess_token_signing").write_text("{}")  # the API's alone
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    lms_stub.StubLmsProvider.built = []
    with pytest.raises(StartupValidationError, match="assess_token_signing: forbidden"):
        await assess_worker.run_checks()
    assert lms_stub.StubLmsProvider.built == []


async def test_a_missing_provider_secret_is_refused_before_the_provider_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 7: the provider's declared secret is checked from its entry point's static
    REQUIRED_SECRETS, before the factory runs."""
    d = _worker_keys(tmp_path / "w")
    (d / lms_stub.STUB_SECRET).chmod(0o600)
    (d / lms_stub.STUB_SECRET).unlink()
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    lms_stub.StubLmsProvider.built = []
    with pytest.raises(StartupValidationError) as e:
        await assess_worker.run_checks()
    assert (
        f"{lms_stub.STUB_SECRET}: required for worker by the LMS provider"
        in e.value.detail
    )
    assert lms_stub.StubLmsProvider.built == []


async def test_a_missing_provider_and_a_key_violation_are_reported_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = _worker_keys(tmp_path / "w")
    (d / "assess_kek").chmod(0o600)
    (d / "assess_kek").unlink()
    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setenv("VEKTRA_ASSESS_SECRETS_DIR", str(d))
    monkeypatch.delenv("VEKTRA_ASSESS_LMS_PROVIDER")
    with pytest.raises(StartupValidationError) as e:
        await assess_worker.run_checks()
    assert "assess_kek: required for worker" in e.value.detail
    assert "VEKTRA_ASSESS_LMS_PROVIDER is unset" in e.value.detail


@pytest.mark.parametrize(
    ("env", "development"),
    [("development", True), ("production", False), (None, False)],
)
def test_the_provider_is_built_with_the_resolved_development_flag(
    monkeypatch: pytest.MonkeyPatch, env: str | None, development: bool
) -> None:
    """Finding 8: the factory receives the vertical's resolved flag (an explicit
    VEKTRA_ENV=development only); the provider never re-derives it."""
    from vektra_assess.config import VektraAssessSettings

    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    if env is None:
        monkeypatch.delenv("VEKTRA_ENV", raising=False)
    else:
        monkeypatch.setenv("VEKTRA_ENV", env)
    lms_stub.StubLmsProvider.built = []
    asyncio.run(assess_worker._load_lms(VektraAssessSettings()))
    assert lms_stub.StubLmsProvider.built == [development]


def test_the_teacher_gate_budget_follows_the_providers_call_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 3: the worker budgets the sequential-LMS-call job from
    ``LmsProvider.call_deadline_s``, as it did from the client's own deadline."""
    from vektra_assess.jobs import JobKind

    monkeypatch.setattr(lms_stub.StubLmsProvider, "call_deadline_s", 90.0)
    checked = _checked(monkeypatch, VEKTRA_ASSESS_WORKER_ALLOW_UNBOUND="true")
    runtime, *_ = assess_worker._compose(checked)
    spec = runtime._handlers[JobKind.TEACHER_GATE]
    assert spec.budget_s >= 3 * 90 + 5 and spec.lease_s >= 2 * spec.budget_s


@pytest.mark.parametrize("deadline", [0.0, -1.0, float("nan"), 601.0])
def test_an_unusable_call_deadline_refuses_the_worker(
    monkeypatch: pytest.MonkeyPatch, deadline: float
) -> None:
    from vektra_assess.config import VektraAssessSettings

    monkeypatch.setenv("VEKTRA_ASSESS_ENABLED", "true")
    monkeypatch.setattr(lms_stub.StubLmsProvider, "call_deadline_s", deadline)
    with pytest.raises(StartupValidationError, match="call_deadline_s"):
        asyncio.run(assess_worker._load_lms(VektraAssessSettings()))
