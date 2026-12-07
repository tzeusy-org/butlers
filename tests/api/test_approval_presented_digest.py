"""The approve route always binds the displayed call; connector provenance is refused."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from butlers.api.routers import approvals as approvals_router

pytestmark = pytest.mark.unit

_ARGS = {"to": "dana@x.com", "subject": "Hi", "body": "Hello"}


async def test_the_approve_route_always_binds_the_displayed_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connector no longer reaches the route, so a decision binds the displayed call."""
    seen: dict[str, Any] = {}

    async def fake_owning(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "ok"

    async def fake_find(_db: Any, _action_id: Any) -> tuple[str, object]:
        return "general", object()

    monkeypatch.setattr(approvals_router, "approve_owning_action", fake_owning)
    monkeypatch.setattr(approvals_router, "_find_action_pool", fake_find)

    result = await approvals_router.approve_approval(
        str(uuid.uuid4()),
        approvals_router.ApprovalApproveRequest(),
        db_mgr=object(),  # type: ignore[arg-type]
        mcp_mgr=object(),  # type: ignore[arg-type]
        callback_actor=None,
    )

    assert result == "ok"
    assert seen["require_displayed_call"] is True
    assert seen["displayed_call"] is None


async def test_connector_provenance_without_callback_authentication_is_refused() -> None:
    with pytest.raises(HTTPException) as caught:
        await approvals_router.approve_approval(
            str(uuid.uuid4()),
            approvals_router.ApprovalApproveRequest(),
            db_mgr=object(),  # type: ignore[arg-type]
            mcp_mgr=object(),  # type: ignore[arg-type]
            callback_actor=approvals_router._TELEGRAM_CALLBACK_ACTOR,
        )
    assert caught.value.status_code == 401
