"""Progressive discovery MCP tools for the single Super-Butler's domain plugins.

Gives the LLM a compact, token-efficient way to inspect available domain
plugins and find domain-specific tools by name or keyword without stuffing
hundreds of tool descriptions into every system prompt.
"""

from __future__ import annotations

from typing import Any

from butlers.core.tool_catalog import RecipientParameters
from butlers.modules.base import ToolMeta
from butlers.plugins.registry import PluginRegistry

PLUGIN_DISCOVERY_TOOL_NAMES: tuple[str, ...] = (
    "plugin_list",
    "plugin_describe",
    "plugin_tools_search",
)


def plugin_discovery_tool_metadata() -> dict[str, ToolMeta]:
    """Return complete catalog metadata for the plugin discovery MCP tools."""
    return {
        name: ToolMeta(
            canonical_name=name,
            module_name="core",
            group_name="plugins",
            namespace="core.plugins",
            llm_presentable=True,
            load_posture="eager",
            effect_class="read",
            output_trust="untrusted",
            output_sensitivity="ordinary",
            resource_params=(),
            selection_bound={},
            safety_args=(),
            approval_policy={"mode": "default"},
            idempotency="none",
            owner_authority=False,
            recipient_params=RecipientParameters(),
            categories=(),
        )
        for name in PLUGIN_DISCOVERY_TOOL_NAMES
    }


def register_plugin_discovery_tools(mcp: Any, registry: PluginRegistry) -> None:
    """Register ``plugin_list``, ``plugin_describe``, and ``plugin_tools_search`` on *mcp*."""

    @mcp.tool()
    async def plugin_list() -> list[dict[str, Any]]:
        """List all domain plugins loaded in this butler with status and tool counts."""
        items: list[dict[str, Any]] = []
        for name in registry.plugin_names:
            entry = registry.get(name)
            if entry is None:
                continue
            items.append(
                {
                    "name": entry.plugin.name,
                    "display_name": entry.plugin.display_name,
                    "description": entry.plugin.description,
                    "schema": entry.plugin.schema,
                    "active": entry.active,
                    "tool_count": len(entry.tools),
                    "schedule_count": len(entry.schedules),
                    "skills": entry.plugin.list_skills(),
                    **({"error": entry.error} if entry.error else {}),
                }
            )
        return items

    @mcp.tool()
    async def plugin_describe(plugin: str) -> dict[str, Any]:
        """Describe one domain plugin's tools, schedules, and skills."""
        entry = registry.get(plugin.strip().lower())
        if entry is None:
            return {
                "error": f"Unknown plugin: {plugin!r}",
                "available": registry.plugin_names,
            }
        return {
            "name": entry.plugin.name,
            "display_name": entry.plugin.display_name,
            "description": entry.plugin.description,
            "schema": entry.plugin.schema,
            "active": entry.active,
            "skills": entry.plugin.list_skills(),
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "parameters": list(t.parameters),
                }
                for t in entry.tools
            ],
            "schedules": [
                {
                    "name": s.name,
                    "cron": s.cron,
                    "dispatch_mode": str(s.dispatch_mode),
                }
                for s in entry.schedules
            ],
        }

    @mcp.tool()
    async def plugin_tools_search(
        query: str,
        plugin: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search loaded domain plugin tools by name or description keyword."""
        needle = query.strip().lower()
        plugin_filter = plugin.strip().lower() if plugin else None
        capped = max(1, min(limit, 100))
        matches: list[dict[str, Any]] = []

        for name in registry.plugin_names:
            if plugin_filter and name != plugin_filter:
                continue
            entry = registry.get(name)
            if entry is None or not entry.active:
                continue
            for tool in entry.tools:
                haystack = f"{tool.name} {tool.description} {tool.plugin}".lower()
                if not needle or needle in haystack:
                    matches.append(
                        {
                            "plugin": tool.plugin,
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": list(tool.parameters),
                        }
                    )
                    if len(matches) >= capped:
                        return matches
        return matches
