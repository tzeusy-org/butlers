"""Real-Postgres Telegram tap -> approval transition -> audit regression."""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from butlers.api.deps import get_db
from butlers.api.owner_auth.config import OwnerAuthConfig
from butlers.api.owner_auth.http import OwnerAuthMiddleware
from butlers.api.routers import approvals as approvals_router
from butlers.config import ApprovalRiskTier
from butlers.connectors import telegram_bot as telegram_bot_module
from butlers.connectors.telegram_bot import TelegramBotConnector, TelegramBotConnectorConfig
from butlers.core.approval_callbacks import (
    APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER,
    mint_approval_callback_token,
)
from butlers.modules.approvals import gate as approvals_gate_module
from butlers.modules.approvals.gate import _make_gate_wrapper
from butlers.modules.approvals.module import ApprovalsModule
from butlers.testing.db_manager import db_manager
from tests.api.auth_helpers import _DomainOwnerState
from tests.audit_helpers import clear_audit_log_for_test

docker_available = shutil.which("docker") is not None
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not docker_available, reason="Docker not available"),
]

_ACTION_ID = UUID("12345678-1234-5678-1234-567812345678")
_REQUESTED_AT = datetime(2026, 7, 17, 8, 0, tzinfo=UTC)
_SECRET = "test-only-approval-callback-secret"
_DASHBOARD_API_KEY = "test-only-dashboard-api-key"
_CALLBACK_CONNECTOR_TOKEN = "test-only-callback-connector-token"


async def test_fixture_skips_decision_memory_writer_when_memory_is_known_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The core-plus-approvals fixture must not fall back to roster memory config."""

    def _unexpected_settings_lookup(_butler_name: str) -> Any:
        raise AssertionError("known absent memory must skip decision-memory settings")

    monkeypatch.setattr(
        approvals_router,
        "_decision_memory_settings_for",
        _unexpected_settings_lookup,
    )

    db_mgr = db_manager({"relationship": object()}, modules={"relationship": ["approvals"]})
    assert db_mgr.butlers_with_module("approvals") == ["relationship"]
    assert db_mgr.butlers_with_module("memory") == []
    writer = approvals_router._decision_memory_writer_for(db_mgr, "relationship", object())

    assert writer is None


class _ExecutingButlerClient:
    """Expose the real owning-butler executor through the MCP dispatch seam."""

    def __init__(self, module: ApprovalsModule) -> None:
        self._module = module
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def ping(self) -> bool:
        return True

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool_name, arguments))
        assert tool_name == "dispatch_approved_action"
        result = await self._module._dispatch_approved_action_by_id(arguments["action_id"])
        return SimpleNamespace(
            is_error=False,
            content=[SimpleNamespace(text=json.dumps(result, default=str))],
        )


class _ExecutingMcpManager:
    """Minimal manager that keeps the API's real MCP dispatch path intact."""

    butler_names = ["relationship"]

    def __init__(self, client: _ExecutingButlerClient) -> None:
        self._client = client

    async def get_client(self, butler_name: str) -> _ExecutingButlerClient:
        assert butler_name == "relationship"
        return self._client


class _CallbackHttpClient:
    """Route dashboard requests through ASGI and emulate the Telegram API."""

    def __init__(self, app: FastAPI) -> None:
        self._dashboard = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://dashboard-api:41200",
        )
        self.telegram_calls: list[tuple[str, dict[str, Any]]] = []
        self.dashboard_calls: list[tuple[str, str, dict[str, Any]]] = []

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        assert url.startswith("http://dashboard-api:41200/")
        self.dashboard_calls.append(("GET", url, kwargs))
        return await self._dashboard.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        if url.startswith("http://dashboard-api:41200/"):
            self.dashboard_calls.append(("POST", url, kwargs))
            return await self._dashboard.post(url, **kwargs)
        self.telegram_calls.append((url, kwargs.get("json", {})))
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"ok": True},
        )

    async def close(self) -> None:
        await self._dashboard.aclose()


