"""The card-digest check and the approve route that no longer requests it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from butlers.api.routers import approvals as approvals_router
from butlers.modules.approvals.previews import args_digest

pytestmark = pytest.mark.unit

_ARGS = {"to": "dana@x.com", "subject": "Hi", "body": "Hello"}


class _Conn:
    def __init__(self, *, presented: Any = ()) -> None:
        self._presented = presented

    async def fetch(self, *_args: Any) -> Any:
        return self._presented


async def _check(conn: _Conn, stored: Any = _ARGS) -> None:
    await approvals_router._require_presented_call_unchanged(conn, uuid.uuid4(), stored)


async def test_matching_digest_passes() -> None:
    await _check(_Conn(presented=[{"args_digest": args_digest(_ARGS)}]))


async def test_any_mismatching_digest_refuses() -> None:
    stale = {"args_digest": args_digest({**_ARGS, "to": "other@x.com"})}
    with pytest.raises(HTTPException) as caught:
        await _check(_Conn(presented=[{"args_digest": args_digest(_ARGS)}, stale]))
    assert caught.value.status_code == 409


async def test_non_list_presented_rows_fail_closed() -> None:
    with pytest.raises(HTTPException) as caught:
        await _check(_Conn(presented=object()))
    assert caught.value.status_code == 409


async def test_the_approve_route_never_runs_the_card_check_and_always_binds_the_displayed_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The connector no longer reaches the route, so its card-digest check is not requested."""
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
    assert "check_presented_digests" not in seen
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
