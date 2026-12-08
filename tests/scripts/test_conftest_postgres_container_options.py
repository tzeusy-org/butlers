"""Tests for how the root conftest configures the shared Postgres testcontainer.

Regression guard for bu-29wkwj.6. The nightly faketime legs failed on every
scheduled run from 2026-07-25 for two reasons this configuration owns:

1. libfaketime shifted only the pytest process clock, so every DB test that
   compares a Postgres ``now()`` against a Python ``datetime.now()`` failed by
   the leg offset unless someone remembered the ``pg_clock`` marker. The
   container now runs under the same shifted clock as the process, as the
   ``postgres`` user: started as root, libfaketime creates its semaphore
   ``/faketime_sem_1`` as root, and the entrypoint's drop to ``postgres`` then
   exits 1 on "sem_open failed ... Permission denied" (run 39770283852).
2. Docker's default 64 MB ``/dev/shm`` ran out once one container had served a
   third of the suite ("could not resize shared memory segment ... No space
   left on device"), and Postgres then crashed into recovery mode.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_LIBRARY = "/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1"


def _load_root_conftest() -> Any:
    """Load the root conftest by path (its patches are idempotent, so this is safe)."""
    spec = importlib.util.spec_from_file_location(
        "_butlers_root_conftest_postgres_options_under_test", REPO_ROOT / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


root_conftest = _load_root_conftest()


class _RecordingContainer:
    """Records the testcontainers builder calls the conftest makes."""

    def __init__(self) -> None:
        self.volumes: list[tuple[str, str, str]] = []
        self.env: dict[str, str] = {}
        self.kwargs: dict[str, object] = {}

    def with_volume_mapping(self, host: str, container: str, mode: str = "ro") -> Any:
        self.volumes.append((host, container, mode))
        return self

    def with_env(self, key: str, value: str) -> Any:
        self.env[key] = value
        return self

    def with_kwargs(self, **kwargs: object) -> Any:
        # testcontainers replaces, not merges, the kwargs on each call.
        self.kwargs = kwargs
        return self


def _configure(environ: dict[str, str]) -> _RecordingContainer:
    container = _RecordingContainer()
    assert root_conftest._configure_postgres_container(container, environ) is container
    return container


def test_container_gets_shm_beyond_the_docker_default() -> None:
    container = _configure({})

    assert container.kwargs == {"shm_size": root_conftest._POSTGRES_SHM_SIZE}
    assert root_conftest._POSTGRES_SHM_SIZE == "1g"


def test_unshifted_process_leaves_the_container_clock_alone() -> None:
    container = _configure({"LD_PRELOAD": "/usr/lib/libother.so"})

    assert container.volumes == []
    assert container.env == {}


@pytest.mark.parametrize(
    "preload",
    [_LIBRARY, f"/usr/lib/libother.so {_LIBRARY}", f"/usr/lib/libother.so:{_LIBRARY}"],
)
def test_shifted_process_shares_its_offset_with_the_container(preload: str) -> None:
    container = _configure({"LD_PRELOAD": preload, "FAKETIME": "+45d"})

    mounted = root_conftest._CONTAINER_FAKETIME_LIBRARY
    assert container.volumes == [(_LIBRARY, mounted, "ro")]
    assert container.env == {"LD_PRELOAD": mounted, "FAKETIME": "+45d"}
    assert container.kwargs == {"shm_size": root_conftest._POSTGRES_SHM_SIZE, "user": "postgres"}


def test_offset_without_the_library_preloaded_is_not_forwarded() -> None:
    container = _configure({"FAKETIME": "+45d"})

    assert container.volumes == []
    assert container.env == {}


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, True),
        ({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}, True),
        ({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}, False),
    ],
)
def test_only_a_discarded_hosted_runner_keeps_the_session_data_volume(environ, expected) -> None:
    # bu-pj05nc: avoid observed expensive teardown on disposable hosted VMs;
    # the restore timeout's cause remains unproven.
    assert root_conftest._delete_session_data_volume(environ) is expected


class _LifecycleContainer:
    def __init__(self, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.stops: list[bool] = []

    def start(self) -> Any:
        if self.fail_start:
            raise RuntimeError("synthetic start failure")
        return self

    def stop(self, force: bool = True, delete_volume: bool = True) -> None:
        assert force is True
        self.stops.append(delete_volume)


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("fail_start", [False, True])
def test_session_container_always_stops_with_the_volume_decision(
    monkeypatch: pytest.MonkeyPatch, hosted: bool, fail_start: bool
) -> None:
    import testcontainers.postgres

    container = _LifecycleContainer(fail_start=fail_start)
    monkeypatch.setattr(testcontainers.postgres, "PostgresContainer", lambda image: container)
    monkeypatch.setattr(root_conftest, "_configure_postgres_container", lambda c, environ: c)
    if hosted:
        monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    else:
        monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    finalizers = []
    request = SimpleNamespace(
        node=SimpleNamespace(stash=pytest.Stash()), addfinalizer=finalizers.append
    )
    fixture = root_conftest.postgres_container.__wrapped__(request)
    if fail_start:
        with pytest.raises(RuntimeError, match="synthetic start failure"):
            next(fixture)
    else:
        assert next(fixture) is container
        assert container.stops == []
        hook = root_conftest.pytest_fixture_setup(
            SimpleNamespace(argname="postgres_container"), request
        )
        next(hook)
        with pytest.raises(StopIteration) as result:
            hook.send(container)
        assert result.value.value is container
        assert finalizers == []
        with pytest.raises(StopIteration):
            next(fixture)
    assert container.stops == [not hosted]


@pytest.mark.parametrize("schema", [None, "public", "health", "switchboard", "chronicler_mem"])
async def test_provisioned_pool_is_administrative(monkeypatch, schema):
    from unittest.mock import AsyncMock

    import asyncpg

    from butlers.db import Database, register_jsonb_codec, schema_search_path

    provision = AsyncMock()
    monkeypatch.setattr(Database, "provision", provision)
    calls = []

    class Pool(asyncpg.Pool):
        def __init__(self):
            self.close = AsyncMock()
            self.terminate = AsyncMock()  # Must never be used on the successful path.

        def __await__(self):
            async def ready():
                return self

            return ready().__await__()

    pool = Pool()

    def create_pool(**kwargs):
        calls.append(kwargs)
        return pool

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(
        asyncpg, "connect", AsyncMock(side_effect=AssertionError("network forbidden"))
    )
    container = _AdminContainer()
    factory = root_conftest.provisioned_postgres_pool.__wrapped__(container)
    async with factory(schema=schema, min_pool_size=2, max_pool_size=4) as actual:
        assert actual is pool
        pool.close.assert_not_awaited()
    pool.close.assert_awaited_once()
    pool.terminate.assert_not_called()
    provision.assert_awaited_once()
    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 5433
    assert kwargs["user"] == "synthetic_admin"
    assert kwargs["password"] == "synthetic_only"
    assert kwargs["database"].startswith("test_")
    assert kwargs["min_size"] == 2
    assert kwargs["max_size"] == 4
    assert kwargs["init"] is register_jsonb_codec
    assert "setup" not in kwargs  # This fixture does not establish a runtime role.
    expected = schema_search_path(schema)
    assert kwargs.get("server_settings") == ({"search_path": expected} if expected else None)
    codec_connection = AsyncMock()
    await kwargs["init"](codec_connection)
    codec = codec_connection.set_type_codec.await_args.kwargs
    assert codec["schema"] == "pg_catalog" and codec["format"] == "binary"
    value = {"nested": [True, None, 2]}
    assert codec["decoder"](codec["encoder"](value)) == value


class _AdminContainer:
    username = "synthetic_admin"
    password = "synthetic_only"

    def get_container_host_ip(self):
        return "127.0.0.1"

    def get_exposed_port(self, port):
        assert port == 5432
        return "5433"


async def test_provisioned_pool_validates_schema_before_effects(monkeypatch):
    from unittest.mock import AsyncMock

    import asyncpg

    from butlers.db import Database

    provision = AsyncMock()
    driver = AsyncMock(side_effect=AssertionError("network forbidden"))
    monkeypatch.setattr(Database, "provision", provision)
    monkeypatch.setattr(asyncpg, "create_pool", driver)
    factory = root_conftest.provisioned_postgres_pool.__wrapped__(_AdminContainer())
    with pytest.raises(ValueError, match="Invalid schema"):
        async with factory(schema="invalid;schema"):
            pytest.fail("invalid schema was accepted")
    provision.assert_not_awaited()
    driver.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    ["body", "cancel", "initialization", "initialization_cancel", "close", "close_cancel"],
)
async def test_provisioned_pool_owns_failure_cleanup(monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock

    import asyncpg

    from butlers.db import Database

    monkeypatch.setattr(Database, "provision", AsyncMock())
    entered = asyncio.Event()
    terminated = []
    closed = []

    class Pool(asyncpg.Pool):
        def __init__(self):
            pass

        def __await__(self):
            async def initialize():
                if failure == "initialization":
                    raise ValueError("synthetic initialization failure")
                if failure == "initialization_cancel":
                    entered.set()
                    await asyncio.Event().wait()
                return self

            return initialize().__await__()

        async def close(self):
            closed.append(self)
            if failure == "close":
                raise ValueError("synthetic close failure")
            if failure == "close_cancel":
                entered.set()
                await asyncio.Event().wait()

        def terminate(self):
            terminated.append(self)

    pool = Pool()
    monkeypatch.setattr(asyncpg, "create_pool", lambda **kwargs: pool)
    monkeypatch.setattr(
        asyncpg, "connect", AsyncMock(side_effect=AssertionError("network forbidden"))
    )
    factory = root_conftest.provisioned_postgres_pool.__wrapped__(_AdminContainer())

    async def consume():
        async with factory(schema="health"):
            if failure == "body":
                raise ValueError("synthetic body failure")
            if failure == "cancel":
                entered.set()
                await asyncio.Event().wait()

    if "cancel" in failure:
        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ValueError, match="synthetic"):
            await consume()
    assert closed == ([] if failure.startswith("initialization") else [pool])
    assert terminated == (
        [pool]
        if failure.startswith("initialization") or failure in {"close", "close_cancel"}
        else []
    )


@pytest.mark.parametrize("retryable", [True, False, "exhausted"])
async def test_provisioned_pool_ssl_retry_is_bounded(monkeypatch, retryable):
    from unittest.mock import AsyncMock

    import asyncpg

    from butlers.db import Database

    monkeypatch.setattr(Database, "provision", AsyncMock())
    calls = []
    terminated = []
    closed = []
    error = (
        ConnectionError("unexpected connection_lost() call") if retryable else ValueError("other")
    )

    class Pool(asyncpg.Pool):
        def __init__(self, fail):
            self.fail = fail

        def __await__(self):
            async def initialize():
                if self.fail:
                    raise error
                return self

            return initialize().__await__()

        async def close(self):
            closed.append(self)

        def terminate(self):
            terminated.append(self)

    first, second = Pool(True), Pool(retryable == "exhausted")

    def create_pool(**kwargs):
        calls.append(kwargs)
        assert len(calls) <= 2
        return first if len(calls) == 1 else second

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    factory = root_conftest.provisioned_postgres_pool.__wrapped__(_AdminContainer())
    if retryable == "exhausted":
        with pytest.raises(ConnectionError):
            async with factory(schema="public"):
                pytest.fail("SSL retry unexpectedly succeeded")
        assert closed == []
        assert calls[1] == {**calls[0], "ssl": "disable"}
    elif retryable:
        async with factory(schema="public") as pool:
            assert pool is second
        assert closed == [second]
        assert calls[1] == {**calls[0], "ssl": "disable"}
    else:
        with pytest.raises(ValueError, match="other"):
            async with factory():
                pytest.fail("unexpected retry")
        assert closed == []
    assert terminated == ([first, second] if retryable == "exhausted" else [first])
    assert len(calls) == (2 if retryable else 1)


@pytest.mark.parametrize("cancel", [False, True])
async def test_provisioned_pool_terminates_native_initialization(monkeypatch, cancel):
    import asyncio
    from unittest.mock import AsyncMock

    import asyncpg

    from butlers.db import Database

    monkeypatch.setattr(Database, "provision", AsyncMock())
    entered = asyncio.Event()
    pools = []
    create_pool = asyncpg.create_pool

    async def connection_boundary(*args, **kwargs):
        if cancel:
            entered.set()
            await asyncio.Event().wait()
        raise ValueError("synthetic native initialization failure")

    def native_pool(**kwargs):
        pool = create_pool(**kwargs, connect=connection_boundary)
        pools.append(pool)
        return pool

    monkeypatch.setattr(asyncpg, "create_pool", native_pool)
    factory = root_conftest.provisioned_postgres_pool.__wrapped__(_AdminContainer())

    async def consume():
        async with factory(schema="health", min_pool_size=1, max_pool_size=1):
            pytest.fail("failed native pool was yielded")

    if cancel:
        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ValueError, match="synthetic native"):
            await consume()
    assert len(pools) == 1
    assert type(pools[0]) is asyncpg.Pool
    assert pools[0].is_closing()
    with pytest.raises(asyncpg.InterfaceError, match="closed"):
        await pools[0].acquire()


@pytest.mark.parametrize(
    ("stdout", "stderr", "unit", "marker", "cleanup_timeout"),
    [
        (b"synthetic-private-stdout", b"synthetic-private-stderr", "bytes", False, False),
        (b"[backup] start: synthetic-private-detail", b"", "bytes", True, False),
        (None, None, "absent", False, False),
        (b"", b"", "bytes", False, False),
        ("synthetic-private-☃", "synthetic-private-error", "characters", False, False),
        (None, None, "absent", False, True),
    ],
    ids=["private-bytes", "observed-marker", "absent", "empty", "unicode", "cleanup-timeout"],
)
def test_restore_client_timeout_keeps_only_closed_diagnostics(
    monkeypatch, stdout, stderr, unit, marker, cleanup_timeout
):
    import json
    import subprocess
    from types import SimpleNamespace

    from tests.integration import test_dashboard_stepup_restore as restore

    timeout = subprocess.TimeoutExpired("synthetic-client", 120, output=stdout, stderr=stderr)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs["timeout"]))
        if len(calls) == 1:
            raise timeout
        if cleanup_timeout:
            raise subprocess.TimeoutExpired("synthetic-cleanup", 10)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(restore, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(restore, "prepare_alias_on_hosted_runner", lambda image: None)
    monkeypatch.setattr(restore.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        restore.client(None, "synthetic-command", "synthetic-password")

    assert caught.value is timeout
    assert calls[0][1] == 120
    name = calls[0][0][calls[0][0].index("--name") + 1]
    assert calls[1] == (["docker", "rm", "--force", name], 10)
    assert len(calls) == 2
    notes = "\n".join(timeout.__notes__)
    assert "synthetic-private" not in notes
    assert len(notes) < 1000
    prefix = "client timeout diagnostics: "
    assert len(timeout.__notes__) == 1 and notes.startswith(prefix)
    diagnostic = json.loads(notes.removeprefix(prefix))
    assert set(diagnostic) == {"execution_stage", "stdout", "stderr"}
    assert diagnostic["execution_stage"] == "unknown"
    for stream, output in (("stdout", stdout), ("stderr", stderr)):
        assert diagnostic[stream] == {
            "captured": output is not None,
            "size": len(output) if output is not None else 0,
            "unit": unit,
            "backup_start_observed": marker if stream == "stdout" else False,
        }


# ---------------------------------------------------------------------------
# Non-Docker loopback-only ephemeral Postgres DSN path (bu-ejow5p.24)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dsn", "expected_host", "expected_port", "expected_user", "expected_pw", "expected_db"),
    [
        (
            "postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres",
            "127.0.0.1",
            5439,
            "qa_ephemeral",
            "scratch",
            "postgres",
        ),
        (
            "postgres://tester:p%40ss@localhost:5440/scratchdb",
            "localhost",
            5440,
            "tester",
            "p@ss",
            "scratchdb",
        ),
        (
            "postgresql://tester:scratch@[::1]:5439/postgres",
            "::1",
            5439,
            "tester",
            "scratch",
            "postgres",
        ),
    ],
)
def test_ephemeral_postgres_server_parses_loopback_dsn(
    dsn: str,
    expected_host: str,
    expected_port: int,
    expected_user: str,
    expected_pw: str,
    expected_db: str,
) -> None:
    from butlers.testing.ephemeral_pg import EphemeralPostgresServer

    server = EphemeralPostgresServer.from_dsn(dsn)
    assert server.get_container_host_ip() == expected_host
    assert server.get_exposed_port(5432) == str(expected_port)
    assert server.username == expected_user
    assert server.password == expected_pw
    assert server.dbname == expected_db
    assert expected_pw not in repr(server)
    expected_host_url = f"[{expected_host}]" if ":" in expected_host else expected_host
    assert f"@{expected_host_url}:{expected_port}/{expected_db}" in server.get_connection_url()
    assert server.get_connection_url(driver="psycopg2").startswith("postgresql+psycopg2://")
    with pytest.raises(ValueError, match="5432"):
        server.get_exposed_port(8080)


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "postgresql://user:pass@prod.db.internal:5432/butlers",
        "postgresql://user:pass@10.0.0.5:5432/butlers",
        "postgresql://user:pass@127.0.0.1:5439/postgres?host=prod.db.internal",
        "postgresql://user:pass@127.0.0.1:5439/postgres?hostaddr=10.0.0.5",
        "postgresql://user:pass@127.0.0.1:5439/postgres?service=prod",
        "postgresql://user:pass@127.0.0.1:5439/postgres?servicefile=/etc/pg_service.conf",
        "postgresql://user:pass@127.0.0.1:5439/postgres#?host=prod.db.internal&port=5432&dbname=butlers",
        "postgresql://user:pass@127.0.0.1:5439/postgres?sslmode=disable#&host=prod.db.internal",
        "http://user:pass@127.0.0.1:5439/postgres",
        "postgresql://127.0.0.1:5439/postgres",
        "postgresql://user:pass@127.0.0.1:5439/postgres\n",
    ],
)
def test_ephemeral_postgres_server_rejects_non_loopback_or_malformed_dsn(bad_dsn: str) -> None:
    from butlers.testing.ephemeral_pg import EphemeralPostgresServer

    with pytest.raises(ValueError):
        EphemeralPostgresServer.from_dsn(bad_dsn)


def test_postgres_container_fixture_uses_ephemeral_dsn_without_docker_and_registers_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import testcontainers.postgres

    from butlers.testing.ephemeral_pg import EphemeralPostgresServer

    monkeypatch.setenv(
        "BUTLERS_EPHEMERAL_PG_DSN",
        "postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres",
    )
    monkeypatch.delenv("QA_EPHEMERAL_PG_DSN", raising=False)
    monkeypatch.setattr(
        testcontainers.postgres,
        "PostgresContainer",
        lambda *_a, **_kw: pytest.fail("Docker PostgresContainer must not be started"),
    )

    finalizers: list[Any] = []
    request = SimpleNamespace(
        node=SimpleNamespace(stash=pytest.Stash()),
        addfinalizer=finalizers.append,
    )
    fixture = root_conftest.postgres_container.__wrapped__(request)
    server = next(fixture)
    assert isinstance(server, EphemeralPostgresServer)
    assert server.get_container_host_ip() == "127.0.0.1"
    assert server.get_exposed_port(5432) == "5439"

    # Non-fixture-owned server triggers pytest_fixture_setup to register drop_test_databases.
    hook = root_conftest.pytest_fixture_setup(
        SimpleNamespace(argname="postgres_container"), request
    )
    next(hook)
    with pytest.raises(StopIteration) as result:
        hook.send(server)
    assert result.value.value is server
    assert len(finalizers) == 1

    with pytest.raises(StopIteration):
        next(fixture)


def test_ephemeral_pg_dsn_unskips_only_postgres_container_tests_when_docker_absent(
    tmp_path: Path,
) -> None:
    """With no docker binary and QA_EPHEMERAL_PG_DSN set, DB tests run while Docker tests skip."""
    import os
    import subprocess

    sample = tmp_path / "test_ephemeral_selection.py"
    sample.write_text(
        "import shutil\n"
        "import pytest\n"
        "from butlers.testing.ephemeral_pg import EphemeralPostgresServer\n\n"
        "docker_available = shutil.which('docker') is not None\n"
        "pytestmark = pytest.mark.skipif(not docker_available, reason='Docker not available')\n\n"
        "def test_uses_pg(postgres_container):\n"
        "    assert isinstance(postgres_container, EphemeralPostgresServer)\n"
        "    assert postgres_container.get_container_host_ip() == '127.0.0.1'\n"
        "    assert postgres_container.get_exposed_port(5432) == '5439'\n\n"
        "def test_pure_docker():\n"
        "    assert False, 'non-postgres_container test must stay skipped without docker'\n",
        encoding="utf-8",
    )

    def _run(dsn: str | None) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = str(tmp_path / "empty-bin")
        env["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT}"
        env.pop("PYTEST_ADDOPTS", None)
        env.pop("BUTLERS_REQUIRE_DOCKER", None)
        env.pop("BUTLERS_EPHEMERAL_PG_DSN", None)
        env.pop("QA_EPHEMERAL_PG_DSN", None)
        if dsn is not None:
            env["QA_EPHEMERAL_PG_DSN"] = dsn
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "conftest",
                "-p",
                "no:cacheprovider",
                "-q",
                "-rA",
                str(sample),
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )

    # Control: without ephemeral DSN and without docker, both skip.
    control = _run(None)
    assert control.returncode == 0, control.stdout + control.stderr
    assert "2 skipped" in control.stdout

    # Enabled: postgres_container test runs and passes; non-DB docker test stays skipped.
    enabled = _run("postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres")
    assert enabled.returncode == 0, enabled.stdout + enabled.stderr
    assert "1 passed, 1 skipped" in enabled.stdout