def _protected_approvals_app(pool: Any, *, mcp_mgr: Any | None = None) -> FastAPI:
    """Build the real API-key gate with only the callback service credential."""
    app = FastAPI()
    app.state.approval_callback_connector_token = _CALLBACK_CONNECTOR_TOKEN
    # Domain lifecycle/connector proof is real; owner-store crypto has its own lane.
    app.state.owner_auth_service = _DomainOwnerState(_DASHBOARD_API_KEY)
    app.add_middleware(OwnerAuthMiddleware, config=OwnerAuthConfig.from_env(_DASHBOARD_API_KEY))
    app.include_router(approvals_router.router)
    app.dependency_overrides[get_db] = lambda: db_manager(
        {"relationship": pool}, modules={"relationship": ["approvals"]}
    )
    app.dependency_overrides[approvals_router.get_mcp_manager] = lambda: (
        mcp_mgr if mcp_mgr is not None else MagicMock()
    )
    return app


@pytest.fixture
async def approval_pool(db):
    """Return an isolated JSONB-aware pool over the production core + approvals migrations."""
    pool = await db("core", "approvals")
    await clear_audit_log_for_test(pool)
    await pool.execute(
        "TRUNCATE TABLE autonomy_suggestions, autonomy_approval_history, "
        "approval_events, pending_actions, approval_rules CASCADE"
    )
    await pool.execute(
        "UPDATE approval_delivery_rollout SET admission_enabled = true WHERE singleton"
    )
    await pool.execute(
        """
        INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at)
        VALUES ($1, 'send_telegram', $2, 'pending', $3)
        """,
        _ACTION_ID,
        {"chat_id": "42"},
        _REQUESTED_AT,
    )
    return pool


