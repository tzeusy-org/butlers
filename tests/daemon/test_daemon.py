"""Tests for the ButlerDaemon class — condensed.

Covers:
- Startup sequence ordering
- Core and module tool registration
- Shutdown sequence (module order, DB close, MCP server)
- MCP server startup (routes, background task, port conflict)
- SSE disconnect guard
- Status tool (info fields, health conditions)
- Startup failure propagation
- Schedule sync
- Module credentials (TOML override, class fallback, identity-scoped)
- Secret detection
- Config flatten helper
- Runtime binary check
- Switchboard client lifecycle (connect, disconnect, heartbeat)
- notify() tool behavior
- route.execute tool behavior
- Non-fatal module startup failures
- Staffer briefing exclusion
- Switchboard registration type field
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from fastmcp import FastMCP as RuntimeFastMCP
from pydantic import BaseModel
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient

from butlers.core.tool_call_capture import (
    reset_current_runtime_trigger_source,
    set_current_runtime_trigger_source,
)
from butlers.credentials import CredentialError
from butlers.daemon import ButlerDaemon, _McpSseDisconnectGuard
from butlers.mcp_patches import (
    apply_streamable_http_client_disconnect_patch,
    apply_streamable_http_disconnect_patch,
)
from butlers.module_state import ModuleStartupStatus
from butlers.modules.base import Module
from butlers.modules.registry import ModuleRegistry
from butlers.testing.daemon import write_butler_config
from butlers.testing.tool_host import host_tools

pytestmark = pytest.mark.unit

# Heartbeat tests wait for background-task progress that needs a few event-loop iterations
# (under a millisecond measured). The wait is a hang guard, not a latency assertion: a loaded
# xdist worker can stall for seconds (bu-dhloi1.319), and a real hang still fails here and, at the
# latest, at the 300s pytest-timeout.
_HANG_GUARD_S = 30.0

# ---------------------------------------------------------------------------
# Test helpers: stub modules
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _disable_file_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep daemon tests independent from workspace log directory permissions."""
    monkeypatch.delenv("BUTLERS_LOG_ROOT", raising=False)
    monkeypatch.setenv("BUTLERS_DISABLE_FILE_LOGGING", "1")


class StubConfigA(BaseModel):
    """Config schema for StubModuleA."""


class StubModuleA(Module):
    """Stub module with no dependencies."""

    def __init__(self) -> None:
        self.started = False
        self.shutdown_called = False
        self.tools_registered = False
        self._startup_config: Any = None
        self._startup_db: Any = None

    name = "stub_a"

    @property
    def config_schema(self) -> type[BaseModel]:
        return StubConfigA

    @property
    def dependencies(self) -> list[str]:
        return []

    @property
    def credentials_env(self) -> list[str]:
        return ["STUB_A_TOKEN"]

    async def register_tools(self, mcp: Any, config: Any, db: Any, butler_name: str) -> None:
        self.tools_registered = True

    def migration_revisions(self) -> str | None:
        return "stub_a"

    async def on_startup(
        self, config: Any, db: Any, credential_store: Any = None, blob_store: Any = None
    ) -> None:
        self.started = True
        self._startup_config = config
        self._startup_db = db

    async def on_shutdown(self) -> None:
        self.shutdown_called = True


class StubConfigB(BaseModel):
    """Config schema for StubModuleB."""


class StubModuleB(Module):
    """Stub module that depends on stub_a."""

    def __init__(self) -> None:
        self.started = False
        self.shutdown_called = False
        self.tools_registered = False

    name = "stub_b"

    @property
    def config_schema(self) -> type[BaseModel]:
        return StubConfigB

    @property
    def dependencies(self) -> list[str]:
        return ["stub_a"]

    async def register_tools(self, mcp: Any, config: Any, db: Any, butler_name: str) -> None:
        self.tools_registered = True

    def migration_revisions(self) -> str | None:
        return None

    async def on_startup(
        self, config: Any, db: Any, credential_store: Any = None, blob_store: Any = None
    ) -> None:
        self.started = True

    async def on_shutdown(self) -> None:
        self.shutdown_called = True


class StubModuleFailStartup(Module):
    """Stub module whose on_startup always raises."""

    def __init__(self) -> None:
        self.started = False
        self.shutdown_called = False
        self.tools_registered = False

    name = "stub_fail"

    @property
    def config_schema(self) -> type[BaseModel] | None:
        return None

    @property
    def dependencies(self) -> list[str]:
        return []

    async def register_tools(self, mcp: Any, config: Any, db: Any, butler_name: str) -> None:
        self.tools_registered = True

    def migration_revisions(self) -> str | None:
        return None

    async def on_startup(
        self, config: Any, db: Any, credential_store: Any = None, blob_store: Any = None
    ) -> None:
        raise RuntimeError("on_startup boom")

    async def on_shutdown(self) -> None:
        self.shutdown_called = True


class _FakeSocket:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.bound: tuple[str, int] | None = None
        self.backlog: int | None = None
        self.closed = False

    def setsockopt(self, *args: Any, **kwargs: Any) -> None:
        return None

    def bind(self, address: tuple[str, int]) -> None:
        self.bound = address

    def listen(self, backlog: int) -> None:
        self.backlog = backlog

    def close(self) -> None:
        self.closed = True


class _FakeUvicornConfig:
    def __init__(self, app: Any, **kwargs: Any) -> None:
        self.app = app
        self.kwargs = kwargs
        self.backlog = 2048


class _DelayedStartedServer:
    def __init__(self, config: Any) -> None:
        self.config = config
        self.started = False
        self._exit_requested = asyncio.Event()

    @property
    def should_exit(self) -> bool:
        return self._exit_requested.is_set()

    @should_exit.setter
    def should_exit(self, value: bool) -> None:
        # The daemon stops uvicorn by assigning ``should_exit``; serve() wakes on it.
        if value:
            self._exit_requested.set()
        else:
            self._exit_requested.clear()

    async def serve(self, sockets: list[Any] | None = None) -> None:
        await asyncio.sleep(0.05)
        self.started = True
        await self._exit_requested.wait()


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _toml_value(v: Any) -> str:
    """Format a Python value as a TOML literal."""
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, list):
        items = ", ".join(f'"{i}"' if isinstance(i, str) else str(i) for i in v)
        return f"[{items}]"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _make_butler_toml(
    tmp_path: Path,
    modules: dict | None = None,
    runtime_type: str | None = None,
    *,
    butler_name: str = "test-butler",
    port: int = 9100,
    db_name: str = "butlers",
) -> Path:
    """Write a minimal butler.toml in tmp_path and return the directory."""
    modules = modules or {}
    schema = butler_name.replace("-", "_")
    toml_lines = [
        "[butler]",
        f'name = "{butler_name}"',
        f"port = {port}",
        'description = "A test butler"',
        "",
        "[butler.db]",
        f'name = "{db_name}"',
        f'schema = "{schema}"',
        "",
        "[[butler.schedule]]",
        'name = "daily-check"',
        'cron = "0 9 * * *"',
        'prompt = "Do the daily check"',
    ]
    for mod_name, mod_cfg in modules.items():
        toml_lines.append(f"\n[modules.{mod_name}]")
        for k, v in mod_cfg.items():
            toml_lines.append(f"{k} = {_toml_value(v)}")
    if runtime_type is not None:
        toml_lines.append("\n[runtime]")
        toml_lines.append(f'type = "{runtime_type}"')
    (tmp_path / "butler.toml").write_text("\n".join(toml_lines))
    return tmp_path


def _make_registry(*module_classes: type[Module]) -> ModuleRegistry:
    """Create a ModuleRegistry with the given module classes pre-registered."""
    registry = ModuleRegistry()
    for cls in module_classes:
        registry.register(cls)
    return registry


@pytest.fixture
def butler_dir(tmp_path: Path) -> Path:
    """Create a temp directory with a minimal butler.toml (no modules)."""
    return _make_butler_toml(tmp_path)


@pytest.fixture
def butler_dir_with_modules(tmp_path: Path) -> Path:
    """Create a temp directory with butler.toml that enables stub_a and stub_b."""
    return _make_butler_toml(
        tmp_path,
        modules={"stub_a": {}, "stub_b": {}},
    )


def _make_runtime_config_row(
    butler_name: str = "test-butler", core_groups: list[str] | None = None
) -> dict:
    """Return a dict-like row for the runtime_config table, as returned by asyncpg.fetchrow."""
    return {
        "butler_name": butler_name,
        "core_groups": core_groups,
        # Restricted fixture rows are legitimate, explicitly reasoned narrowing.
        "core_groups_narrowing_reason": "Fixture group restriction"
        if core_groups is not None
        else None,
        "catalog_read_sensitivity": "normal",
        "max_concurrent": 3,
        "max_queued": 10,
        "seeded_at": None,
        "updated_at": None,
    }


def _make_fetchrow_side_effect(
    butler_name: str = "test-butler", core_groups: list[str] | None = None
):
    """Return an async side_effect for pool.fetchrow that returns runtime_config rows
    for runtime_config queries and None for all other queries."""

    async def _fetchrow(query: str, *args, **kwargs):
        if "runtime_config" in query:
            return _make_runtime_config_row(butler_name, core_groups=core_groups)
        return None

    return _fetchrow


def _infra(*, core_groups: list[str] | None = None):
    """A DB-free pool and spawner for tests that run daemon phases on a host."""
    mock_conn = AsyncMock()
    mock_conn.execute = AsyncMock(return_value=None)
    mock_conn.fetchrow = AsyncMock(return_value=None)
    mock_conn.fetchval = AsyncMock(return_value=None)
    mock_conn.fetch = AsyncMock(return_value=[])
    transaction_depth = 0

    async def enter_transaction():
        nonlocal transaction_depth
        transaction_depth += 1

    async def exit_transaction(*_exc):
        nonlocal transaction_depth
        transaction_depth -= 1
        return False

    mock_conn.is_in_transaction = MagicMock(side_effect=lambda: transaction_depth > 0)
    mock_conn.transaction = MagicMock()
    mock_conn.transaction.return_value.__aenter__ = AsyncMock(side_effect=enter_transaction)
    mock_conn.transaction.return_value.__aexit__ = AsyncMock(side_effect=exit_transaction)

    mock_pool = AsyncMock()
    # Acquire and transaction are synchronous factories for async contexts.
    mock_pool.acquire = MagicMock()
    mock_pool.acquire.return_value.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    mock_pool.fetchval = AsyncMock(return_value=None)
    mock_pool.execute = AsyncMock(return_value=None)
    mock_pool.fetchrow = AsyncMock(side_effect=_make_fetchrow_side_effect(core_groups=core_groups))
    mock_pool.fetch = AsyncMock(return_value=[])

    mock_spawner = MagicMock()
    mock_spawner.stop_accepting = MagicMock()
    mock_spawner.drain = AsyncMock()
    return {"mock_pool": mock_pool, "mock_spawner": mock_spawner}


