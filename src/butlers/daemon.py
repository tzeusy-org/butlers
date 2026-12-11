"""Butler daemon — the central orchestrator for a single butler instance.

The ButlerDaemon manages the lifecycle of a butler:
1. Load config from butler.toml
2. Initialize telemetry
3. Initialize modules (topological order)
4. Validate module config schemas
5. Validate butler.env credentials (env-only fast-fail for non-secret config)
6. Provision database
7. Run core Alembic migrations
8. Run module Alembic migrations
8b. Create CredentialStore; validate module credentials via DB-first resolution (non-fatal)
9. Module on_startup (topological order)
10. Create Spawner with runtime adapter (verify binary on PATH)
10b. Wire message classification pipeline (switchboard only)
11. Sync TOML schedules to DB
11b. Open MCP client connection to Switchboard (non-switchboard butlers)
12. Create FastMCP server and register core tools
13. Register module MCP tools
13b. Apply approval gates to configured gated tools
14. Start FastMCP SSE server on configured port
15. Launch switchboard heartbeat (non-switchboard butlers)
16. Start internal scheduler loop (calls tick() every tick_interval_seconds)
17. Start legacy liveness reporter (retained until L4 retirement)
18. Commit the L1 boot epoch before the same-port identity route advertises acceptance

On startup failure, already-initialized modules get on_shutdown() called.

Graceful shutdown: (a) stops advertising route acceptance, (b) stops the MCP server,
(c) cancels scheduler loop (waits for in-progress tick() to finish),
(d) stops accepting new triggers, drains in-flight runtime sessions up to a configurable timeout,
(e) cancels switchboard heartbeat, (f) closes Switchboard MCP client,
(h) cancels liveness reporter loop, (i) shuts down modules in reverse topological order,
(j) closes DB pool.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import socket
import ssl
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Annotated, Any, NotRequired, TypedDict, cast
from urllib.parse import quote, quote_plus

import asyncpg
import httpx  # noqa: F401 — re-export; tests patch butlers.daemon.httpx.AsyncClient
import uvicorn
from fastapi import APIRouter
from fastmcp import Client as MCPClient
from fastmcp import FastMCP
from pydantic import ConfigDict, Field, ValidationError
from starlette.routing import Mount, Route

import butlers.background as _background
from butlers.config import (
    ButlerConfig,
    parse_approval_config,
    validate_approval_config,
)
from butlers.core.metrics import ButlerMetrics
from butlers.core.model_routing import Complexity
from butlers.core.scheduler.dispatch import tick as _tick
from butlers.core.spawner import Spawner
from butlers.core.state import state_get as _state_get
from butlers.core.state import state_set as _state_set
from butlers.core.tick_guard import scheduler_tick_gate
from butlers.core.tool_call_capture import (
    get_current_runtime_session_id,
)
from butlers.core.tool_catalog import (
    AUTHORIZATION_FIELDS,
    ToolCatalog,
    ToolCatalogError,
    build_tool_catalog,
    declared_approval_mode,
    validate_tool_metadata,
)
from butlers.core.utils import generate_uuid7_string
from butlers.credential_store import (
    CredentialStore,
    ensure_secrets_schema,
    resolve_owner_entity_info,
    shared_db_name_from_env,
)
from butlers.daemon_utils import (
    _extract_identity_scope_credentials,
    _format_validation_error,
)
from butlers.db import Database, schema_search_path
from butlers.exceptions import ChannelEgressOwnershipError
from butlers.guards import _McpRuntimeSessionGuard, _McpSseDisconnectGuard
from butlers.mcp_patches import apply_streamable_http_disconnect_patch
from butlers.mcp_wrappers import _SpanWrappingMCP, _ToolCallLoggingMCP
from butlers.module_state import (
    _MODULE_DISABLED_BY_KEY_SUFFIX,
    _MODULE_ENABLED_KEY_PREFIX,
    _MODULE_ENABLED_KEY_SUFFIX,
    ModuleRuntimeState,
    ModuleStartupStatus,
)
from butlers.modules.approvals.gate import apply_approval_gates
from butlers.modules.base import Module, ToolMeta
from butlers.modules.pipeline import MessagePipeline
from butlers.modules.registry import ModuleRegistry, default_registry
from butlers.storage import S3BlobStore

logger = logging.getLogger(__name__)

_MCP_SERVER_START_TIMEOUT_S = 5.0
_MCP_SERVER_START_POLL_INTERVAL_S = 0.01


@dataclass(frozen=True)
class _SchedulerRuntimeContext:
    """Timezone and butler-owned hooks shared by every scheduler entry point."""

    default_timezone: str
    prompt_hooks: dict[str, Any] | None
    completion_hooks: dict[str, Any] | None


_DEFAULT_TELEGRAM_CHAT_CONTACT_INFO_TYPE = "telegram_chat_id"
_NO_TELEGRAM_CHAT_CONFIGURED_ERROR = (
    "No bot <-> user telegram chat has been configured - please add a "
    "telegram_chat_id entity_info entry on the owner entity via the dashboard"
)

# A small, explicit compatibility map for durable actions written before the
# relationship dedup producer adopted the registered memory callable name.
# Keep this at the owning-butler boundary: it lets an already-approved legacy
# row use the normal audited executor without rewriting its provenance or
# allowing a generic cross-butler tool lookup.
_LEGACY_APPROVAL_TOOL_ALIASES: dict[str, dict[str, str]] = {
    "relationship": {"entity_merge": "memory_entity_merge"},
}


async def _resolve_mcp_tool(mcp: Any, tool_name: str) -> Any | None:
    """Resolve a tool by name via FastMCP public API."""
    get_tool = getattr(mcp, "get_tool", None)
    if not callable(get_tool):
        raise RuntimeError("FastMCP instance does not expose required get_tool(name) API")

    try:
        tool_obj = get_tool(tool_name)
        if inspect.isawaitable(tool_obj):
            tool_obj = await tool_obj
    except KeyError:
        return None
    return tool_obj


class NotifyRequestContextInput(TypedDict):
    """notify.request_context contract passed through to notify.v1."""

    request_id: Annotated[str, Field(description="UUID7 request ID from REQUEST CONTEXT.")]
    source_channel: Annotated[
        str, Field(description="Source channel from REQUEST CONTEXT (for example telegram).")
    ]
    source_endpoint_identity: Annotated[
        str, Field(description="Source endpoint identity from REQUEST CONTEXT.")
    ]
    source_sender_identity: Annotated[
        str, Field(description="Source sender identity from REQUEST CONTEXT.")
    ]
    source_thread_identity: NotRequired[
        Annotated[
            str,
            Field(
                description=(
                    "Required for telegram reply/react intents; identifies the source thread/chat."
                )
            ),
        ]
    ]
    received_at: NotRequired[
        Annotated[str, Field(description="Optional RFC3339 source receive timestamp.")]
    ]


_ROUTE_ERROR_RETRYABLE: dict[str, bool] = {
    "validation_error": False,
    "target_unavailable": True,
    "timeout": True,
    "overload_rejected": True,
    "internal_error": False,
}


class LocalSwitchboardClient:
    """Daemon-owned transport to its already registered local MCP tools.

    Modules receive only call_tool transport; MCP server custody and tool
    registration remain in the daemon infrastructure.
    """

    def __init__(self, mcp: FastMCP) -> None:
        self._mcp = mcp

    async def call_tool(self, name: str, arguments: dict) -> Any:
        async with MCPClient(self._mcp) as client:
            return await client.call_tool(name, arguments)


class _SplitServiceServer(uvicorn.Server):
    """Serve Service TLS and private runtime HTTP with one ASGI lifespan."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return

        self.started = False
        config = self.config
        loop = asyncio.get_running_loop()
        protocol_factory = cast(Callable[..., asyncio.Protocol], config.http_protocol_class)

        def protocol() -> asyncio.Protocol:
            return protocol_factory(
                config=config,
                server_state=self.server_state,
                app_state=self.lifespan.state,
                _loop=loop,
            )

        try:
            local = await loop.create_server(
                protocol, host="127.0.0.1", port=config.port, backlog=config.backlog
            )
        except BaseException:
            await self.shutdown(sockets=sockets)
            raise
        self.servers.append(local)
        self.started = True