async def test_gate_park_owner_approve_executes_edits_and_preserves_provenance(
    approval_pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real parked action must execute, edit Telegram, and retain callback provenance."""

    async def original_tool(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("The original tool must not run before the owner approves it")

    monkeypatch.setattr(
        approvals_gate_module,
        "resolve_action_target_contact",
        AsyncMock(return_value=None),
    )
    park = _make_gate_wrapper(
        tool_name="telegram_send_message",
        original_fn=original_tool,
        pool=approval_pool,
        expiry_hours=72,
        risk_tier=ApprovalRiskTier.MEDIUM,
        rule_precedence=(),
        butler_name="relationship",
    )
    parked = await park(
        chat_id="42",
        text="Approved callback integration proof",
        _why="The owner requested this outbound message.",
        _evidence=[],
        _blast_radius="contact",
        _reversibility="compensable",
    )
    assert parked["status"] == "pending_approval"
    action_id = UUID(parked["action_id"])
    requested_at = await approval_pool.fetchval(
        "SELECT requested_at FROM pending_actions WHERE id = $1", action_id
    )

    module = ApprovalsModule()
    await module.on_startup(config=None, db=approval_pool)
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_original_tool(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
        executed_calls.append((tool_name, tool_args))
        return {"status": "sent", "message_id": "outbound-approval-proof"}

    module.set_tool_executor(execute_original_tool)
    mcp_client = _ExecutingButlerClient(module)
    app = _protected_approvals_app(approval_pool, mcp_mgr=_ExecutingMcpManager(mcp_client))
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    owner_resolver = AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True))
    monkeypatch.setattr(telegram_bot_module, "resolve_owner_channel_via_definer", owner_resolver)
    token = mint_approval_callback_token(
        action_id=action_id,
        verb="a",
        requested_at=requested_at,
        secret=_SECRET,
    )

    try:
        handled = await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq-approve",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
        detail = await http_client.get(
            f"http://dashboard-api:41200/api/approvals/{action_id}",
            headers={APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER: _CALLBACK_CONNECTOR_TOKEN},
        )
    finally:
        await http_client.close()

    assert handled is True
    owner_resolver.assert_awaited_once_with(connector._db_pool, "telegram_bot", "9001")
    action = await approval_pool.fetchrow(
        "SELECT status, decided_by, execution_result FROM pending_actions WHERE id = $1", action_id
    )
    assert action is not None
    assert action["status"] == "executed"
    assert action["decided_by"] == "human:owner@telegram"
    assert action["execution_result"]["success"] is True
    assert action["execution_result"]["result"] == {
        "status": "sent",
        "message_id": "outbound-approval-proof",
    }
    assert executed_calls == [
        (
            "telegram_send_message",
            {"chat_id": "42", "text": "Approved callback integration proof"},
        )
    ]
    assert mcp_client.calls == [("dispatch_approved_action", {"action_id": str(action_id)})]
    assert detail.status_code == 200
    assert detail.json()["data"]["status"] == "executed"
    assert detail.json()["data"]["decided_by"] == "human:owner@telegram"
    audit = await approval_pool.fetchrow(
        "SELECT actor, action, target FROM public.audit_log WHERE target = $1", str(action_id)
    )
    assert audit is not None
    assert dict(audit) == {
        "actor": "human:owner@telegram",
        "action": "approval.approve",
        "target": str(action_id),
    }
    event_rows = await approval_pool.fetch(
        "SELECT event_type, actor FROM approval_events WHERE action_id = $1 ORDER BY occurred_at",
        action_id,
    )
    assert {(row["event_type"], row["actor"]) for row in event_rows} == {
        ("action_queued", "system:approval_gate"),
        ("action_approved", "human:owner@telegram"),
        ("approval_delivery_terminal", "human:owner@telegram"),
        ("action_execution_succeeded", "system:executor"),
    }
    assert [url.rsplit("/", 1)[-1] for url, _ in http_client.telegram_calls] == [
        "answerCallbackQuery",
        "editMessageText",
    ]
    assert http_client.telegram_calls[1][1] == {
        "chat_id": "9001",
        "message_id": 44,
        "text": "✅ Approved",
        "parse_mode": "HTML",
    }


async def test_dashboard_notify_retry_holds_row_lock_against_abandon(
    approval_pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A notification side effect cannot be abandoned after delivery begins.

    This exercises the real dashboard retry and abandonment routes against
    PostgreSQL. Approved notify runs in its owning daemon (RFC 0038 D13): the
    API dispatches ``dispatch_approved_action`` and the owner's executor hands
    the stored envelope to its authenticated approved-notify hop. That hop
    pauses; Abandon must remain blocked on the executor's row lock until the
    delivery result and terminal execution event are durable.
    """
    action_id = uuid4()
    tool_args = {
        "intent": "insight",
        "channel": "telegram",
        "recipient": "42",
        "message": "Race-proof delivery",
    }
    await approval_pool.execute(
        """
        INSERT INTO pending_actions (id, tool_name, tool_args, status)
        VALUES ($1, 'notify', $2, 'approved')
        """,
        action_id,
        tool_args,
    )
    delivery_started = asyncio.Event()
    release_delivery = asyncio.Event()
    abandon_started = asyncio.Event()
    replay_started = asyncio.Event()

    from butlers.core.approved_delivery import approved_notify_request
    from butlers.modules.approvals import module as approvals_module
    from butlers.modules.approvals import operations as approvals_operations
    from butlers.modules.approvals.approved_notify import deliver_approved_notify
    from butlers.modules.approvals.execution_context import approval_tool_args_digest
    from butlers.modules.approvals.executor import execute_approved_action

    execution_attempts = 0

    async def _observe_execution(**kwargs: Any) -> Any:
        nonlocal execution_attempts
        execution_attempts += 1
        if execution_attempts == 2:
            replay_started.set()
        return await execute_approved_action(**kwargs)

    monkeypatch.setattr(approvals_module, "execute_approved_action", _observe_execution)

    real_abandon = approvals_operations.abandon_approved_action

    async def _observe_abandon(*args: Any, **kwargs: Any) -> dict[str, Any]:
        abandon_started.set()
        return await real_abandon(*args, **kwargs)

    monkeypatch.setattr(approvals_operations, "abandon_approved_action", _observe_abandon)

    hop_calls: list[tuple[UUID, str, dict[str, Any]]] = []

    async def _blocking_approved_notify_hop(
        approved_action_id: UUID, args_digest: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        # The source's authenticated hop receives exactly what its proof binds.
        hop_calls.append((approved_action_id, args_digest, payload))
        delivery_started.set()
        await release_delivery.wait()
        return {"status": "ok", "message_id": "notify-race-proof"}

    owner_daemon = SimpleNamespace(
        config=SimpleNamespace(name="relationship"),
        _approved_notify_dispatch=_blocking_approved_notify_hop,
    )

    async def _owner_executor(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == "notify"
        return await deliver_approved_notify(owner_daemon, arguments)

    module = ApprovalsModule()
    await module.on_startup(config=None, db=approval_pool)
    module.set_tool_executor(_owner_executor)
    owner_client = _ExecutingButlerClient(module)
    app = _protected_approvals_app(approval_pool, mcp_mgr=_ExecutingMcpManager(owner_client))
    headers = {"X-API-Key": _DASHBOARD_API_KEY}

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://dashboard-api:41200"
        ) as retry_client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://dashboard-api:41200"
        ) as abandon_client,
    ):
        retry_task = asyncio.create_task(
            retry_client.post(f"/api/approvals/{action_id}/retry", headers=headers)
        )
        await asyncio.wait_for(delivery_started.wait(), timeout=2)
        replay_task = asyncio.create_task(
            retry_client.post(f"/api/approvals/{action_id}/retry", headers=headers)
        )
        await asyncio.wait_for(replay_started.wait(), timeout=2)
        abandon_task = asyncio.create_task(
            abandon_client.post(
                f"/api/approvals/{action_id}/abandon",
                json={"reason": "Owner changed their mind"},
                headers=headers,
            )
        )
        await asyncio.wait_for(abandon_started.wait(), timeout=2)

        # Give the Abandon route a scheduling turn. Before the fix it completes
        # here, marking the row abandoned while delivery is still in flight.
        await asyncio.sleep(0.05)
        abandon_blocked = not abandon_task.done()
        replay_blocked = not replay_task.done()

        release_delivery.set()
        retry_response = await asyncio.wait_for(retry_task, timeout=2)
        replay_response = await asyncio.wait_for(replay_task, timeout=2)
        abandon_response = await asyncio.wait_for(abandon_task, timeout=2)

    assert abandon_blocked, "Abandon must wait once notification delivery has begun"
    assert replay_blocked, "A concurrent retry must wait for the first execution's result"
    assert retry_response.status_code == 200, retry_response.text
    assert retry_response.json()["data"]["status"] == "executed"
    assert replay_response.status_code == 200, replay_response.text
    assert replay_response.json()["data"]["status"] == "executed"
    assert abandon_response.status_code == 409, abandon_response.text
    assert hop_calls == [
        (
            action_id,
            approval_tool_args_digest(tool_args),
            approved_notify_request("relationship", tool_args),
        )
    ]
    assert {name for name, _ in owner_client.calls} == {"dispatch_approved_action"}

    action = await approval_pool.fetchrow(
        "SELECT status, execution_result FROM pending_actions WHERE id = $1", action_id
    )
    assert action is not None
    assert action["status"] == "executed"
    assert action["execution_result"]["success"] is True
    events = await approval_pool.fetch(
        "SELECT event_type FROM approval_events WHERE action_id = $1", action_id
    )
    assert [row["event_type"] for row in events] == ["action_execution_succeeded"]


