"""Unit tests for the DomainPlugin architecture (`butlers.plugins`)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP

from butlers.config import ConfigError, ScheduleDispatchMode, load_config
from butlers.plugins import (
    DirectIngressDispatcher,
    PluginDatabaseManager,
    PluginRegistry,
    discover_plugins,
    infer_domain_hints,
    load_plugin_config,
    namespace_job_name,
    namespace_schedule_name,
    register_plugin_discovery_tools,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ROSTER_DIR = _REPO_ROOT / "roster"


def test_discover_plugins_loads_all_roster_plugins() -> None:
    plugins = discover_plugins(_ROSTER_DIR)
    names = [p.name for p in plugins]
    assert names == [
        "chronicler",
        "concierge",
        "education",
        "finance",
        "general",
        "health",
        "home",
        "lifestyle",
        "messenger",
        "relationship",
        "switchboard",
        "travel",
    ]
    for plugin in plugins:
        assert plugin.enabled is True
        assert plugin.display_name
        assert plugin.schema == plugin.name


def test_jarvis_config_loads_in_super_butler_mode() -> None:
    cfg = load_config(_ROSTER_DIR / "jarvis")
    assert cfg.name == "jarvis"
    assert cfg.port == 41100
    assert cfg.plugins == ["*"]
    assert cfg.switchboard_url is None
    assert "memory" in cfg.modules
    assert "approvals" in cfg.modules
    assert "switchboard" in cfg.modules
    assert "telegram" in cfg.modules


def test_load_plugin_config_rejects_mismatched_name(tmp_path: Path) -> None:
    pdir = tmp_path / "books"
    pdir.mkdir()
    (pdir / "plugin.toml").write_text('[plugin]\nname = "other"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="does not match directory name"):
        load_plugin_config(pdir)


def test_load_plugin_config_rejects_unknown_keys(tmp_path: Path) -> None:
    pdir = tmp_path / "books"
    pdir.mkdir()
    (pdir / "plugin.toml").write_text(
        '[plugin]\nname = "books"\nunknown_field = 123\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match="Unknown key"):
        load_plugin_config(pdir)


def test_schedule_and_job_namespacing() -> None:
    assert namespace_schedule_name("finance", "insight-scan") == "finance:insight-scan"
    assert namespace_schedule_name("chronicler", "chronicler_day_close") == "chronicler_day_close"
    assert namespace_schedule_name("finance", "finance:already") == "finance:already"
    assert namespace_job_name("finance", "insight_scan") == "finance:insight_scan"
    assert namespace_job_name("finance", "finance:insight_scan") == "finance:insight_scan"


@pytest.mark.asyncio
async def test_plugin_registry_loads_all_roster_plugins_without_collisions() -> None:
    jarvis_cfg = load_config(_ROSTER_DIR / "jarvis")
    registry = PluginRegistry(roster_dir=_ROSTER_DIR)
    entries = registry.load_plugins(
        jarvis_cfg.plugins,
        already_loaded_modules=set(jarvis_cfg.modules.keys()),
    )
    assert len(entries) == 12
    assert all(e.active for e in entries), [
        (e.plugin.name, e.error) for e in entries if not e.active
    ]

    mcp = FastMCP("jarvis-test")
    parent_db = SimpleNamespace(pool=None, schema="switchboard", db_name="butlers")
    db_mgr = PluginDatabaseManager(parent_db)
    db_mgr.db_for = lambda schema: SimpleNamespace(  # type: ignore[method-assign]
        pool=None, schema=schema or "switchboard", db_name="butlers"
    )

    by_plugin = await registry.register_all_tools(mcp, db_mgr, "jarvis")
    register_plugin_discovery_tools(mcp, registry)

    tools = await mcp.list_tools()
    tool_names = [t.name for t in tools]
    assert len(tool_names) == len(set(tool_names))
    assert len(by_plugin["finance"]) > 20
    assert len(by_plugin["relationship"]) > 40
    assert len(by_plugin["health"]) > 20
    assert {"plugin_list", "plugin_describe", "plugin_tools_search"} <= set(tool_names)

    # All 110 schedules across all 10 plugins must have unique names after namespacing.
    schedules = registry.collect_schedules()
    sched_names = [s.name for s in schedules]
    assert len(schedules) >= 100
    assert len(sched_names) == len(set(sched_names))

    # Job routing resolves namespaced job names cleanly back to (plugin, raw_job).
    job_scheds = [s for s in schedules if s.dispatch_mode == ScheduleDispatchMode.JOB]
    assert job_scheds
    for sched in job_scheds:
        assert sched.job_name is not None
        route = registry.resolve_job_route(sched.job_name)
        assert route is not None, f"Missing route for {sched.job_name}"
        plugin_name, raw_job = route
        assert plugin_name in registry.plugin_names
        assert raw_job


@pytest.mark.asyncio
async def test_plugin_registry_exclusions_and_unknown_rejection() -> None:
    registry = PluginRegistry(roster_dir=_ROSTER_DIR)
    entries = registry.load_plugins(
        ["*", "!education", "!home"], already_loaded_modules={"contacts"}
    )
    names = {e.plugin.name for e in entries}
    assert "education" not in names
    assert "home" not in names
    assert "finance" in names

    with pytest.raises(ValueError, match="Unknown domain plugin"):
        PluginRegistry(roster_dir=_ROSTER_DIR).load_plugins(["nonexistent_domain"])


@pytest.mark.asyncio
async def test_plugin_discovery_tools_return_structured_catalog() -> None:
    jarvis_cfg = load_config(_ROSTER_DIR / "jarvis")
    registry = PluginRegistry(roster_dir=_ROSTER_DIR)
    registry.load_plugins(["finance", "travel"], already_loaded_modules=set(jarvis_cfg.modules))

    mcp = FastMCP("jarvis-discovery")
    db_mgr = PluginDatabaseManager(SimpleNamespace(pool=None, schema="switchboard"))
    db_mgr.db_for = lambda schema: SimpleNamespace(pool=None, schema=schema)  # type: ignore[method-assign]
    await registry.register_all_tools(mcp, db_mgr, "jarvis")
    register_plugin_discovery_tools(mcp, registry)

    list_fn = (await mcp.get_tool("plugin_list")).fn
    describe_fn = (await mcp.get_tool("plugin_describe")).fn
    search_fn = (await mcp.get_tool("plugin_tools_search")).fn

    listed = await list_fn()
    assert [item["name"] for item in listed] == ["finance", "travel"]
    assert all(item["active"] is True and item["tool_count"] > 0 for item in listed)

    fin = await describe_fn("finance")
    assert fin["name"] == "finance"
    assert any(t["name"] == "record_transaction" for t in fin["tools"])

    unknown = await describe_fn("mars")
    assert "error" in unknown and unknown["available"] == ["finance", "travel"]

    matches = await search_fn("transaction", plugin="finance", limit=5)
    assert matches and all(m["plugin"] == "finance" for m in matches)


@pytest.mark.asyncio
async def test_direct_ingress_dispatcher_infers_hints_and_triggers_once() -> None:
    jarvis_cfg = load_config(_ROSTER_DIR / "jarvis")
    registry = PluginRegistry(roster_dir=_ROSTER_DIR)
    registry.load_plugins(jarvis_cfg.plugins, already_loaded_modules=set(jarvis_cfg.modules))

    assert infer_domain_hints("Paid $42 for electricity bill", registry)[0] == "finance"
    assert infer_domain_hints("Flight boarding pass and hotel check-in", registry)[0] == "travel"
    assert infer_domain_hints("Turn off the bedroom lights and AC", registry)[0] == "home"
    assert "lifestyle" in infer_domain_hints("listening now", registry, source_channel="spotify")

    calls: list[dict] = []

    async def fake_trigger(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    dispatcher = DirectIngressDispatcher(registry, fake_trigger)
    res = await dispatcher.dispatch(
        "Log my blood pressure medication dose",
        source_channel="telegram",
        sender_identity="owner",
        request_id="req-123",
    )
    assert res.handled is True
    assert "health" in res.hinted_plugins
    assert len(calls) == 1
    assert calls[0]["request_id"] == "req-123"
    assert "Suggested Domain Plugins:" in calls[0]["prompt"]
    assert "health" in calls[0]["prompt"]


def test_plugin_database_manager_reuses_parent_and_scopes_others() -> None:
    parent = SimpleNamespace(
        db_name="butlers",
        host="localhost",
        port=5432,
        user="postgres",
        password="secret",
        ssl=None,
        schema="switchboard",
        pool="parent-pool",
    )
    mgr = PluginDatabaseManager(parent)
    assert mgr.db_for(None) is parent
    assert mgr.db_for("switchboard") is parent
    assert mgr.pool_for("switchboard") == "parent-pool"

    fin_db = mgr.db_for("finance")
    assert fin_db is not parent
    assert fin_db.schema == "finance"
    assert mgr.db_for("finance") is fin_db
    assert mgr.schemas == ["finance"]


@pytest.mark.asyncio
async def test_jarvis_full_tool_registration_and_catalog_finalization(monkeypatch) -> None:
    """Full jarvis boot path: core + modules + all 12 plugins + gates + catalog finalization."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from butlers.daemon import ButlerDaemon
    from butlers.modules.registry import default_registry

    monkeypatch.setattr("butlers.db.Database.connect", AsyncMock())
    db = SimpleNamespace(
        pool=AsyncMock(),
        schema="switchboard",
        db_name="butlers",
        host="localhost",
        port=5432,
        user="jarvis-test",
        password=None,
        ssl=None,
        min_pool_size=1,
        max_pool_size=1,
    )
    daemon = ButlerDaemon(_ROSTER_DIR / "jarvis", db=db)
    daemon.config = load_config(_ROSTER_DIR / "jarvis")
    daemon.mcp = FastMCP("jarvis-full-catalog")
    daemon.spawner = MagicMock()
    registry = default_registry()
    daemon._modules = [registry._modules[m]() for m in daemon.config.modules]
    daemon._module_configs = daemon._validate_module_configs()

    plugin_reg = PluginRegistry(roster_dir=_ROSTER_DIR, module_registry=registry)
    plugin_reg.load_plugins(
        daemon.config.plugins,
        already_loaded_modules=set(daemon.config.modules.keys()),
    )
    plugin_db_mgr = PluginDatabaseManager(db)
    plugin_db_mgr.db_for = lambda schema: SimpleNamespace(  # type: ignore[method-assign]
        pool=AsyncMock(), schema=schema or "switchboard", db_name="butlers"
    )
    daemon._plugin_registry = plugin_reg
    daemon._plugin_db_manager = plugin_db_mgr

    before = asyncio.all_tasks()
    try:
        daemon._register_core_tools()
        await daemon._register_module_tools()
        registered_by_plugin = await plugin_reg.register_all_tools(
            daemon.mcp, plugin_db_mgr, daemon.config.name
        )
        for tools in registered_by_plugin.values():
            for tool_info in tools:
                daemon._tool_module_map[tool_info.name] = tool_info.module
                daemon._registered_tool_names.add(tool_info.name)
        register_plugin_discovery_tools(daemon.mcp, plugin_reg)
        for discovery_tool in ("plugin_list", "plugin_describe", "plugin_tools_search"):
            daemon._tool_module_map[discovery_tool] = "core"
            daemon._registered_tool_names.add(discovery_tool)

        await daemon._apply_approval_gates()
        catalog = await daemon._finalize_tool_catalog()
        assert not daemon._tool_registration_failures
        assert "plugin_list" in catalog
        assert "telegram_send_message" in catalog
        assert "ingest" in catalog
        assert "list_transactions" in catalog
        assert "medication_list" in catalog
        assert "contact_list" in catalog or "contact_get" in catalog
        assert len(catalog) > 300
    finally:
        tasks = asyncio.all_tasks() - before
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
