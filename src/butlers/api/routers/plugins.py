"""Domain Plugins API endpoints.

Provides read endpoints for inspecting discovered domain plugins loaded into
the unified Super-Butler runtime:

- ``GET /api/plugins`` — list all discovered domain plugins
- ``GET /api/plugins/{name}`` — inspect a single domain plugin's tools/schedules/skills
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from butlers.api.models import ApiResponse
from butlers.plugins import DomainPlugin, discover_plugins

router = APIRouter(prefix="/api/plugins", tags=["plugins"])


class PluginScheduleSummary(BaseModel):
    name: str
    cron: str
    dispatch_mode: str
    job_name: str | None = None


class PluginSummary(BaseModel):
    name: str
    display_name: str
    description: str
    schema_name: str | None = None
    enabled: bool
    modules: list[str]
    schedule_count: int
    has_api_router: bool
    has_migrations: bool
    skills: list[str]
    keywords: list[str]


class PluginDetail(PluginSummary):
    schedules: list[PluginScheduleSummary]


def _to_summary(plugin: DomainPlugin) -> PluginSummary:
    return PluginSummary(
        name=plugin.name,
        display_name=plugin.display_name,
        description=plugin.config.description,
        schema_name=plugin.schema,
        enabled=plugin.enabled,
        modules=sorted(plugin.config.modules.keys()),
        schedule_count=len(plugin.config.schedules),
        has_api_router=plugin.api_router_path is not None,
        has_migrations=plugin.migrations_dir is not None,
        skills=plugin.list_skills(),
        keywords=list(plugin.config.keywords),
    )


def _to_detail(plugin: DomainPlugin) -> PluginDetail:
    summary = _to_summary(plugin)
    return PluginDetail(
        **summary.model_dump(),
        schedules=[
            PluginScheduleSummary(
                name=s.name,
                cron=s.cron,
                dispatch_mode=str(s.dispatch_mode),
                job_name=s.job_name,
            )
            for s in plugin.config.schedules
        ],
    )


@router.get("", response_model=ApiResponse[list[PluginSummary]])
async def list_plugins() -> ApiResponse[list[PluginSummary]]:
    """Return all discovered domain plugins sorted by name."""
    plugins = discover_plugins()
    return ApiResponse[list[PluginSummary]](data=[_to_summary(p) for p in plugins])


@router.get("/{name}", response_model=ApiResponse[PluginDetail])
async def get_plugin(name: str) -> ApiResponse[PluginDetail]:
    """Return detailed metadata for a single domain plugin."""
    by_name = {p.name: p for p in discover_plugins()}
    plugin = by_name.get(name)
    if plugin is None:
        raise HTTPException(status_code=404, detail=f"Domain plugin not found: {name!r}")
    return ApiResponse[PluginDetail](data=_to_detail(plugin))
