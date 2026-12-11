"""MCP client manager and butler discovery dependencies for the dashboard API.

Provides:
- ``MCPClientManager``: lazy FastMCP client connections to running butler daemons
  with graceful unreachable handling and connection caching.
- ``discover_butlers()``: scans the roster directory to find all configured butlers.
- FastAPI dependency functions for injecting the manager and butler configs
  into route handlers.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import mcp.types
from fastapi import Depends
from fastmcp.exceptions import ToolError

from butlers.mcp_liveness import LivenessClient as MCPClient

if TYPE_CHECKING:
    pass

from butlers.api.db import DatabaseManager
from butlers.config import ConfigError, load_config
from butlers.core.pricing import PricingConfig, load_pricing
from butlers.credential_store import (
    ensure_secrets_schema,
    shared_db_name_from_env,
)
from butlers.db import Database, database_name_from_env, db_params_from_env

logger = logging.getLogger(__name__)

# Default roster location relative to the repository root.
_DEFAULT_ROSTER_DIR = Path(__file__).resolve().parents[3] / "roster"
_MCP_CLIENT_CLOSE_TIMEOUT_S = 5.0

# These optional relation families drive the dashboard's graceful fan-out
# surfaces.  Capture their presence once startup has finished wiring each
# schema so a later UndefinedTableError is never mistaken for a deliberately
# uninstalled module. Memory relations may be privately owned in a schema
# distinct from a butler's domain tables, so snapshot them separately.
_OPTIONAL_DOMAIN_RELATIONS_TO_SNAPSHOT = ("butler_secrets",)
_OPTIONAL_MEMORY_RELATIONS_TO_SNAPSHOT = (
    "episodes",
    "facts",
    "rules",
    "memory_links",
    "episode_tombstones",
)


@dataclass(frozen=True)
class ButlerConnectionInfo:
    """Lightweight record of a butler's identity and MCP connection details."""

    name: str
    port: int
    description: str | None = None
    db_name: str | None = None
    db_schema: str | None = None
    modules: frozenset[str] = field(default_factory=frozenset)
    type: str = "butler"  # "butler" or "staffer"
    memory_schema: str | None = None
    # Registration liveness TTL from ``[butler.runtime_seed]``; deployment
    # readiness derives its sustained window from the roster's longest one.
    liveness_ttl_seconds: int | None = None
    plugins: tuple[str, ...] = ()

    @property
    def sse_url(self) -> str:
        """SSE endpoint URL for this butler's MCP server.

        BUTLERS_HOST names the domain container. SWITCHBOARD_MCP_URL selects
        the separate control service when that topology is enabled.
        """
        from butlers.core.mcp_urls import resolve_cross_container_mcp_url

        return resolve_cross_container_mcp_url(f"http://localhost:{self.port}/sse")


class ButlerNotFoundError(KeyError):
    """Raised when a butler name is not found in the registry.

    Subclasses ``KeyError`` for backward compatibility with code that catches
    ``KeyError`` for butler-lookup failures, but is distinct from raw
    ``KeyError`` so that the API middleware can return a targeted 404 response
    instead of masking unrelated dict-access bugs as routing errors.
    """

    def __init__(self, butler_name: str) -> None:
        self.butler_name = butler_name
        super().__init__(butler_name)

    def __str__(self) -> str:
        return f"Butler not found: {self.butler_name!r}"


class ButlerUnreachableError(Exception):
    """Raised when a butler MCP server cannot be reached."""

    def __init__(self, butler_name: str, cause: Exception | None = None) -> None:
        self.butler_name = butler_name
        self.cause = cause
        msg = f"Butler '{butler_name}' is unreachable"
        if cause:
            msg += f": {cause}"
        super().__init__(msg)