async def _host(
    butler_dir: Path,
    infra: dict | None = None,
    *,
    registry: ModuleRegistry | None = None,
    start_modules: bool = False,
) -> ButlerDaemon:
    """The daemon's own tool and module phases on a DB-free host, with no boot.

    Core tools register as at startup; declared modules are selected, validated
    and their tools registered (and started, with *start_modules*). Tests whose
    subject is the boot itself use ``booted_daemon`` instead (bu-rvgzmf.2).
    """
    import butlers.lifecycle as lifecycle

    infra = infra or _infra()
    daemon = (await host_tools(butler_dir, pool=infra["mock_pool"])).daemon
    daemon.spawner = infra["mock_spawner"]
    if registry is not None:
        daemon._registry = registry
    state = lifecycle.StartupState()
    state.pool = infra["mock_pool"]
    # Core tools follow the runtime config's groups, so resolve it and register
    # them again, as startup does.
    await lifecycle._startup_runtime_config(daemon, state)
    daemon.mcp = RuntimeFastMCP(daemon.config.name)
    daemon._register_core_tools()
    await lifecycle._startup_modules(daemon, state)
    await lifecycle._startup_module_config(daemon, state)
    if start_modules:
        await lifecycle._startup_module_startup(daemon, state)
    await daemon._register_module_tools()
    for mod in daemon._modules:
        daemon._module_statuses.setdefault(mod.name, ModuleStartupStatus(status="active"))
    return daemon


async def _tool(daemon: ButlerDaemon, name: str):
    return (await daemon.mcp.get_tool(name)).fn


# ---------------------------------------------------------------------------
# Startup sequence
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_startup_sequence(booted_daemon, tmp_path: Path) -> None:
    """A real boot loads config, wires the runtime-config accessor and records started_at.

    The documented order is the phase list itself: telemetry and credentials before
    the database, migrations before module credentials, schedules before the spawner,
    and the MCP server after core tools.
    """
    import butlers.lifecycle as lifecycle

    phases = lifecycle.STARTUP_PHASES
    documented = [
        lifecycle._startup_telemetry,
        lifecycle._startup_credentials,
        lifecycle._startup_database,
        lifecycle._startup_core_migrations,
        lifecycle._startup_credential_store,
        lifecycle._startup_schedules,
        lifecycle._startup_spawner,
        lifecycle._startup_core_tools,
        lifecycle._startup_mcp_server,
    ]
    assert [phases.index(phase) for phase in documented] == sorted(
        phases.index(phase) for phase in documented
    )

    before = time.monotonic()
    booted = await booted_daemon(write_butler_config(tmp_path, "general"))
    after = time.monotonic()
    daemon = booted.daemon

    assert daemon.config.name == "general"
    assert daemon.db.runtime_config_accessor is daemon._runtime_config_accessor
    assert daemon._started_at is not None
    assert before <= daemon._started_at <= after


# ---------------------------------------------------------------------------
# Core and module tool registration
# ---------------------------------------------------------------------------


async def test_all_core_tools_registered(butler_dir: Path) -> None:
    """All core tools are registered on the daemon's FastMCP by its own registration."""
    daemon = await _host(butler_dir, registry=ModuleRegistry())
    registered_tools = [tool.name for tool in await daemon.mcp.list_tools()]

    # A domain butler receives its actual group-gated surface, not a parallel
    # hand-maintained catalog.  The dispatcher inventory test owns exhaustive
    # coverage; this test protects the daemon integration seam.
    assert len(set(registered_tools)) == 77
    assert {"metric_baseline_get", "skill_read"} <= set(registered_tools)
    assert "report_error" not in registered_tools
    assert "get_healing_status" not in registered_tools
    assert "retry_healing" not in registered_tools
    assert {
        "cost_claim_assert",
        "cost_claim_amend",
        "cost_claim_retract",
        "cost_claim_list_mine",
        "cost_claim_resolve",
    } <= set(registered_tools)
    assert {"state_get", "notify", "deadline_create", "delegate_wake", "route.execute"} <= set(
        registered_tools
    )
    assert {
        "chronicler_day_close_refresh",
        "delivery_preferences_set",
        "ingest",
    }.isdisjoint(registered_tools)


# REQ-entity-graph-007: graph-group allowlist control, on the runtime config phase.
@pytest.mark.parametrize(
    ("core_groups", "graph_enabled"),
    [
        (["graph"], True),
        (["infra"], False),
        (None, True),
    ],
    ids=["graph-allowlisted", "graph-omitted", "null-all-groups"],
)
async def test_graph_core_group_registration(
    butler_dir: Path, core_groups: list[str] | None, graph_enabled: bool
) -> None:
    """The graph group follows the existing allowlist and always-on gates."""
    daemon = await _host(butler_dir, _infra(core_groups=core_groups), registry=ModuleRegistry())
    registered_tools = {tool.name for tool in await daemon.mcp.list_tools()}

    graph_tools = {"entity_graph_walk", "entity_graph_path"}
    assert graph_tools.issubset(registered_tools) is graph_enabled
    # Existing infrastructure controls remain callable even when a group
    # allowlist excludes graph and every other ordinary core group.
    assert {"route.execute", "cancel_session"}.issubset(registered_tools)


async def test_module_lifecycle(butler_dir_with_modules: Path, tmp_path, monkeypatch) -> None:
    """Module tools registered, order is topological, on_startup called, migrations chosen."""
    import butlers.lifecycle as lifecycle

    registry = _make_registry(StubModuleA, StubModuleB)
    module_root = tmp_path / "module_chains"
    migrations = module_root / "stub_a" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "001_stub.py").write_text("# Synthetic module migration directory.\n")
    monkeypatch.setattr("butlers.migrations.MODULES_DIR", module_root)
    migration_chains: list[str] = []

    async def record_migration(_url, chain="core", schema=None):
        migration_chains.append(chain)

    monkeypatch.setattr(lifecycle, "run_migrations", record_migration)

    daemon = await _host(butler_dir_with_modules, registry=registry, start_modules=True)
    statuses, daemon._module_statuses = daemon._module_statuses, {}  # as before step 8
    state = lifecycle.StartupState()
    state.db_url = "postgresql://unused"
    await lifecycle._startup_module_migrations(daemon, state)
    daemon._module_statuses = statuses

    for mod in daemon._modules:
        assert mod.tools_registered, f"Module {mod.name} tools not registered"
        assert mod.started, f"Module {mod.name} on_startup not called"
    module_names = [m.name for m in daemon._modules]
    assert module_names.index("stub_a") < module_names.index("stub_b")
    # stub_a has a migration directory; stub_b has no chain.
    assert migration_chains == ["stub_a"]


async def test_schedule_sync_precedes_enabled_module_startup() -> None:
    """A module observes the post-sync schedule state when its startup hook runs."""
    import butlers.lifecycle as lifecycle

    phases = lifecycle.STARTUP_PHASES
    assert phases.index(lifecycle._startup_schedules) < phases.index(
        lifecycle._startup_module_startup
    )


# ---------------------------------------------------------------------------
# Shutdown sequence
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_shutdown_stops_mcp_server(booted_daemon, tmp_path: Path) -> None:
    """A real shutdown stops the MCP server and shuts modules down despite a module error."""
    config_dir = write_butler_config(
        tmp_path, "general", extra_toml="[modules.stub_a]\n\n[modules.stub_b]\n"
    )
    booted = await booted_daemon(
        config_dir,
        registry=_make_registry(StubModuleA, StubModuleB),
        credentials={"STUB_A_TOKEN": "synthetic-token"},
    )
    daemon = booted.daemon
    assert {name: st.status for name, st in daemon._module_statuses.items()} == {
        "stub_a": "active",
        "stub_b": "active",
    }
    server, server_task = daemon._server, daemon._server_task
    assert server is not None and server_task is not None
    shutdown_order: list[str] = []

    for mod in daemon._modules:
        original = mod.on_shutdown
        if mod.name == "stub_b":

            async def failing_shutdown():
                shutdown_order.append("stub_b")
                raise RuntimeError("shutdown failed")

            mod.on_shutdown = failing_shutdown
        else:

            async def make_tracker(name=mod.name, orig=original):
                shutdown_order.append(name)
                await orig()

            mod.on_shutdown = make_tracker  # type: ignore[method-assign]

    await booted.shutdown()

    assert server.should_exit is True
    assert server_task.done()
    assert daemon._server is None
    assert daemon._server_task is None
    # Reverse topological order; stub_b's error does not stop stub_a's shutdown.
    assert shutdown_order == ["stub_b", "stub_a"]


# ---------------------------------------------------------------------------
# MCP server startup
# ---------------------------------------------------------------------------


async def test_start_mcp_server_waits_until_uvicorn_reports_started(butler_dir: Path) -> None:
    """Startup must not advance until the local /mcp server is actually ready."""
    from butlers.config import load_config

    daemon = ButlerDaemon(butler_dir)
    daemon.config = load_config(butler_dir)
    daemon.mcp = RuntimeFastMCP("test-butler")
    daemon.db = MagicMock(pool=AsyncMock())

    with (
        patch("butlers.daemon.uvicorn.Config", _FakeUvicornConfig),
        patch("butlers.daemon.uvicorn.Server", _DelayedStartedServer),
        patch("butlers.daemon.socket.socket", _FakeSocket),
    ):
        await daemon._start_mcp_server()

    assert daemon._server is not None
    assert daemon._server.started is True
    assert daemon._server.config.kwargs["timeout_graceful_shutdown"] == (
        daemon.config.shutdown_timeout_s
    )
    assert daemon._server.config.kwargs["timeout_graceful_shutdown"] > 0
    assert daemon._server_task is not None
    assert daemon._mcp_socket is not None

    daemon._server.should_exit = True
    await asyncio.wait_for(daemon._server_task, timeout=1)
    daemon._mcp_socket.close()
    daemon._server_task = None
    daemon._server = None
    daemon._mcp_socket = None


def test_build_mcp_http_app_routes_and_health() -> None:
    """Combined app keeps SSE routes, serves streamable HTTP at /mcp, and /health returns 200."""
    mcp = RuntimeFastMCP("test-butler")
    app = ButlerDaemon._build_mcp_http_app(mcp, butler_name="test-butler")

    assert isinstance(app, _McpSseDisconnectGuard)
    route_map = {(type(route).__name__, route.path): route for route in app._app.routes}
    assert ("Route", "/mcp") in route_map
    assert ("Route", "/sse") in route_map
    assert ("Route", "/health") in route_map
    assert ("Mount", "/messages") in route_map
    assert route_map[("Route", "/mcp")].methods is None
    assert route_map[("Route", "/sse")].methods == {"GET", "HEAD"}

    with TestClient(app) as client:
        # Wrong Content-Type returns 400
        bad_response = client.post(
            "/mcp",
            headers={"accept": "application/json, text/event-stream", "content-type": "text/plain"},
            content="{}",
        )
        assert bad_response.status_code == 400

        # Health endpoint returns 200
        health_response = client.get("/health")
        assert health_response.status_code == 200
        assert health_response.json() == {"status": "ok"}


# ---------------------------------------------------------------------------
# SSE disconnect guard
# ---------------------------------------------------------------------------