async def test_owner_reject_tap_transitions_and_audits_via_standard_approval_route(
    approval_pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _protected_approvals_app(approval_pool)

    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    owner_resolver = AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True))
    monkeypatch.setattr(telegram_bot_module, "resolve_owner_channel_via_definer", owner_resolver)

    token = mint_approval_callback_token(
        action_id=_ACTION_ID,
        verb="r",
        requested_at=_REQUESTED_AT,
        secret=_SECRET,
    )
    try:
        handled = await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq1",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await http_client.close()

    assert handled is True
    owner_resolver.assert_awaited_once_with(connector._db_pool, "telegram_bot", "9001")
    action = await approval_pool.fetchrow(
        "SELECT status, decided_by FROM pending_actions WHERE id = $1", _ACTION_ID
    )
    assert dict(action) == {"status": "rejected", "decided_by": "human:owner@telegram"}
    event_actor = await approval_pool.fetchval(
        "SELECT actor FROM approval_events WHERE action_id = $1", _ACTION_ID
    )
    assert event_actor == "human:owner@telegram"
    audit = await approval_pool.fetchrow(
        "SELECT actor, action, target FROM public.audit_log WHERE target = $1", str(_ACTION_ID)
    )
    assert dict(audit) == {
        "actor": "human:owner@telegram",
        "action": "approval.deny",
        "target": str(_ACTION_ID),
    }
    assert [url.rsplit("/", 1)[-1] for url, _ in http_client.telegram_calls] == [
        "answerCallbackQuery",
        "editMessageText",
    ]
    assert [method for method, _, _ in http_client.dashboard_calls] == ["GET", "POST"]
    for _, _, call_kwargs in http_client.dashboard_calls:
        assert call_kwargs["headers"][APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER] == (
            _CALLBACK_CONNECTOR_TOKEN
        )


