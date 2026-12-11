"""API tests for ``/api/plugins`` domain plugin endpoints."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from butlers.api.routers.plugins import router as plugins_router


@pytest.fixture
def plugins_app() -> FastAPI:
    app = FastAPI()
    app.include_router(plugins_router)
    return app


@pytest.mark.asyncio
async def test_list_plugins_endpoint_returns_discovered_plugins(plugins_app: FastAPI) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=plugins_app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/plugins")
    assert resp.status_code == 200
    body = resp.json()
    names = [item["name"] for item in body["data"]]
    assert "finance" in names
    assert "health" in names
    assert "travel" in names
    assert "chronicler" in names
    assert "relationship" in names


@pytest.mark.asyncio
async def test_get_plugin_endpoint_returns_detail_and_404(plugins_app: FastAPI) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=plugins_app), base_url="http://test"
    ) as client:
        ok = await client.get("/api/plugins/finance")
        missing = await client.get("/api/plugins/does_not_exist")
    assert ok.status_code == 200
    data = ok.json()["data"]
    assert data["name"] == "finance"
    assert data["schema_name"] == "finance"
    assert data["has_api_router"] is True
    assert data["schedule_count"] == len(data["schedules"]) > 0
    assert missing.status_code == 404