class ButlerDaemon:
    """Central orchestrator for a single butler instance."""

    def __init__(
        self,
        config_dir: Path | None = None,
        registry: ModuleRegistry | None = None,
        *,
        butler_name: str | None = None,
        db: Database | None = None,
        control_profile: str | None = None,
        service_tls_dir: Path | None = None,
        service_tls_bind: str | None = None,
    ) -> None:
        if config_dir is None and butler_name is None:
            raise ValueError("Either config_dir or butler_name must be provided")
        if config_dir is not None and butler_name is not None:
            raise ValueError("Cannot provide both config_dir and butler_name")
        configured_name = config_dir.name if config_dir is not None else butler_name
        if service_tls_dir is not None and control_profile is None and configured_name != "health":
            raise ValueError("Switchboard service TLS requires a control profile")
        if (service_tls_dir is None) != (service_tls_bind is None):
            raise ValueError("Service TLS requires both material and a pod IP bind")
        if service_tls_bind is not None:
            address = IPv4Address(service_tls_bind)
            if address.is_loopback or address.is_unspecified or address.is_multicast:
                raise ValueError("Service TLS requires a non-loopback IPv4 pod IP")

        # If butler_name is provided, derive config_dir from roster/
        if butler_name is not None:
            self.config_dir = Path("roster") / butler_name
        else:
            self.config_dir = config_dir  # type: ignore

        self._control_profile = control_profile
        self._service_tls_dir = service_tls_dir
        self._service_tls_bind = service_tls_bind
        self._registry = registry or default_registry()
        self.config: ButlerConfig | None = None
        self.db: Database | None = db  # Allow injected Database for testing
        self.mcp: FastMCP | None = None
        self.spawner: Spawner | None = None
        self._modules: list[Module] = []
        self._module_statuses: dict[str, ModuleStartupStatus] = {}
        self._module_runtime_states: dict[str, ModuleRuntimeState] = {}
        self._module_configs: dict[str, Any] = {}
        self._gated_tool_originals: dict[str, Any] = {}
        # Maps registered tool name → module name for gating and introspection.
        self._tool_module_map: dict[str, str] = {}
        self._plugin_registry: Any = None
        self._plugin_db_manager: Any = None
        self._direct_ingress: Any = None
        self._resolved_tool_metadata: dict[str, ToolMeta] = {}
        self._tool_catalog: ToolCatalog | None = None
        self._finance_warning_control_owner = None
        self._declared_tool_names: set[str] = set()
        self._effective_tool_names: set[str] = set()
        self._registered_tool_names: set[str] = set()
        self._tool_registration_failures: dict[str, dict[str, str]] = {}
        self._started_at: float | None = None
        self._accepting_connections = False
        self._shutting_down = False
        # Set by `butlers up` to this daemon's share of the process shutdown budget.
        self._shutdown_budget_s: float | None = None
        self._boot_instance_id = uuid.UUID(generate_uuid7_string())
        self._boot_epoch: int | None = None
        self._boot_registration_task: asyncio.Task | None = None
        self._server: uvicorn.Server | None = None
        self._server_task: asyncio.Task | None = None
        self._mcp_socket: socket.socket | None = None
        self._switchboard_heartbeat_task: asyncio.Task | None = None
        self._scheduler_loop_task: asyncio.Task | None = None
        self._route_inbox_recovery_task: asyncio.Task | None = None
        self._liveness_reporter_task: asyncio.Task | None = None
        self.switchboard_client: MCPClient | None = None
        self._pipeline: MessagePipeline | None = None
        self._buffer: Any = None  # DurableBuffer instance (switchboard only)
        # RFC 0038 M6 goal runtime (GoalRuntime). Dark: set only by trusted
        # control-plane construction; started when its switch is on.
        self.goal_runtime: Any = None
        # Pool for daemon audit writes to public.audit_log. Set during startup.
        self._audit_pool: asyncpg.Pool | None = None
        self._shared_credentials_db: Database | None = None
        self._credential_store: CredentialStore | None = None
        # Cached park -> Switchboard delivery boundary (bu-mda0r). Built once
        # in _apply_approval_gates() (after the credential store and DB pool
        # exist) and reused by every PENDING park path on this daemon: the
        # gate wrapper, the email/recipient guards (via approvals_hooks), the
        # calendar overlap-approval enqueuer, and notify()'s own park sites.
        self._approval_push_runtime: Any | None = None
        # RFC 0023 recovery remains dormant until the authenticated Messenger
        # boundary supplies this narrow runtime in a later rollout slice.
        self._approval_delivery_runtime: Any | None = None
        # The trusted cohost installs this authenticated hop beside that runtime;
        # an approved notify carries its single-use proof over it (RFC 0038 D13).
        self._approved_notify_dispatch: Any | None = None
        self._approval_delivery_task: asyncio.Task | None = None
        self._approval_delivery_stop: asyncio.Event | None = None
        self.blob_store: S3BlobStore | None = None
        # Background tasks spawned by route.execute accept phase (non-messenger butlers)
        self._route_inbox_tasks: set[asyncio.Task] = set()
        # Root-logger handler that mirrors application logs into butler_logs.
        # Attached after the DB pool is ready (lifecycle step 6b) and detached
        # in shutdown before the pool is closed.
        self._db_log_handler: logging.Handler | None = None

    @property
    def _active_modules(self) -> list[Module]:
        """Return modules that have not failed during startup."""
        return [
            m
            for m in self._modules
            if m.name not in self._module_statuses
            or self._module_statuses[m.name].status == "active"
        ]

    def _cascade_module_failures(self) -> None:
        """Mark modules whose dependencies failed as ``cascade_failed``.

        Uses a fixed-point loop: if module B depends on module A and A is
        failed/cascade_failed, B is marked cascade_failed too.  Repeats
        until no new cascades are found.
        """
        failed_names = {
            name
            for name, s in self._module_statuses.items()
            if s.status in ("failed", "cascade_failed")
        }
        changed = True
        while changed:
            changed = False
            for mod in self._modules:
                if mod.name in failed_names:
                    continue
                for dep in mod.dependencies:
                    if dep in failed_names:
                        self._module_statuses[mod.name] = ModuleStartupStatus(
                            status="cascade_failed",
                            phase="dependency",
                            error=f"Dependency '{dep}' failed",
                        )
                        failed_names.add(mod.name)
                        changed = True
                        logger.warning(
                            "Module '%s' cascade-failed: dependency '%s' is unavailable",
                            mod.name,
                            dep,
                        )
                        break

    async def _init_module_runtime_states(self, pool: asyncpg.Pool) -> None:
        """Initialise ``_module_runtime_states`` from startup results + state store.

        For each module:
        - health is derived from ``_module_statuses`` (active / failed / cascade_failed).
        - enabled is read from the state store (key ``module::{name}::enabled``).
          If no stored value exists, healthy modules default to ``True``.
          Failed/cascade_failed modules default to ``False`` and cannot be enabled.

        **Self-healing:** If a module was disabled by a previous startup failure
        (``disabled_by == "failure"``) but is now healthy, it is automatically
        re-enabled.  User-intentional disables (``disabled_by == "user"``) are
        always respected.
        """
        for mod in self._modules:
            startup = self._module_statuses.get(mod.name)
            health = startup.status if startup else "active"
            is_unavailable = health in ("failed", "cascade_failed")

            # Look up sticky state from previous runs
            key = f"{_MODULE_ENABLED_KEY_PREFIX}{mod.name}{_MODULE_ENABLED_KEY_SUFFIX}"
            disabled_by_key = (
                f"{_MODULE_ENABLED_KEY_PREFIX}{mod.name}{_MODULE_DISABLED_BY_KEY_SUFFIX}"
            )
            stored_value = await _state_get(pool, key)

            if is_unavailable:
                # Failed modules are always disabled; persist that to store
                enabled = False
                await _state_set(pool, key, False)
                await _state_set(pool, disabled_by_key, "failure")
            elif stored_value is None:
                # First boot — healthy modules start enabled
                enabled = True
                await _state_set(pool, key, True)
            else:
                enabled = bool(stored_value)
                # Self-healing: module was disabled by a failure but is now
                # healthy — automatically re-enable it.
                if not enabled:
                    disabled_by = await _state_get(pool, disabled_by_key)
                    if disabled_by != "user":
                        logger.info(
                            "Module %r was disabled by a previous failure but is now "
                            "healthy — auto-re-enabling",
                            mod.name,
                        )
                        enabled = True
                        await _state_set(pool, key, True)

            self._module_runtime_states[mod.name] = ModuleRuntimeState(
                health=health,
                enabled=enabled,
                failure_phase=startup.phase if startup else None,
                failure_error=startup.error if startup else None,
            )

    def get_module_states(self) -> dict[str, ModuleRuntimeState]:
        """Return a snapshot of all module runtime states (health + enabled).

        Returns a dict keyed by module name.  Each value is a
        :class:`ModuleRuntimeState` with ``health``, ``enabled``,
        ``failure_phase``, and ``failure_error``.
        """
        return dict(self._module_runtime_states)

    async def set_module_enabled(self, name: str, enabled: bool) -> bool:
        """Toggle the runtime enabled flag for a module.

        Persists the change to the KV state store for cross-restart stickiness.

        Returns ``True`` on success.  Raises ``ValueError`` if the module does
        not exist or is unavailable (failed / cascade_failed) — unavailable
        modules cannot be re-enabled at runtime.
        """
        state = self._module_runtime_states.get(name)
        if state is None:
            raise ValueError(f"Unknown module: {name!r}")

        if state.health in ("failed", "cascade_failed"):
            raise ValueError(
                f"Module {name!r} is unavailable (health={state.health!r}) and cannot be toggled"
            )

        state.enabled = enabled
        if not self.db or not self.db.pool:
            raise RuntimeError("Cannot set module state: database not connected.")
        pool = self.db.pool
        key = f"{_MODULE_ENABLED_KEY_PREFIX}{name}{_MODULE_ENABLED_KEY_SUFFIX}"
        disabled_by_key = f"{_MODULE_ENABLED_KEY_PREFIX}{name}{_MODULE_DISABLED_BY_KEY_SUFFIX}"
        await _state_set(pool, key, enabled)
        # Mark user-intentional disables so self-healing doesn't override them.
        if not enabled:
            await _state_set(pool, disabled_by_key, "user")
        else:
            # Clear the disabled_by marker on re-enable.
            await _state_set(pool, disabled_by_key, None)
        if name == "approvals":
            from butlers.core.approval_delivery_worker import (
                start_approval_delivery_worker,
                stop_approval_delivery_worker,
            )

            if enabled:
                await start_approval_delivery_worker(self)
            else:
                await stop_approval_delivery_worker(self)
        logger.info("Module %r enabled=%s (persisted to state store)", name, enabled)
        return True

    async def start(self) -> None:
        """Execute the full startup sequence.

        Steps execute in order. A failure at any step prevents subsequent steps.
        Module-specific steps (config validation, credentials, migrations,
        on_startup, tool registration) are non-fatal per-module: a failing
        module is recorded as failed and skipped in later phases while the
        butler continues to start with the remaining healthy modules.

        The implementation lives in :mod:`butlers.lifecycle` to keep this file
        focused on class structure.  See :func:`butlers.lifecycle.run_startup`
        for the full step-by-step documentation.
        """
        from butlers.lifecycle import run_startup

        await run_startup(self)

    def _wire_pipelines(self, pool: Any) -> None:
        """Attach a MessagePipeline to modules that support set_pipeline().

        Only the switchboard butler classifies and routes inbound channel
        messages. Other butlers skip pipeline wiring entirely.

        Also creates and starts the DurableBuffer that replaces the unbounded
        asyncio.create_task() dispatch with a bounded in-memory queue.

        The implementation lives in :mod:`butlers.switchboard_wiring` to keep
        this file focused on class structure.
        """
        from butlers.switchboard_wiring import wire_pipelines

        wire_pipelines(self, pool)

    async def _recover_route_inbox(self, pool: asyncpg.Pool) -> None:
        """Recover eligible route-inbox rows under a fenced processing lease.

        Called on startup to recover from crashes or restarts. Accepted rows
        and stale processing leases are eligible for recovery; reclaimed
        dashboard processing rows reconcile their durable predecessor and
        suppress automatic replay when it is unprovable.

        The implementation lives in :mod:`butlers.switchboard_wiring` to keep
        this file focused on class structure.
        """
        from butlers.switchboard_wiring import recover_route_inbox

        await recover_route_inbox(self, pool)

    def _identity_facts(self) -> dict[str, Any]:
        """Expose bounded process facts, never a self-authored liveness time."""
        contract = self.config.runtime_seed
        server_running = self._server_task is not None and not self._server_task.done()
        accepting = (
            self._boot_epoch is not None
            and self._accepting_connections
            and not self._shutting_down
            and server_running
            and self.spawner is not None
            and self.spawner._accepting
        )
        return {
            "schema_version": "butler.control.v1",
            "butler_name": self.config.name,
            "boot_instance_id": str(self._boot_instance_id),
            "boot_epoch": self._boot_epoch or 0,
            "route_contract": {
                "min": contract.route_contract_min,
                "max": contract.route_contract_max,
            },
            "accepting_routes": bool(accepting),
        }

    async def _register_boot_epoch(self) -> bool:
        """Commit one UUIDv7 boot epoch via the L1 role-bound operation."""
        if self._shutting_down or self.db is None or self.db.pool is None:
            return False
        try:
            if self.config.name == "switchboard":
                from butlers.tools.switchboard.registry.registry import seed_missing_roster_butlers

                # The Switchboard alone owns legacy registry INSERTs.  A
                # transient failure is retried with this same boot UUID; the
                # seed never updates an existing policy/provenance/epoch row.
                await seed_missing_roster_butlers(self.db.pool, self.config_dir.parent)
            epoch = await self.db.pool.fetchval(
                "SELECT public.register_butler_boot($1, $2)",
                self.config.name,
                self._boot_instance_id,
            )
            if type(epoch) is not int or epoch <= 0:
                raise ValueError("invalid boot registration receipt")
        except Exception:
            logger.warning("Boot registration unavailable for butler=%s", self.config.name)
            return False
        self._boot_epoch = epoch
        return True

    async def _retry_boot_registration(self) -> None:
        """Recover startup-order races without inventing a new process UUID."""
        delay_s = 5
        while not self._shutting_down and self._boot_epoch is None:
            await asyncio.sleep(delay_s)
            if await self._register_boot_epoch() and not self._shutting_down:
                from butlers.core.catalog_publication import start_catalog_publication

                try:
                    await start_catalog_publication(self, self.db.pool)
                except Exception:
                    # No acceptance from a partial/uncertain publication. Its
                    # retained operation is available to bounded shutdown.
                    self._catalog_publication_failed = True
                    return
                self._accepting_connections = True
                logger.info("Boot epoch committed for butler=%s", self.config.name)
                return
            delay_s = min(delay_s * 2, 60)

    async def _start_mcp_server(self) -> None:
        """Start the FastMCP SSE server as a background asyncio task.

        Pre-creates a TCP socket with SO_REUSEADDR set, then passes it to uvicorn
        via the ``sockets`` parameter so that re-binding after a crash (e.g. sockets
        stuck in TIME_WAIT) does not trigger uvicorn's sys.exit(1) shutdown path.

        The socket is stored on ``self._mcp_socket`` and closed in shutdown after
        the server task finishes.
        """
        from butlers.core.fact_authority import FactReceiverContextRegistry

        assert self.config is not None and self.mcp is not None
        service_tls = self._service_listener_tls()
        if service_tls is not None and self.config.name == "health":
            from butlers.core.service_plane.health_peer_admission import (
                HealthMedicationPeerAdmission,
            )

            self.mcp.add_middleware(HealthMedicationPeerAdmission())
        self._fact_receiver_registry = FactReceiverContextRegistry(self.db.pool, self.config.name)
        if self.config.name in {"finance", "switchboard"}:
            from butlers.config import list_butlers
            from butlers.core.control_plane_identity import IDENTITY_PATH, expected_from_roster
            from butlers.core.finance_warning_control import VERIFY_PATH, FinanceWarningControlOwner

            expected = next(
                (
                    target
                    for target in expected_from_roster(list_butlers(self.config_dir.parent))
                    if target.name == "switchboard"
                ),
                None,
            )
            verifier_url = (
                expected.url.removesuffix(IDENTITY_PATH) + VERIFY_PATH if expected else None
            )
            route_call = None
            if self.config.name == "switchboard":
                from butlers.tools.switchboard.routing.route import route

                route_call = route
            self._finance_warning_control_owner = FinanceWarningControlOwner(
                self, route_call=route_call, verifier_url=verifier_url
            )

        app = self._build_mcp_http_app(
            self.mcp,
            butler_name=self.config.name,
            approval_push_runtime=self._approval_push_runtime,
            runtime_probe_coordinator=self._build_runtime_probe_coordinator(),
            dashboard_call_route=self._build_dashboard_call_route(),
            identity_provider=self._identity_facts,
            route_preflight=self._build_route_preflight(),
            fact_source_registry=getattr(self, "_fact_source_registry", None),
            fact_receiver_registry=self._fact_receiver_registry,
            finance_warning_control_owner=self._finance_warning_control_owner,
            service_relay_route=self._build_service_relay_route(),
        )
        service_host = self._service_tls_bind or "0.0.0.0"
        config = uvicorn.Config(
            app,
            host=service_host,
            port=self.config.port,
            log_level="warning",
            log_config=None,
            timeout_graceful_shutdown=self.config.shutdown_timeout_s,
        )
        if service_tls is not None:
            config.ssl_context_factory = lambda _config, _default: service_tls
        # Pre-create the socket with SO_REUSEADDR so that a previously bound socket
        # in TIME_WAIT (e.g. after SIGKILL) does not block re-binding.  Raising the
        # OSError here (before the asyncio task is running) gives callers a clear,
        # catchable error instead of uvicorn's sys.exit(1).
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((service_host, self.config.port))
            sock.listen(config.backlog)
        except BaseException:
            sock.close()
            raise
        self._mcp_socket = sock
        server_type = _SplitServiceServer if service_tls is not None else uvicorn.Server
        self._server = server_type(config)
        self._server_task = asyncio.create_task(self._server.serve(sockets=[sock]))
        deadline = time.monotonic() + _MCP_SERVER_START_TIMEOUT_S
        try:
            while not getattr(self._server, "started", False):
                if self._server_task.done():
                    # Surface the underlying exception (or absence thereof) before
                    # converting to a startup-specific RuntimeError below.
                    await self._server_task
                    raise RuntimeError(
                        f"MCP server task exited before startup completed for {self.config.name}"
                    )
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "MCP server did not become ready within "
                        f"{_MCP_SERVER_START_TIMEOUT_S:.1f}s for {self.config.name}"
                    )
                await asyncio.sleep(_MCP_SERVER_START_POLL_INTERVAL_S)
        except BaseException:
            # Stop the server before releasing startup state and its sockets.
            if not self._server_task.done():
                self._server.should_exit = True
                self._server_task.cancel()
                await asyncio.gather(self._server_task, return_exceptions=True)
            self._server_task = None
            self._server = None
            if self._mcp_socket is not None:
                self._mcp_socket.close()
                self._mcp_socket = None
            raise

    @staticmethod
    def _route_signature(route: Any) -> tuple[str, str | None, tuple[str, ...] | None]:
        methods = getattr(route, "methods", None)
        normalized_methods = tuple(sorted(str(method) for method in methods)) if methods else None
        return (type(route).__name__, getattr(route, "path", None), normalized_methods)

    @staticmethod
    def _attach_route_via_public_api(target: Any, route: Any) -> bool:
        if isinstance(route, Mount) and hasattr(target, "mount"):
            target.mount(path=route.path, app=route.app, name=route.name)
            return True

        if isinstance(route, Route):
            methods = sorted(route.methods) if route.methods else None
            add_api_route = getattr(target, "add_api_route", None)
            if callable(add_api_route):
                add_api_route(
                    route.path,
                    endpoint=route.endpoint,
                    methods=methods,
                    name=route.name,
                    include_in_schema=getattr(route, "include_in_schema", True),
                )
                return True

            add_route = getattr(target, "add_route", None)
            if callable(add_route):
                add_route(route.path, route.endpoint, methods=methods, name=route.name)
                return True

        return False

    def _build_runtime_probe_coordinator(self) -> Any | None:
        """Build Switchboard's runtime-probe coordinator, or ``None`` elsewhere.

        Only Switchboard owns this control plane: ``core_201`` grants the
        replay-receipt table to ``butler_switchboard_rw`` alone, so no other
        butler could commit a receipt even if it exposed the route.

        The coordinator is built whether or not a verifier keyring is mounted.
        Without one it answers every request ``503/unavailable``, which is the
        deployed state in this phase --- the route exists, verified by tests
        against fixture keys, and does nothing in production.
        """
        if self.config.name != "switchboard":
            return None
        pool = self.db.pool if self.db is not None else None
        if pool is None:
            return None

        from butlers.core.runtime_probe_control.coordinator import RuntimeProbeCoordinator

        # The credential store is passed as the Codex authority explicitly, the
        # same way the dashboard's verification path passes it: a probe must
        # never infer authority from the pool it happens to hold. Other runtimes
        # get the same store for their keys, as the spawner's adapters do.
        return RuntimeProbeCoordinator(
            pool,
            codex_auth_authority=self._credential_store,
            credential_store=self._credential_store,
        )

    def _build_dashboard_call_route(self) -> Any | None:
        """RFC 0038 D7 dashboard service calls, on Switchboard's service listener only."""
        config = self.config
        if (
            config is None
            or config.name != "switchboard"
            or self.db is None
            or self.db.pool is None
        ):
            return None

        from butlers.core.service_plane.dashboard_route import (
            build_switchboard_dashboard_call_route,
        )

        # No broker signer reaches Switchboard yet: forward unsigned, as itself,
        # until the broker cutover (bu-jnhxc5) wires the signer and drops this.
        return build_switchboard_dashboard_call_route(
            self.db.pool, unsigned_until_broker_cutover=True
        )

    def _build_route_preflight(self) -> Any | None:
        """Mount the effect-free route canary only on Switchboard's backend port."""
        if self.config.name != "switchboard" or self.db is None or self.db.pool is None:
            return None

        from butlers.config import list_butlers
        from butlers.tools.switchboard.routing.preflight import RoutePreflight

        return RoutePreflight(self.db.pool, list_butlers(self.config_dir.parent))

    def _service_listener_tls(self) -> ssl.SSLContext | None:
        directory = self._service_tls_dir
        if directory is None:
            return None
        config = self.config
        if self._control_profile is not None:
            if config is None or (config.name, config.port) != ("switchboard", 41100):
                raise ValueError(
                    "Service TLS is configured outside the Switchboard service listener"
                )
        elif config is None or (config.name, config.port) != ("health", 41103):
            raise ValueError("Service TLS is configured outside the Health service listener")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        try:
            context.load_cert_chain(
                directory / "tls.crt", directory / "tls.key", password=lambda: b""
            )
        except OSError:
            raise RuntimeError(
                f"{config.name.capitalize()} service TLS material is unavailable or invalid"
            ) from None
        return context

    def _build_service_relay_route(self) -> Any | None:
        """RFC 0038 D7 named relays, on Switchboard's service listener only."""
        config, config_dir, db = self.config, self.config_dir, self.db
        if config is None or config.name != "switchboard" or config_dir is None:
            return None
        if db is None or db.pool is None:
            return None

        from butlers.core.service_plane.wiring import build_switchboard_relay_route

        return build_switchboard_relay_route(db.pool, config_dir.parent)

    @classmethod
    def _build_mcp_http_app(
        cls,
        mcp: FastMCP,
        *,
        butler_name: str,
        approval_push_runtime: Any | None = None,
        runtime_probe_coordinator: Any | None = None,
        dashboard_call_route: Any | None = None,
        identity_provider: Any | None = None,
        route_preflight: Any | None = None,
        fact_source_registry: Any | None = None,
        fact_receiver_registry: Any | None = None,
        finance_warning_control_owner: Any | None = None,
        service_relay_route: Any | None = None,
    ) -> Any:
        """Build a unified ASGI app exposing streamable HTTP and legacy SSE MCP routes."""
        apply_streamable_http_disconnect_patch()
        # Codex and other modern MCP clients use streamable HTTP at /mcp.
        streamable_app = mcp.http_app(path="/mcp", transport="streamable-http")
        # Existing internal clients still use SSE at /sse + /messages.
        sse_app = mcp.http_app(path="/sse", transport="sse")

        supports_include_router = hasattr(streamable_app, "include_router")
        sse_router = APIRouter() if supports_include_router else None
        seen_routes = {cls._route_signature(route) for route in streamable_app.routes}
        for route in sse_app.routes:
            signature = cls._route_signature(route)
            if signature in seen_routes:
                continue
            if sse_router is not None:
                # Include-router keeps route operations, but mounted sub-apps
                # (e.g. /messages for SSE) must be attached to the parent app.
                target = streamable_app if isinstance(route, Mount) else sse_router
                if not cls._attach_route_via_public_api(target, route):
                    target.routes.append(route)
            else:
                if not cls._attach_route_via_public_api(streamable_app, route):
                    streamable_app.routes.append(route)
            seen_routes.add(signature)
        if sse_router is not None:
            streamable_app.include_router(sse_router)

        # Add a /health readiness probe endpoint.  Connectors (telegram, gmail)
        # poll this before starting their ingestion loops to avoid delivering
        # messages into a ConnectionError while the MCP server is still starting.
        from starlette.requests import Request
        from starlette.responses import JSONResponse

        async def _health_endpoint(request: Request) -> JSONResponse:
            return JSONResponse({"status": "ok"})

        health_route = Route("/health", _health_endpoint, methods=["GET"])
        if not cls._attach_route_via_public_api(streamable_app, health_route):
            streamable_app.routes.append(health_route)

        if identity_provider is not None:

            async def _identity_endpoint(request: Request) -> JSONResponse:
                return JSONResponse(identity_provider())

            identity_route = Route(
                "/internal/control-plane/identity", _identity_endpoint, methods=["GET"]
            )
            if not cls._attach_route_via_public_api(streamable_app, identity_route):
                streamable_app.routes.append(identity_route)

        if butler_name == "switchboard" and route_preflight is not None:
            from butlers.tools.switchboard.routing.preflight import build_route_preflight_route

            preflight_route = build_route_preflight_route(route_preflight)
            if not cls._attach_route_via_public_api(streamable_app, preflight_route):
                streamable_app.routes.append(preflight_route)

        # Switchboard's private runtime-probe control plane.  Attached beside
        # /health rather than registered as an MCP tool, so it is invisible to
        # tool enumeration and unreachable from a model session.
        #
        # The readiness gate is attached with it, never separately: a 200/ready
        # from a process with no control route would tell the signed client to
        # go and sign a capability for a 404.
        if runtime_probe_coordinator is not None:
            from butlers.core.runtime_probe_control.endpoint import (
                build_runtime_probe_control_route,
                build_runtime_probe_readiness_route,
            )

            for control_route in (
                build_runtime_probe_control_route(runtime_probe_coordinator),
                build_runtime_probe_readiness_route(),
            ):
                if not cls._attach_route_via_public_api(streamable_app, control_route):
                    streamable_app.routes.append(control_route)

        # RFC 0038 D7 dashboard service calls: never an MCP tool; 404 until
        # BUTLERS_SERVICE_PLANE_AUTH is on. Only Switchboard builds the route.
        if dashboard_call_route is not None:
            if not cls._attach_route_via_public_api(streamable_app, dashboard_call_route):
                streamable_app.routes.append(dashboard_call_route)

        if fact_source_registry is not None:
            for source_route in (
                fact_source_registry.route(),
                fact_source_registry.recovery_route(),
            ):
                if not cls._attach_route_via_public_api(streamable_app, source_route):
                    streamable_app.routes.append(source_route)
        if fact_receiver_registry is not None:
            receiver_route = fact_receiver_registry.route()
            if not cls._attach_route_via_public_api(streamable_app, receiver_route):
                streamable_app.routes.append(receiver_route)

        # RFC 0038 D7 named relays: service listener only, never an MCP tool.
        # The route refuses everything (404) until BUTLERS_SERVICE_PLANE_AUTH is on.
        if butler_name == "switchboard" and service_relay_route is not None:
            if not cls._attach_route_via_public_api(streamable_app, service_relay_route):
                streamable_app.routes.append(service_relay_route)

        if butler_name == "switchboard" and finance_warning_control_owner is not None:
            control_route = finance_warning_control_owner.route()
            if not cls._attach_route_via_public_api(streamable_app, control_route):
                streamable_app.routes.append(control_route)

        guarded_app = _McpRuntimeSessionGuard(
            streamable_app,
            butler_name=butler_name,
            approval_push_runtime=approval_push_runtime,
        )
        return _McpSseDisconnectGuard(guarded_app, butler_name=butler_name)

    async def _create_audit_pool(self, own_pool: asyncpg.Pool) -> asyncpg.Pool | None:
        """Return the pool for daemon-side audit logging.

        Audit entries land in ``public.audit_log``, which every butler runtime
        role may INSERT, so each butler writes them through its own pool and
        verified role. A separate role-less pool is refused since #5016.
        """
        return own_pool

    async def _connect_switchboard(self) -> None:
        """Open an MCP client connection to the Switchboard butler.

        Skips connection for the Switchboard butler itself (it IS the
        Switchboard) and when no ``switchboard_url`` is configured.

        Connection failures are logged as warnings but do not prevent
        butler startup — the butler can operate without the Switchboard,
        though the ``notify()`` tool will return errors until the
        connection is established.

        The FastMCP Client is entered as a long-lived async context
        manager (via ``__aenter__``). ``_disconnect_switchboard`` calls
        ``__aexit__`` to clean up.

        The implementation lives in :mod:`butlers.switchboard_wiring` to keep
        this file focused on class structure.
        """
        from butlers.switchboard_wiring import connect_switchboard

        await connect_switchboard(self)

    async def _disconnect_switchboard(self) -> None:
        """Close the Switchboard MCP client connection if open.

        The implementation lives in :mod:`butlers.switchboard_wiring` to keep
        this file focused on class structure.
        """
        from butlers.switchboard_wiring import disconnect_switchboard

        await disconnect_switchboard(self)

    async def _resolve_default_notify_recipient(
        self,
        *,
        channel: str,
        intent: str,
        recipient: str | None,
        request_context: dict[str, Any] | None = None,
    ) -> str | None:
        """Resolve notify recipient with progressive fallback.

        Resolution order:
        1. Explicit ``recipient`` string → use as-is.
        2. ``request_context.source_endpoint_identity`` for matching channel
           → extract identifier (e.g. ``telegram:12345`` → ``12345``).
        3. Owner entity lookup via ``public.entity_info`` (Telegram send only).
        """
        resolved_recipient = recipient.strip() if isinstance(recipient, str) else None
        if resolved_recipient:
            return resolved_recipient

        # Try extracting from request_context (the sender's channel identity).
        if request_context is not None:
            endpoint = request_context.get("source_endpoint_identity", "")
            if isinstance(endpoint, str) and endpoint.startswith(f"{channel}:"):
                extracted = endpoint[len(channel) + 1 :]
                if extracted:
                    return extracted

        if channel != "telegram" or intent not in ("send", "insight"):
            return None

        pool = self.db.pool if self.db is not None else None
        if pool is not None:
            chat_id = await resolve_owner_entity_info(
                pool, _DEFAULT_TELEGRAM_CHAT_CONTACT_INFO_TYPE
            )
            if chat_id:
                return chat_id.strip() or None

        return None

    async def _resolve_telegram_username_recipient(
        self, username: str
    ) -> tuple[str, str | None] | None:
        """Resolve a Telegram ``@username`` to the numeric chat id the Bot API needs.

        The Bot API cannot message a private user by username, so a notify to one
        must name the numeric chat id before it parks for approval (bu-dhloi1.177).
        The owner resolves through the schema-safe owner definer plus the owner's
        chat id; any other contact through ``relationship.entity_facts``. Returns
        ``(chat_id, contact_name)``, or ``None`` when the username is unknown, ambiguous
        or maps to no numeric id. Only ``telegram:``-prefixed handles can match.
        """
        from butlers.identity import (
            resolve_entity_telegram_chat_id,
            resolve_telegram_username_contact,
        )

        pool = self.db.pool if self.db is not None else None
        if pool is None:
            return None
        contact = await resolve_telegram_username_contact(pool, username)
        if contact is None or contact.entity_id is None:
            return None
        if "owner" in contact.roles:
            chat_id = await resolve_owner_entity_info(
                pool, _DEFAULT_TELEGRAM_CHAT_CONTACT_INFO_TYPE
            )
        else:
            chat_id = await resolve_entity_telegram_chat_id(pool, contact.entity_id)
        chat_id = chat_id.strip() if isinstance(chat_id, str) else ""
        if not (chat_id.isascii() and chat_id.isdigit()):
            return None
        return chat_id, contact.name

    # Maps notify channel names to the entity_facts predicate used for delivery.
    # Channels that collapse to ``has-handle`` (e.g. ``telegram``) require an
    # additional object-value filter to avoid cross-platform ambiguity — see
    # ``_CHANNEL_HANDLE_PREFIX`` below.
    _CHANNEL_TO_PREDICATE: dict[str, str] = {
        "telegram": "has-handle",
        "email": "has-email",
        "phone": "has-phone",
        "sms": "has-phone",
    }

    # Telegram ``telegram_user_id`` entries in contact_info are written to
    # entity_facts as ``has-handle`` with object value ``telegram:<numeric_id>``.
    # This prefix disambiguates telegram from other ``has-handle`` entries
    # (e.g. linkedin, twitter, website handles).  For delivery, the numeric
    # part after the prefix is returned as the Telegram chat/user ID.
    _TELEGRAM_HANDLE_PREFIX = "telegram:"

    # Kept for use by ``_notifications.py`` error messages (references the
    # CI-type name for user-facing error text).
    _CHANNEL_TO_CONTACT_INFO_TYPE: dict[str, str] = {
        "telegram": "telegram_chat_id",
    }

    async def _resolve_entity_channel_identifier(
        self, *, entity_id: uuid.UUID, channel: str, msg_context: str | None = None
    ) -> str | None:
        """Resolve the channel identifier for a specific entity_id and channel type.

        Reads directly from ``relationship.entity_facts`` keyed on the entity.

        Resolution:
        - channel → predicate (``_CHANNEL_TO_PREDICATE``)
        - For ``telegram``: queries ``has-handle`` WHERE object starts with
          ``"telegram:"`` (the format written by the reconciler for
          ``telegram_user_id`` entries).  Returns the numeric part after the
          prefix, which equals the Telegram user/chat ID used for delivery.
          This prefix disambiguates Telegram from other ``has-handle`` entries
          (linkedin, twitter, etc.).
        - For ``email``/``phone``/``sms``: queries the corresponding predicate
          and returns the raw object value.

        Note on ``msg_context``: ``relationship.entity_facts`` has no ``context``
        column, so context-preference ordering (preferring work vs. personal
        addresses) is not preserved in this read path.  ``msg_context`` is still
        used downstream by the email guard (``check_email_recipient``) for
        context validation — only the context-aware *ordering* during resolution
        is dropped.

        Email addresses carrying an active ``undeliverable-email`` fact are skipped. When the
        entity has addresses and every one is dead, raises ``NoLiveEmailAddressError`` (notify
        surfaces ``no_live_address`` rather than parking or sending).

        Returns the identifier value on success, ``None`` if:
        - No DB pool is available.
        - No matching ``entity_facts`` row exists.
        - The ``relationship.entity_facts`` table does not exist (graceful
          schema-not-ready guard).
        - The executing role cannot read ``relationship.entity_facts`` due to
          schema isolation.
        """
        from butlers.identity import _CHANNEL_TYPE_TO_PREDICATE

        predicate = self._CHANNEL_TO_PREDICATE.get(channel)
        if predicate is None:
            # Channel has no known predicate mapping — cannot resolve via entity_facts.
            predicate = _CHANNEL_TYPE_TO_PREDICATE.get(channel)
        if predicate is None:
            logger.debug(
                "_resolve_entity_channel_identifier: no predicate for channel=%r; returning None",
                channel,
            )
            return None

        pool = self.db.pool if self.db is not None else None
        if pool is None:
            return None

        try:
            async with pool.acquire() as conn:
                # Query entity_facts for the active triple.
                # For telegram, filter to entries with the "telegram:" prefix
                # to avoid ambiguity with other has-handle entries (linkedin, etc.).
                # rel_019 normalised all legacy telegram has-handle rows to the
                # "telegram:" prefix in production, so no verbatim/unprefixed
                # fallback is required (bu-3nu0x).
                if channel == "telegram" and predicate == "has-handle":
                    row = await conn.fetchrow(
                        """
                        SELECT ef.object
                        FROM relationship.entity_facts ef
                        WHERE ef.subject    = $1
                          AND ef.predicate  = $2
                          AND ef.object LIKE $3
                          AND ef.object_kind = 'literal'
                          AND ef.validity   = 'active'
                        ORDER BY ef."primary" DESC NULLS LAST, ef.created_at ASC
                        LIMIT 1
                        """,
                        entity_id,
                        predicate,
                        self._TELEGRAM_HANDLE_PREFIX + "%",
                    )
                    if row is None:
                        return None
                    raw = row["object"]
                    if raw and raw.startswith(self._TELEGRAM_HANDLE_PREFIX):
                        # Strip prefix; return the numeric Telegram user/chat ID.
                        numeric = raw[len(self._TELEGRAM_HANDLE_PREFIX) :].strip()
                        return numeric or None
                    return None
                else:
                    # An email address carrying an active ``undeliverable-email`` fact (a bound,
                    # authenticated permanent bounce) is skipped, so another live address wins.
                    dead_filter = ""
                    if channel == "email":
                        dead_filter = """
                          AND NOT EXISTS (
                              SELECT 1 FROM relationship.entity_facts dead
                              WHERE dead.subject = ef.subject
                                AND dead.predicate = 'undeliverable-email'
                                AND dead.object_kind = 'literal'
                                AND dead.validity = 'active'
                                AND lower(btrim(dead.object)) = lower(btrim(ef.object))
                          )"""
                    row = await conn.fetchrow(
                        f"""
                        SELECT ef.object
                        FROM relationship.entity_facts ef
                        WHERE ef.subject    = $1
                          AND ef.predicate  = $2
                          AND ef.object_kind = 'literal'
                          AND ef.validity   = 'active'{dead_filter}
                        ORDER BY ef."primary" DESC NULLS LAST, ef.created_at ASC
                        LIMIT 1
                        """,  # noqa: S608 - dead_filter is a constant fragment, never user input
                        entity_id,
                        predicate,
                    )
                    if row is None:
                        if channel == "email" and await conn.fetchrow(
                            """
                            SELECT 1 AS present
                            FROM relationship.entity_facts ef
                            WHERE ef.subject = $1
                              AND ef.predicate = $2
                              AND ef.object_kind = 'literal'
                              AND ef.validity = 'active'
                            LIMIT 1
                            """,
                            entity_id,
                            predicate,
                        ):
                            from butlers.entity_facts_channels import NoLiveEmailAddressError

                            raise NoLiveEmailAddressError(str(entity_id))
                        return None
                    value = row["object"]
                    if not value:
                        return None
                    stripped = value.strip()
                    return stripped or None

        except Exception as exc:  # noqa: BLE001
            from butlers.credential_store import (
                _is_missing_column_or_schema_error,
                _is_missing_table_error,
            )

            if (
                _is_missing_table_error(exc)
                or _is_missing_column_or_schema_error(exc)
                or isinstance(exc, asyncpg.InsufficientPrivilegeError)
            ):
                logger.debug(
                    "_resolve_entity_channel_identifier skipped for entity_id=%s channel=%r; "
                    "relationship entity facts unavailable: %s",
                    entity_id,
                    channel,
                    exc,
                )
                return None
            raise

    async def _dispatch_scheduled_task(
        self,
        *,
        trigger_source: str,
        prompt: str | None = None,
        job_name: str | None = None,
        job_args: dict[str, Any] | None = None,
        complexity: Complexity = Complexity.WORKHORSE,
        max_token_budget: int | None = None,
    ) -> Any:
        """Dispatch one scheduled task via deterministic jobs or prompt fallback.

        Thin wrapper — implementation lives in :func:`butlers.background.dispatch_scheduled_task`.
        """
        target_butler = self.config.name
        target_pool = self.db.pool if self.db is not None else None
        effective_job_name = job_name

        # Route namespaced domain plugin jobs (e.g. ``finance:insight_scan``)
        # to the owning plugin's job handler and schema-scoped DB pool.
        if job_name and self._plugin_registry is not None:
            route = self._plugin_registry.resolve_job_route(job_name)
            if route is not None:
                plugin_name, raw_job_name = route
                entry = self._plugin_registry.get(plugin_name)
                target_butler = plugin_name
                effective_job_name = raw_job_name
                if entry is not None and self._plugin_db_manager is not None:
                    target_pool = self._plugin_db_manager.pool_for(entry.plugin.schema)

        return await _background.dispatch_scheduled_task(
            butler_name=target_butler,
            pool=target_pool,
            spawner=self.spawner,
            trigger_source=trigger_source,
            prompt=prompt,
            job_name=effective_job_name,
            job_args=job_args,
            complexity=complexity,
            max_token_budget=max_token_budget,
            switchboard_client=self.switchboard_client,
            approval_push_runtime=self._approval_push_runtime,
            credential_store=self._credential_store,
            chronicler_continuation=vars(self).get("_chronicler_continuation"),
        )

    async def _build_scheduler_runtime_context(self) -> _SchedulerRuntimeContext:
        """Resolve scheduler timezone and butler-owned hooks for any tick entry point."""
        if self.db is None or self.db.pool is None:
            raise RuntimeError("Scheduler runtime context requires an initialized database")

        # Resolve the owner's general timezone so hour-pinned crons fire at the
        # intended local time, failing open to UTC.  Resolved once at loop
        # start; a timezone change takes effect after the next daemon restart,
        # consistent with other cold scheduler config.
        from butlers.core.general_settings import resolve_general_timezone

        shared_pool = (
            self._credential_store.shared_pool if self._credential_store is not None else None
        )
        default_timezone = await resolve_general_timezone(shared_pool)

        # Build butler-specific scheduler hooks. Chronicler binds the exact local
        # day into its prompt before dispatch, then persists the prose output to
        # tier2_cache after completion. Both hooks receive the same tick timestamp
        # and effective timezone, avoiding the UTC/local rollover defect (#2681).
        prompt_hooks = None
        completion_hooks = None
        if self.config.name == "chronicler":
            from butlers.chronicler.day_close_writer import (
                build_day_close_completion_hooks,
                build_day_close_prompt_hooks,
            )

            # Wire the memory write-back loop (bu-93y4rt, tasks.md §8) when the
            # memory module is enabled and started. store_fact_fn writes ONLY to
            # the chronicler's own schema. It is optional: without it the hook
            # keeps doing exactly the tier2-cache write it always has.
            store_fact_fn = None
            memory_module = self._resolve_memory_module()
            if memory_module is not None:
                try:
                    memory_engine = memory_module._get_embedding_engine()
                    # Use the memory module's OWN runtime pool, which targets the
                    # dedicated memory schema (chronicler_mem) when configured —
                    # NOT self.db.pool (the chronicler domain schema). This is why
                    # synthesized facts land in chronicler_mem while chronicler.*
                    # domain tables stay untouched (bu-93y4rt / bu-w6jca).
                    memory_pool = memory_module._get_pool()
                except Exception:
                    logger.warning(
                        "Failed to resolve memory pool/engine; chronicler "
                        "write-back disabled for this run",
                        exc_info=True,
                    )
                    memory_engine = None
                    memory_pool = None

                if memory_engine is not None and memory_pool is not None:
                    from butlers.chronicler.writeback import build_chronicler_fact_writer

                    memory_schema = (memory_module._config.memory_schema or "").strip()
                    if memory_schema:
                        store_fact_fn = build_chronicler_fact_writer(
                            memory_pool, memory_engine, memory_schema=memory_schema
                        )
                    else:
                        logger.warning(
                            "Chronicler fact write-back disabled because its memory module "
                            "does not configure an explicit private memory_schema"
                        )

            from butlers.chronicler.day_close_continuation import DayCloseContinuation
            from butlers.chronicler.day_close_refresh import held_refresh_service

            if vars(self).get("_chronicler_continuation") is None:
                self._chronicler_continuation = DayCloseContinuation(
                    held_refresh_service(self, self.db.pool), default_timezone
                )

            prompt_hooks = build_day_close_prompt_hooks(timezone=default_timezone)
            completion_hooks = build_day_close_completion_hooks(
                self.db.pool,
                timezone=default_timezone,
                store_fact_fn=store_fact_fn,
            )

        return _SchedulerRuntimeContext(
            default_timezone=default_timezone,
            prompt_hooks=prompt_hooks,
            completion_hooks=completion_hooks,
        )

    async def _scheduler_loop(self) -> None:
        """Periodically call tick() to dispatch due scheduled tasks.

        Thin wrapper — implementation lives in :func:`butlers.background.scheduler_loop`.

        On cancellation (graceful shutdown):
        - If sleeping between ticks, the loop exits immediately.
        - If a tick() call is in-progress, ``asyncio.shield()`` wraps the inner
          task so that the CancelledError interrupts only the await but the
          tick itself continues running; the loop then awaits the shielded task
          to let the in-progress tick() finish before exiting.
        """
        if self.db is None or self.db.pool is None or self.spawner is None:
            logger.warning("Scheduler loop: DB or spawner not ready, loop will not run")
            return

        runtime_context = await self._build_scheduler_runtime_context()

        daemon = self
        # Under the receiver cutover every butler reads its own administrative
        # policy through sw_053's role-derived function on its own pool. The
        # legacy resolver reads switchboard tables, which only the switchboard's
        # runtime role may SELECT, so other butlers skip the gate there.
        from butlers.tools.switchboard.registry.registry import receiver_route_cutover_enabled

        gate_on_own_pool = self.config.name == "switchboard" or receiver_route_cutover_enabled()
        await _background.scheduler_loop(
            pool=self.db.pool,
            dispatch_fn=self._dispatch_scheduled_task,
            interval=self.config.scheduler.tick_interval_seconds,
            butler_name=self.config.name,
            tick_fn=_tick,
            get_switchboard_client=lambda: daemon.switchboard_client,
            get_db=lambda: daemon.db,
            prompt_hooks=runtime_context.prompt_hooks,
            completion_hooks=runtime_context.completion_hooks,
            get_eligibility_pool=lambda: daemon.db.pool if gate_on_own_pool else None,
            default_timezone=runtime_context.default_timezone,
            chronicler_continuation=vars(self).get("_chronicler_continuation"),
            tick_gate=scheduler_tick_gate(self),
        )

    def _resolve_memory_module(self) -> Any | None:
        """Return the started memory module instance, or ``None``.

        Used to wire the chronicler day-close memory write-back (bu-93y4rt):
        the caller reads the module's embedding engine and its runtime pool
        (which targets the dedicated ``chronicler_mem`` schema). Returns
        ``None`` when the memory module is absent or failed to start, so the
        day-close hook falls back to cache-only behaviour.
        """
        for mod in self._modules:
            if mod.name != "memory":
                continue
            status = self._module_statuses.get(mod.name)
            if status is not None and status.status != "active":
                return None
            return mod
        return None

    async def _liveness_reporter_loop(self) -> None:
        """Periodically POST to the Switchboard's heartbeat endpoint to signal liveness.

        Thin wrapper — implementation lives in :func:`butlers.background.liveness_reporter_loop`.

        Connection failures are logged at WARNING level — transient unavailability is
        expected (e.g., Switchboard not yet started) and does not break the loop.

        On cancellation (graceful shutdown), the loop exits cleanly.
        """
        await _background.liveness_reporter_loop(
            butler_name=self.config.name,
            url=f"{self.config.scheduler.switchboard_url}/api/switchboard/heartbeat",
            interval=self.config.scheduler.heartbeat_interval_seconds,
            butler_type_value=self.config.type.value,
        )

    async def _switchboard_heartbeat_loop(self) -> None:
        """Periodically check and re-establish the Switchboard connection.

        All exceptions (except ``CancelledError``) are swallowed so that the
        heartbeat never crashes the butler.

        The implementation lives in :mod:`butlers.switchboard_wiring` to keep
        this file focused on class structure.
        """
        from butlers.switchboard_wiring import switchboard_heartbeat_loop

        await switchboard_heartbeat_loop(self)

    def _collect_module_credentials(self) -> dict[str, list[str]]:
        """Collect credentials_env from enabled modules.

        Sources (in priority order):
        1. ``credentials_env`` declared in butler.toml under ``[modules.<name>]``
        2. Identity-scoped ``user``/``bot`` config sections (if present/enabled)
        3. Module class ``credentials_env`` property (fallback)

        This aligns with the spec: credential declarations are config-driven
        via butler.toml, with the module class providing defaults.
        """
        creds: dict[str, list[str]] = {}
        loaded_modules = {mod.name: mod for mod in self._modules}
        for mod_name, mod_cfg in self.config.modules.items():
            # 1. Check TOML config first (spec-driven)
            toml_creds = mod_cfg.get("credentials_env")
            if toml_creds is not None:
                if isinstance(toml_creds, str):
                    creds[mod_name] = [toml_creds] if toml_creds else []
                elif isinstance(toml_creds, list):
                    creds[mod_name] = [
                        item for item in toml_creds if isinstance(item, str) and item
                    ]
                else:
                    logger.warning(
                        "Ignoring invalid type for credentials_env in module '%s' config. "
                        "Expected a string or list of strings, but got %s.",
                        mod_name,
                        type(toml_creds).__name__,
                    )
                    creds[mod_name] = []
                continue

            # 2. Extract identity-scoped env vars from validated config.
            validated_cfg = self._module_configs.get(mod_name)
            scoped_creds = _extract_identity_scope_credentials(mod_name, validated_cfg)
            if scoped_creds:
                creds.update(scoped_creds)
                continue

            # 3. Fallback to module class property
            mod = loaded_modules.get(mod_name)
            if mod is not None:
                env_list = mod.credentials_env
                if env_list:
                    creds[mod_name] = list(env_list)
        return creds

    def _build_db_url(self) -> str:
        """Build SQLAlchemy-compatible DB URL from Database config."""
        db = self.db
        user = quote(db.user, safe="")
        password = quote(db.password, safe="")
        db_name = quote(db.db_name, safe="")
        base = f"postgresql://{user}:{password}@{db.host}:{db.port}/{db_name}"
        schema = db.schema if isinstance(db.schema, str) else None
        search_path = schema_search_path(schema)
        if search_path is None:
            return base
        options = quote_plus(f"-csearch_path={search_path}")
        return f"{base}?options={options}"

    async def _check_health(self) -> str:
        """Check health of all core components.

        Returns 'ok' when all components are healthy, 'degraded' when the DB
        pool is unavailable or any module has a non-active status.
        """
        try:
            pool = self.db.pool if self.db else None
            if pool is None:
                return "degraded"
            await pool.fetchval("SELECT 1")
        except Exception:
            logger.warning("Health check failed: DB pool unavailable")
            return "degraded"

        # Any failed module degrades overall health.
        if any(s.status != "active" for s in self._module_statuses.values()):
            return "degraded"

        return "ok"

    def _register_core_tools(self) -> None:
        """Register all core MCP tools on the FastMCP server.

        Every tool handler is wrapped with a tool_span that creates a
        butler.tool.<name> span with a butler.name attribute.

        Tool definitions live in butlers.core_tools, grouped by domain.
        This method is a thin dispatcher: it builds the shared ToolContext
        and _core_tool factory, then delegates to register_all_core_tools.
        """
        from butlers.core_tools import ToolContext, register_all_core_tools
        from butlers.core_tools._media import GOAL_RUNTIME_DARK_TOOLS
        from butlers.core_tools._temporal import TEMPORAL_DARK_TOOLS

        # Registration owns this snapshot state. Some focused integration
        # seams construct a daemon without calling __init__, so initialise it
        # at the boundary instead of requiring callers to reproduce private
        # constructor internals.
        self._declared_tool_names = getattr(self, "_declared_tool_names", set())
        self._effective_tool_names = getattr(self, "_effective_tool_names", set())
        self._registered_tool_names = getattr(self, "_registered_tool_names", set())
        self._tool_registration_failures = getattr(self, "_tool_registration_failures", {})
        self._tool_module_map = getattr(self, "_tool_module_map", {})

        butler_name = self.config.name
        butler_type = self.config.type
        mcp = _ToolCallLoggingMCP(self.mcp, butler_name, module_name="core")
        _route_metrics = ButlerMetrics(butler_name=butler_name)

        # Group-aware core tool decorator — mirrors the module _tool(group) pattern.
        # When core_groups is None (default), all groups are enabled (backward compat).
        # When set, only tools in the listed groups are registered on the MCP server.
        # Read the accessor's reconciled Git authority / reasoned runtime narrowing.
        _accessor = getattr(self, "_runtime_config_accessor", None)
        if _accessor is not None and _accessor._cache is not None:
            _core_groups = _accessor._cache.core_groups
        else:
            _core_groups = self.config.runtime_seed.core_groups

        # Name-gated groups: only effective for specific butlers.
        _name_gated_groups = {
            "switchboard_routing": "switchboard",
            "switchboard_backfill": "switchboard",
        }

        # Log warnings for ineffective group inclusions
        if _core_groups is not None:
            for group in _core_groups:
                required_name = _name_gated_groups.get(group)
                if required_name and butler_name != required_name:
                    logger.warning(
                        "core_groups includes '%s' but butler_name='%s' (only effective "
                        "for '%s'); group will have no effect",
                        group,
                        butler_name,
                        required_name,
                    )

        _declared_groups = self.config.runtime_seed.core_groups
        _declared_core_names: set[str] = set()
        _effective_core_names: set[str] = set()

        def _core_tool(group: str, **tool_kwargs):
            def register(fn):
                tool_name = tool_kwargs.get("name", fn.__name__)
                if _declared_groups is None or group in _declared_groups:
                    _declared_core_names.add(tool_name)
                if _core_groups is None or group in _core_groups:
                    _effective_core_names.add(tool_name)
                    return mcp.tool(**tool_kwargs)(fn)
                return fn

            return register

        raw_plugins = getattr(self.config, "plugins", ())
        has_plugins = isinstance(raw_plugins, (list, tuple, set, frozenset)) and bool(raw_plugins)
        ctx = ToolContext(
            daemon=self,
            pool=self.db.pool,
            spawner=self.spawner,
            butler_name=butler_name,
            butler_type=butler_type,
            is_switchboard=butler_name == "switchboard" or has_plugins,
            is_messenger=butler_name == "messenger" or has_plugins,
            route_metrics=_route_metrics,
        )
        register_all_core_tools(ctx, mcp, _core_tool)
        # Dark build (RFC 0038): _finalize_tool_catalog catalogs these, then
        # hides them from today's classify-and-route sessions.
        self._goal_runtime_dark_tools = (
            GOAL_RUNTIME_DARK_TOOLS | TEMPORAL_DARK_TOOLS
        ) & mcp._registered_tool_names
        direct_names = mcp._registered_tool_names - _effective_core_names
        self._declared_tool_names.update(_declared_core_names | direct_names)
        self._effective_tool_names.update(_effective_core_names | direct_names)
        self._registered_tool_names.update(mcp._registered_tool_names)
        for tool_name in mcp._registered_tool_names:
            self._tool_module_map[tool_name] = "core"

    def _collect_tool_metadata(self) -> dict[str, ToolMeta]:
        """Merge module sensitivities with the central presentation inventory."""
        from butlers.core.tool_presentation_inventory import TOOL_PRESENTATION_BY_NAME

        sensitivities: dict[str, ToolMeta] = {}
        for mod in self._active_modules:
            try:
                declared = mod.tool_metadata()
                if declared:
                    sensitivities.update(declared)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Module '%s' tool_metadata() failed: %s", mod.name, exc)

        plugin_registry = getattr(self, "_plugin_registry", None)
        if plugin_registry is not None:
            sensitivities.update(plugin_registry.collect_tool_metadata())

        # Keep declarations for approval validation even when a focused test or
        # gated configuration omits the handler. The catalog consumes only
        # names returned by the final FastMCP registry.
        resolved: dict[str, ToolMeta] = dict(sensitivities)
        for tool_name in getattr(self, "_registered_tool_names", set()):
            sensitivity = sensitivities.get(tool_name, ToolMeta())
            actual_owner = self._tool_module_map.get(tool_name)
            if actual_owner is None:
                raise ToolCatalogError(f"registered tool has no owner: {tool_name}")
            module_classified = validate_tool_metadata(tool_name, actual_owner, sensitivity)
            presentation = TOOL_PRESENTATION_BY_NAME.get(tool_name)
            if presentation is None:
                if not module_classified:
                    resolved[tool_name] = sensitivity
                    continue
                # Configuration-specific module tools use the existing module
                # declaration channel; the actual daemon still binds authority.
                presentation = sensitivity
            if actual_owner != presentation.module_name:
                raise ToolCatalogError(
                    f"tool presentation owner mismatch for {tool_name!r}: "
                    f"registered={actual_owner!r}, declared={presentation.module_name!r}"
                )
            if module_classified:
                conflicts = {
                    "canonical_name": (sensitivity.canonical_name, presentation.canonical_name),
                    "module_name": (sensitivity.module_name, presentation.module_name),
                    "group_name": (sensitivity.group_name, presentation.group_name),
                    "namespace": (sensitivity.namespace, presentation.namespace),
                    "llm_presentable": (
                        sensitivity.llm_presentable,
                        presentation.llm_presentable,
                    ),
                    "load_posture": (sensitivity.load_posture, presentation.load_posture),
                }
                mismatches = [
                    field_name
                    for field_name, (supplied, canonical) in conflicts.items()
                    if supplied != canonical
                ]
                if mismatches:
                    raise ToolCatalogError(
                        f"tool presentation metadata conflicts with central inventory for "
                        f"{tool_name!r}: {', '.join(mismatches)}"
                    )
            try:
                approval_mode = declared_approval_mode(presentation.approval_policy)
                if presentation.approval_policy != {"mode": approval_mode}:
                    raise ToolCatalogError("declarations may supply only approval_policy.mode")
            except ToolCatalogError as exc:
                raise ToolCatalogError(
                    f"invalid approval_policy declaration for {tool_name!r}: {exc}"
                ) from exc
            resolved[tool_name] = ToolMeta(
                arg_sensitivities=dict(sensitivity.arg_sensitivities),
                canonical_name=presentation.canonical_name,
                module_name=presentation.module_name,
                group_name=presentation.group_name,
                namespace=presentation.namespace,
                llm_presentable=presentation.llm_presentable,
                load_posture=presentation.load_posture,
                **{
                    field_name: getattr(presentation, field_name)
                    for field_name in AUTHORIZATION_FIELDS
                    if field_name not in {"owner_domain", "approval_policy"}
                },
                owner_domain=self.config.name,
                approval_policy={"mode": approval_mode},
                content_params=presentation.content_params,
                resource_pair=presentation.resource_pair,
                read_stores=presentation.read_stores,
                write_stores=presentation.write_stores,
                unknown_output_source=presentation.unknown_output_source,
            )
            policy = parse_approval_config(self.config.modules.get("approvals"))
            if policy is not None:
                gate = policy.gated_tools.get(tool_name)
                resolved[tool_name].approval_policy = {
                    "mode": approval_mode,
                    "enabled": policy.enabled,
                    "configured_gate": gate is not None,
                    "expiry_hours": policy.get_effective_expiry(tool_name),
                    "risk_tier": policy.get_effective_risk_tier(tool_name).value,
                    "rule_precedence": policy.rule_precedence,
                }
                if tool_name in {
                    "calendar_create_event",
                    "calendar_update_event",
                    "calendar_delete_event",
                    "calendar_update_event_instance",
                    "calendar_delete_event_instance",
                    "drive_write_file",
                    "drive_create_folder",
                    "drive_move_file",
                } and (policy.enabled or presentation.module_name in policy.domain_producers):
                    # Descriptive configuration, never evidence of an owner
                    # decision or a generic gate for unrelated capabilities.
                    resolved[tool_name].approval_policy = {
                        **(resolved[tool_name].approval_policy or {}),
                        "domain_producer": True,
                    }
            # Explicit new declarations cannot silently contradict the inventory.
            for field_name in AUTHORIZATION_FIELDS:
                supplied = getattr(sensitivity, field_name, None)
                canonical = getattr(resolved[tool_name], field_name)
                if field_name == "approval_policy" and supplied is not None:
                    canonical = {"mode": approval_mode}
                if supplied is not None and supplied != canonical:
                    raise ToolCatalogError(
                        f"tool authorization metadata conflicts with central inventory for "
                        f"{tool_name!r}: {field_name}"
                    )
        self._resolved_tool_metadata = resolved
        return resolved

    async def _finalize_tool_catalog(self) -> ToolCatalog:
        """Publish an all-or-nothing snapshot of final post-approval definitions.

        Goal-runtime dark tools (RFC 0038 dark build) are in the snapshot with
        their declared metadata, then disabled on FastMCP: today's
        classify-and-route sessions can neither list nor call them.
        """
        dark: set[str] = set(getattr(self, "_goal_runtime_dark_tools", ()))
        server = self.mcp
        if dark and server is not None:
            server.enable(names=dark, components={"tool"})
        try:
            candidate = await build_tool_catalog(
                server,
                tool_owners=self._tool_module_map,
                tool_metadata=self._resolved_tool_metadata or self._collect_tool_metadata(),
            )
        finally:
            if dark and server is not None:
                server.disable(names=dark, components={"tool"})
        current = getattr(self, "_tool_catalog", None)
        if current is not None and current.generation_digest == candidate.generation_digest:
            return current
        self._tool_catalog = candidate
        # Republish a real definition replacement, never renew an old digest
        # against a changed registry. The role-bound owner is created only by
        # the explicitly enabled final-startup publication hook.
        publication = getattr(self, "_catalog_publication", None)
        if publication is not None:
            try:
                await publication.publish(candidate)
            except BaseException:
                await publication.retire()
                raise
        return candidate

    @property
    def tool_catalog(self) -> ToolCatalog:
        """Return the finalized generation without re-reading or mutating FastMCP."""
        if self._tool_catalog is None:
            raise RuntimeError("tool catalog has not been finalized")
        return self._tool_catalog

    def _validate_module_configs(self) -> dict[str, Any]:
        """Validate each module's raw config dict against its config_schema.

        Returns a mapping of module name to validated Pydantic model instance.
        If a module has no config_schema (returns None), the raw dict is passed
        through for backward compatibility.

        Extra fields not declared in the schema are rejected. Missing required
        fields and type mismatches produce clear error messages.

        Modules that fail validation are recorded in ``_module_statuses``
        and excluded from later startup phases (non-fatal).
        """
        validated: dict[str, Any] = {}
        # Keys consumed at the butler level (not part of module schemas)
        _BUTLER_LEVEL_KEYS = {"credentials_env", "enabled"}
        for mod in self._modules:
            raw_config = {
                k: v
                for k, v in self.config.modules.get(mod.name, {}).items()
                if k not in _BUTLER_LEVEL_KEYS
            }
            schema = mod.config_schema
            if schema is None:
                validated[mod.name] = raw_config
                continue
            # Create a strict variant that forbids extra fields, unless the
            # schema already configures its own extra handling.
            effective_schema = schema
            current_extra = schema.model_config.get("extra")
            if current_extra is None:
                effective_schema = type(
                    f"{schema.__name__}Strict",
                    (schema,),
                    {"model_config": ConfigDict(extra="forbid")},
                )
            try:
                validated[mod.name] = effective_schema.model_validate(raw_config)
            except ValidationError as exc:
                error_msg = _format_validation_error(
                    f"Config validation failed for module '{mod.name}'", exc
                )
                self._module_statuses[mod.name] = ModuleStartupStatus(
                    status="failed", phase="config", error=error_msg
                )
                logger.warning("Module '%s' disabled: %s", mod.name, error_msg)
        return validated

    async def _register_module_tools(self) -> None:
        """Register MCP tools from all loaded modules.

        Skips modules that have already been marked as failed.  Tool
        registration failures are non-fatal: the module is recorded as
        failed and skipped.

        Module tools are registered through a ``_SpanWrappingMCP`` proxy that
        automatically wraps each tool handler with a ``butler.tool.<name>``
        span carrying the ``butler.name`` attribute.
        """
        self._declared_tool_names = getattr(self, "_declared_tool_names", set())
        self._effective_tool_names = getattr(self, "_effective_tool_names", set())
        self._registered_tool_names = getattr(self, "_registered_tool_names", set())
        self._tool_registration_failures = getattr(self, "_tool_registration_failures", {})
        self._tool_module_map = getattr(self, "_tool_module_map", {})

        for mod in self._modules:
            mod_status = self._module_statuses.get(mod.name)
            if mod_status is not None and mod_status.status != "active":
                continue

            raw_plugins = getattr(self.config, "plugins", ())
            has_plugins = isinstance(raw_plugins, (list, tuple, set, frozenset)) and bool(
                raw_plugins
            )
            wrapped_mcp = _SpanWrappingMCP(
                self.mcp,
                self.config.name,
                module_name=mod.name,
                module_runtime_states=self._module_runtime_states,
                is_messenger=self.config.name == "messenger" or has_plugins,
            )
            try:
                validated_config = self._module_configs.get(mod.name)
                await mod.register_tools(
                    wrapped_mcp, validated_config, self.db, butler_name=self.config.name
                )
            except ChannelEgressOwnershipError:
                # Security guard: a non-messenger butler tried to grab channel
                # egress. Fail loud — do not silently disable and continue.
                raise
            except Exception as exc:
                error_msg = str(exc)
                self._module_statuses[mod.name] = ModuleStartupStatus(
                    status="failed", phase="tools", error=error_msg
                )
                logger.warning(
                    "Module '%s' disabled: tool registration failed: %s", mod.name, error_msg
                )
            finally:
                # Preserve partial registration evidence when a module fails
                # after installing only some of its handlers.
                for tool_name in wrapped_mcp._registered_tool_names:
                    self._tool_module_map[tool_name] = mod.name
                self._declared_tool_names.update(wrapped_mcp._declared_tool_names)
                self._effective_tool_names.update(wrapped_mcp._declared_tool_names)
                self._registered_tool_names.update(wrapped_mcp._registered_tool_names)
                self._tool_registration_failures.update(
                    {
                        tool_name: {"module_name": mod.name, "error_type": error_type}
                        for tool_name, error_type in wrapped_mcp._registration_failures.items()
                    }
                )

        # Allow modules to cross-wire after all tools are registered.
        module_map = {mod.name: mod for mod in self._modules}
        for mod in self._modules:
            try:
                mod.on_all_modules_ready(module_map)
            except Exception as exc:
                logger.warning("Module '%s' on_all_modules_ready failed: %s", mod.name, exc)

    async def _apply_approval_gates(self) -> dict[str, Any]:
        """Parse approval config and wrap gated tools with approval interception.

        Parses the ``[modules.approvals]`` section from the butler config,
        then calls ``apply_approval_gates`` to wrap tools whose names appear
        in the ``gated_tools`` configuration.

        Returns the mapping of tool_name -> original handler for gated tools.
        """
        approvals_raw = self.config.modules.get("approvals")
        approval_config = parse_approval_config(approvals_raw)

        # The approvals module also uses this map after a human manually
        # approves an action to derive its autonomy fingerprint.  Wire it
        # whenever that module is active, not only when this butler enables
        # automatic approval gates.  A disabled gate must not silently change
        # the fingerprint basis to the all-args fallback.
        approvals_module = next(
            (mod for mod in self._active_modules if mod.name == "approvals"),
            None,
        )
        tool_metadata = ButlerDaemon._collect_tool_metadata(self)
        canonical_preparers: dict[str, Any] = {}
        response_modules: list[Any] = []
        for module in self._active_modules:
            # A declared method, not a permissive mock/dynamic attribute, owns
            # this trusted startup extension. Caller JSON cannot register it.
            declared = getattr(type(module), "canonical_approval_preparers", None)
            if not callable(declared):
                continue
            prepared = module.canonical_approval_preparers()
            if set(prepared).intersection(canonical_preparers):
                raise RuntimeError("duplicate canonical approval preparer")
            canonical_preparers.update(prepared)
            if prepared:
                response_modules.append(module)
        if canonical_preparers and (
            approvals_module is None
            or approval_config is None
            or not approval_config.enabled
            or not set(canonical_preparers).issubset(approval_config.gated_tools)
            or not callable(getattr(approvals_module, "set_tool_executor", None))
        ):
            raise RuntimeError("canonical response requires its owning approval gate and executor")
        if approvals_module is not None:
            set_tool_metadata = getattr(approvals_module, "set_tool_metadata", None)
            if callable(set_tool_metadata):
                set_tool_metadata(tool_metadata)

        # The executor is required for *all* approval queues, even when no
        # automatic gates are configured.  Relationship, for example, creates
        # its own human-gated merge proposals and has an empty ``gated_tools``
        # map.  It must still dispatch an approved row through the registered
        # tool in this daemon, never through a different butler or a gate-wrapped
        # public call.
        originals: dict[str, Any] = {}
        if approvals_module is not None:
            set_policy = getattr(approvals_module, "set_approval_policy", None)
            if callable(set_policy):
                set_policy(approval_config)

            set_executor = getattr(approvals_module, "set_tool_executor", None)
            mcp = getattr(self, "mcp", None)
            butler_name = getattr(self.config, "name", "")
            # Direct approval producers bypass the normal gate wrapper, so
            # validate their declared durable commands against this daemon's
            # actual registered MCP surface before it can accept new work.
            if mcp is not None:
                from butlers.modules.approvals.command_contracts import (
                    validate_owner_command_registry,
                )

                await validate_owner_command_registry(mcp, butler_name)
            if callable(set_executor) and mcp is not None:
                aliases = _LEGACY_APPROVAL_TOOL_ALIASES.get(butler_name, {})

                async def _execute_approved_tool(
                    tool_name: str,
                    tool_args: dict[str, Any],
                    *,
                    _originals: dict[str, Any] = originals,
                    _aliases: dict[str, str] = aliases,
                    _mcp: Any = mcp,
                ) -> Any:
                    """Run a registered tool outside the approval gate.

                    Gated tools use their captured pre-gate handler. Ungated
                    approval producers resolve the tool from this daemon's MCP
                    registry. Legacy aliases are deliberately scoped to the
                    owning relationship runtime and never mutate the stored
                    action name.
                    """
                    if tool_name == "notify":
                        # notify() would re-check the recipient and re-park the
                        # approved call; send its stored envelope instead, with
                        # this daemon's single-use proof when the cohost has one.
                        from butlers.modules.approvals.approved_notify import (
                            deliver_approved_notify,
                        )

                        return await deliver_approved_notify(self, tool_args)
                    executable_name = _aliases.get(tool_name, tool_name)
                    original_fn = _originals.get(executable_name) or _originals.get(tool_name)
                    if original_fn is None:
                        tool_obj = await _resolve_mcp_tool(_mcp, executable_name)
                        if tool_obj is None:
                            raise RuntimeError(
                                f"No registered handler for approved tool: {executable_name}"
                            )
                        original_fn = getattr(tool_obj, "fn", None)
                        if not callable(original_fn):
                            raise RuntimeError(
                                f"Registered handler is unavailable for approved tool: "
                                f"{executable_name}"
                            )

                    # Under domain verification enforcement, execute_approved_action
                    # binds an in-process approved_replay VerifiedLineage scoped to
                    # this capability and task (RFC 0038 D7, bu-m1u7zy.22).
                    raw_result = original_fn(**tool_args)
                    if inspect.isawaitable(raw_result):
                        raw_result = await raw_result
                    if isinstance(raw_result, dict):
                        if raw_result.get("error"):
                            raise RuntimeError(str(raw_result["error"]))
                        if raw_result.get("success") is False:
                            raise RuntimeError("tool reported unsuccessful execution")
                    return raw_result

                _execute_approved_tool.resolve_tool_name = (  # type: ignore[attr-defined]
                    lambda name, _aliases=aliases: _aliases.get(name, name)
                )
                set_executor(_execute_approved_tool)
                # A module that defers its own approved steps re-runs them through the same
                # retry the dashboard uses; it can never approve, only re-run an approved card.
                execute_card = getattr(approvals_module, "execute_approved_card", None)
                if callable(execute_card):
                    for peer in self._active_modules:
                        wire = getattr(peer, "set_approved_card_executor", None)
                        if callable(wire):
                            wire(execute_card)

        # Fail closed before any gate wrapping happens: reject startup if the
        # approval config names a tool no module registered, or (when modules
        # declare arg_sensitivities={"_write": True}) leaves a chat-reachable
        # write tool ungated. All module tools are already registered on
        # self.mcp by this point (lifecycle.py registers modules before
        # calling this method). Only butlers with approvals enabled pay for
        # listing the registered tool set, and this runs after the direct
        # owner-command registry check above so that check's more specific
        # handler-drift diagnostics surface first.
        if approval_config is not None and approval_config.enabled:
            registered_tools = {tool.name for tool in await self.mcp.list_tools()}
            validate_approval_config(approval_config, registered_tools, tool_metadata)

        if approval_config is None or not approval_config.enabled:
            return originals

        pool = self.db.pool

        decision_memory_writer = None
        if approvals_module is not None:
            get_decision_memory_writer = getattr(
                approvals_module, "get_decision_memory_writer", None
            )
            if callable(get_decision_memory_writer):
                decision_memory_writer = get_decision_memory_writer()

        # Cached once and reused by every PENDING park path on this daemon
        # (see the field docstring on __init__), not just the gate wrapper.
        self._approval_push_runtime = self._build_approval_push_runtime()
        if self._approval_push_runtime is not None:
            await self._warn_if_approval_callback_secret_missing()

        wrapped_originals = await apply_approval_gates(
            self.mcp,
            approval_config,
            pool,
            self.config.name,
            tool_metadata=tool_metadata,
            decision_memory_writer=decision_memory_writer,
            approval_push_runtime=self._approval_push_runtime,
            **({"canonical_preparers": canonical_preparers} if canonical_preparers else {}),
        )
        # Keep the executor closure wired above, but make its captured mapping
        # available once gate wrapping has saved the original handlers.
        originals.update(wrapped_originals)
        if not set(canonical_preparers).issubset(wrapped_originals):
            raise RuntimeError("canonical response handler was not gated")
        for module in response_modules:
            module.set_response_approval_ready(True)

        if originals:
            logger.info(
                "Applied approval gates to %d tool(s): %s",
                len(originals),
                ", ".join(sorted(originals.keys())),
            )

        return originals

    def _build_approval_push_runtime(self) -> Any | None:
        """Build the deterministic park → Switchboard delivery boundary.

        Approval pushes originate at the daemon gate rather than a model-facing
        ``notify()`` tool.  The resulting control-plane envelope still travels
        through Switchboard and Messenger, preserving their delivery logging and
        owner-channel validation while deliberately avoiding the insight broker.
        """
        from butlers.modules.approvals.notifications import ApprovalPushRuntime

        pool = self.db.pool if self.db is not None else None
        if pool is None or self._credential_store is None:
            logger.warning(
                "Approval push runtime unavailable; parked actions will remain dashboard-only "
                "(butler=%s)",
                self.config.name,
            )
            return None

        async def _resolve_owner_recipient() -> str | None:
            return await self._resolve_default_notify_recipient(
                channel="telegram",
                intent="send",
                recipient=None,
            )

        async def _dispatch(envelope: dict[str, Any]) -> None:
            deliver_args = {
                "source_butler": self.config.name,
                "notify_request": envelope,
            }
            client = self.switchboard_client
            if client is None:
                if self.config.name != "switchboard":
                    raise RuntimeError(
                        "Switchboard client not connected; cannot deliver approval request"
                    )
                from butlers.tools.switchboard.notification.deliver import (
                    deliver as switchboard_deliver,
                )

                result = await switchboard_deliver(
                    pool,
                    source_butler=self.config.name,
                    notify_request=envelope,
                )
                if result.get("status") == "failed":
                    raise RuntimeError(
                        "Approval request delivery failed: "
                        f"{result.get('error') or 'unknown error'}"
                    )
                return

            result = await asyncio.wait_for(
                client.call_tool("deliver", deliver_args),
                timeout=_background._DEFERRED_NOTIFY_TIMEOUT_S,
            )
            if result.is_error:
                error_text = str(result.content[0].text) if result.content else "Unknown error"
                raise RuntimeError(f"Approval request delivery failed: {error_text}")
            if isinstance(result.data, dict) and result.data.get("status") == "failed":
                error_text = str(result.data.get("error") or "Unknown error")
                raise RuntimeError(f"Approval request delivery failed: {error_text}")

        return ApprovalPushRuntime(
            dispatch=_dispatch,
            resolve_owner_recipient=_resolve_owner_recipient,
            credential_store=self._credential_store,
        )

    async def _warn_if_approval_callback_secret_missing(self) -> None:
        """Log loudly, once at startup, when APPROVAL_CALLBACK_SECRET is unresolvable.

        Durable delivery needs this Tier 1 secret to sign single-action callbacks.
        Report missing configuration at startup without enabling admission or
        worker startup. This never raises: unavailable callbacks must not take
        the daemon down, and the dashboard review door remains available.
        """
        if self._credential_store is None:
            return
        from butlers.core.approval_callbacks import APPROVAL_CALLBACK_SECRET_KEY

        try:
            secret = await self._credential_store.resolve(
                APPROVAL_CALLBACK_SECRET_KEY, env_fallback=False
            )
        except Exception:  # noqa: BLE001 - a probe failure must not block startup
            logger.warning(
                "Could not probe %s at startup (butler=%s)",
                APPROVAL_CALLBACK_SECRET_KEY,
                self.config.name,
                exc_info=True,
            )
            return

        if not secret:
            logger.error(
                "DEGRADED: %s is not provisioned (butler=%s). Every approval push will "
                "resolve 'failed' before dispatch -- parked actions will NOT reach the "
                "owner via Telegram until this secret is provisioned. Dashboard review "
                "remains the only reachable decision path; see ApprovalMetrics."
                "callback_secret_configured for the same signal on the dashboard.",
                APPROVAL_CALLBACK_SECRET_KEY,
                self.config.name,
            )

    def _wire_calendar_approval_enqueuer(self) -> None:
        """Wire calendar and Drive domain gates to their owning approval queue.

        Enabling this callback does not install unrelated tool gates or grant
        standing rules. Both consumers retain exact stored-call replay checks.
        """
        approvals_raw = self.config.modules.get("approvals")
        approval_config = parse_approval_config(approvals_raw)
        if approval_config is None:
            return
        approvals = next((m for m in self._active_modules if m.name == "approvals"), None)
        if (
            approvals is None
            or not callable(getattr(approvals, "_tool_executor", None))
            or getattr(self.db, "pool", None) is None
        ):
            return

        setters = [
            getattr(mod, "set_approval_enqueuer", None)
            for mod in self._active_modules
            if mod.name in {"calendar", "google_drive"}
            and (approval_config.enabled or mod.name in approval_config.domain_producers)
            and callable(getattr(mod, "set_approval_enqueuer", None))
        ]
        if not setters:
            return

        pool = self.db.pool
        expiry_hours = approval_config.default_expiry_hours
        approval_push_runtime = self._approval_push_runtime
        origin_butler = self.config.name

        async def _enqueue_overlap_action(
            tool_name: str,
            tool_args: dict[str, Any],
            agent_summary: str,
        ) -> str:
            """Park the owning domain's exact requested call without delivery here."""
            import uuid as _uuid
            from datetime import UTC as _UTC
            from datetime import datetime as _dt
            from datetime import timedelta as _td

            from butlers.modules.approvals.events import (
                ApprovalEventType,
                record_approval_event,
            )
            from butlers.modules.approvals.park import park_pending_action

            action_id = _uuid.uuid4()
            now = _dt.now(_UTC)
            expires_at = now + _td(hours=expiry_hours)

            # Bind the sanitized dict directly (no json.dumps, no ::jsonb cast):
            # every asyncpg pool here registers register_jsonb_codec() (db.py),
            # whose encoder already calls json.dumps() once. Passing a
            # pre-serialized string double-encodes it into a jsonb-typed STRING
            # instead of an OBJECT (bu-cymc4/bu-bstqu; mirrors gate.py's fix).
            safe_tool_args = json.loads(json.dumps(tool_args, default=str))

            # Atomic action + delivery-intent admission; provider delivery is
            # intentionally outside this calendar callback.
            await park_pending_action(
                pool,
                action_id=action_id,
                tool_name=tool_name,
                tool_args=safe_tool_args,
                agent_summary=agent_summary,
                requested_at=now,
                expires_at=expires_at,
                session_id=get_current_runtime_session_id(),
                origin_butler=origin_butler,
                approval_push_runtime=approval_push_runtime,
            )
            await record_approval_event(
                pool,
                ApprovalEventType.ACTION_QUEUED,
                actor=(
                    "system:calendar_overlap_gate"
                    if tool_name.startswith("calendar_")
                    else "system:drive_party_gate"
                ),
                action_id=action_id,
                reason=(
                    "calendar overlap override requires approval"
                    if tool_name.startswith("calendar_")
                    else "Drive destination audience requires approval"
                ),
                metadata={"tool_name": tool_name},
                occurred_at=now,
            )

            logger.info(
                "Calendar overlap override enqueued for approval (action=%s, tool=%s)",
                action_id,
                tool_name,
            )
            return str(action_id)

        for set_enqueuer in setters:
            if callable(set_enqueuer):
                set_enqueuer(_enqueue_overlap_action)
        logger.info("Wired calendar overlap-approval enqueuer via approvals module")

    def _wire_module_runtime(self) -> None:
        """Wire spawner and switchboard_client into modules that define wire_runtime().

        Called after ``_connect_switchboard()`` (step 11b) and
        ``_register_module_tools()`` (step 13) so that both the spawner and the
        switchboard client are already set when the modules receive their
        runtime references.

        Modules that do not define ``wire_runtime`` are silently skipped.
        Failures are non-fatal: a warning is logged and startup continues so
        that one misconfigured module cannot prevent the butler from serving.

        The repo root is located by walking up from ``config_dir`` until a
        ``pyproject.toml`` marker is found.  This handles both the standard
        ``roster/<butler-name>/`` layout and arbitrary config directories passed
        in tests or custom deployments.  Falls back to ``config_dir.parent``
        if no marker is found.
        """
        if self.spawner is None:
            logger.debug("_wire_module_runtime: spawner not yet set — skipping")
            return

        # Register the daemon's spawner in the core hook so QaModule can
        # retrieve it at dispatch time without holding a
        # direct reference on their __init__ (Vision Rule 2).
        from butlers.core.spawn_hooks import register_spawner

        register_spawner(self.spawner)

        # Walk up from config_dir to find the repo root (marked by pyproject.toml).
        _candidate = self.config_dir.resolve()
        repo_root = _candidate.parent  # fallback: one level up
        for _parent in [_candidate, *_candidate.parents]:
            if (_parent / "pyproject.toml").exists():
                repo_root = _parent
                break

        for mod in self._active_modules:
            wire_fn = getattr(mod, "wire_runtime", None)
            if wire_fn is None or not callable(wire_fn):
                continue
            try:
                client = self.switchboard_client
                wire_kwargs: dict[str, Any] = {"switchboard_client": client}
                if "switchboard_client_getter" in inspect.signature(wire_fn).parameters:
                    # Late-bound: the heartbeat loop replaces the attribute on reconnect.
                    wire_kwargs["switchboard_client_getter"] = lambda: self.switchboard_client
                wire_fn(self.spawner, repo_root, **wire_kwargs)
                logger.debug(
                    "Wired runtime into module '%s' (switchboard_client=%s)",
                    mod.name,
                    "connected" if self.switchboard_client is not None else "None",
                )
            except Exception:
                logger.warning("Module '%s' wire_runtime() failed", mod.name, exc_info=True)

    async def shutdown(self) -> None:
        """Graceful shutdown.

        1. Stop MCP server
        2. Stop durable buffer (drain queue, cancel workers)
        2b. Cancel in-flight route_inbox background tasks
        2c. Cancel internal scheduler loop (wait for in-progress tick() to finish)
        3. Stop accepting new triggers and drain in-flight runtime sessions
        4. Cancel switchboard heartbeat
        5. Close Switchboard MCP client
        6. Module on_shutdown in reverse topological order
        7. Close DB pool

        The implementation lives in :mod:`butlers.lifecycle` to keep this file
        focused on class structure.  See :func:`butlers.lifecycle.run_shutdown`
        for the full step-by-step documentation.
        """
        from butlers.lifecycle import run_shutdown

        await run_shutdown(self)

    async def _build_credential_store(self, local_pool: asyncpg.Pool) -> CredentialStore:
        """Build local/fallback resolution plus an explicit global authority.

        ``cli-auth/codex`` must receive ``system_global_pool`` even in a flat
        topology where it is the same object as ``local_pool``.  A missing
        global pool is intentionally represented as absent rather than being
        inferred from the local credential scope.
        """
        fallback_pools: list[asyncpg.Pool] = []
        schema_topology = bool(self.config.db_schema)
        configured_shared_db_name = shared_db_name_from_env()
        shared_db_name = configured_shared_db_name
        shared_db_schema: str | None = None
        if schema_topology:
            shared_db_name = self.config.db_name
            shared_db_schema = "public"
            if (
                os.environ.get("BUTLER_SHARED_DB_NAME") is not None
                and configured_shared_db_name != shared_db_name
            ):
                logger.warning(
                    "Using transitional BUTLER_SHARED_DB_NAME=%s override in one-db mode; "
                    "expected %s",
                    configured_shared_db_name,
                    shared_db_name,
                )
                shared_db_name = configured_shared_db_name

        shared_pool: asyncpg.Pool | None = None

        if schema_topology:
            # Runtime pools must hold a verified role, so a same-database shared
            # pool reads ``public`` credentials under this butler's own role.
            owner_delegates = isinstance(self.db, Database) and self.db.db_name == shared_db_name
            if owner_delegates:
                shared_db = self.db.for_owned_schema(shared_db_schema)
            else:
                shared_db = Database.from_env(shared_db_name)
                shared_db.set_schema(shared_db_schema)
            if shared_db is self.db:
                # Test harnesses may patch Database.from_env to always return the
                # main DB object. Treat that as local-only mode.
                shared_pool = local_pool
            else:
                try:
                    if not owner_delegates:
                        await shared_db.provision()
                    shared_pool = await shared_db.connect()
                    await ensure_secrets_schema(shared_pool)
                    self._shared_credentials_db = shared_db
                except Exception:
                    logger.warning(
                        "Shared credential DB unavailable (db=%s, schema=%s); "
                        "Codex system-global authority is unavailable",
                        shared_db_name,
                        shared_db_schema,
                    )
                    await shared_db.close()
                    shared_pool = None
        elif self.db is not None and self.db.db_name == shared_db_name:
            shared_pool = local_pool
        else:
            shared_db = Database.from_env(shared_db_name)
            if shared_db is self.db:
                # Test harnesses may patch Database.from_env to always return the
                # main DB object. Treat that as local-only mode.
                shared_pool = local_pool
            else:
                try:
                    await shared_db.provision()
                    shared_pool = await shared_db.connect()
                    await ensure_secrets_schema(shared_pool)
                    self._shared_credentials_db = shared_db
                except Exception:
                    logger.warning(
                        "Shared credential DB unavailable (db=%s); "
                        "Codex system-global authority is unavailable",
                        shared_db_name,
                    )
                    await shared_db.close()
                    shared_pool = None

        if shared_pool is not None and shared_pool is not local_pool:
            fallback_pools.append(shared_pool)

        return CredentialStore(
            local_pool,
            fallback_pools=fallback_pools,
            system_global_pool=shared_pool,
        )

    @staticmethod
    def _validate_dashboard_read_arguments(tool_name: str, arguments: dict[str, Any]) -> None:
        """Validate remote read arguments against the provider's plugin declarations.

        Capture signatures using the same registration path as Concierge. This
        declares no endpoint and executes no handler; remote availability remains
        the routed MCP call's responsibility. Core tools consume only this callback.
        """
        import inspect
        from typing import get_type_hints

        from pydantic import TypeAdapter

        from butlers.modules.dashboard_read.tools import register_tools

        handlers: dict[str, Any] = {}

        class ReadRegistry:
            def tool(self):
                def capture(fn):
                    handlers[fn.__name__] = fn
                    return fn

                return capture

        register_tools(ReadRegistry(), None)
        handler = handlers[tool_name]
        bound = inspect.signature(handler).bind(**arguments)
        hints = get_type_hints(handler)
        for name, value in bound.arguments.items():
            TypeAdapter(hints[name]).validate_python(value, strict=True)