async def test_non_primary_owner_tap_leaves_the_action_and_audit_stores_untouched(
    approval_pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _protected_approvals_app(approval_pool)
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    owner_resolver = AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), False))
    monkeypatch.setattr(telegram_bot_module, "resolve_owner_channel_via_definer", owner_resolver)
    token = mint_approval_callback_token(
        action_id=_ACTION_ID,
        verb="r",
        requested_at=_REQUESTED_AT,
        secret=_SECRET,
    )

    try:
        handled = await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq1",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await http_client.close()

    assert handled is True
    owner_resolver.assert_awaited_once_with(connector._db_pool, "telegram_bot", "9001")
    action = await approval_pool.fetchrow(
        "SELECT status, decided_by FROM pending_actions WHERE id = $1", _ACTION_ID
    )
    assert dict(action) == {"status": "pending", "decided_by": None}
    events = await approval_pool.fetch(
        "SELECT event_type, actor FROM approval_events WHERE action_id = $1", _ACTION_ID
    )
    assert events == []
    audit_rows = await approval_pool.fetch(
        "SELECT actor, action FROM public.audit_log WHERE target = $1", str(_ACTION_ID)
    )
    assert audit_rows == []
    assert [url.rsplit("/", 1)[-1] for url, _ in http_client.telegram_calls] == [
        "answerCallbackQuery"
    ]
    assert http_client.telegram_calls[0][1]["text"] == ""
    assert http_client.dashboard_calls == []


async def test_expired_owner_reject_tap_expires_without_human_decision_provenance(
    approval_pool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await approval_pool.execute(
        "UPDATE pending_actions SET expires_at = now() - interval '1 minute' WHERE id = $1",
        _ACTION_ID,
    )
    app = _protected_approvals_app(approval_pool)
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    monkeypatch.setattr(
        telegram_bot_module,
        "resolve_owner_channel_via_definer",
        AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True)),
    )
    token = mint_approval_callback_token(
        action_id=_ACTION_ID,
        verb="r",
        requested_at=_REQUESTED_AT,
        secret=_SECRET,
    )

    try:
        handled = await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq1",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await http_client.close()

    assert handled is True
    action = await approval_pool.fetchrow(
        "SELECT status, decided_by FROM pending_actions WHERE id = $1", _ACTION_ID
    )
    assert dict(action) == {"status": "expired", "decided_by": "system:expiry"}
    events = await approval_pool.fetch(
        "SELECT event_type, actor FROM approval_events WHERE action_id = $1 ORDER BY occurred_at",
        _ACTION_ID,
    )
    assert [dict(event) for event in events] == [
        {"event_type": "action_expired", "actor": "system:expiry"}
    ]
    audit_rows = await approval_pool.fetch(
        "SELECT actor, action FROM public.audit_log WHERE target = $1", str(_ACTION_ID)
    )
    assert audit_rows == []
    assert [url.rsplit("/", 1)[-1] for url, _ in http_client.telegram_calls] == [
        "answerCallbackQuery",
        "editMessageText",
    ]
    assert http_client.telegram_calls[0][1]["text"] == "Already handled."
    assert [method for method, _, _ in http_client.dashboard_calls] == ["GET", "POST", "GET"]
    assert http_client.dashboard_calls[1][1].endswith(f"/api/approvals/{_ACTION_ID}/deny")
    for _, _, call_kwargs in http_client.dashboard_calls:
        assert call_kwargs["headers"][APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER] == (
            _CALLBACK_CONNECTOR_TOKEN
        )