class DashboardButlerClient(MCPClient):
    """The dashboard's client for one butler; every tool call passes here.

    RFC 0038 D7: with ``BUTLERS_SERVICE_PLANE_AUTH`` on, a call to a
    model-reachable tool (declared presentable, or undeclared) is carried by
    Switchboard's service listener under a signed service-call capability,
    never sent to the butler directly. A service-only tool stays direct. One
    exception is classified: ``schedule_create`` carrying exactly the
    owner-creation claim stays direct, because the target verifies and
    consumes that single-use owner capability in its own transaction.

    The override sits on ``call_tool_mcp``, which ``call_tool`` itself calls,
    so FastMCP's result parsing --- ``ToolError`` on ``isError``, structured
    data --- runs the same on both paths. ``tests/contracts/
    test_dashboard_tool_call_inventory.py`` holds every dashboard call site to
    this client and classifies each one.

    The carrier is handed in, never imported here: this module sits inside
    the relationship Finder's no-LLM import walk, and the signed-call client
    reaches the runtime graph. The app wires
    ``butlers.api.control_plane_carrier.carry_via_control_plane`` at startup;
    without a carrier a call that must be carried fails closed as unreachable,
    and never falls back to the direct path.
    """

    def __init__(
        self,
        *args: Any,
        butler_name: str,
        carrier: ControlPlaneCarrier | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.butler_name = butler_name
        self._carrier = carrier

    async def call_tool_mcp(
        self,
        name: str,
        arguments: dict[str, Any],
        progress_handler: Any | None = None,
        # FastMCP's own signature, overridden as is.
        timeout: datetime.timedelta | float | int | None = None,  # noqa: ASYNC109
        meta: dict[str, Any] | None = None,
    ) -> mcp.types.CallToolResult:
        if not control_plane_carries(name, meta):
            if self.butler_name == "health":
                from butlers.core.service_plane.health_peer import (
                    MEDICATION_SERVICE_TOOL,
                    call_dashboard_health_service,
                )

                url = getattr(self.transport, "url", None)
                if name == MEDICATION_SERVICE_TOOL and url is not None:
                    protected = await call_dashboard_health_service(
                        str(url), arguments, progress_handler, timeout, meta
                    )
                    if protected is not None:
                        return protected
            return await super().call_tool_mcp(name, arguments, progress_handler, timeout, meta)
        if meta:
            raise ToolError("the control plane carries no request meta")
        if self._carrier is None:
            raise ButlerUnreachableError(
                self.butler_name, cause=RuntimeError("no control-plane carrier is wired")
            )
        return await self._carrier(self.butler_name, name, arguments, timeout)


#: Carries one dashboard tool call through Switchboard: ``(butler, tool,
#: arguments, timeout)``. Raises ``ButlerUnreachableError`` when it cannot.
ControlPlaneCarrier = Callable[
    [str, str, dict[str, Any], datetime.timedelta | float | int | None],
    Awaitable[mcp.types.CallToolResult],
]


def control_plane_carries(tool: str, meta: dict[str, Any] | None = None) -> bool:
    """Whether a dashboard call to *tool* goes through the control plane now."""
    from butlers.core.owner_creation_claim import META_KEY
    from butlers.core.service_plane.dashboard_call import routes_through_control_plane
    from butlers.core.service_plane.switch import service_plane_auth_enabled

    if not service_plane_auth_enabled() or not routes_through_control_plane(tool):
        return False
    owner_creation = tool == "schedule_create" and meta is not None and set(meta) == {META_KEY}
    return not owner_creation


def is_tool_absent_error(exc: BaseException) -> bool:
    """Return True if *exc* means the target butler never registered this tool.

    ``fastmcp.Client.call_tool`` raises ``ToolError`` with message
    ``"Unknown tool: '<name>'"`` when the butler's ``FastMCP`` instance has no
    tool of that name. Core tools are gated by a butler's ``core_groups`` -- the
    ``_core_tool(group)`` no-op decorator in ``daemon.py`` leaves a tool
    unregistered when its group is not enabled -- so a dashboard proxy call to a
    structurally-absent core tool surfaces here rather than as a transport
    failure. Concrete cases in the API layer: ``state_set`` / ``state_delete``
    on ``switchboard`` (omits the ``state`` group) and ``module.set_enabled`` /
    ``module.states`` on ``finance`` / ``relationship`` (omit ``module_mgmt``).

    This is a client-visible *configuration* state, not a transient fault, so
    write proxies should render it as ``409`` and read/fan-out proxies as a
    graceful degraded payload -- never a ``500``. Any *other* ``ToolError`` (a
    tool that IS registered but raised for its own reason) is a genuine failure
    and must still surface as a ``5xx``; callers must re-raise it. The spend
    router has its own staffer-specific absence classification; this helper is
    separate. ``memory.py::_is_missing_memory_schema_error`` applies the same
    classify-before-flagging principle for its own domain.
    """
    return isinstance(exc, ToolError) and str(exc).startswith("Unknown tool:")


class MCPClientManager:
    """Manages lazy FastMCP client connections to running butler MCP servers.

    Clients are created on first access and cached for reuse. If a butler's
    MCP server is unreachable, the manager raises ``ButlerUnreachableError``
    with clear diagnostics.

    Usage::

        mgr = MCPClientManager()
        mgr.register("switchboard", ButlerConnectionInfo("switchboard", 41100))
        client = await mgr.get_client("switchboard")
        tools = await client.list_tools()
        await mgr.close()
    """

    def __init__(self, *, carrier: ControlPlaneCarrier | None = None) -> None:
        self._registry: dict[str, ButlerConnectionInfo] = {}
        self._clients: dict[str, MCPClient] = {}
        self._carrier = carrier

    def register(self, butler_name: str, info: ButlerConnectionInfo) -> None:
        """Register a butler's connection info.

        Parameters
        ----------
        butler_name:
            The butler's name (used as lookup key).
        info:
            Connection details for the butler.
        """
        if butler_name in self._registry:
            logger.warning("Butler %s already registered; overwriting", butler_name)
        self._registry[butler_name] = info
        logger.debug("Registered butler: %s at port %d", butler_name, info.port)

    @property
    def butler_names(self) -> list[str]:
        """Return list of all registered butler names."""
        return list(self._registry.keys())

    def get_connection_info(self, butler_name: str) -> ButlerConnectionInfo | None:
        """Return connection info for a butler, or None if not registered."""
        return self._registry.get(butler_name)

    async def get_client(self, butler_name: str) -> MCPClient:
        """Get a connected MCP client for the given butler.

        Creates and connects a new client on first call, then caches it.
        If the butler is not registered or the connection fails, raises
        ``ButlerUnreachableError``.

        Parameters
        ----------
        butler_name:
            Name of the butler to connect to.

        Returns
        -------
        MCPClient
            A connected FastMCP client.

        Raises
        ------
        ButlerUnreachableError
            If the butler is not registered or connection fails.
        """
        # Return cached client if still connected
        if butler_name in self._clients:
            client = self._clients[butler_name]
            if client.is_connected():
                return client
            # Client exists but disconnected — clean it up
            logger.info("Client for %s disconnected; reconnecting", butler_name)
            await self._close_client(butler_name)

        info = self._registry.get(butler_name)
        if info is None:
            raise ButlerUnreachableError(
                butler_name,
                cause=KeyError(f"Butler '{butler_name}' is not registered"),
            )

        try:
            client = DashboardButlerClient(
                info.sse_url,
                name=f"dashboard-{butler_name}",
                butler_name=butler_name,
                carrier=self._carrier,
            )
            await client.__aenter__()
            self._clients[butler_name] = client
            logger.info("Connected to butler %s at %s", butler_name, info.sse_url)
            return client
        except Exception as exc:
            raise ButlerUnreachableError(butler_name, cause=exc) from exc

    async def _close_client(
        self, butler_name: str, *, expected_client: MCPClient | None = None
    ) -> None:
        """Close a single client connection."""
        # Compare and remove without an intervening await: a failed request
        # must never evict a healthy replacement installed by another request.
        if expected_client is not None and self._clients.get(butler_name) is not expected_client:
            return
        client = self._clients.pop(butler_name, None)
        if client is not None:
            try:
                await asyncio.wait_for(
                    client.__aexit__(None, None, None), timeout=_MCP_CLIENT_CLOSE_TIMEOUT_S
                )
                logger.debug("Closed client for butler: %s", butler_name)
            except Exception as exc:
                logger.warning(
                    "Error closing client for butler %s (%s)", butler_name, type(exc).__name__
                )

    async def invalidate_client(
        self, butler_name: str, *, expected_client: MCPClient | None = None
    ) -> None:
        """Evict a cached client, optionally only the one a failed request observed."""
        await self._close_client(butler_name, expected_client=expected_client)

    async def close(self) -> None:
        """Close all managed client connections."""
        names = list(self._clients.keys())
        for name in names:
            await self._close_client(name)
        logger.info("MCPClientManager closed (%d clients)", len(names))


@dataclass(frozen=True)
class DiscoveryDiagnostics:
    """What one roster discovery pass saw, beyond the configs it loaded.

    ``directories`` holds every roster subdirectory name, including ones skipped
    for lacking ``butler.toml``; ``failed`` holds directories whose config did not
    parse, or whose ``butler.name`` differs from the directory name. A retirement signal
    needs a found roster and zero failures.
    """

    roster_found: bool = False
    directories: frozenset[str] = frozenset()
    failed: frozenset[str] = frozenset()

    @property
    def clean(self) -> bool:
        return self.roster_found and not self.failed

    def is_retired(self, name: str) -> bool:
        """True only when this clean pass found no ``roster/<name>/`` directory."""
        return self.clean and name not in self.directories


def discover_butlers(
    roster_dir: Path | None = None,
) -> list[ButlerConnectionInfo]:
    """Scan the roster directory and return connection info for all configured butlers.

    Each subdirectory of ``roster_dir`` containing a ``butler.toml`` is loaded
    via the existing config loader. Directories that fail to parse are logged
    as warnings and skipped.

    Parameters
    ----------
    roster_dir:
        Path to the roster directory. Defaults to ``<repo>/roster/``.

    Returns
    -------
    list[ButlerConnectionInfo]
        Sorted by butler name for deterministic ordering.
    """
    return discover_butlers_with_diagnostics(roster_dir)[0]


def discover_butlers_with_diagnostics(
    roster_dir: Path | None = None,
) -> tuple[list[ButlerConnectionInfo], DiscoveryDiagnostics]:
    """Like :func:`discover_butlers`, also reporting what the pass saw."""
    if roster_dir is None:
        roster_dir = _DEFAULT_ROSTER_DIR

    if not roster_dir.is_dir():
        logger.warning("Roster directory not found: %s", roster_dir)
        return [], DiscoveryDiagnostics()

    butlers: list[ButlerConnectionInfo] = []
    directories: set[str] = set()
    failed: set[str] = set()

    for entry in sorted(roster_dir.iterdir()):
        if not entry.is_dir():
            continue
        directories.add(entry.name)
        toml_path = entry / "butler.toml"
        if not toml_path.exists():
            continue

        try:
            config = load_config(entry)
            memory_schema = config.modules.get("memory", {}).get("memory_schema")
            if config.name != entry.name:
                # The retirement signal keys on the roster directory name while legacy
                # liveness episodes key on ``butler.name``. A mismatch could make a live
                # butler read as retired or block a real retirement, so it fails closed:
                # recording it as failed disables retirement fleet-wide until it is fixed.
                failed.add(entry.name)
                logger.warning(
                    "Butler name %r does not match its roster directory %r; "
                    "retirement is disabled until they match",
                    config.name,
                    entry.name,
                )
            butlers.append(
                ButlerConnectionInfo(
                    name=config.name,
                    port=config.port,
                    description=config.description,
                    db_name=config.db_name or None,
                    db_schema=config.db_schema or None,
                    memory_schema=memory_schema,
                    modules=frozenset(config.modules.keys()),
                    type=config.type.value,
                    liveness_ttl_seconds=config.runtime_seed.liveness_ttl_seconds,
                    plugins=tuple(config.plugins),
                )
            )
        except ConfigError as exc:
            failed.add(entry.name)
            logger.warning("Skipping butler in %s: %s", entry.name, exc)

    logger.info("Discovered %d butler(s) from %s", len(butlers), roster_dir)
    return butlers, DiscoveryDiagnostics(
        roster_found=True, directories=frozenset(directories), failed=frozenset(failed)
    )


# ---------------------------------------------------------------------------
# Module-level singleton for FastAPI dependency injection
#
# TEST-ISOLATION REQUIREMENT (enforced, see bu-ci857 / bu-0iq18):
# These singletons are module-global state shared across tests that run in the
# same Python process (xdist workers). Any test that mutates them MUST restore
# them on teardown. The correct pattern is:
#
#   monkeypatch.setattr(deps_module, "_singleton_name", <new_value>)
#
# pytest then auto-restores the original value after the test, even on failure.
# Do NOT use manual ``try/finally`` restores or bare assignment — they are
# fragile under exceptions and miss xdist worker-lifetime isolation.
#
# Current mutation sites:
#   - _db_manager: tests/api/test_utilities.py (monkeypatch ✓, hardened bu-ci857)
#   - _pricing_config: tests/api/test_pricing.py (monkeypatch ✓, hardened bu-0iq18)
#   - _mcp_manager, _butler_configs: never mutated directly — tests use
#     app.dependency_overrides[get_mcp_manager/get_butler_configs] instead ✓
# ---------------------------------------------------------------------------

_mcp_manager: MCPClientManager | None = None
_butler_configs: list[ButlerConnectionInfo] | None = None
_discovery_diagnostics: DiscoveryDiagnostics = DiscoveryDiagnostics()


def get_discovery_diagnostics() -> DiscoveryDiagnostics:
    """Diagnostics of the startup discovery pass (empty, so never clean, before init)."""
    return _discovery_diagnostics


def init_dependencies(
    roster_dir: Path | None = None,
    *,
    carrier: ControlPlaneCarrier | None = None,
) -> tuple[MCPClientManager, list[ButlerConnectionInfo]]:
    """Initialize the module-level singletons.

    Called once during app startup (in the lifespan handler). Discovers
    butlers from the roster and pre-registers them in the MCP client manager.
    *carrier* carries model-reachable calls through Switchboard (RFC 0038 D7;
    see :class:`DashboardButlerClient`).

    Returns the manager and config list for use in the lifespan handler.
    """
    global _mcp_manager, _butler_configs, _discovery_diagnostics  # noqa: PLW0603

    configs, _discovery_diagnostics = discover_butlers_with_diagnostics(roster_dir)
    manager = MCPClientManager(carrier=carrier)

    for info in configs:
        manager.register(info.name, info)

    _mcp_manager = manager
    _butler_configs = configs
    return manager, configs


async def shutdown_dependencies() -> None:
    """Clean up module-level singletons. Called during app shutdown."""
    global _mcp_manager, _butler_configs  # noqa: PLW0603

    if _mcp_manager is not None:
        await _mcp_manager.close()
        _mcp_manager = None
    _butler_configs = None


def get_mcp_manager() -> MCPClientManager:
    """FastAPI dependency: provides the MCPClientManager singleton.

    Usage::

        @router.get("/butlers/{name}/tools")
        async def butler_tools(mgr: MCPClientManager = Depends(get_mcp_manager)):
            client = await mgr.get_client(name)
            return await client.list_tools()
    """
    if _mcp_manager is None:
        raise RuntimeError("MCPClientManager not initialized — call init_dependencies() first")
    return _mcp_manager


def get_butler_configs() -> list[ButlerConnectionInfo]:
    """FastAPI dependency: provides the list of discovered butler configs.

    Usage::

        @router.get("/butlers")
        async def list_butlers(configs = Depends(get_butler_configs)):
            return [{"name": c.name, "port": c.port} for c in configs]
    """
    if _butler_configs is None:
        raise RuntimeError("Butler configs not initialized — call init_dependencies() first")
    return _butler_configs


# ---------------------------------------------------------------------------
# Pricing configuration singleton
# (See test-isolation requirement note above for the full module-globals block)
# ---------------------------------------------------------------------------


_pricing_config: PricingConfig | None = None


def init_pricing(path: Path | None = None) -> PricingConfig:
    """Initialize the pricing configuration singleton.

    Called once during app startup.
    """
    global _pricing_config  # noqa: PLW0603
    _pricing_config = load_pricing(path)
    return _pricing_config


def get_pricing() -> PricingConfig:
    """FastAPI dependency: provides the PricingConfig singleton.

    Raises RuntimeError if called before init_pricing().
    """
    if _pricing_config is None:
        raise RuntimeError("PricingConfig not initialized")
    return _pricing_config


# ---------------------------------------------------------------------------
# DatabaseManager singleton
# (See test-isolation requirement note above for the full module-globals block)
# ---------------------------------------------------------------------------

_db_manager: DatabaseManager | None = None


def _db_params_from_env() -> dict[str, str | int | None]:
    """Read DB connection params from environment variables."""
    return db_params_from_env()


async def init_db_manager(
    butler_configs: list[ButlerConnectionInfo],
) -> DatabaseManager:
    """Create the DatabaseManager singleton and add pools for each butler.

    Called once during app startup (in the lifespan handler).
    """
    global _db_manager  # noqa: PLW0603

    # Resolve every target before opening any pool. A supplied DATABASE_URL is
    # the canonical target for the daemon publisher, dashboard pools, and
    # dedicated fleet-event listener; its missing-path configuration error must
    # not be downgraded to an individual pool-provisioning warning.
    resolved_butler_db_names = [
        (cfg, database_name_from_env(cfg.db_name or "butlers")) for cfg in butler_configs
    ]
    effective_db_names = {db_name for _, db_name in resolved_butler_db_names}
    all_schema_scoped = bool(butler_configs) and all(cfg.db_schema for cfg in butler_configs)
    one_db_schema_topology = len(effective_db_names) == 1 and all_schema_scoped

    configured_shared_db_name = shared_db_name_from_env()
    shared_db_env_override = os.environ.get("BUTLER_SHARED_DB_NAME")
    shared_db_name = configured_shared_db_name
    shared_db_schema: str | None = None
    if one_db_schema_topology:
        canonical_db_name = next(iter(effective_db_names))
        if shared_db_env_override is None:
            shared_db_name = canonical_db_name
        elif database_name_from_env(configured_shared_db_name) != canonical_db_name:
            logger.warning(
                "Using transitional BUTLER_SHARED_DB_NAME=%s override in one-db mode; expected %s",
                configured_shared_db_name,
                canonical_db_name,
            )
        shared_db_schema = "public"
    # Validate the shared target before any manager pool is opened, while still
    # leaving connection/provisioning failures in the existing per-pool warning
    # path below.
    resolved_shared_db_name = database_name_from_env(shared_db_name)

    params = _db_params_from_env()
    mgr = DatabaseManager(**params)

    for cfg, _ in resolved_butler_db_names:
        mgr.register_configured_modules(cfg.name, cfg.modules)

    for cfg, resolved_db_name in resolved_butler_db_names:
        try:
            db = Database.from_env(cfg.db_name or "butlers")
            db.set_schema(cfg.db_schema)
            await db.provision()
            await mgr.add_butler(
                cfg.name,
                db_name=db.db_name,
                db_schema=cfg.db_schema,
                memory_schema=cfg.memory_schema,
                modules=cfg.modules,
            )
            await mgr.snapshot_relation_presence(
                cfg.name,
                _OPTIONAL_DOMAIN_RELATIONS_TO_SNAPSHOT,
            )
            await mgr.snapshot_memory_relation_presence(
                cfg.name,
                _OPTIONAL_MEMORY_RELATIONS_TO_SNAPSHOT,
            )
        except Exception:
            logger.warning(
                "Failed to add DB pool for butler %r (db=%s, schema=%s)",
                cfg.name,
                resolved_db_name,
                cfg.db_schema or "default",
                exc_info=True,
            )

    # Also ensure schema-scoped DB pools exist for discovered domain plugins so
    # domain API routers (/api/finance/*, /api/health/*, etc.) remain backed by
    # their domain schemas when running in single Super-Butler mode.
    if any(cfg.plugins for cfg in butler_configs):
        from butlers.plugins import discover_plugins

        existing_pool_names = {cfg.name for cfg, _ in resolved_butler_db_names}
        for plugin in discover_plugins():
            if not plugin.enabled or plugin.name in existing_pool_names:
                continue
            plugin_schema = plugin.schema or plugin.name
            try:
                plugin_db = Database.from_env(shared_db_name)
                plugin_db.set_schema(plugin_schema)
                await plugin_db.provision()
                await mgr.add_butler(
                    plugin.name,
                    db_name=plugin_db.db_name,
                    db_schema=plugin_schema,
                    modules=frozenset(plugin.config.modules.keys()),
                )
                existing_pool_names.add(plugin.name)
            except Exception:
                logger.warning(
                    "Failed to add DB pool for domain plugin %r (schema=%s)",
                    plugin.name,
                    plugin_schema,
                    exc_info=True,
                )

    # The API layer never calls Database.from_env() with a role parameter —
    # schema isolation is enforced at the butler-daemon layer, not here.
    # SET ROLE is therefore always disabled for API-managed pools; report that
    # honest state on the health endpoint so operators can see it.
    mgr.set_role_enforcement_disabled(True)

    try:
        shared_db = Database.from_env(shared_db_name)
        shared_db.set_schema(shared_db_schema)
        await shared_db.provision()
        await mgr.set_credential_shared_pool(shared_db.db_name, db_schema=shared_db_schema)
        await ensure_secrets_schema(mgr.credential_shared_pool())
        await mgr.snapshot_relation_presence(
            "shared-public",
            ("butler_secrets",),
            pool=mgr.credential_shared_pool(),
        )
    except Exception:
        logger.warning(
            "Failed to initialize shared credential DB pool (db=%s, schema=%s)",
            resolved_shared_db_name,
            shared_db_schema,
            exc_info=True,
        )

    _db_manager = mgr
    return mgr


async def shutdown_db_manager() -> None:
    """Close the DatabaseManager singleton. Called during app shutdown."""
    global _db_manager  # noqa: PLW0603
    if _db_manager is not None:
        await _db_manager.close()
        _db_manager = None


def get_db_manager() -> DatabaseManager:
    """FastAPI dependency: provides the DatabaseManager singleton."""
    if _db_manager is None:
        raise RuntimeError("DatabaseManager not initialized — call init_db_manager() first")
    return _db_manager


# The public dependency and legacy singleton accessor share one callable identity.
get_db = get_db_manager
Db = Annotated[DatabaseManager, Depends(get_db)]


def get_db_optional() -> DatabaseManager | None:
    """Allow existing best-effort reads before manager initialization.

    Only the manager's existing uninitialized RuntimeError is suppressed; pool,
    query and authorization errors retain their original handling.
    """
    try:
        return get_db()
    except RuntimeError:
        return None


OptionalDb = Annotated[DatabaseManager | None, Depends(get_db_optional)]
