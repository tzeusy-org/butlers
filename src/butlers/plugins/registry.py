"""In-process DomainPlugin registry for the single Super-Butler runtime.

Loads enabled :class:`~butlers.plugins.spec.DomainPlugin` instances, wires
their :class:`~butlers.modules.base.Module` subclasses onto the shared
FastMCP server, tracks exact tool-to-plugin ownership, namespaces plugin
schedules cleanly to prevent collisions, and routes deterministic plugin jobs
to the owning plugin's schema-scoped DB pool.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from butlers.config import ScheduleDispatchMode, ScheduleSpec
from butlers.modules.base import Module
from butlers.modules.registry import ModuleRegistry, default_registry
from butlers.plugins.spec import DomainPlugin, discover_plugins

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PluginToolInfo:
    """Compact descriptor for a single MCP tool registered by a domain plugin."""

    name: str
    plugin: str
    module: str
    description: str = ""
    parameters: tuple[str, ...] = ()


@dataclass
class PluginRuntimeEntry:
    """Live runtime bookkeeping for one loaded domain plugin."""

    plugin: DomainPlugin
    modules: list[Module] = field(default_factory=list)
    module_configs: dict[str, Any] = field(default_factory=dict)
    tools: list[PluginToolInfo] = field(default_factory=list)
    schedules: list[ScheduleSpec] = field(default_factory=list)
    active: bool = True
    error: str | None = None


def namespace_schedule_name(plugin_name: str, schedule_name: str) -> str:
    """Ensure a plugin schedule name is uniquely namespaced across domains."""
    prefixes = (f"{plugin_name}:", f"{plugin_name}_", f"{plugin_name}-")
    if schedule_name.startswith(prefixes):
        return schedule_name
    return f"{plugin_name}:{schedule_name}"


def namespace_job_name(plugin_name: str, job_name: str) -> str:
    """Return the canonical namespaced job key ``<plugin>:<job_name>``."""
    if ":" in job_name:
        return job_name
    return f"{plugin_name}:{job_name}"


class _ToolCaptureMCP:
    """Transparent FastMCP proxy that records tool names registered by one plugin."""

    def __init__(self, inner: Any, captured: list[tuple[str, Any]]) -> None:
        self._inner = inner
        self._captured = captured

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        inner_decorator = self._inner.tool(*args, **kwargs)
        declared_name = kwargs.get("name")

        # Handle both @mcp.tool and @mcp.tool(...)
        if args and callable(args[0]) and not kwargs:
            fn = args[0]
            self._captured.append((getattr(fn, "__name__", str(fn)), fn))
            return inner_decorator

        def wrapper(fn: Any) -> Any:
            tool_name = declared_name or getattr(fn, "__name__", str(fn))
            self._captured.append((tool_name, fn))
            return inner_decorator(fn)

        return wrapper

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


def _extract_tool_info(
    tool_name: str,
    fn: Any,
    *,
    plugin_name: str,
    module_name: str,
) -> PluginToolInfo:
    import inspect

    doc = (inspect.getdoc(fn) or "").splitlines()
    first_line = doc[0].strip() if doc else ""
    params: tuple[str, ...] = ()
    try:
        sig = inspect.signature(fn)
        params = tuple(sig.parameters.keys())
    except (TypeError, ValueError):
        pass
    return PluginToolInfo(
        name=tool_name,
        plugin=plugin_name,
        module=module_name,
        description=first_line,
        parameters=params,
    )


class PluginRegistry:
    """Manages discovery, lifecycle, tool ownership, and job routing for domain plugins."""

    def __init__(
        self,
        *,
        roster_dir: Path | None = None,
        module_registry: ModuleRegistry | None = None,
    ) -> None:
        self._roster_dir = roster_dir
        self._module_registry = module_registry or default_registry()
        self._entries: dict[str, PluginRuntimeEntry] = {}
        self._tool_to_plugin: dict[str, str] = {}
        self._job_routes: dict[str, tuple[str, str]] = {}

    @property
    def entries(self) -> dict[str, PluginRuntimeEntry]:
        return dict(self._entries)

    @property
    def plugin_names(self) -> list[str]:
        return sorted(self._entries.keys())

    @property
    def tool_to_plugin(self) -> dict[str, str]:
        return dict(self._tool_to_plugin)

    def get(self, name: str) -> PluginRuntimeEntry | None:
        return self._entries.get(name)

    def plugin_for_tool(self, tool_name: str) -> str | None:
        return self._tool_to_plugin.get(tool_name)

    def resolve_job_route(self, job_name: str) -> tuple[str, str] | None:
        """Map a namespaced schedule ``job_name`` back to ``(plugin_name, raw_job_name)``."""
        if job_name in self._job_routes:
            return self._job_routes[job_name]
        if ":" in job_name:
            plugin_name, raw_job = job_name.split(":", 1)
            if plugin_name in self._entries:
                return (plugin_name, raw_job)
        return None

    def load_plugins(
        self,
        requested: list[str] | tuple[str, ...],
        *,
        already_loaded_modules: set[str] | None = None,
    ) -> list[PluginRuntimeEntry]:
        """Discover and select plugins matching *requested* (``["*"]`` loads all enabled)."""
        discovered = {p.name: p for p in discover_plugins(self._roster_dir)}
        excluded: set[str] = set()
        want_all = False
        explicit: list[str] = []

        for item in requested:
            token = item.strip()
            if not token:
                continue
            if token == "*":
                want_all = True
            elif token.startswith("!"):
                excluded.add(token[1:].strip())
            else:
                explicit.append(token)

        if want_all:
            selected_names = [
                name
                for name, plugin in sorted(discovered.items())
                if plugin.enabled and name not in excluded
            ]
        else:
            selected_names = [name for name in explicit if name not in excluded]
            missing = [name for name in selected_names if name not in discovered]
            if missing:
                raise ValueError(f"Unknown domain plugin(s): {', '.join(sorted(missing))}")

        claimed_modules = set(already_loaded_modules or ())
        loaded: list[PluginRuntimeEntry] = []

        for name in selected_names:
            plugin = discovered[name]
            entry = PluginRuntimeEntry(plugin=plugin)
            plugin_mod_configs = {
                mod_name: mod_cfg
                for mod_name, mod_cfg in plugin.config.modules.items()
                if mod_name not in claimed_modules
            }
            if plugin_mod_configs:
                try:
                    # Dependencies already loaded on the parent Super-Butler (e.g.
                    # ``contacts``, ``memory``, ``calendar``) satisfy plugin module
                    # dependency checks without instantiating duplicates.
                    combined_for_dep_check = {
                        **{dep: {} for dep in claimed_modules},
                        **plugin_mod_configs,
                    }
                    ordered = self._module_registry.load_from_config(combined_for_dep_check)
                    modules = [m for m in ordered if m.name in plugin_mod_configs]
                    validated: dict[str, Any] = {}
                    for mod in modules:
                        raw_cfg = plugin_mod_configs.get(mod.name, {})
                        validated[mod.name] = mod.config_schema.model_validate(raw_cfg or {})
                    entry.modules = modules
                    entry.module_configs = validated
                    claimed_modules.update(mod.name for mod in modules)
                except Exception as exc:
                    entry.active = False
                    entry.error = f"{type(exc).__name__}: {exc}"
                    logger.error("Failed to initialize plugin %r: %s", name, exc, exc_info=True)

            # Collect & namespace schedules cleanly.
            namespaced_schedules: list[ScheduleSpec] = []
            for sched in plugin.config.schedules:
                ns_name = namespace_schedule_name(name, sched.name)
                ns_job = (
                    namespace_job_name(name, sched.job_name)
                    if sched.dispatch_mode == ScheduleDispatchMode.JOB and sched.job_name
                    else sched.job_name
                )
                if sched.dispatch_mode == ScheduleDispatchMode.JOB and sched.job_name and ns_job:
                    self._job_routes[ns_job] = (name, sched.job_name)
                namespaced_schedules.append(
                    sched.model_copy(update={"name": ns_name, "job_name": ns_job})
                )
            entry.schedules = namespaced_schedules

            self._entries[name] = entry
            loaded.append(entry)

        return loaded

    async def startup_all(
        self,
        db_manager: Any,
        *,
        credential_store: Any = None,
        blob_store: Any = None,
    ) -> None:
        """Connect plugin DB schemas and run ``on_startup`` for every active plugin module."""
        schemas = {
            entry.plugin.schema
            for entry in self._entries.values()
            if entry.active and entry.plugin.schema
        }
        if hasattr(db_manager, "connect_schemas"):
            await db_manager.connect_schemas(schemas)

        for entry in self._entries.values():
            if not entry.active:
                continue
            plugin_db = db_manager.db_for(entry.plugin.schema)
            for mod in entry.modules:
                cfg = entry.module_configs.get(mod.name)
                try:
                    await mod.on_startup(
                        config=cfg,
                        db=plugin_db,
                        credential_store=credential_store,
                        blob_store=blob_store,
                    )
                except Exception as exc:
                    entry.active = False
                    entry.error = f"{mod.name} startup failed: {type(exc).__name__}: {exc}"
                    logger.error(
                        "Plugin %r module %r startup failed: %s",
                        entry.plugin.name,
                        mod.name,
                        exc,
                        exc_info=True,
                    )
                    break

    async def register_all_tools(
        self,
        mcp: Any,
        db_manager: Any,
        butler_name: str,
    ) -> dict[str, list[PluginToolInfo]]:
        """Register every active plugin's MCP tools on *mcp* and record ownership."""
        for entry in self._entries.values():
            if not entry.active:
                continue
            plugin_db = db_manager.db_for(entry.plugin.schema)
            entry.tools = []
            for mod in entry.modules:
                captured: list[tuple[str, Any]] = []
                proxy = _ToolCaptureMCP(mcp, captured)
                cfg = entry.module_configs.get(mod.name)
                try:
                    await mod.register_tools(
                        mcp=proxy,
                        config=cfg,
                        db=plugin_db,
                        butler_name=butler_name,
                    )
                except Exception as exc:
                    entry.active = False
                    entry.error = f"{mod.name} register_tools failed: {type(exc).__name__}: {exc}"
                    logger.error(
                        "Plugin %r module %r register_tools failed: %s",
                        entry.plugin.name,
                        mod.name,
                        exc,
                        exc_info=True,
                    )
                    break
                for tool_name, fn in captured:
                    info = _extract_tool_info(
                        tool_name,
                        fn,
                        plugin_name=entry.plugin.name,
                        module_name=mod.name,
                    )
                    entry.tools.append(info)
                    self._tool_to_plugin[tool_name] = entry.plugin.name

        return {name: list(entry.tools) for name, entry in self._entries.items()}

    def collect_schedules(self) -> list[ScheduleSpec]:
        """Return all namespaced schedules across active plugins."""
        result: list[ScheduleSpec] = []
        for entry in self._entries.values():
            if entry.active:
                result.extend(entry.schedules)
        return result

    def collect_tool_metadata(self) -> dict[str, Any]:
        """Aggregate ``tool_metadata()`` from all active plugin modules + discovery tools."""
        from butlers.plugins.tools import plugin_discovery_tool_metadata

        combined: dict[str, Any] = dict(plugin_discovery_tool_metadata())
        for entry in self._entries.values():
            if not entry.active:
                continue
            for mod in entry.modules:
                meta_fn = getattr(mod, "tool_metadata", None)
                if callable(meta_fn):
                    meta = meta_fn()
                    if isinstance(meta, dict):
                        combined.update(meta)
        return combined

    async def shutdown_all(self, db_manager: Any | None = None) -> None:
        """Shut down all plugin modules in reverse order and close plugin DB pools."""
        for entry in reversed(list(self._entries.values())):
            for mod in reversed(entry.modules):
                try:
                    await mod.on_shutdown()
                except Exception:
                    logger.warning(
                        "Error shutting down plugin %r module %r",
                        entry.plugin.name,
                        mod.name,
                        exc_info=True,
                    )
        if db_manager is not None and hasattr(db_manager, "close_all"):
            await db_manager.close_all()