@pytest.mark.parametrize(
    "callback_headers",
    [
        {},
        {APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER: "wrong-callback-connector-token"},
    ],
    ids=["missing-credential", "wrong-credential"],
)
async def test_protected_callback_api_rejects_missing_or_wrong_connector_credential(
    approval_pool,
    callback_headers: dict[str, str],
) -> None:
    app = _protected_approvals_app(approval_pool)
    decision_headers = {
        **callback_headers,
        "X-Butlers-Decision-Actor": "owner@telegram",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dashboard-api:41200"
    ) as client:
        detail = await client.get(f"/api/approvals/{_ACTION_ID}", headers=callback_headers)
        decision = await client.post(
            f"/api/approvals/{_ACTION_ID}/deny", json={}, headers=decision_headers
        )
        unrelated = await client.get("/api/approvals", headers=callback_headers)

    assert detail.status_code == 401
    assert decision.status_code == 401
    assert unrelated.status_code == 401
    assert (
        await approval_pool.fetchval("SELECT status FROM pending_actions WHERE id = $1", _ACTION_ID)
        == "pending"
    )


async def test_callback_credential_cannot_be_used_as_a_dashboard_edit_credential(
    approval_pool,
) -> None:
    app = _protected_approvals_app(approval_pool)
    callback_headers = {APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER: _CALLBACK_CONNECTOR_TOKEN}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://dashboard-api:41200"
    ) as client:
        missing_provenance = await client.post(
            f"/api/approvals/{_ACTION_ID}/deny", json={}, headers=callback_headers
        )
        attempted_edit = await client.post(
            f"/api/approvals/{_ACTION_ID}/approve",
            json={"edits": {"chat_id": "attacker"}},
            headers={
                **callback_headers,
                "X-Butlers-Decision-Actor": "owner@telegram",
            },
        )

    assert missing_provenance.status_code == 403
    assert attempted_edit.status_code == 403
    assert (
        await approval_pool.fetchval("SELECT status FROM pending_actions WHERE id = $1", _ACTION_ID)
        == "pending"
    )


@pytest.mark.parametrize("connector_token", [None, "wrong-callback-connector-token"])
async def test_callback_without_a_valid_connector_credential_never_transitions_or_claims_success(
    approval_pool,
    monkeypatch: pytest.MonkeyPatch,
    connector_token: str | None,
) -> None:
    app = _protected_approvals_app(approval_pool)
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=connector_token,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    monkeypatch.setattr(
        telegram_bot_module,
        "resolve_owner_channel_via_definer",
        AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True)),
    )
    token = mint_approval_callback_token(
        action_id=_ACTION_ID,
        verb="r",
        requested_at=_REQUESTED_AT,
        secret=_SECRET,
    )

    try:
        handled = await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq1",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await http_client.close()

    assert handled is True
    status = await approval_pool.fetchval(
        "SELECT status FROM pending_actions WHERE id = $1", _ACTION_ID
    )
    assert status == "pending"
    assert [url.rsplit("/", 1)[-1] for url, _ in http_client.telegram_calls] == [
        "answerCallbackQuery"
    ]
    assert http_client.telegram_calls[0][1]["text"] == ""