async def test_sse_disconnect_guard(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ClientDisconnect on /messages/ suppressed with 202 and logged; non-disconnect bubbles."""
    sent_messages: list[dict[str, Any]] = []

    async def disconnecting_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise ClientDisconnect()

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent_messages.append(message)

    guard = _McpSseDisconnectGuard(disconnecting_app, butler_name="test-butler")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/messages/",
        "query_string": b"session_id=abc123",
    }

    with caplog.at_level(logging.DEBUG, logger="butlers.guards"):
        await guard(scope, receive, send)

    assert any(
        "Suppressed expected MCP SSE POST disconnect" in rec.message for rec in caplog.records
    )
    assert sent_messages == [
        {"type": "http.response.start", "status": 202, "headers": [(b"content-length", b"0")]},
        {"type": "http.response.body", "body": b""},
    ]

    # Non-disconnect exception bubbles through
    async def booming_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise RuntimeError("boom")

    guard2 = _McpSseDisconnectGuard(booming_app, butler_name="test-butler")
    scope2 = {"type": "http", "method": "POST", "path": "/messages/", "query_string": b""}

    async def noop_send(message: dict[str, Any]) -> None:
        return None

    with pytest.raises(RuntimeError):
        await guard2(scope2, receive, noop_send)


async def test_sse_disconnect_guard_completes_started_response() -> None:
    """ClientDisconnect after response start MUST finish the response body only."""
    sent_messages: list[dict[str, Any]] = []

    async def disconnecting_after_start(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 202, "headers": []})
        raise ClientDisconnect()

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent_messages.append(message)

    guard = _McpSseDisconnectGuard(disconnecting_after_start, butler_name="test-butler")
    await guard(
        {
            "type": "http",
            "method": "POST",
            "path": "/messages/",
            "query_string": b"session_id=abc123",
        },
        receive,
        send,
    )

    assert sent_messages == [
        {"type": "http.response.start", "status": 202, "headers": []},
        {"type": "http.response.body", "body": b""},
    ]


async def test_sse_disconnect_guard_leaves_completed_response_untouched() -> None:
    """ClientDisconnect after a fully completed response MUST NOT emit additional ASGI messages."""
    sent_messages: list[dict[str, Any]] = []

    async def disconnecting_after_complete(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 202, "headers": []})
        # Final body chunk (more_body omitted, defaults to False) — response is complete.
        await send({"type": "http.response.body", "body": b"ok"})
        # Simulate ClientDisconnect raised during cleanup, after the response completed.
        raise ClientDisconnect()

    async def receive() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent_messages.append(message)

    guard = _McpSseDisconnectGuard(disconnecting_after_complete, butler_name="test-butler")
    await guard(
        {
            "type": "http",
            "method": "POST",
            "path": "/messages/",
            "query_string": b"session_id=abc123",
        },
        receive,
        send,
    )

    # Guard MUST leave the completed response alone — no synthetic start, no extra body.
    assert sent_messages == [
        {"type": "http.response.start", "status": 202, "headers": []},
        {"type": "http.response.body", "body": b"ok"},
    ]


async def test_streamable_http_disconnect_patch_is_idempotent() -> None:
    """Repeated calls MUST leave exactly one filter instance attached."""
    import mcp.server.streamable_http as streamable_http

    from butlers.mcp_patches import _StandaloneSseDisconnectFilter

    apply_streamable_http_disconnect_patch()
    apply_streamable_http_disconnect_patch()
    apply_streamable_http_disconnect_patch()

    filters = [
        f for f in streamable_http.logger.filters if isinstance(f, _StandaloneSseDisconnectFilter)
    ]
    assert len(filters) == 1


async def test_streamable_http_disconnect_patch_downgrades_client_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Expected client-disconnect tracebacks MUST be downgraded to DEBUG.

    Exercises the upstream logger directly so we catch behavior regressions
    regardless of how ``_handle_get_request`` evolves internally. We log
    exactly what upstream logs from its ``standalone_sse_writer`` inner
    coroutine (message + exc_info) and assert the filter rewrites the record.
    """
    import mcp.server.streamable_http as streamable_http

    apply_streamable_http_disconnect_patch()

    logger = streamable_http.logger
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            raise anyio.ClosedResourceError()
        except anyio.ClosedResourceError:
            logger.exception("Error in standalone SSE writer")

    target = [rec for rec in caplog.records if rec.name == logger.name]
    assert target, "expected at least one log record on the streamable_http logger"
    rec = target[-1]
    # Filter rewrites msg to the disconnect text at DEBUG level and strips exc_info.
    assert rec.levelno == logging.DEBUG
    assert rec.exc_info is None
    assert rec.exc_text is None
    assert rec.getMessage() == "Standalone SSE stream closed during client disconnect"
    # The original upstream error message MUST NOT appear anywhere.
    assert not any("Error in standalone SSE writer" in r.getMessage() for r in target)


async def test_streamable_http_disconnect_patch_preserves_unrelated_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unrelated exceptions on the same logger MUST surface normally."""
    import mcp.server.streamable_http as streamable_http

    apply_streamable_http_disconnect_patch()

    logger = streamable_http.logger
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logger.exception("Error in standalone SSE writer")

        # Different message + disconnect exc — also should pass through unchanged.
        try:
            raise anyio.ClosedResourceError()
        except anyio.ClosedResourceError:
            logger.exception("Something else entirely")

    records = [rec for rec in caplog.records if rec.name == logger.name]
    # Unrelated RuntimeError keeps its ERROR level and traceback.
    runtime_rec = next(r for r in records if r.getMessage() == "Error in standalone SSE writer")
    assert runtime_rec.levelno == logging.ERROR
    assert runtime_rec.exc_info is not None

    # Disconnect under a different message is untouched.
    other_rec = next(r for r in records if r.getMessage() == "Something else entirely")
    assert other_rec.levelno == logging.ERROR
    assert other_rec.exc_info is not None


async def test_streamable_http_client_disconnect_patch_is_idempotent() -> None:
    """Repeated calls MUST leave exactly one client-side filter instance attached."""
    import mcp.client.streamable_http as streamable_http

    from butlers.mcp_patches import _ClientSseParseDisconnectFilter

    apply_streamable_http_client_disconnect_patch()
    apply_streamable_http_client_disconnect_patch()
    apply_streamable_http_client_disconnect_patch()

    filters = [
        f for f in streamable_http.logger.filters if isinstance(f, _ClientSseParseDisconnectFilter)
    ]
    assert len(filters) == 1


async def test_streamable_http_client_disconnect_patch_downgrades_closed_resource_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Expected client-side teardown tracebacks MUST be downgraded to DEBUG."""
    import mcp.client.streamable_http as streamable_http

    apply_streamable_http_client_disconnect_patch()

    logger = streamable_http.logger
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            raise anyio.ClosedResourceError()
        except anyio.ClosedResourceError:
            logger.exception("Error parsing SSE message")

    target = [rec for rec in caplog.records if rec.name == logger.name]
    assert target, "expected at least one log record on the streamable_http client logger"
    rec = target[-1]
    assert rec.levelno == logging.DEBUG
    assert rec.exc_info is None
    assert rec.exc_text is None
    assert rec.getMessage() == "Streamable HTTP SSE reader closed during client disconnect"
    assert not any("Error parsing SSE message" in r.getMessage() for r in target)


async def test_streamable_http_client_disconnect_patch_preserves_unrelated_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Actual parse/runtime failures on the client logger MUST surface normally."""
    import mcp.client.streamable_http as streamable_http

    apply_streamable_http_client_disconnect_patch()

    logger = streamable_http.logger
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            logger.exception("Error parsing SSE message")

        try:
            raise anyio.ClosedResourceError()
        except anyio.ClosedResourceError:
            logger.exception("Different client message")

    records = [rec for rec in caplog.records if rec.name == logger.name]
    parse_rec = next(r for r in records if r.getMessage() == "Error parsing SSE message")
    assert parse_rec.levelno == logging.ERROR
    assert parse_rec.exc_info is not None

    other_rec = next(r for r in records if r.getMessage() == "Different client message")
    assert other_rec.levelno == logging.ERROR
    assert other_rec.exc_info is not None


# ---------------------------------------------------------------------------
# Status tool
# ---------------------------------------------------------------------------


async def _get_status_fn(butler_dir, infra=None, *, registry=None):
    """The daemon's status tool on a host whose readiness phase has completed."""
    daemon = await _host(butler_dir, infra, registry=registry or ModuleRegistry())
    daemon._started_at = time.monotonic()  # set by the readiness phase
    return daemon, await _tool(daemon, "status")


async def test_status_tool(butler_dir: Path, butler_dir_with_modules: Path) -> None:
    """status() returns correct info fields; with modules lists their names; health=ok on SELECT 1."""
    # Both fixtures share tmp_path; construct the intended declaration set at each phase.
    _make_butler_toml(butler_dir)
    _, status_fn = await _get_status_fn(butler_dir)
    result = await status_fn()
    assert result["name"] == "test-butler"
    assert result["description"] == "A test butler"
    assert result["port"] == 9100
    assert result["modules"] == {}
    assert result["health"] == "ok"
    assert isinstance(result["uptime_seconds"], float)

    # With modules: declarations must match the registry supplied to this fixture.
    _make_butler_toml(butler_dir_with_modules, modules={"stub_a": {}, "stub_b": {}})
    registry = _make_registry(StubModuleA, StubModuleB)
    _, status_fn2 = await _get_status_fn(butler_dir_with_modules, registry=registry)
    result2 = await status_fn2()
    assert set(result2["modules"].keys()) == {"stub_a", "stub_b"}
    assert all(v["status"] == "active" for v in result2["modules"].values())


async def test_health_degraded(butler_dir: Path) -> None:
    """status() returns health=degraded when pool raises or DB is None."""
    infra = _infra()
    mock_pool = infra["mock_pool"]
    daemon, status_fn = await _get_status_fn(butler_dir, infra)

    mock_pool.fetchval = AsyncMock(side_effect=ConnectionRefusedError("refused"))
    result = await status_fn()
    assert result["health"] == "degraded"

    # DB is None also degrades
    mock_pool.fetchval = AsyncMock(return_value=1)
    daemon.db = None
    result2 = await status_fn()
    assert result2["health"] == "degraded"


# ---------------------------------------------------------------------------
# Startup failure propagation
# ---------------------------------------------------------------------------


async def test_startup_failure_propagation() -> None:
    """A fatal phase error propagates and stops every later phase.

    Credentials are validated before the database is provisioned, and the database
    before migrations run, so a credential failure never reaches the database and a
    provisioning failure never runs a migration.
    """
    import butlers.lifecycle as lifecycle

    phases = lifecycle.STARTUP_PHASES
    assert phases.index(lifecycle._startup_credentials) < phases.index(lifecycle._startup_database)
    assert phases.index(lifecycle._startup_database) < phases.index(
        lifecycle._startup_core_migrations
    )

    ran: list[str] = []

    async def credentials(_daemon, _state):
        ran.append("credentials")
        raise CredentialError("missing PG_DSN")

    async def database(_daemon, _state):
        ran.append("database")

    with pytest.raises(CredentialError, match="missing PG_DSN"):
        await lifecycle.run_startup(MagicMock(), [credentials, database])
    assert ran == ["credentials"]


# ---------------------------------------------------------------------------
# Switchboard client connection lifecycle
# ---------------------------------------------------------------------------


def _domain_config_directories() -> list[Path]:
    roster = Path(__file__).resolve().parents[2] / "roster"
    return [
        path.parent
        for path in sorted(roster.glob("*/butler.toml"))
        if path.parent.name != "switchboard"
    ]


async def test_switchboard_client_lifecycle(butler_dir: Path, monkeypatch) -> None:
    """Client None pre-start; the connect phase sets it; disconnect clears it; failure non-fatal."""
    # Before start: client is always None
    assert ButlerDaemon(butler_dir).switchboard_client is None

    # Successful connect -> client set; disconnect -> client cleared
    daemon = await _host(butler_dir)
    daemon.config.switchboard_url = "http://switchboard.test/mcp"
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    apply_patch_mock = MagicMock()
    with (
        patch("butlers.switchboard_wiring.MCPClient", return_value=mock_client),
        patch(
            "butlers.switchboard_wiring.apply_streamable_http_client_disconnect_patch",
            apply_patch_mock,
        ),
    ):
        await daemon._connect_switchboard()
    assert daemon.switchboard_client is mock_client
    apply_patch_mock.assert_called_once_with()
    await daemon._disconnect_switchboard()
    assert daemon.switchboard_client is None

    # Connect failure: the phase does not raise; client stays None
    daemon2 = await _host(butler_dir)
    daemon2.config.switchboard_url = "http://switchboard.test/mcp"
    mock_client2 = AsyncMock()
    mock_client2.__aenter__ = AsyncMock(side_effect=RuntimeError("Connection refused"))
    with patch("butlers.switchboard_wiring.MCPClient", return_value=mock_client2):
        await daemon2._connect_switchboard()
    assert daemon2.switchboard_client is None

    # Super-Butler jarvis hosts switchboard/ingress in-process, so switchboard_url stays None.
    # A standalone non-plugin butler still honors SWITCHBOARD_MCP_URL for heartbeat reconnect.
    from butlers.config import load_config

    monkeypatch.setenv("SWITCHBOARD_MCP_URL", "http://butlers-control:41100/sse")
    jarvis_dir = Path(__file__).parent.parent.parent / "roster" / "jarvis"
    jarvis_cfg = await asyncio.to_thread(load_config, jarvis_dir)
    assert jarvis_cfg.switchboard_url is None

    standalone_dir = butler_dir.parent / "standalone-domain"
    standalone_dir.mkdir(exist_ok=True)
    (standalone_dir / "butler.toml").write_text(
        '[butler]\nname = "standalone"\nport = 41199\n'
        '[butler.switchboard]\nurl = "http://localhost:41100/mcp"\n'
        '[butler.db]\nname = "butlers"\nschema = "standalone"\n',
        encoding="utf-8",
    )
    domain = ButlerDaemon(standalone_dir)
    domain.config = await asyncio.to_thread(load_config, standalone_dir)
    expected = "http://butlers-control:41100/mcp"
    assert domain.config.switchboard_url == expected
    connected = asyncio.Event()
    reconnected_client = AsyncMock()
    reconnected_client.__aenter__.side_effect = lambda connected=connected: connected.set()
    with (
        patch(
            "butlers.switchboard_wiring.MCPClient", return_value=reconnected_client
        ) as constructor,
        patch("butlers.switchboard_wiring._SWITCHBOARD_HEARTBEAT_INTERVAL_S", 0),
    ):
        heartbeat = asyncio.create_task(domain._switchboard_heartbeat_loop())
        try:
            await asyncio.wait_for(connected.wait(), timeout=_HANG_GUARD_S)
        finally:
            heartbeat.cancel()
            await heartbeat
        constructor.assert_called_once_with(expected, name=f"butler-{domain.config.name}")
        assert domain.switchboard_client is reconnected_client
        await domain._disconnect_switchboard()
        assert domain.switchboard_client is None


async def test_switchboard_heartbeat_uses_ping_for_liveness_probe(butler_dir: Path) -> None:
    """Heartbeat checks Switchboard liveness with ping(), not list_tools()."""
    daemon = ButlerDaemon(butler_dir)
    ping_called = asyncio.Event()

    class _Client:
        def __init__(self) -> None:
            self.ping_calls = 0
            self.list_tools_calls = 0

        async def ping(self) -> bool:
            self.ping_calls += 1
            ping_called.set()
            return True

        async def list_tools(self) -> list[object]:
            self.list_tools_calls += 1
            return []

    client = _Client()
    daemon.switchboard_client = client

    with patch("butlers.switchboard_wiring._SWITCHBOARD_HEARTBEAT_INTERVAL_S", 0):
        task = asyncio.create_task(daemon._switchboard_heartbeat_loop())
        await asyncio.wait_for(ping_called.wait(), timeout=_HANG_GUARD_S)
        task.cancel()
        await task

    assert client.ping_calls == 1
    assert client.list_tools_calls == 0


async def test_switchboard_heartbeat_reconnects_on_stale_ping_error(butler_dir: Path) -> None:
    """A stale Switchboard client is evicted and reconnected on heartbeat."""
    daemon = ButlerDaemon(butler_dir)
    ping_called = asyncio.Event()
    reconnect_done = asyncio.Event()

    class _Client:
        def __init__(self) -> None:
            self.ping_calls = 0

        async def ping(self) -> None:
            self.ping_calls += 1
            ping_called.set()
            raise anyio.ClosedResourceError()

    client = _Client()
    daemon.switchboard_client = client

    disconnect = AsyncMock()

    async def connect(_: Any) -> None:
        reconnect_done.set()

    with (
        patch("butlers.switchboard_wiring._SWITCHBOARD_HEARTBEAT_INTERVAL_S", 0),
        patch("butlers.switchboard_wiring.disconnect_switchboard", new=disconnect),
        patch("butlers.switchboard_wiring.connect_switchboard", new=AsyncMock(side_effect=connect)),
    ):
        task = asyncio.create_task(daemon._switchboard_heartbeat_loop())
        await asyncio.wait_for(ping_called.wait(), timeout=_HANG_GUARD_S)
        await asyncio.wait_for(reconnect_done.wait(), timeout=_HANG_GUARD_S)
        task.cancel()
        await task

    assert client.ping_calls == 1
    disconnect.assert_awaited_once_with(daemon)


async def _raise_stray() -> None:
    """A ``CancelledError`` with no ``.cancel()`` on the running task."""
    future = asyncio.get_running_loop().create_future()
    future.cancel()
    await future


@pytest.mark.parametrize("stage", ["ping", "disconnect", "connect"])
async def test_a_stray_cancel_does_not_end_the_switchboard_heartbeat(
    butler_dir: Path, stage: str
) -> None:
    """The loop returns on ``CancelledError``, and nothing restarts it (bu-dhloi1.131)."""
    daemon = ButlerDaemon(butler_dir)
    pings = 0
    survived = asyncio.Event()

    class _Client:
        async def ping(self) -> None:
            nonlocal pings
            pings += 1
            if pings == 1:
                if stage == "ping":
                    await _raise_stray()
                raise RuntimeError("dead")
            survived.set()

    client = _Client()
    daemon.switchboard_client = client

    disconnects = 0

    async def disconnect(_: Any) -> None:
        nonlocal disconnects
        disconnects += 1
        if stage == "disconnect":
            await _raise_stray()

    async def connect(_: Any) -> None:
        if stage == "connect":
            await _raise_stray()

    with (
        patch("butlers.switchboard_wiring._SWITCHBOARD_HEARTBEAT_INTERVAL_S", 0),
        patch("butlers.switchboard_wiring.disconnect_switchboard", new=disconnect),
        patch("butlers.switchboard_wiring.connect_switchboard", new=connect),
    ):
        task = asyncio.create_task(daemon._switchboard_heartbeat_loop())
        await asyncio.wait_for(survived.wait(), timeout=_HANG_GUARD_S)
        assert not task.done()
        task.cancel()
        await asyncio.wait_for(task, timeout=_HANG_GUARD_S)

    assert not task.cancelled()
    # Whichever step strayed, the dead connection was evicted rather than pinged forever.
    assert disconnects == 1


async def test_a_real_cancel_during_ping_still_ends_the_switchboard_heartbeat(
    butler_dir: Path,
) -> None:
    daemon = ButlerDaemon(butler_dir)
    pinging = asyncio.Event()
    disconnect = AsyncMock()

    class _Client:
        async def ping(self) -> None:
            pinging.set()
            await asyncio.Event().wait()

    daemon.switchboard_client = _Client()

    with (
        patch("butlers.switchboard_wiring._SWITCHBOARD_HEARTBEAT_INTERVAL_S", 0),
        patch("butlers.switchboard_wiring.disconnect_switchboard", new=disconnect),
    ):
        task = asyncio.create_task(daemon._switchboard_heartbeat_loop())
        await asyncio.wait_for(pinging.wait(), timeout=_HANG_GUARD_S)
        task.cancel()
        await asyncio.wait_for(task, timeout=_HANG_GUARD_S)

    disconnect.assert_not_awaited()


# ---------------------------------------------------------------------------
# notify() tool
# ---------------------------------------------------------------------------


async def _start_daemon_with_notify(butler_dir: Path, infra: dict | None = None):
    """The daemon's notify tool on a DB-free host."""
    daemon = await _host(butler_dir, infra)
    return daemon, await _tool(daemon, "notify")


async def test_notify_schema_and_channels(butler_dir: Path) -> None:
    """notify schema contract; unsupported channel rejects; no switchboard rejects valid channels."""
    runtime_mcp = (await _host(butler_dir)).mcp

    get_tools = getattr(runtime_mcp, "get_tools", None)
    if callable(get_tools):
        tools = await get_tools()
        notify_tool = tools["notify"].model_dump()
    else:
        notify_tool = (await runtime_mcp.get_tool("notify")).model_dump()

    description = notify_tool["description"] or ""
    assert "notify.v1" in description

    params = notify_tool["parameters"]
    channel_schema = params["properties"]["channel"]
    # `channel` is optional (`Literal[...] | None`), so its JSON schema may carry
    # the enum at the top level OR inside an `anyOf` branch (string-enum branch +
    # null branch). Extract the enum robustly from whichever shape is generated.
    if "enum" in channel_schema:
        channel_enum = set(channel_schema["enum"])
        permits_null = channel_schema.get("type") == "null"
    else:
        branches = channel_schema.get("anyOf", [])
        channel_enum = {v for b in branches for v in b.get("enum", [])}
        permits_null = any(b.get("type") == "null" for b in branches)
    # Advertised channels must match notify()'s _SUPPORTED_CHANNELS exactly
    # (telegram, email). whatsapp delivery is wired at the routing layer but is
    # NOT enabled through the notify() tool, so it must not be over-advertised.
    assert channel_enum == {"telegram", "email"}
    # Optional contract: the schema must permit null/omission of channel.
    permits_omission = permits_null or "channel" not in params.get("required", [])
    assert permits_omission, f"channel must be optional; schema={channel_schema!r}"

    # Unsupported channel → error
    _, notify_fn = await _start_daemon_with_notify(butler_dir)
    result = await notify_fn(channel="sms", message="Hello")
    assert result["status"] == "error"
    assert "Unsupported channel" in result["error"]

    # whatsapp is advertised nowhere and rejected at runtime: the signature and
    # _SUPPORTED_CHANNELS stay in sync (regression guard for bu-82ufx).
    result_wa = await notify_fn(channel="whatsapp", message="Hello")
    assert result_wa["status"] == "error"
    assert "Unsupported channel" in result_wa["error"]

    # Valid channel, no switchboard → error (not channel error)
    result2 = await notify_fn(channel="email", message="Hello")
    assert result2["status"] == "error"
    assert "Switchboard is not connected" in result2["error"]


async def test_notify_delivery_and_failures(butler_dir: Path) -> None:
    """Delivery payload correct; telegram owner resolution; delivery errors surfaced; connection errors reported."""
    patches = _infra()
    daemon, notify_fn = await _start_daemon_with_notify(butler_dir, patches)
    assert notify_fn is not None

    mock_call_result = MagicMock()
    mock_call_result.is_error = False
    mock_call_result.data = {"notification_id": "abc-123", "status": "sent"}
    mock_client = AsyncMock()
    mock_client.call_tool = AsyncMock(return_value=mock_call_result)
    daemon.switchboard_client = mock_client

    # Successful delivery: payload has source_butler + schema_version
    result = await notify_fn(channel="email", message="Hello world")
    assert result["status"] == "ok"
    payload = mock_client.call_tool.await_args.args[1]
    assert payload["source_butler"] == "test-butler"
    assert payload["notify_request"]["schema_version"] == "notify.v1"

    # Telegram owner resolution: with chat_id → success; without → error
    mock_client.call_tool = AsyncMock(return_value=mock_call_result)
    with patch("butlers.daemon.resolve_owner_entity_info", new=AsyncMock(return_value="123456789")):
        r_tg = await notify_fn(channel="telegram", message="Update", intent="send")
    assert r_tg["status"] == "ok"

    with patch("butlers.daemon.resolve_owner_entity_info", new=AsyncMock(return_value=None)):
        r_tg2 = await notify_fn(channel="telegram", message="Update", intent="send")
    assert r_tg2["status"] == "error"

    # Attachments: every file is fetched and pinned (sha256 + size) on the
    # envelope; email refuses them and a missing blob sends nothing.
    import hashlib

    from butlers.storage.blobs import BlobNotFoundError

    blobs = {"s3://butlers/test-butler/statement.pdf": b"%PDF statement"}

    async def _get_blob(ref: str) -> bytes:
        if ref not in blobs:
            raise BlobNotFoundError(ref)
        return blobs[ref]

    daemon.blob_store = MagicMock(scheme="s3", bucket="butlers", get=_get_blob)
    files = [
        {
            "filename": "statement.pdf",
            "media_type": "application/pdf",
            "storage_ref": "s3://butlers/test-butler/statement.pdf",
        },
        {"filename": "spend.csv", "media_type": "text/csv", "content_text": "a,b\n1,2\n"},
    ]
    mock_client.call_tool = AsyncMock(return_value=mock_call_result)
    with patch("butlers.daemon.resolve_owner_entity_info", new=AsyncMock(return_value="123")):
        r_files = await notify_fn(
            channel="telegram", message="October", intent="send", attachments=files
        )
    assert r_files["status"] == "ok"
    sent = mock_client.call_tool.await_args.args[1]["notify_request"]["delivery"]["attachments"]
    assert sent[0]["sha256"] == hashlib.sha256(b"%PDF statement").hexdigest()
    assert sent[1]["size_bytes"] == len(b"a,b\n1,2\n")
    mock_client.call_tool.reset_mock()
    r_email_files = await notify_fn(channel="email", message="October", attachments=files)
    assert r_email_files["code"] == "unsupported_attachment"
    with patch("butlers.daemon.resolve_owner_entity_info", new=AsyncMock(return_value="123")):
        r_missing = await notify_fn(
            channel="telegram",
            message="October",
            attachments=[{**files[0], "storage_ref": "s3://butlers/test-butler/gone.pdf"}],
        )
        # RFC 0016: another butler's key prefix is outside this butler's reach.
        r_foreign = await notify_fn(
            channel="telegram",
            message="October",
            attachments=[{**files[0], "storage_ref": "s3://butlers/health/statement.pdf"}],
        )
    assert r_missing["code"] == "attachment_unavailable"
    assert r_foreign["code"] == "attachment_forbidden"
    mock_client.call_tool.assert_not_awaited()

    # Delivery failure surfaced
    mock_call_result_fail = MagicMock()
    mock_call_result_fail.is_error = False
    mock_call_result_fail.data = {
        "notification_id": "fail-id",
        "status": "failed",
        "error": "source_thread_identity required",
        "error_class": "validation_error",
        "retryable": False,
    }
    mock_client.call_tool = AsyncMock(return_value=mock_call_result_fail)
    r_fail = await notify_fn(channel="email", message="Hello")
    assert r_fail["status"] == "error"
    assert r_fail["error_class"] == "validation_error"

    # Empty message rejected
    r_empty = await notify_fn(channel="telegram", message="")
    assert r_empty["status"] == "error"

    # Connection error
    mock_client2 = AsyncMock()
    mock_client2.call_tool = AsyncMock(side_effect=ConnectionError("refused"))
    daemon.switchboard_client = mock_client2
    r_conn = await notify_fn(channel="email", message="Hello")
    assert r_conn["status"] == "error"
    assert "unreachable" in r_conn["error"].lower()


async def test_manual_chronicler_refresh_suppresses_notify_without_affecting_schedule(
    tmp_path: Path,
) -> None:
    """Historical regeneration is silent; the normal scheduled close still delivers."""
    butler_dir = _make_butler_toml(tmp_path, butler_name="chronicler")
    daemon, notify_fn = await _start_daemon_with_notify(butler_dir)
    assert notify_fn is not None
    mock_result = MagicMock(is_error=False, data={"notification_id": "n-1", "status": "sent"})
    daemon.switchboard_client = AsyncMock()
    daemon.switchboard_client.call_tool = AsyncMock(return_value=mock_result)

    manual_token = set_current_runtime_trigger_source("api:day_close_refresh:2026-09-03")
    try:
        manual_result = await notify_fn(channel="email", message="Historical summary")
    finally:
        reset_current_runtime_trigger_source(manual_token)

    assert manual_result == {
        "status": "suppressed",
        "reason": "manual_day_close_refresh_tool_policy",
        "retryable": False,
    }
    daemon.switchboard_client.call_tool.assert_not_awaited()

    scheduled_token = set_current_runtime_trigger_source("schedule:chronicler_day_close")
    try:
        scheduled_result = await notify_fn(channel="email", message="Scheduled summary")
    finally:
        reset_current_runtime_trigger_source(scheduled_token)

    assert scheduled_result["status"] == "ok"
    daemon.switchboard_client.call_tool.assert_awaited_once()


# ---------------------------------------------------------------------------
# route.execute tool
# ---------------------------------------------------------------------------


def _route_request_context() -> dict[str, Any]:
    return {
        "request_id": "018f6f4e-5b3b-7b2d-9c2f-7b7b6b6b6b6b",
        "received_at": "2026-02-14T00:00:00Z",
        "source_channel": "mcp",
        "source_endpoint_identity": "switchboard",
        "source_sender_identity": "health",
    }


async def _start_daemon_with_route_execute(butler_dir: Path, infra: dict | None = None):
    """The daemon's route.execute tool on a DB-free host, with its modules registered."""
    daemon = await _host(butler_dir, infra)
    return daemon, await _tool(daemon, "route.execute")


async def test_route_execute_messenger_scenarios(tmp_path: Path, monkeypatch) -> None:
    """route.execute: missing notify_request errors; success delivers; missing recipient errors."""
    from types import SimpleNamespace

    monkeypatch.setattr(
        "butlers.identity.resolve_channel_contact_with_owner_corroboration",
        AsyncMock(return_value=SimpleNamespace(roles=["owner"])),
    )
    # Missing notify_request → validation_error
    m1 = tmp_path / "m1"
    m1.mkdir()
    patches = _infra()
    butler_dir = _make_butler_toml(
        m1, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    _, fn = await _start_daemon_with_route_execute(butler_dir, patches)
    assert fn is not None

    result = await fn(
        schema_version="route.v1",
        request_context=_route_request_context(),
        input={"prompt": "Deliver.", "context": {}},
    )
    assert result["schema_version"] == "route_response.v1"
    assert result["status"] == "error"
    assert result["error"]["class"] == "validation_error"

    # Success: delivery proceeds; notify_response normalized
    m2 = tmp_path / "m2"
    m2.mkdir()
    patches2 = _infra()
    butler_dir2 = _make_butler_toml(
        m2, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    daemon2, fn2 = await _start_daemon_with_route_execute(butler_dir2, patches2)
    assert fn2 is not None
    telegram_module = next(m for m in daemon2._modules if m.name == "telegram")
    telegram_module._send_message = AsyncMock(return_value={"result": {"message_id": 321}})

    result2 = await fn2(
        schema_version="route.v1",
        request_context=_route_request_context(),
        input={
            "prompt": "Deliver.",
            "context": {
                "notify_request": {
                    "schema_version": "notify.v1",
                    "origin_butler": "health",
                    "delivery": {
                        "intent": "send",
                        "channel": "telegram",
                        "message": "Take your medication.",
                        "recipient": "12345",
                    },
                }
            },
        },
    )
    assert result2["status"] == "ok"
    nr = result2["result"]["notify_response"]
    assert nr["status"] == "ok"
    assert nr["delivery"]["channel"] == "telegram"

    # Attachments: telegram delivers through _send_files with the pinned items;
    # email refuses them with unsupported_attachment before any send.
    attachment = {
        "filename": "statement.pdf",
        "media_type": "application/pdf",
        "storage_ref": "s3://butlers/finance/statement.pdf",
        "sha256": "a" * 64,
        "size_bytes": 12,
    }
    telegram_module._send_files = AsyncMock(return_value={"result": {"message_id": 654}})
    email_module = next(m for m in daemon2._modules if m.name == "email")
    email_module._send_email = AsyncMock()
    for channel, recipient in (
        ("telegram", "12345"),
        ("email", "recipient@example.com"),
        ("whatsapp", "6512345678@s.whatsapp.net"),
    ):
        result_files = await fn2(
            schema_version="route.v1",
            request_context=_route_request_context(),
            input={
                "prompt": "Deliver.",
                "context": {
                    "notify_request": {
                        "schema_version": "notify.v1",
                        "origin_butler": "health",
                        "delivery": {
                            "intent": "send",
                            "channel": channel,
                            "message": "Your statement.",
                            "recipient": recipient,
                            "attachments": [attachment],
                        },
                    }
                },
            },
        )
        if channel == "telegram":
            assert result_files["status"] == "ok"
            assert result_files["result"]["notify_response"]["delivery"]["delivery_id"] == "654"
            telegram_module._send_files.assert_awaited_once_with(
                "12345", "[health] Your statement.", [attachment], None, origin_butler="health"
            )
        else:
            assert result_files["status"] == "error"
            assert result_files["error"]["class"] == "validation_error"
            assert "unsupported_attachment" in result_files["error"]["message"]
            email_module._send_email.assert_not_awaited()

    # Messenger re-checks the RFC 0016 key prefix against the verified origin:
    # health may not attach a finance blob even with a well-formed pinned item.
    del telegram_module._send_files
    telegram_module._blob_store = MagicMock(scheme="s3", bucket="butlers", get=AsyncMock())
    telegram_module._upload_file = AsyncMock()
    with (
        patch("butlers.modules.telegram.require_permission", new=AsyncMock()),
        patch("butlers.modules.telegram.require_custody_clear", new=AsyncMock()),
        patch("butlers.modules.telegram.write_audit_entry", new=AsyncMock()),
    ):
        foreign = await fn2(
            schema_version="route.v1",
            request_context=_route_request_context(),
            input={
                "prompt": "Deliver.",
                "context": {
                    "notify_request": {
                        "schema_version": "notify.v1",
                        "origin_butler": "health",
                        "delivery": {
                            "intent": "send",
                            "channel": "telegram",
                            "message": "Your statement.",
                            "recipient": "12345",
                            "attachments": [attachment],
                        },
                    }
                },
            },
        )
    assert foreign["status"] == "error"
    assert foreign["error"]["message"].startswith("attachment_forbidden")
    telegram_module._blob_store.get.assert_not_awaited()
    telegram_module._upload_file.assert_not_awaited()

    # Missing required recipient → validation_error
    m3 = tmp_path / "m3"
    m3.mkdir()
    patches3 = _infra()
    butler_dir3 = _make_butler_toml(
        m3, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    _, fn3 = await _start_daemon_with_route_execute(butler_dir3, patches3)
    assert fn3 is not None

    result3 = await fn3(
        schema_version="route.v1",
        request_context=_route_request_context(),
        input={
            "prompt": "Deliver.",
            "context": {
                "notify_request": {
                    "schema_version": "notify.v1",
                    "origin_butler": "health",
                    "delivery": {"intent": "send", "channel": "email", "message": "Report ready."},
                }
            },
        },
    )
    assert result3["status"] == "error"
    assert result3["error"]["class"] == "validation_error"


@pytest.mark.parametrize(
    ("intent", "delivery_fields", "notify_context", "expected_tool", "expected_args"),
    [
        (
            "send",
            {"recipient": "recipient@example.com", "subject": "Status"},
            None,
            "email_send_message",
            {
                "to": "recipient@example.com",
                "subject": "[health] Status",
                "body": "Requested update.",
            },
        ),
        (
            "reply",
            {"subject": "Re: Status"},
            {
                "request_id": "018f6f4e-5b3b-7b2d-9c2f-7b7b6b6b6b6b",
                "source_channel": "email",
                "source_endpoint_identity": "gmail",
                "source_sender_identity": "recipient@example.com",
                "source_thread_identity": "thread-123",
            },
            "email_reply_to_thread",
            {
                "to": "recipient@example.com",
                "thread_id": "thread-123",
                "body": "Requested update.",
                "subject": "[health] Re: Status",
            },
        ),
    ],
)
@pytest.mark.parametrize("send_tools", [True, False], ids=["send-tools", "no-send-tools"])
async def test_route_execute_parks_email_actions_with_native_tool_args(
    tmp_path: Path,
    intent: str,
    delivery_fields: dict[str, str],
    notify_context: dict[str, str] | None,
    expected_tool: str,
    expected_args: dict[str, str],
    send_tools: bool,
) -> None:
    """Approved route deliveries must replay with the registered email tool contract."""
    from butlers.modules.approvals.email_guard import EmailGuardDecision

    butler_dir = _make_butler_toml(
        tmp_path,
        butler_name="messenger",
        modules={"telegram": {}, "email": {"send_tools": send_tools}},
    )
    patches = _infra()
    _, route_execute_fn = await _start_daemon_with_route_execute(butler_dir, patches)
    assert route_execute_fn is not None

    action_id = uuid.uuid4()
    guard = AsyncMock(
        return_value=EmailGuardDecision(
            allowed=False,
            reason="parked",
            action_id=action_id,
            contact_desc="unknown contact",
        )
    )
    notify_request: dict[str, Any] = {
        "schema_version": "notify.v1",
        "origin_butler": "health",
        "delivery": {
            "intent": intent,
            "channel": "email",
            "message": "Requested update.",
            **delivery_fields,
        },
    }
    if notify_context is not None:
        notify_request["request_context"] = notify_context

    with patch("butlers.core.approvals_hooks.check_email_recipient", new=guard):
        result = await route_execute_fn(
            schema_version="route.v1",
            request_context=_route_request_context(),
            input={
                "prompt": "Deliver.",
                "context": {"notify_request": notify_request},
            },
        )

    assert result["status"] == "error"
    assert result["error"]["class"] == "validation_error"
    call_kwargs = guard.await_args.kwargs
    assert call_kwargs["rule_tool_name"] == expected_tool
    assert call_kwargs["rule_match_args"] == expected_args
    # Spec: module-approvals "Pending Actions Store Replayable Executable Commands".
    # The park is the registered native command, never the routing envelope, so the
    # card's registered preview applies and approval replays through that tool.
    if send_tools:
        assert call_kwargs["park_tool_name"] == expected_tool
        assert call_kwargs["park_tool_args"] == expected_args
    else:
        # Without send_tools this daemon registers no native email tool, so its
        # approved executor could never replay one: keep the routed envelope.
        assert call_kwargs["park_tool_name"] == "route.execute"
        assert call_kwargs["park_tool_args"]["input"]["context"]["notify_request"] == (
            notify_request
        )

    # Spec: REQ-core-notify-032; only committed typed recipient parks emit a review reference.
    refusal = result["result"]["notify_response"]
    assert refusal.get("approval_review") == {"action_id": str(action_id), "butler": "messenger"}
    assert refusal["delivery"]["channel"] == "email"
    assert refusal["request_context"]["request_id"] == result["request_context"]["request_id"]
    for reason, parked_id in (
        ("parking_failed", action_id),
        ("parked", None),
        ("parked", str(action_id)),
    ):
        guard.return_value = EmailGuardDecision(
            allowed=False,
            reason=reason,
            action_id=parked_id,
            contact_desc="unknown contact",
        )
        with patch("butlers.core.approvals_hooks.check_email_recipient", new=guard):
            rejected = await route_execute_fn(
                schema_version="route.v1",
                request_context=_route_request_context(),
                input={"prompt": "Deliver.", "context": {"notify_request": notify_request}},
            )
        assert rejected["status"] == "error"
        assert "approval_review" not in rejected["result"]["notify_response"]


@pytest.mark.parametrize(
    ("intent", "context", "inert", "expected_tool", "expected_args"),
    [
        (
            "send",
            None,
            False,
            "telegram_send_message",
            {"chat_id": "9001", "text": "[health] Requested update."},
        ),
        (
            "reply",
            {
                "request_id": "018f6f4e-5b3b-7b2d-9c2f-7b7b6b6b6b6b",
                "source_channel": "telegram_bot",
                "source_endpoint_identity": "switchboard",
                "source_sender_identity": "9001",
                "source_thread_identity": "9001:44",
            },
            False,
            "telegram_reply_to_message",
            {"chat_id": "9001", "message_id": 44, "text": "[health] Requested update."},
        ),
        # Inert-link rendering has no native tool argument, so it keeps the exact
        # routed envelope (its replay re-enters route.execute with that flag).
        ("send", None, True, "route.execute", None),
    ],
)
async def test_route_execute_parks_telegram_actions_with_native_tool_args(
    tmp_path: Path,
    intent: str,
    context: dict[str, str] | None,
    inert: bool,
    expected_tool: str,
    expected_args: dict[str, Any] | None,
) -> None:
    """A non-owner Telegram park stores the registered tool and its handler args."""
    from butlers.modules.approvals.email_guard import EmailGuardDecision

    butler_dir = _make_butler_toml(
        tmp_path, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    _, route_execute_fn = await _start_daemon_with_route_execute(butler_dir, _infra())
    assert route_execute_fn is not None
    guard = AsyncMock(
        return_value=EmailGuardDecision(
            allowed=False, reason="parked", action_id=uuid.uuid4(), contact_desc="unknown"
        )
    )
    notify_request: dict[str, Any] = {
        "schema_version": "notify.v1",
        "origin_butler": "health",
        "delivery": {
            "intent": intent,
            "channel": "telegram",
            "message": "Requested update.",
            **({"recipient": "9001"} if intent == "send" else {}),
        },
    }
    if context is not None:
        notify_request["request_context"] = context
    if inert:
        notify_request["render_links_inert"] = True
    route_args = {
        "schema_version": "route.v1",
        "request_context": _route_request_context(),
        "input": {"prompt": "Deliver.", "context": {"notify_request": notify_request}},
    }

    with patch("butlers.core.approvals_hooks.check_recipient", new=guard):
        result = await route_execute_fn(**route_args)

    assert result["status"] == "error"
    call_kwargs = guard.await_args.kwargs
    assert call_kwargs["park_tool_name"] == expected_tool
    assert call_kwargs["park_tool_args"] == (route_args if expected_args is None else expected_args)


@pytest.mark.parametrize(
    ("principal", "issuer", "tamper", "delivers"),
    [
        # RFC 0038 D13 positive: Switchboard's protected hop attests this exact send.
        ("switchboard", "health", None, True),
        # A bare flag (no kernel-admitted Switchboard principal) is an inert field.
        (None, "health", None, False),
        # Any changed byte in the routed envelope is outside the attestation.
        ("switchboard", "health", "digest", False),
        # An attestation for another source cannot cover this source's send.
        ("switchboard", "relationship", None, False),
        # A malformed attestation is ignored, never partially honoured.
        ("switchboard", "health", "malformed", False),
    ],
    ids=["verified", "bare-flag", "digest-mismatch", "foreign-issuer", "malformed"],
)
async def test_route_execute_honours_only_an_authenticated_approved_notify_attestation(
    tmp_path: Path, principal: str | None, issuer: str, tamper: str | None, delivers: bool
) -> None:
    """An owner-approved notify is delivered once, never parked a second time.

    The shared approval matcher is the one authority: it honours Switchboard's
    attestation only when it arrived on the kernel-admitted hop and covers the
    exact routed ``notify_request``. Everything else parks as before.
    """
    import copy

    import butlers.core.approvals_hooks as approval_hooks
    from butlers.core.approved_delivery import notify_request_digest
    from butlers.modules.approvals.email_guard import EmailGuardDecision
    from butlers.modules.approvals.execution_context import get_approval_execution_context

    butler_dir = _make_butler_toml(
        tmp_path, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    patches = _infra()
    daemon, route_execute_fn = await _start_daemon_with_route_execute(butler_dir, patches)
    assert route_execute_fn is not None
    telegram_module = next(module for module in daemon._modules if module.name == "telegram")
    telegram_module._send_message = AsyncMock(return_value={"result": {"message_id": 321}})
    guard = AsyncMock(
        return_value=EmailGuardDecision(
            allowed=False, reason="parked", action_id=uuid.uuid4(), contact_desc="unknown"
        )
    )
    notify_request = {
        "schema_version": "notify.v1",
        "origin_butler": "health",
        "delivery": {
            "intent": "send",
            "channel": "telegram",
            "message": "Approved words.",
            "recipient": "900800700",
        },
    }
    attested = copy.deepcopy(notify_request)
    if tamper == "digest":
        attested["delivery"]["message"] = "Different words."
    attestation: Any = {
        "issuer": issuer,
        "action_id": str(uuid.uuid4()),
        "notify_digest": notify_request_digest(attested),
    }
    if tamper == "malformed":
        attestation = {**attestation, "extra": "field"}

    def approved_execution_matches(*, tool_name: str, tool_args: dict[str, Any]) -> bool:
        return get_approval_execution_context(tool_name=tool_name, tool_args=tool_args) is not None

    hook_pool = patches["mock_pool"]
    hook_runtime = approval_hooks.register_approval_hooks(
        hook_pool,
        email_guard=AsyncMock(),
        recipient_guard=guard,
        park_pending_action=AsyncMock(),
        approved_execution_matches=approved_execution_matches,
    )
    try:
        with patch(
            "butlers.core_tools._routing.protected_approval_principal",
            new=lambda *, audience: (
                principal if audience == "messenger:approval-recovery" else None
            ),
        ):
            result = await route_execute_fn(
                schema_version="route.v1",
                request_context=_route_request_context(),
                input={
                    "prompt": "Deliver.",
                    "context": {
                        "notify_request": notify_request,
                        "_trusted_approved_notify": attestation,
                    },
                },
            )
    finally:
        approval_hooks.unregister_approval_hooks(hook_pool, hook_runtime)

    if delivers:
        assert result["status"] == "ok", result
        guard.assert_not_awaited()
        telegram_module._send_message.assert_awaited_once()
    else:
        assert result["status"] == "error"
        guard.assert_awaited_once()
        telegram_module._send_message.assert_not_awaited()


async def test_route_execute_revalidates_notify_decision_dossier(tmp_path: Path) -> None:
    """Messenger receives and rechecks dossier metadata from a deferred envelope."""
    import butlers.core.approvals_hooks as approval_hooks
    from butlers.modules.approvals.email_guard import check_recipient

    butler_dir = _make_butler_toml(
        tmp_path, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    patches = _infra()
    daemon, route_execute_fn = await _start_daemon_with_route_execute(butler_dir, patches)
    assert route_execute_fn is not None
    telegram_module = next(module for module in daemon._modules if module.name == "telegram")
    telegram_module._send_message = AsyncMock(return_value={"result": {"message_id": 321}})
    non_owner = MagicMock(roles=["contact"])
    standing_rule = MagicMock(id="rule-123")
    match_rules = AsyncMock(return_value=standing_rule)
    claim_rule_use = AsyncMock(return_value=True)
    hook_pool = patches["mock_pool"]
    hook_runtime = approval_hooks.register_approval_hooks(
        hook_pool,
        email_guard=AsyncMock(),
        recipient_guard=check_recipient,
        park_pending_action=AsyncMock(),
    )
    try:
        with (
            patch(
                "butlers.identity.resolve_contact_by_channel",
                new=AsyncMock(return_value=non_owner),
            ),
            patch("butlers.modules.approvals.rules.match_rules", new=match_rules),
            patch("butlers.modules.approvals.rules.claim_rule_use", new=claim_rule_use),
        ):
            result = await route_execute_fn(
                schema_version="route.v1",
                request_context=_route_request_context(),
                input={
                    "prompt": "Deliver.",
                    "context": {
                        "notify_request": {
                            "schema_version": "notify.v1",
                            "origin_butler": "health",
                            "delivery": {
                                "intent": "send",
                                "channel": "telegram",
                                "message": "Requested update.",
                                "recipient": "900800700",
                            },
                            "decision_dossier": {
                                "why": "The recipient asked for this update.",
                                "evidence": [
                                    {
                                        "type": "text",
                                        "ref": "request-900800700",
                                        "note": "The original request.",
                                    }
                                ],
                                "blast_radius": "contact",
                                "reversibility": "compensable",
                            },
                        }
                    },
                },
            )
    finally:
        approval_hooks.unregister_approval_hooks(hook_pool, hook_runtime)

    assert result["status"] == "ok"
    match_rules.assert_awaited_once()
    claim_rule_use.assert_awaited_once()
    telegram_module._send_message.assert_awaited_once()

    # Spec: REQ-core-notify-032; the same non-email adapter stays blocked after a park.
    from butlers.modules.approvals.email_guard import EmailGuardDecision

    action_id = uuid.uuid4()
    blocked_guard = AsyncMock(
        return_value=EmailGuardDecision(
            allowed=False,
            reason="parked",
            action_id=action_id,
            contact_desc="contact",
        )
    )
    with patch("butlers.core.approvals_hooks.check_recipient", new=blocked_guard):
        blocked = await route_execute_fn(
            schema_version="route.v1",
            request_context=_route_request_context(),
            input={
                "prompt": "Deliver.",
                "context": {
                    "notify_request": {
                        "schema_version": "notify.v1",
                        "origin_butler": "health",
                        "delivery": {
                            "intent": "send",
                            "channel": "telegram",
                            "message": "Requested update.",
                            "recipient": "900800700",
                        },
                        "decision_dossier": {
                            "why": "Requested update.",
                            "evidence": [],
                            "blast_radius": "contact",
                            "reversibility": "compensable",
                        },
                    }
                },
            },
        )
    assert blocked["status"] == "error"
    assert blocked["result"]["notify_response"].get("approval_review") == {
        "action_id": str(action_id),
        "butler": "messenger",
    }
    telegram_module._send_message.assert_awaited_once()  # No second provider effect.


async def test_route_execute_rejects_non_owner_missing_decision_dossier(tmp_path: Path) -> None:
    """A direct or legacy deferred envelope cannot park/deliver without why."""
    import butlers.core.approvals_hooks as approval_hooks
    from butlers.core.tool_call_capture import (
        reset_current_runtime_session_id,
        set_current_runtime_session_id,
    )
    from butlers.modules.approvals.email_guard import check_recipient

    butler_dir = _make_butler_toml(
        tmp_path, butler_name="messenger", modules={"telegram": {}, "email": {}}
    )
    patches = _infra()
    daemon, route_execute_fn = await _start_daemon_with_route_execute(butler_dir, patches)
    assert route_execute_fn is not None
    telegram_module = next(module for module in daemon._modules if module.name == "telegram")
    telegram_module._send_message = AsyncMock()
    non_owner = MagicMock(roles=["contact"])
    match_rules = AsyncMock(side_effect=AssertionError("rules must not be queried"))
    hook_pool = patches["mock_pool"]
    hook_runtime = approval_hooks.register_approval_hooks(
        hook_pool,
        email_guard=AsyncMock(),
        recipient_guard=check_recipient,
        park_pending_action=AsyncMock(),
    )
    # This owner exercises an LLM runtime; deterministic proposals have their own
    # factual server dossier and are covered by the scheduled-delivery owner.
    session_token = set_current_runtime_session_id(str(uuid.uuid4()))
    try:
        with (
            patch(
                "butlers.identity.resolve_contact_by_channel",
                new=AsyncMock(return_value=non_owner),
            ),
            patch("butlers.modules.approvals.rules.match_rules", new=match_rules),
        ):
            result = await route_execute_fn(
                schema_version="route.v1",
                request_context=_route_request_context(),
                input={
                    "prompt": "Deliver.",
                    "context": {
                        "notify_request": {
                            "schema_version": "notify.v1",
                            "origin_butler": "health",
                            "delivery": {
                                "intent": "send",
                                "channel": "telegram",
                                "message": "Undocumented update.",
                                "recipient": "900800700",
                            },
                        }
                    },
                },
            )
    finally:
        reset_current_runtime_session_id(session_token)
        approval_hooks.unregister_approval_hooks(hook_pool, hook_runtime)

    assert result["status"] == "error"
    assert result["error"]["class"] == "validation_error"
    assert result["error"]["retryable"] is True
    assert "why is required" in result["error"]["message"]
    notify_error = result["result"]["notify_response"]["error"]
    assert notify_error["class"] == "validation_error"
    assert notify_error["retryable"] is True
    assert "why is required" in notify_error["message"]
    match_rules.assert_not_awaited()
    telegram_module._send_message.assert_not_awaited()
    pending_inserts = [
        call
        for call in patches["mock_pool"].execute.await_args_list
        if "INSERT INTO pending_actions" in call.args[0]
    ]
    assert pending_inserts == []


# ---------------------------------------------------------------------------
# Non-fatal module startup
# ---------------------------------------------------------------------------


async def test_non_fatal_module_failures(tmp_path: Path, monkeypatch) -> None:
    """Failed modules marked failed/cascade_failed; on_startup failures degrade health/tools.

    The daemon's own credential, startup and registration phases run on a DB-free
    host; the boot-level isolation is covered by the real boots in
    ``tests/daemon/test_graceful_shutdown.py`` and ``tests/smoke`` (bu-rvgzmf.2).
    """
    import butlers.lifecycle as lifecycle

    # Credentials failure: stub_a's token is nowhere, so it fails; stub_b cascade-fails.
    monkeypatch.delenv("STUB_A_TOKEN", raising=False)
    butler_dir = _make_butler_toml(tmp_path, modules={"stub_a": {}, "stub_b": {}})
    infra = _infra()
    daemon = (await host_tools(butler_dir, pool=infra["mock_pool"])).daemon
    daemon._registry = _make_registry(StubModuleA, StubModuleB)
    state = lifecycle.StartupState()
    state.pool = infra["mock_pool"]
    for phase in (
        lifecycle._startup_modules,
        lifecycle._startup_module_config,
        lifecycle._startup_credentials,
        lifecycle._startup_credential_store,
        lifecycle._startup_module_startup,
    ):
        await phase(daemon, state)
    await daemon._register_module_tools()
    daemon._started_at = time.monotonic()

    assert daemon._module_statuses["stub_a"].status == "failed"
    assert daemon._module_statuses["stub_a"].phase == "credentials"
    assert daemon._module_statuses["stub_b"].status == "cascade_failed"
    assert "stub_a" in daemon._module_statuses["stub_b"].error
    # status() reports phase+error for failed, cascade_failed for dependents
    result = await (await _tool(daemon, "status"))()
    stub_a_info = result["modules"]["stub_a"]
    assert stub_a_info["status"] == "failed"
    assert stub_a_info["phase"] == "credentials"
    assert "STUB_A_TOKEN" in stub_a_info["error"]
    assert result["modules"]["stub_b"]["status"] == "cascade_failed"

    # on_startup failure: failed module skipped in tools/shutdown; active module healthy
    fail_subdir = tmp_path / "fail"
    fail_subdir.mkdir()
    butler_dir2 = _make_butler_toml(fail_subdir, modules={"stub_fail": {}, "stub_a": {}})
    daemon2 = await _host(
        butler_dir2, registry=_make_registry(StubModuleFailStartup, StubModuleA), start_modules=True
    )
    daemon2._started_at = time.monotonic()

    assert daemon2._module_statuses["stub_fail"].status == "failed"
    assert daemon2._module_statuses["stub_fail"].phase == "startup"
    assert daemon2._module_statuses["stub_a"].status == "active"
    fail_mod = next(m for m in daemon2._modules if m.name == "stub_fail")
    active_mod = next(m for m in daemon2._modules if m.name == "stub_a")
    assert not fail_mod.tools_registered
    assert active_mod.tools_registered
    r2 = await (await _tool(daemon2, "status"))()
    assert r2["health"] == "degraded"
    assert r2["modules"]["stub_fail"]["status"] == "failed"
    assert r2["modules"]["stub_a"]["status"] == "active"
    await daemon2.shutdown()
    assert not fail_mod.shutdown_called
    assert active_mod.shutdown_called


# ---------------------------------------------------------------------------
# Staffer briefing exclusion
# ---------------------------------------------------------------------------


def _make_staffer_toml(tmp_path: Path, *, with_briefing_schedule: bool = True) -> Path:
    """Write a minimal staffer butler.toml with optional briefing schedule."""
    lines = [
        "[butler]",
        'name = "test-staffer"',
        "port = 9200",
        'description = "A test staffer"',
        'type = "staffer"',
        "",
        "[butler.db]",
        'name = "butlers"',
        'schema = "test_staffer"',
    ]
    if with_briefing_schedule:
        lines += [
            "",
            "[[butler.schedule]]",
            'name = "daily_briefing_contribution"',
            'cron = "55 6 * * *"',
            'dispatch_mode = "job"',
            'job_name = "daily_briefing_contribution"',
        ]
    lines += [
        "",
        "[[butler.schedule]]",
        'name = "other-job"',
        'cron = "0 8 * * *"',
        'dispatch_mode = "job"',
        'job_name = "some_other_job"',
    ]
    (tmp_path / "butler.toml").write_text("\n".join(lines))
    return tmp_path


async def test_staffer_briefing_exclusion_and_type_field(tmp_path: Path, monkeypatch) -> None:
    """Staffer excludes daily_briefing_contribution from schedules; liveness payload includes type='staffer'."""
    import butlers.lifecycle as lifecycle

    # Part 1: the schedules phase filters the staffer's briefing job
    butler_dir = _make_staffer_toml(tmp_path, with_briefing_schedule=True)
    daemon = await _host(butler_dir)
    synced: list = []

    async def record_sync(_pool, schedules, *args, **kwargs):
        synced.append(schedules)

    monkeypatch.setattr(lifecycle, "sync_schedules", record_sync)
    from types import SimpleNamespace

    state = lifecycle.StartupState()
    state.pool = daemon.db.pool
    # No shared pool: the phase falls back to its default timezone and no quiet policy.
    state.credential_store = SimpleNamespace(shared_pool=None)
    await lifecycle._startup_schedules(daemon, state)

    (schedules_arg,) = synced
    job_names = [s.job_name for s in schedules_arg]
    assert "daily_briefing_contribution" not in job_names
    assert "some_other_job" in job_names

    # Part 2: liveness payload type field
    sub = tmp_path / "t2"
    sub.mkdir()
    daemon2 = await _host(_make_staffer_toml(sub, with_briefing_schedule=False))
    try:
        posted_payloads: list[dict] = []

        class _FakeResp:
            status_code = 200

            def raise_for_status(self) -> None:
                pass

        async def mock_post(url: str, *, json: dict) -> object:  # noqa: ANN001
            posted_payloads.append(json)
            return _FakeResp()

        mock_http_client = MagicMock()
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)
        mock_http_client.post = mock_post
        sleep_call_count = 0

        async def _one_then_cancel(*args: object, **kwargs: object) -> None:
            nonlocal sleep_call_count
            sleep_call_count += 1
            if sleep_call_count >= 2:
                raise asyncio.CancelledError

        with (
            patch("butlers.daemon.httpx.AsyncClient", return_value=mock_http_client),
            patch("butlers.daemon.asyncio.sleep", side_effect=_one_then_cancel),
        ):
            try:
                await daemon2._liveness_reporter_loop()
            except asyncio.CancelledError:
                pass

        assert len(posted_payloads) >= 1
        assert all(p["type"] == "staffer" for p in posted_payloads)
    finally:
        await daemon2.shutdown()


@pytest.mark.parametrize("known_prefix", [True, False])
async def test_registered_messenger_preserves_native_telegram_partial_outcome(
    tmp_path, monkeypatch, known_prefix
):
    """The actual route closure consumes the real adapter, not a caller partial label."""
    from types import SimpleNamespace

    import httpx

    monkeypatch.setattr(
        "butlers.identity.resolve_channel_contact_with_owner_corroboration",
        AsyncMock(return_value=SimpleNamespace(roles=["owner"])),
    )
    monkeypatch.setattr("butlers.modules.telegram.require_permission", AsyncMock())
    monkeypatch.setattr("butlers.modules.telegram.require_custody_clear", AsyncMock())
    monkeypatch.setattr("butlers.modules.telegram.write_audit_entry", AsyncMock())
    butler_dir = _make_butler_toml(tmp_path, butler_name="messenger", modules={"telegram": {}})
    daemon, execute = await _start_daemon_with_route_execute(butler_dir)
    telegram = next(m for m in daemon._modules if m.name == "telegram")
    requests = []

    async def post(url, *, json):
        requests.append(json)
        if not known_prefix:
            raise httpx.ReadTimeout("controlled unknown receipt")
        return httpx.Response(
            200 if len(requests) == 1 else 500,
            request=httpx.Request("POST", url),
            json={"ok": True, "result": {"message_id": 1}},
        )

    monkeypatch.setattr(telegram, "_get_client", lambda: SimpleNamespace(post=post))
    monkeypatch.setattr(telegram, "_base_url", lambda: "https://telegram.test")
    result = await execute(
        schema_version="route.v1",
        request_context=_route_request_context(),
        input={
            "prompt": "Deliver.",
            "context": {
                "notify_request": {
                    "schema_version": "notify.v1",
                    "origin_butler": "health",
                    "delivery": {
                        "intent": "send",
                        "channel": "telegram",
                        "message": "x" * 9000,
                        "recipient": "12345",
                    },
                }
            },
        },
    )
    assert result["status"] == "error"
    assert result["error"]["class"] == ("delivery_error" if known_prefix else "timeout")
    field = "partial_delivery" if known_prefix else "telegram_effect_uncertain"
    assert result["error"][field] is True
    assert ("partial_delivery" in result["error"]) is known_prefix
    assert result["error"]["retryable"] is False
    assert result["result"]["notify_response"]["error"][field] is True
    assert result["transport"]["outcome"] == "uncertain"
    if known_prefix:
        assert result["error"]["message_ids"] == [1]
        assert result["result"]["notify_response"]["error"]["message_ids"] == [1]
    else:
        assert "message_ids" not in result["error"]
        assert "message_ids" not in result["result"]["notify_response"]["error"]
    assert len(requests) == (2 if known_prefix else 1)


@pytest.mark.parametrize(
    ("reason", "error_class", "retryable"),
    [
        ("endpoint_held", "validation_error", False),
        ("eligibility_unknown", "target_unavailable", True),
    ],
)
async def test_route_execute_maps_custody_refusals_before_provider(
    tmp_path, monkeypatch, reason, error_class, retryable
):
    """REQ-endpoint-custody-holds-007: the real route closure reports each fence refusal."""
    from types import SimpleNamespace

    from butlers.core.custody_egress import CustodyEgressRefused

    monkeypatch.setattr(
        "butlers.identity.resolve_channel_contact_with_owner_corroboration",
        AsyncMock(return_value=SimpleNamespace(roles=["owner"])),
    )
    monkeypatch.setattr("butlers.modules.telegram.require_permission", AsyncMock())
    monkeypatch.setattr(
        "butlers.modules.telegram.require_custody_clear",
        AsyncMock(side_effect=CustodyEgressRefused(reason)),
    )
    monkeypatch.setattr("butlers.modules.telegram.write_audit_entry", AsyncMock())
    butler_dir = _make_butler_toml(tmp_path, butler_name="messenger", modules={"telegram": {}})
    daemon, execute = await _start_daemon_with_route_execute(butler_dir)
    telegram = next(m for m in daemon._modules if m.name == "telegram")
    post = AsyncMock()
    monkeypatch.setattr(telegram, "_get_client", lambda: SimpleNamespace(post=post))
    monkeypatch.setattr(telegram, "_base_url", lambda: "https://telegram.test")
    result = await execute(
        schema_version="route.v1",
        request_context=_route_request_context(),
        input={
            "prompt": "Deliver.",
            "context": {
                "notify_request": {
                    "schema_version": "notify.v1",
                    "origin_butler": "health",
                    "delivery": {
                        "intent": "send",
                        "channel": "telegram",
                        "message": "hello",
                        "recipient": "12345",
                    },
                }
            },
        },
    )
    post.assert_not_awaited()
    assert result["status"] == "error"
    assert result["error"]["class"] == error_class
    assert result["error"]["retryable"] is retryable
    assert reason in result["error"]["message"]
    assert "12345" not in result["error"]["message"]
    assert result["transport"]["outcome"] == "not_attempted"
    assert result["result"]["notify_response"]["error"]["class"] == error_class


@pytest.mark.asyncio
async def test_actual_http_app_keeps_finance_bearer_pending_through_mcp_handshake(monkeypatch):
    """Real daemon HTTP assembly + fresh streamable Client, not a fake guard."""
    from types import SimpleNamespace

    import httpx
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    from butlers.core import finance_warning_control as control
    from butlers.modules.registry import default_registry

    pool = object()
    module = default_registry()._modules["finance"]()
    mcp = RuntimeFastMCP("finance-http-proof")
    await module.register_tools(mcp, module.config_schema(), SimpleNamespace(pool=pool), "finance")
    daemon = SimpleNamespace(db=SimpleNamespace(pool=pool), config=SimpleNamespace(name="finance"))
    owner = control.FinanceWarningControlOwner(daemon)
    daemon._finance_warning_control_owner = owner
    observed = []

    async def consume(args, reader):
        observed.append((control._pending.get(), args, reader.__name__))
        return None

    monkeypatch.setattr(owner, "consume_and_read", consume)
    app = ButlerDaemon._build_mcp_http_app(
        mcp, butler_name="finance", finance_warning_control_owner=owner
    )

    def factory(**kw):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kw)

    args = {"subject": str(uuid.UUID(int=1)), "selected_date": "2026-10-27", "epoch": 0}
    try:
        async with app._app._app.router.lifespan_context(app._app._app):
            async with asyncio.timeout(10):
                async with Client(
                    StreamableHttpTransport(
                        "http://fixed/mcp",
                        headers={control.HEADER: "synthetic-pending"},
                        httpx_client_factory=factory,
                    )
                ) as client:
                    await client.list_tools()
                    assert observed == []
                    result = await client.call_tool(control.TOOL, args)
                    assert result.data is None
                    assert observed == [("synthetic-pending", args, control.TOOL)]
        assert control._pending.get() is None
    finally:
        await owner.close(1)
