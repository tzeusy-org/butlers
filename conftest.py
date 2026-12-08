"""Project-wide pytest configuration and shared fixture registration.

Canonical shared fixture definitions live in
``butlers.testing.shared_fixtures``.  Importing them here registers
``mock_spawner`` once for every configured test tree, including ``tests/`` and
``roster/*/tests/``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from importlib.machinery import ModuleSpec
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

# --- Package-source guard (bu-1redj) -----------------------------------------
#
# A worktree whose ``.venv`` is a *symlink* to another checkout's venv inherits
# that venv's editable-install ``.pth``, which hardcodes the other checkout's
# ``src/``.  ``import butlers`` then resolves outside this tree and the suite
# validates someone else's working copy while looking like it validated the
# branch diff.  CI never sees it (fresh checkout, fresh install); what it
# destroys is local pre-push confidence.
#
# Because the damage *is* false confidence, this refuses to run rather than
# warning into a scrollback nobody reads.  It runs before the first ``butlers``
# import below, so the wrong package is never loaded at all.

PACKAGE_SOURCE_GUARD_BANNER = "the `butlers` package does not resolve inside this checkout"

_ALLOW_EXTERNAL_PACKAGE_ENV = "BUTLERS_ALLOW_EXTERNAL_PACKAGE"
_REPO_ROOT = Path(__file__).resolve().parent


def _package_source_paths(spec: ModuleSpec | None) -> list[Path]:
    """Every filesystem location *spec* would load the package from.

    Both halves matter: ``origin`` is the ``__init__.py`` a regular package
    loads, ``submodule_search_locations`` is all a namespace package has.
    """
    if spec is None:
        return []
    paths = [Path(spec.origin)] if spec.origin and spec.origin != "namespace" else []
    paths.extend(Path(location) for location in spec.submodule_search_locations or [])
    return paths


def _external_package_error(repo_root: Path, source_paths: list[Path]) -> str | None:
    """Describe an out-of-tree ``butlers``, or return ``None`` when it is in tree.

    "In tree" means under ``<repo_root>/src``, not merely under *repo_root*: a
    stale non-editable copy sitting in the worktree's own ``.venv`` is the same
    hazard, since the code under test is a copy rather than the working tree.

    An empty *source_paths* means nothing is installed; that is a plain
    ``ImportError`` a moment later, and it already says so clearly.
    """
    expected_root = (repo_root / "src").resolve()
    for path in source_paths:
        resolved = path.resolve()
        if resolved == expected_root or expected_root in resolved.parents:
            continue
        return (
            f"\n{PACKAGE_SOURCE_GUARD_BANNER}.\n\n"
            f"  this checkout : {repo_root}\n"
            f"  expected under: {expected_root}\n"
            f"  resolved to   : {resolved}\n\n"
            "Running the suite now would validate that other source tree instead of\n"
            "this one (bu-1redj). The usual cause is a `.venv` symlinked to another\n"
            "checkout's venv, whose editable-install .pth hardcodes that checkout's src/.\n\n"
            "  check:  ls -ld .venv\n"
            "  repair: rm .venv && uv sync --dev    # rm on a symlink drops the link only\n\n"
            "Do NOT run `uv sync` while .venv is still a symlink: it mutates the linked\n"
            "venv and can re-point the other checkout's .pth at this worktree.\n\n"
            f"Set {_ALLOW_EXTERNAL_PACKAGE_ENV}=1 to test the external package on purpose.\n"
        )
    return None


def _assert_butlers_resolves_in_tree() -> None:
    if os.environ.get(_ALLOW_EXTERNAL_PACKAGE_ENV):
        return
    message = _external_package_error(
        _REPO_ROOT, _package_source_paths(importlib.util.find_spec("butlers"))
    )
    if message is not None:
        raise RuntimeError(message)


_assert_butlers_resolves_in_tree()

from butlers.testing.shared_fixtures import (  # noqa: E402
    MockSpawner,
    SpawnerResult,
    mock_spawner,
)

__all__ = ["MockSpawner", "SpawnerResult", "mock_spawner"]


@pytest.fixture(autouse=True)
def _mock_s3_startup_check(monkeypatch):
    """Globally skip S3 connectivity checks in daemon tests.

    Patches the daemon's startup to skip the S3 head_bucket call.
    Tests that specifically test S3 (test_blob_storage.py) use moto's
    ThreadedMotoServer and call startup_check() directly on the instance.
    """

    async def _noop_startup_check(self):
        pass

    from butlers.storage.blobs import S3BlobStore

    monkeypatch.setattr(S3BlobStore, "startup_check", _noop_startup_check)


@pytest.fixture(autouse=True)
def _fake_embedding_engine(monkeypatch):
    """Globally replace the real sentence-transformers model with a deterministic fake.

    The real ``EmbeddingEngine`` loads ``all-MiniLM-L6-v2`` from HuggingFace at
    construction time.  In CI this triggers an HTTP 429 rate-limit on fresh
    runners that have no local model cache, causing random test failures.

    This fixture replaces ``EmbeddingEngine`` in the helpers module with a fake
    class that produces 384-dimensional vectors seeded deterministically by the
    hash of the input text — no network access, no model files, reproducible
    across runs.

    Tests that specifically exercise the caching/singleton behaviour of
    ``get_embedding_engine()`` already patch ``EmbeddingEngine`` locally inside a
    ``unittest.mock.patch`` context manager; those local patches take precedence
    over this fixture and are unaffected.

    The ``_embedding_engines`` singleton cache is cleared before each test and
    restored afterwards so that tests cannot accidentally share a stale real
    engine that was constructed before this fixture applied.
    """
    import hashlib

    class _FakeEmbeddingEngine:
        """Deterministic drop-in for EmbeddingEngine — no model/network needed."""

        _DIMENSION = 384

        def __init__(self, model_name: str = "all-MiniLM-L6-v2") -> None:
            self._model_name = model_name
            self._dim = self._DIMENSION

        @property
        def model_name(self) -> str:
            return self._model_name

        @property
        def dimension(self) -> int:
            return self._dim

        def embed(self, text: str) -> list[float]:
            return self._hash_vec(text or " ")

        def embed_batch(self, texts: list[str]) -> list[list[float]]:
            return [self.embed(t) for t in texts]

        def _hash_vec(self, text: str) -> list[float]:
            """Seed a 384-float vector from the SHA-256 digest of *text*.

            Each dimension is derived from a different 4-byte slice of a
            sequence of SHA-256 digests (re-hashing as needed), normalised to
            the range [-1, 1].  The result is stable across Python versions and
            OS platforms.
            """
            raw = hashlib.sha256(text.encode()).digest()
            # Extend to cover 384 * 4 bytes = 1536 bytes (6 rounds of 256 bits).
            while len(raw) < self._DIMENSION * 4:
                raw += hashlib.sha256(raw).digest()
            import struct

            floats: list[float] = []
            for i in range(self._DIMENSION):
                (uint,) = struct.unpack_from(">I", raw, i * 4)
                floats.append((uint / 0xFFFF_FFFF) * 2.0 - 1.0)
            return floats

    # Patch the class used by get_embedding_engine() to construct new instances.
    from butlers.modules.memory.tools import _helpers

    monkeypatch.setattr(_helpers, "EmbeddingEngine", _FakeEmbeddingEngine)

    # Clear the singleton cache so no test inherits a stale real engine that was
    # constructed before this fixture applied.  Restore the original entries on
    # teardown so other fixtures/tests are not affected by cross-test state.
    saved_cache = dict(_helpers._embedding_engines)
    _helpers._embedding_engines.clear()
    yield
    _helpers._embedding_engines.clear()
    _helpers._embedding_engines.update(saved_cache)


@pytest.fixture(autouse=True)
def _quiet_hours_live_clock_tripwire(monkeypatch):
    """Fail a test whose outcome depends on the hour it runs (bu-gfi2kd).

    See ``butlers.testing.quiet_hours_tripwire`` for the shape and its limits.
    """
    from butlers.core import approvals_policy
    from butlers.testing.quiet_hours_tripwire import checked_policy_local_now, failure_message

    violations: list[str] = []
    monkeypatch.setattr(
        approvals_policy,
        "_policy_local_now",
        checked_policy_local_now(approvals_policy._policy_local_now, violations),
    )
    yield
    if violations:
        pytest.fail(failure_message(violations), pytrace=False)


@pytest.fixture(autouse=True)
def _restore_approval_hook_runtimes():
    """Keep pool-scoped approvals runtimes hermetic between tests."""
    import butlers.core.approvals_hooks as _hooks

    saved_runtimes = dict(_hooks._approval_hooks_by_pool)
    _hooks._approval_hooks_by_pool.clear()
    try:
        yield
    finally:
        _hooks._approval_hooks_by_pool.clear()
        _hooks._approval_hooks_by_pool.update(saved_runtimes)


@pytest.fixture(autouse=True)
def _restore_fact_source_registry(monkeypatch):
    """Keep a registry that a test's daemon start registers within that test.

    ``ButlerDaemon.start`` registers the process-wide fact source registry, and
    a leaked one reroutes later pipelines' identity resolution through the
    owning-role MCP resolver. Capture the actual prior object; teardown restores
    it without clearing its live reports or replacing it with None.
    """
    from butlers.core import fact_authority

    monkeypatch.setattr(fact_authority, "_source_registry", fact_authority.source_registry())


if TYPE_CHECKING:
    from asyncpg.pool import Pool
    from testcontainers.postgres import PostgresContainer

from butlers.testing.ephemeral_pg import (  # noqa: E402
    EphemeralPostgresServer,
    drop_ephemeral_database,
    ephemeral_pg_dsn_from_env,
)

docker_available = (
    shutil.which("docker") is not None or ephemeral_pg_dsn_from_env(os.environ) is not None
)
logger = logging.getLogger(__name__)
_TESTCONTAINER_START_LOCK_PATH = os.path.join(
    tempfile.gettempdir(), "butlers-testcontainers-start.lock"
)
_DEFAULT_XDIST_AUTO_WORKERS = 3

_TESTCONTAINER_STOP_RETRY_ATTEMPTS = 4
_TESTCONTAINER_STOP_BASE_DELAY_SECONDS = 0.1
_TRANSIENT_DOCKER_STARTUP_ERROR_MARKERS = (
    "error while fetching server api version",
    "read timed out",
)
# The one marker set for teardown. Everything that retries a container removal
# classifies through ``_is_transient_docker_teardown_error``; do not add a second
# list somewhere else (bu-1y1qs). "read timed out" is here as well as in the
# startup set: a busy daemon can time out the remove call it is in fact still
# processing.
_TRANSIENT_DOCKER_TEARDOWN_ERROR_MARKERS = (
    "did not receive an exit event",
    "tried to kill container",
    "no such container",
    "removal of container",
    "is already in progress",
    "is dead or marked for removal",
    "read timed out",
)


def _iter_exception_messages(exc: BaseException) -> Iterator[str]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))

        message = str(current).strip()
        if message:
            yield message.lower()

        explanation = getattr(current, "explanation", None)
        if explanation:
            if isinstance(explanation, bytes):
                explanation_text = explanation.decode("utf-8", errors="replace")
            else:
                explanation_text = str(explanation)
            explanation_text = explanation_text.strip()
            if explanation_text:
                yield explanation_text.lower()

        if current.__cause__ is not None:
            current = current.__cause__
            continue

        if current.__context__ is not None and not current.__suppress_context__:
            current = current.__context__
            continue

        current = None


def _is_transient_docker_teardown_error(exc: Exception) -> bool:
    """True when a teardown failure is a Docker race rather than real breakage.

    Two rules, both deliberate (bu-1y1qs):

    - A ``requests`` read timeout is transient by *type*, independent of message
      text. The daemon has usually completed the removal we stopped waiting for,
      and a contended host produces these in bursts (AGENTS.md, "Do not run two
      full backend gates concurrently").
    - Otherwise match ``_TRANSIENT_DOCKER_TEARDOWN_ERROR_MARKERS`` across the
      whole ``__cause__``/``__context__`` chain and any docker-py
      ``.explanation``. Deliberately *not* gated on an HTTP 500: docker-py
      raises ``NotFound`` (404) for "No such container" and a 409 for "removal
      of container ... is already in progress", which are exactly the races
      worth tolerating, so a 500-only rule would call them fatal.
    """
    try:
        from requests.exceptions import ReadTimeout
    except Exception:  # pragma: no cover - requests ships as a docker-py dependency
        pass
    else:
        if isinstance(exc, ReadTimeout):
            return True

    return any(
        marker in message
        for message in _iter_exception_messages(exc)
        for marker in _TRANSIENT_DOCKER_TEARDOWN_ERROR_MARKERS
    )


def _is_transient_docker_startup_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return all(marker in message for marker in _TRANSIENT_DOCKER_STARTUP_ERROR_MARKERS)


def _initialize_docker_client_with_retry(
    initialize: Callable[[], None],
    *,
    max_attempts: int = 3,
) -> None:
    for attempt in range(1, max_attempts + 1):
        try:
            initialize()
            return
        except Exception as exc:
            if not _is_transient_docker_startup_error(exc) or attempt >= max_attempts:
                raise
            time.sleep(0.5 * attempt)


@contextmanager
def _serialize_testcontainer_startup() -> Iterator[None]:
    """Serialize Docker container creation across xdist workers.

    Session-scoped fixtures still instantiate once per worker process under
    pytest-xdist. Locking only the Docker API create/start section avoids the
    `requests.exceptions.ReadTimeout` bursts seen when many workers ask the
    daemon to create `pgvector/pgvector:pg17` containers at the same time.
    """

    fd = os.open(_TESTCONTAINER_START_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _container_identity(container: object) -> str:
    """Best-effort ``name (short-id)`` for a docker-py container, for warnings."""
    name = getattr(container, "name", None) or "<unnamed>"
    container_id = getattr(container, "id", None) or "<unknown-id>"
    return f"{name} ({container_id[:12]})"


def _remove_container_with_retry(
    container: object,
    *,
    force: bool,
    delete_volume: bool,
    max_attempts: int = _TESTCONTAINER_STOP_RETRY_ATTEMPTS,
    base_delay_seconds: float = _TESTCONTAINER_STOP_BASE_DELAY_SECONDS,
) -> None:
    """Remove a container, retrying the known transient Docker teardown races.

    A final *transient* failure warns and returns instead of raising, and that
    is the contract, not an oversight (openspec/specs/testing/spec.md, scenario
    "Resilient testcontainer teardown"). Raising would turn a Docker race in a
    session-scoped fixture's teardown into a red ~40-minute gate after every
    test had already passed, while the damage it reports — one leaked container
    — is recoverable: Ryuk reaps the ordinary case and
    ``scripts/reap_orphaned_testcontainers.py`` sweeps the residue
    (docs/testing/orphaned-testcontainers.md). Non-transient errors still raise
    on the first attempt.
    """
    delay = base_delay_seconds
    for attempt in range(1, max_attempts + 1):
        try:
            container.remove(force=force, v=delete_volume)
            return
        except Exception as exc:
            if not _is_transient_docker_teardown_error(exc):
                raise
            if attempt < max_attempts:
                logger.warning(
                    "Transient Docker teardown race removing %s (attempt %s/%s): %s",
                    _container_identity(container),
                    attempt,
                    max_attempts,
                    exc,
                )
                time.sleep(delay)
                delay *= 2
                continue
            # Giving up here leaks a live container (bu-3zu5l): name it, so the
            # orphan is traceable to this run instead of being rediscovered
            # weeks later by `docker ps`. Sweep with
            # `python3 scripts/reap_orphaned_testcontainers.py`.
            warnings.warn(
                f"Leaked test container {_container_identity(container)}: ignoring transient "
                f"Docker teardown error after retries: {exc}. This can happen under "
                "pytest-xdist container shutdown races. Sweep leftovers with "
                "`python3 scripts/reap_orphaned_testcontainers.py`.",
                RuntimeWarning,
                stacklevel=2,
            )
            return


def _install_resilient_testcontainers_startup() -> None:
    from testcontainers.core.docker_client import DockerClient

    if getattr(DockerClient.__init__, "__butlers_resilient_startup__", False):
        return

    original_init = DockerClient.__init__

    def _resilient_init(self: object, **kwargs: object) -> None:
        _initialize_docker_client_with_retry(lambda: original_init(self, **kwargs))

    _resilient_init.__butlers_resilient_startup__ = True
    _resilient_init.__wrapped__ = original_init
    DockerClient.__init__ = _resilient_init


def _install_serialized_testcontainers_run() -> None:
    from testcontainers.core.docker_client import DockerClient

    if getattr(DockerClient.run, "__butlers_serialized_start__", False):
        return

    original_run = DockerClient.run

    def _serialized_run(self: object, *args: object, **kwargs: object) -> object:
        with _serialize_testcontainer_startup():
            from scripts.ci_test_images import prepare_alias_on_hosted_runner

            # Only an actual known container consumer acquires content.
            # Ryuk reaches this same boundary under its existing policy.
            prepare_alias_on_hosted_runner(args[0] if args else kwargs.get("image"))
            return original_run(self, *args, **kwargs)

    _serialized_run.__butlers_serialized_start__ = True
    _serialized_run.__wrapped__ = original_run
    DockerClient.run = _serialized_run


def _install_resilient_testcontainers_stop() -> None:
    """Install the *only* patch this repo puts on ``DockerContainer.stop``.

    ``_resilient_stop`` reimplements upstream ``stop`` (testcontainers 4.14.2)
    exactly, with ``container.remove`` swapped for the retrying variant. The
    retry deliberately sits around the removal call and not around the whole
    ``stop``: a second layer wrapping ``stop`` would also re-run ``remove`` when
    only ``client.close()`` had failed, and would multiply the attempt budget by
    its own. This file used to carry such a layer; it was removed in bu-1y1qs
    and ``tests/scripts/test_conftest_teardown_patch.py`` fails if one comes
    back.
    """
    from testcontainers.core.container import DockerContainer

    if getattr(DockerContainer.stop, "__butlers_resilient__", False):
        return

    original_stop = DockerContainer.stop

    def _resilient_stop(self: object, force: bool = True, delete_volume: bool = True) -> None:
        if self._container:
            _remove_container_with_retry(
                self._container,
                force=force,
                delete_volume=delete_volume,
            )
        self.get_docker_client().client.close()

    _resilient_stop.__butlers_resilient__ = True
    _resilient_stop.__wrapped__ = original_stop
    DockerContainer.stop = _resilient_stop


_install_resilient_testcontainers_startup()
_install_serialized_testcontainers_run()
_install_resilient_testcontainers_stop()


# --- Docker-skip guard for lanes that guarantee Docker (bu-u5euwb.37) ---------
#
# Real-PG tests skip with exactly ``DOCKER_UNAVAILABLE_SKIP_REASON`` when the
# docker CLI is absent, which keeps a Docker-less laptop usable. In a CI lane
# that guarantees Docker, the same skip would let a broken runner pass green
# while running none of those tests. ``scripts/ci_lanes.py`` sets
# ``BUTLERS_REQUIRE_DOCKER=1`` for such lanes, and this hook turns that skip
# into a failure there. Unset, nothing changes.

DOCKER_UNAVAILABLE_SKIP_REASON = "Docker not available"
REQUIRE_DOCKER_ENV = "BUTLERS_REQUIRE_DOCKER"


def _docker_required() -> bool:
    return os.environ.get(REQUIRE_DOCKER_ENV, "").strip().lower() in {"1", "true", "yes"}


def _is_docker_unavailable_skip(report: pytest.TestReport | pytest.CollectReport) -> bool:
    """True for a plain skip (not an xfail) whose reason is the Docker one."""
    if not report.skipped or hasattr(report, "wasxfail"):
        return False
    longrepr = report.longrepr
    if not (isinstance(longrepr, tuple) and len(longrepr) == 3):
        return False
    reason = str(longrepr[2]).removeprefix("Skipped: ")
    return reason == DOCKER_UNAVAILABLE_SKIP_REASON


def _fail_required_docker_skip(report: pytest.TestReport | pytest.CollectReport) -> None:
    if _docker_required() and _is_docker_unavailable_skip(report):
        report.outcome = "failed"
        report.longrepr = (
            f"{REQUIRE_DOCKER_ENV}=1, but this skipped with "
            f"{DOCKER_UNAVAILABLE_SKIP_REASON!r}: this lane guarantees Docker, "
            "so a real-PG skip here means the runner lost it."
        )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report: pytest.TestReport = yield
    _fail_required_docker_skip(report)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    # A module-level ``pytest.skip(..., allow_module_level=True)`` skips at
    # collection, so it reaches a CollectReport and never a TestReport.
    report: pytest.CollectReport = yield
    _fail_required_docker_skip(report)
    return report


_FIXTURE_OWNED_POSTGRES = pytest.StashKey[object]()


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest
) -> Generator[None, object, object]:
    result = yield
    if fixturedef.argname == "postgres_container" and result is not request.node.stash.get(
        _FIXTURE_OWNED_POSTGRES, None
    ):
        from butlers.testing.migration import drop_test_databases

        # A reused server survives fixture teardown. Retire this worker's
        # databases while its fixture connection is still available.
        request.addfinalizer(lambda: drop_test_databases(result))
    return result


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Cap ``-n auto`` to the repo's intended worker count.

    CI integration commands explicitly pass ``-n auto``, which bypasses the
    ``pyproject.toml`` default and can fan out enough workers to overwhelm
    Docker-backed testcontainers startup. Keep auto aligned with the repo's
    documented three-worker contract unless an explicit override is supplied.
    """

    raw = os.environ.get("PYTEST_XDIST_AUTO_WORKERS")
    if raw:
        return max(1, int(raw))
    return _DEFAULT_XDIST_AUTO_WORKERS


# Docker's default /dev/shm is 64 MB. One session container accumulates hundreds
# of test databases, and Postgres's dynamic shared memory (the cumulative stats
# area grows with every relation) outgrew it late in the single-job faketime legs:
# "could not resize shared memory segment ... No space left on device", then a
# crash into recovery mode that errored every later DB test (bu-29wkwj.6).
_POSTGRES_SHM_SIZE = "1g"
_CONTAINER_FAKETIME_LIBRARY = "/opt/butlers-faketime/libfaketime.so.1"


def _configure_postgres_container(container: Any, environ: Mapping[str, str]) -> Any:
    """Apply the shared Postgres container's options.

    When the pytest process runs under libfaketime (the nightly faketime legs),
    the container gets the same library and offset, so SQL ``now()`` and Python
    ``datetime.now()`` stay in agreement. Without it every DB test comparing the
    two clocks failed by the leg offset unless it carried the ``pg_clock``
    marker, and new tests kept arriving without one (bu-29wkwj.6).

    The shifted container starts as ``postgres``, not root: libfaketime in the
    root entrypoint creates its ``/faketime_sem_1`` semaphore as root, and after
    the entrypoint drops to ``postgres`` it exits on "sem_open failed ...
    Permission denied" (run 39770283852).
    """
    offset = environ.get("FAKETIME")
    library = next(
        (
            path
            for path in re.split(r"[:\s]+", environ.get("LD_PRELOAD", ""))
            if os.path.basename(path).startswith("libfaketime")
        ),
        None,
    )
    if not offset or library is None:
        return container.with_kwargs(shm_size=_POSTGRES_SHM_SIZE)
    return (
        container.with_kwargs(shm_size=_POSTGRES_SHM_SIZE, user="postgres")
        .with_volume_mapping(library, _CONTAINER_FAKETIME_LIBRARY, mode="ro")
        .with_env("LD_PRELOAD", _CONTAINER_FAKETIME_LIBRARY)
        .with_env("FAKETIME", offset)
    )


def _delete_session_data_volume(environ: Mapping[str, str]) -> bool:
    """Whether session teardown should delete the container's anonymous PGDATA volume.

    CI has observed 25-60+ s volume-removal calls and concurrent restore-client
    timeouts. Avoiding anonymous-volume deletion on disposable hosted VMs is
    a contention mitigation; these observations do not establish the timeout's
    cause or guarantee the ordering of test bodies and worker teardown.

    Hosted VMs are discarded after the job. Everywhere else (developer
    machines and self-hosted runners), teardown still requests volume deletion
    so retained hosts do not accumulate session data. Container-removal errors
    retain the existing retry/warning behavior; this decision is not proof that
    cleanup succeeded.
    """
    return environ.get("RUNNER_ENVIRONMENT") != "github-hosted"


def _unique_test_db_name() -> str:
    return f"test_{uuid.uuid4().hex[:12]}"


def _is_docker_unavailable_skipif_mark(mark: pytest.Mark) -> bool:
    return (
        mark.name == "skipif"
        and mark.kwargs.get("reason") == DOCKER_UNAVAILABLE_SKIP_REASON
        and (mark.kwargs.get("condition") is True or (bool(mark.args) and mark.args[0] is True))
    )


def _item_uses_postgres_container(item: pytest.Item) -> bool:
    fixtureinfo = getattr(item, "_fixtureinfo", None)
    if fixtureinfo is not None:
        closure = getattr(fixtureinfo, "names_closure", ())
        if "postgres_container" in closure:
            return True
    return "postgres_container" in getattr(item, "fixturenames", ())


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Unskip ``postgres_container``-backed tests when a non-Docker ephemeral DSN is set.

    Many existing DB tests guard themselves with a file-local
    ``pytest.mark.skipif(not shutil.which("docker"), reason="Docker not available")``.
    When an operator or QA verifier explicitly provides a validated loopback
    ephemeral Postgres DSN on a Docker-less host, remove only that exact skip
    from items that transitively depend on ``postgres_container`` while leaving
    Docker-CLI tests untouched.
    """
    if shutil.which("docker") is not None or ephemeral_pg_dsn_from_env(os.environ) is None:
        return

    pg_items = [item for item in items if _item_uses_postgres_container(item)]
    if not pg_items:
        return

    pg_item_set = set(pg_items)
    ancestor_nodes: list[pytest.Node] = []
    seen_ancestors: set[int] = set()
    for item in pg_items:
        for node in item.listchain()[:-1]:
            if id(node) not in seen_ancestors:
                seen_ancestors.add(id(node))
                ancestor_nodes.append(node)

    for ancestor in ancestor_nodes:
        docker_marks = [m for m in ancestor.own_markers if _is_docker_unavailable_skipif_mark(m)]
        if not docker_marks:
            continue
        ancestor.own_markers = [
            m for m in ancestor.own_markers if not _is_docker_unavailable_skipif_mark(m)
        ]
        for item in items:
            if item not in pg_item_set and ancestor in item.listchain():
                for mark in docker_marks:
                    item.own_markers.append(mark)

    for item in pg_items:
        item.own_markers = [
            m for m in item.own_markers if not _is_docker_unavailable_skipif_mark(m)
        ]


@pytest.fixture(scope="session")
def postgres_container(request: pytest.FixtureRequest) -> Iterator[PostgresContainer]:
    """Shared Postgres server for all DB-backed tests in this pytest session.

    Supports two backends:
    - Opt-in non-Docker ephemeral Postgres (bu-ejow5p.24) when
      ``BUTLERS_EPHEMERAL_PG_DSN`` or ``QA_EPHEMERAL_PG_DSN`` is set to a
      validated loopback DSN. Teardown drops every test database created by this
      worker via ``pytest_fixture_setup`` without touching Docker.
    - Default Docker testcontainer (``pgvector/pgvector:pg17``), shared across
      the session with per-test database isolation.
    """
    ephemeral_dsn = ephemeral_pg_dsn_from_env(os.environ)
    if ephemeral_dsn is not None:
        # Intentionally do NOT stash _FIXTURE_OWNED_POSTGRES: pytest_fixture_setup
        # registers drop_test_databases(server) so all databases created during
        # this session are retired on teardown while the sidecar stays up.
        yield EphemeralPostgresServer.from_dsn(ephemeral_dsn)  # type: ignore[misc]
        return

    from testcontainers.postgres import PostgresContainer

    container = _configure_postgres_container(
        PostgresContainer("pgvector/pgvector:pg17"), os.environ
    )
    # Equivalent to ``with container`` (stop also runs after a failed start),
    # except that the volume decision is explicit rather than always-delete.
    try:
        started = container.start()
        # Stopping the fixture-owned server disposes of all of its databases.
        request.node.stash[_FIXTURE_OWNED_POSTGRES] = started
        from butlers.testing.storage import observe

        with observe(started):
            yield started
    finally:
        container.stop(delete_volume=_delete_session_data_volume(os.environ))


@pytest.fixture
def provisioned_postgres_pool(
    postgres_container: PostgresContainer,
) -> Callable[..., AbstractAsyncContextManager[Pool]]:
    """Create a fresh database and asyncpg pool for a single test usage.

    Tests should use this as:
        async with provisioned_postgres_pool() as pool:
            ...

    Pass ``schema=`` to scope the pool's search_path (mirrors one-db/
    multi-schema production topology, e.g. a real "switchboard"-scoped pool
    for tests that need schema-qualified queries to resolve without an
    explicit prefix, or "public" to reproduce a caller whose search_path
    lacks the schema entirely).
    """
    import asyncpg

    from butlers.db import (
        Database,
        register_jsonb_codec,
        schema_search_path,
        should_retry_with_ssl_disable,
    )

    @asynccontextmanager
    async def _provision(
        *,
        min_pool_size: int = 1,
        max_pool_size: int = 3,
        schema: str | None = None,
    ) -> AsyncIterator[Pool]:
        # Validate before provisioning: this scopes administrative test queries,
        # and does not establish or bypass a runtime role.
        search_path = schema_search_path(schema)
        db = Database(
            db_name=_unique_test_db_name(),
            host=postgres_container.get_container_host_ip(),
            port=int(postgres_container.get_exposed_port(5432)),
            user=postgres_container.username,
            password=postgres_container.password,
            min_pool_size=min_pool_size,
            max_pool_size=max_pool_size,
        )
        from butlers.testing.storage import database_event

        database_event("intent", postgres_container, db.db_name, "F")
        await db.provision()
        database_event("created", postgres_container, db.db_name, "F")
        database_event("ready", postgres_container, db.db_name, "F")
        pool_kwargs = {
            "host": db.host,
            "port": db.port,
            "user": db.user,
            "password": db.password,
            "database": db.db_name,
            "min_size": min_pool_size,
            "max_size": max_pool_size,
            "init": register_jsonb_codec,
        }
        if search_path is not None:
            pool_kwargs["server_settings"] = {"search_path": search_path}
        if db.ssl is not None:
            pool_kwargs["ssl"] = db.ssl

        async def _open_pool():
            # Keep the native pool while initialization is awaited so a failed
            # or cancelled initialization cannot orphan its owned connections.
            candidate = asyncpg.create_pool(**pool_kwargs)
            try:
                return await candidate
            except BaseException:
                candidate.terminate()
                raise

        try:
            pool = await _open_pool()
        except Exception as exc:
            if not should_retry_with_ssl_disable(exc, db.ssl):
                raise
            pool_kwargs["ssl"] = "disable"
            pool = await _open_pool()
        try:
            yield pool
        finally:
            try:
                await pool.close()
            except BaseException:
                pool.terminate()
                raise
            finally:
                if isinstance(postgres_container, EphemeralPostgresServer):
                    await asyncio.to_thread(drop_ephemeral_database, postgres_container, db.db_name)

    return _provision


@pytest.fixture
async def db(postgres_container: PostgresContainer) -> AsyncIterator[Callable[..., Any]]:
    """Async factory for pools on fresh migrated clones (``butlers.testing.db``).

    ``pool = await db("core", "relationship", schemas={"relationship": "relationship"},
    schema="relationship")``. ``await db.open(url, schema=...)`` opens a pool on a URL
    from ``fresh_db`` when a test also needs that URL (raw connections, admin sessions).
    Every pool it opened closes at teardown.
    """
    from butlers.testing.db import migrated_pool, open_pool

    pools: list[Pool] = []

    async def _make(*chains: str, **kwargs: Any) -> Pool:
        pool = await migrated_pool(postgres_container, *chains, **kwargs)
        pools.append(pool)
        return pool

    async def _open(db_url: str, **kwargs: Any) -> Pool:
        pool = await open_pool(db_url, **kwargs)
        pools.append(pool)
        return pool

    _make.open = _open  # type: ignore[attr-defined]

    try:
        yield _make
    finally:
        for pool in reversed(pools):
            try:
                await asyncio.wait_for(pool.close(), timeout=10)
            except BaseException:
                pool.terminate()
                raise


@pytest.fixture
async def db_pool(db: Callable[..., Any]) -> Pool:
    """A pool on a fresh core-migrated clone."""
    return await db("core")


@pytest.fixture
def fresh_db(postgres_container: PostgresContainer) -> Callable[..., str]:
    """Sync factory returning a fresh migrated database URL, for migration-subject tests.

    ``url = fresh_db("core", revisions={"core": "core_170"})``.
    """
    from butlers.testing.db import migrated_url

    def _make(*chains: str, **kwargs: Any) -> str:
        return migrated_url(postgres_container, *chains, **kwargs)

    return _make


@pytest.fixture
async def booted_daemon(
    postgres_container: PostgresContainer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[Callable[..., Any]]:
    """Async factory for real daemon boots with no LLM (``butlers.testing.daemon``).

    ``booted = await booted_daemon(config_dir)`` starts the butler in ``config_dir`` on a
    fresh ``core`` clone (pass more chains after it) under a fake runtime adapter;
    ``await booted.call_tool("status")`` calls it over HTTP. Teardown shuts down every
    daemon still running.
    """
    from butlers.testing.daemon import DaemonBooter

    booter = DaemonBooter(postgres_container, monkeypatch, tmp_path_factory.mktemp("daemon"))
    try:
        yield booter.boot
    finally:
        await booter.close()


@pytest.fixture
async def tool_host(postgres_container: PostgresContainer) -> AsyncIterator[Callable[..., Any]]:
    """Async factory: a butler's core tools on a fresh clone, with no daemon lifecycle.

    ``host = await tool_host(config_dir)`` registers the tools and connects the
    butler's pool; ``await host.call("remind", ...)`` runs a handler in process. Use it
    when the subject is a tool's SQL, not the boot. See ``butlers.testing.tool_host``.
    """
    from butlers.testing.tool_host import ToolHosts

    hosts = ToolHosts(postgres_container)
    try:
        yield hosts
    finally:
        await hosts.close()


@pytest.fixture(scope="module")
async def _shared_daemons(
    postgres_container: PostgresContainer,
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[Any]:
    """The module's shared boots; tests use ``shared_booted_daemon``."""
    from butlers.testing.daemon import DaemonBooter, SharedDaemons

    patcher = pytest.MonkeyPatch()
    root = tmp_path_factory.mktemp("shared-daemon")
    booter = DaemonBooter(postgres_container, patcher, root)
    try:
        yield SharedDaemons(booter, root)
    finally:
        try:
            await booter.close()
        finally:
            patcher.undo()


@pytest.fixture
async def shared_booted_daemon(_shared_daemons: Any) -> AsyncIterator[Any]:
    """One boot per module and configuration, for tests that only read daemon state.

    ``booted = await shared_booted_daemon(registered=True)`` (name, chains, ``schema=``,
    ``extra_toml=`` and ``credentials=`` as for ``booted_daemon``) returns the module's
    boot for that configuration. The fake runtime is reset before each test; a test
    that changes durable daemon state (route inbox or session rows, config) fails at
    teardown and its boot is replaced. See ``butlers.testing.daemon.SharedDaemons``.
    """
    try:
        yield _shared_daemons
    finally:
        await _shared_daemons.verify()