async def _park_presented_email(approval_pool, monkeypatch: pytest.MonkeyPatch) -> tuple[UUID, str]:
    """Park an email send through the real gate and present its card (RFC 0023)."""
    from butlers.modules.approvals.delivery_recovery import (
        ApprovalDeliveryRenderer,
        ApprovalDeliveryRepository,
    )

    async def original_tool(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("The original tool must not run before the owner approves it")

    monkeypatch.setattr(
        approvals_gate_module, "resolve_action_target_contact", AsyncMock(return_value=None)
    )
    park = _make_gate_wrapper(
        tool_name="email_send_message",
        original_fn=original_tool,
        pool=approval_pool,
        expiry_hours=72,
        risk_tier=ApprovalRiskTier.MEDIUM,
        rule_precedence=(),
        butler_name="relationship",
    )
    parked = await park(
        to="dana@x.com",
        subject="Re: Thursday",
        body="Thursday at 3pm works.",
        _why="She asked for the slot.",
        _evidence=[],
        _blast_radius="contact",
        _reversibility="irreversible",
    )
    assert parked["status"] == "pending_approval"
    action_id = UUID(parked["action_id"])

    # Admission schedules the presentation from the owner's quiet-hours policy, so
    # whether it is claimable depends on the wall clock; make it due now.
    scheduled = await approval_pool.execute(
        """
        UPDATE approval_delivery_presentations AS p
           SET not_before = clock_timestamp(), next_attempt_at = clock_timestamp()
          FROM approval_delivery_intents AS i
         WHERE i.id = p.intent_id AND i.action_id = $1 AND p.state = 'ready'
        """,
        action_id,
    )
    assert scheduled == "UPDATE 1", "admission must leave one ready direct presentation"

    repository = ApprovalDeliveryRepository(approval_pool)
    claim = await repository.claim_next()
    assert claim is not None
    subject = await repository.load_render_subject(claim)
    envelope = ApprovalDeliveryRenderer(
        dashboard_base_url="https://dash.example.test"
    ).render_single(
        subject,
        owner_recipient="9001",
        owner_tokens={
            verb: mint_approval_callback_token(
                action_id=action_id,
                verb=letter,
                requested_at=subject.action["requested_at"],
                secret=_SECRET,
            )
            for verb, letter in (("approve", "a"), ("reject", "r"))
        },
    )
    assert await repository.mark_handoff_started(claim)
    return action_id, envelope["delivery"]["message"]


async def _tap_approve(
    approval_pool, monkeypatch: pytest.MonkeyPatch, action_id: UUID
) -> tuple[_CallbackHttpClient, list[tuple[str, dict[str, Any]]]]:
    requested_at = await approval_pool.fetchval(
        "SELECT requested_at FROM pending_actions WHERE id = $1", action_id
    )
    module = ApprovalsModule()
    await module.on_startup(config=None, db=approval_pool)
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    async def execute_original_tool(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
        executed_calls.append((tool_name, tool_args))
        return {"status": "sent"}

    module.set_tool_executor(execute_original_tool)
    app = _protected_approvals_app(
        approval_pool, mcp_mgr=_ExecutingMcpManager(_ExecutingButlerClient(module))
    )
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    http_client = _CallbackHttpClient(app)
    connector._http_client = http_client
    monkeypatch.setattr(
        telegram_bot_module,
        "resolve_owner_channel_via_definer",
        AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True)),
    )
    token = mint_approval_callback_token(
        action_id=action_id, verb="a", requested_at=requested_at, secret=_SECRET
    )
    try:
        await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "cbq-approve",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await http_client.close()
    return http_client, executed_calls


async def test_card_shows_stored_call_and_unchanged_tap_executes_once(
    approval_pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The presented card carries the stored recipients/body and its digest."""
    from butlers.modules.approvals.previews import args_digest

    action_id, message = await _park_presented_email(approval_pool, monkeypatch)
    stored = await approval_pool.fetchrow(
        "SELECT tool_args FROM pending_actions WHERE id = $1", action_id
    )
    assert "dana@x.com" in message and "Thursday at 3pm works." in message
    digest = await approval_pool.fetchval(
        "SELECT p.args_digest FROM approval_delivery_presentations p "
        "JOIN approval_delivery_intents i ON i.id = p.intent_id WHERE i.action_id = $1",
        action_id,
    )
    assert digest == args_digest(stored["tool_args"])

    _, executed_calls = await _tap_approve(approval_pool, monkeypatch, action_id)

    assert [name for name, _ in executed_calls] == ["email_send_message"]
    status = await approval_pool.fetchval(
        "SELECT status FROM pending_actions WHERE id = $1", action_id
    )
    assert status == "executed"


async def test_tap_after_the_call_changed_executes_nothing(
    approval_pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored call that no longer matches the presented digest is never executed."""
    action_id, _ = await _park_presented_email(approval_pool, monkeypatch)
    await approval_pool.execute(
        "UPDATE pending_actions SET tool_args = $2 WHERE id = $1",
        action_id,
        {"to": "mallory@evil.test", "subject": "Re: Thursday", "body": "Wire the money."},
    )

    http_client, executed_calls = await _tap_approve(approval_pool, monkeypatch, action_id)

    assert executed_calls == []
    status = await approval_pool.fetchval(
        "SELECT status FROM pending_actions WHERE id = $1", action_id
    )
    assert status == "pending"
    edits = [body for url, body in http_client.telegram_calls if url.endswith("editMessageText")]
    assert len(edits) == 1
    assert "changed since shown" in edits[0]["text"].lower()


async def test_authenticated_approval_preserves_long_exact_args_digest_and_final_receipt(
    approval_pool, monkeypatch
):
    """Actual callback approval executes the unchanged stored call before chunking."""
    from butlers.modules.approvals.previews import args_digest
    from butlers.modules.telegram import TelegramModule

    telegram = TelegramModule()
    telegram._db = SimpleNamespace(pool=approval_pool)
    telegram._butler_name = "relationship"
    payloads = []

    async def post(url, *, json):
        payloads.append(dict(json))
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"ok": True, "result": {"message_id": len(payloads)}},
        )

    monkeypatch.setattr(telegram, "_get_client", lambda: SimpleNamespace(post=post))
    monkeypatch.setattr(telegram, "_base_url", lambda: "https://telegram.test")
    monkeypatch.setattr(
        approvals_gate_module, "resolve_action_target_contact", AsyncMock(return_value=None)
    )
    source = "approved long text " * 600
    args = {"chat_id": "42", "text": source}
    gate = _make_gate_wrapper(
        tool_name="telegram_send_message",
        original_fn=telegram._send_message,
        pool=approval_pool,
        expiry_hours=72,
        risk_tier=ApprovalRiskTier.MEDIUM,
        rule_precedence=(),
        butler_name="relationship",
    )
    parked = await gate(
        **args,
        _why="Explicit controlled outbound request.",
        _evidence=[],
        _blast_radius="contact",
        _reversibility="compensable",
    )
    assert parked["status"] == "pending_approval" and payloads == []
    action_id = UUID(parked["action_id"])
    before = await approval_pool.fetchrow(
        "SELECT tool_args, requested_at FROM pending_actions WHERE id=$1", action_id
    )
    pinned = args_digest(before["tool_args"])
    module = ApprovalsModule()
    await module.on_startup(config=None, db=approval_pool)

    async def execute(tool_name, tool_args):
        assert tool_name == "telegram_send_message" and tool_args == args
        assert args_digest(tool_args) == pinned
        return await telegram._send_message(**tool_args)

    module.set_tool_executor(execute)
    app = _protected_approvals_app(
        approval_pool, mcp_mgr=_ExecutingMcpManager(_ExecutingButlerClient(module))
    )
    client = _CallbackHttpClient(app)
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret=_SECRET,
            approval_callback_connector_token=_CALLBACK_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    connector._http_client = client
    monkeypatch.setattr(
        telegram_bot_module,
        "resolve_owner_channel_via_definer",
        AsyncMock(return_value=(SimpleNamespace(roles=["owner"]), True)),
    )
    token = mint_approval_callback_token(
        action_id=action_id, verb="a", requested_at=before["requested_at"], secret=_SECRET
    )
    try:
        assert await connector._maybe_handle_approval_callback(
            {
                "callback_query": {
                    "id": "controlled-long-approve",
                    "data": token,
                    "from": {"id": 9001},
                    "message": {"chat": {"id": 9001}, "message_id": 44},
                }
            }
        )
    finally:
        await client.close()
    async with approval_pool.acquire() as independent:
        after = await independent.fetchrow(
            "SELECT status, tool_args, execution_result FROM pending_actions WHERE id=$1", action_id
        )
    assert after["status"] == "executed"
    assert after["tool_args"] == args and args_digest(after["tool_args"]) == pinned
    assert "".join(p["text"] for p in payloads) == source
    assert len(payloads) > 1
    result = after["execution_result"]["result"]["result"]
    assert result["message_id"] == len(payloads)
    assert result["message_ids"] == list(range(1, len(payloads) + 1))
