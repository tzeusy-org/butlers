"""Approved-action replay lineage for non-goal actions under enforcement (RFC 0038 D7, bu-m1u7zy.22).

Covers AC2 through AC6:
- AC2: Owner-decided non-goal pending actions replayed via dashboard approve/dispatch,
  Telegram callback, ``approve_action``, Retry, and deferred calendar sweep run exactly
  once under an ``approved_replay`` lineage accepted by domain verification; goal-effect
  replay remains broker-only.
- AC3: Rule-approved rows (including via Retry), goal effects, non-pending-execution rows,
  digest-mismatched rows, wire-assertion smuggling, and unrelated lineages are refused.
- AC4: Replayed writes carry fixed non-owner origin ``approved_replay``: land as
  ``third_party`` regardless of exposure, and refuse owner-class authority reports.
- AC5: Non-goal parks record exposure, origin, and D6 taint anchor from the parking call's
  lineage (``approvals_026``); unrecorded rows fail closed and replay as exposed (unit + DB).
- AC6: Any model-reachable call nested in a service tool without an admitted lineage
  (or for another tool, in a spawned task, or after replay exits) is refused.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from butlers.api.routers import approvals as approvals_router
from butlers.capability_broker.assertions import (
    LIFETIME_SECONDS,
    AssertionSigner,
    _b64,
    dashboard_assertion_payload,
    verify_assertion,
)
from butlers.capability_broker.contracts import BrokerRefused
from butlers.capability_broker.verification import (
    AssertionVerificationMiddleware,
    DomainVerifier,
    service_plane_tool_names,
)
from butlers.core import fact_authority, goal_lineage
from butlers.core.capability_json import arguments_digest, canonical_bytes
from butlers.core.goal_lineage import (
    APPROVED_REPLAY_ORIGIN,
    APPROVED_REPLAY_PRINCIPAL,
    ExposedOwnerAuthorityError,
    VerifiedLineage,
    approving_lineage,
    carrying_forward,
    current_lineage,
    event_lineage,
    is_exposed_lineage,
    lineage_scope,
    service_plane_scope,
    taint_insert,
    taint_stamp,
    unverified_call_refusal,
)
from butlers.core.runtime_probe_control.keys import VerifierKey, VerifierKeyring
from butlers.daemon import ButlerDaemon
from butlers.mcp_wrappers import _SpanWrappingMCP
from butlers.modules.approvals.execution_context import get_approval_execution_context
from butlers.modules.approvals.executor import execute_approved_action
from butlers.modules.approvals.goal_fence import GOAL_EFFECT_REQUIRES_BROKER
from butlers.modules.approvals.goal_park import GoalLineage, park_goal_effect
from butlers.modules.approvals.models import PendingAction
from butlers.modules.approvals.module import ApprovalsModule
from butlers.modules.approvals.park import (
    _capture_parking_lineage,
    park_external_proposal,
    park_pending_action,
    park_prepared_action,
)
from butlers.modules.approvals.replay_lineage import (
    APPROVED_REPLAY_REFUSED,
    ApprovedReplayRefused,
    build_approved_replay_lineage,
)
from butlers.modules.memory.content_authority import resolve_content_authority
from butlers.modules.memory.storage import _stamp_authority

_pg = pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available")
_MIGRATION = "butlers.modules.approvals.migrations.026_non_goal_park_lineage"
_ARGS: dict[str, Any] = {"recipient": "bob@example.test", "body": "hello"}


@pytest.fixture(autouse=True)
def _reset_enforcement():
    yield
    goal_lineage.set_enforcement(False)


def _approved_row(
    *,
    action_id: uuid.UUID | None = None,
    tool_name: str = "email_send_message",
    tool_args: dict[str, Any] | None = None,
    status: str = "approved",
    decided_by: str | None = "human:dashboard",
    approval_rule_id: uuid.UUID | None = None,
    execution_result: dict[str, Any] | None = None,
    goal_id: uuid.UUID | None = None,
    goal_invocation_id: uuid.UUID | None = None,
    goal_origin: str | None = None,
    park_exposed: bool | None = None,
    park_origin: str | None = None,
    park_taint_goal_id: uuid.UUID | None = None,
    park_taint_invocation_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    return {
        "id": action_id or uuid.uuid4(),
        "tool_name": tool_name,
        "tool_args": dict(_ARGS if tool_args is None else tool_args),
        "status": status,
        "requested_at": datetime(2026, 12, 7, tzinfo=UTC),
        "decided_by": decided_by,
        "decided_at": datetime(2026, 12, 7, tzinfo=UTC) if decided_by else None,
        "approval_rule_id": approval_rule_id,
        "execution_result": execution_result,
        "session_id": None,
        "origin": None,
        "goal_id": goal_id,
        "goal_invocation_id": goal_invocation_id,
        "goal_origin": goal_origin,
        "park_exposed": park_exposed,
        "park_origin": park_origin,
        "park_taint_goal_id": park_taint_goal_id,
        "park_taint_invocation_id": park_taint_invocation_id,
    }


def _goal_lineage(*, exposed: bool, origin: str = "owner", capability: str = "email_send_message"):
    return VerifiedLineage(
        goal_id=uuid.uuid4(),
        invocation_id=uuid.uuid4(),
        depth=0,
        origin=origin,
        exposed=exposed,
        capability=capability,
        args_digest=arguments_digest(_ARGS),
        call_id=uuid.uuid4(),
    )


def _dashboard_lineage(capability: str = "email_send_message") -> VerifiedLineage:
    return VerifiedLineage.from_payload(
        dashboard_assertion_payload(
            audience="messenger", capability=capability, arguments=_ARGS, now=1_800_000_000
        )
    )


class _InMemoryApprovalsDB:
    """Minimal in-memory store faithful to the executor's SELECT/UPDATE queries."""

    def __init__(self) -> None:
        self.actions: dict[uuid.UUID, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    def put(self, row: dict[str, Any]) -> uuid.UUID:
        aid = row["id"]
        self.actions[aid] = dict(row)
        return aid

    async def fetchval(self, query: str, *_args: Any) -> Any:
        if "clock_timestamp" in query:
            return datetime.now(UTC)
        return None

    async def fetch(self, _query: str, *_args: Any) -> list[Any]:
        return []

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        if "FROM pending_actions" in query and args:
            return self.actions.get(args[0])
        if "UPDATE pending_actions" in query and "RETURNING" in query:
            action_id = next((a for a in reversed(args) if isinstance(a, uuid.UUID)), None)
            if action_id is None or action_id not in self.actions:
                return None
            row = self.actions[action_id]
            if row["status"] != "pending":
                return None
            row["status"] = args[0]
            row["decided_by"] = args[1]
            row["decided_at"] = args[2]
            return dict(row)
        return None

    async def execute(self, query: str, *args: Any) -> str:
        if "UPDATE pending_actions" in query and "SET status = $1, execution_result = $2" in query:
            status, exec_result, decided_at, action_id, expected_status = args
            row = self.actions.get(action_id)
            if row is None or row["status"] != expected_status:
                return "UPDATE 0"
            row["status"] = status
            row["execution_result"] = exec_result
            row["decided_at"] = decided_at
            return "UPDATE 1"
        if "INSERT INTO approval_events" in query:
            self.events.append({"args": args})
            return "INSERT 0 1"
        return "OK"


@asynccontextmanager
async def _enforced_approvals_domain(
    db: _InMemoryApprovalsDB,
    *,
    butler_name: str = "messenger",
    tool_name: str = "email_send_message",
    aliases: dict[str, str] | None = None,
    handler_side_effect: Any = None,
):
    """Build a real FastMCP + _SpanWrappingMCP + AssertionVerificationMiddleware domain."""
    server = FastMCP(butler_name)
    proxy = _SpanWrappingMCP(
        server, butler_name, module_name=butler_name, is_messenger=(butler_name == "messenger")
    )
    observed: list[dict[str, Any]] = []
    call_count = 0

    async def _run_target(kwargs: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        lin = current_lineage()
        observed.append(
            {
                "args": dict(kwargs),
                "lineage": lin,
                "taint": taint_stamp(),
                "exposed": is_exposed_lineage(),
                "event_lineage": event_lineage(),
                "approval_ctx": get_approval_execution_context(
                    tool_name=tool_name, tool_args=kwargs
                ),
                "approving_lineage": approving_lineage(tool_name, kwargs),
            }
        )
        if handler_side_effect is not None:
            result = handler_side_effect(kwargs, call_count)
            if asyncio.iscoroutine(result):
                return await result
            return result
        return {"status": "sent", "calls": call_count}

    if tool_name == "calendar_update_event":

        @proxy.tool(name="calendar_update_event")
        async def calendar_update_event(
            event_id: str,
            calendar_id: str,
            title: str | None = None,
            start_at: str | None = None,
            end_at: str | None = None,
            all_day: bool | None = None,
            timezone: str | None = None,
            description: str | None = None,
            body: str | None = None,
            location: str | None = None,
            attendees: list[str] | None = None,
            recurrence_rule: str | None = None,
            recurrence_scope: str = "series",
            instance_start_at: str | None = None,
            color_id: str | None = None,
            conflict_policy: str | None = None,
            entity_ids: list[str] | None = None,
            clear_entity_ids: bool = False,
            request_id: str | None = None,
        ) -> dict[str, Any]:
            return await _run_target(
                {
                    "title": title,
                    "start_at": start_at,
                    "end_at": end_at,
                    "all_day": all_day,
                    "timezone": timezone,
                    "description": description,
                    "body": body,
                    "location": location,
                    "attendees": attendees,
                    "recurrence_rule": recurrence_rule,
                    "recurrence_scope": recurrence_scope,
                    "instance_start_at": instance_start_at,
                    "color_id": color_id,
                    "calendar_id": calendar_id,
                    "conflict_policy": conflict_policy,
                    "entity_ids": entity_ids,
                    "clear_entity_ids": clear_entity_ids,
                    "request_id": request_id,
                    "event_id": event_id,
                }
            )

    elif tool_name == "memory_entity_merge":

        @proxy.tool(name="memory_entity_merge")
        async def memory_entity_merge(
            source_entity_id: str, target_entity_id: str
        ) -> dict[str, Any]:
            return await _run_target(
                {"source_entity_id": source_entity_id, "target_entity_id": target_entity_id}
            )

    else:

        @proxy.tool(name=tool_name)
        async def email_send_message(recipient: str, body: str) -> dict[str, Any]:
            return await _run_target({"recipient": recipient, "body": body})

    @proxy.tool(name="other_model_tool")
    async def other_model_tool(note: str = "x") -> dict[str, Any]:
        return {"note": note}

    module = ApprovalsModule()
    module._db = db
    module._butler_name = butler_name
    module._tool_metadata = {}
    alias_map = dict(aliases or {})

    async def _daemon_executor(name: str, args: dict[str, Any]) -> Any:
        executable = alias_map.get(name, name)
        tool_obj = await server.get_tool(executable)
        if tool_obj is None:
            raise RuntimeError(f"No registered handler for approved tool: {executable}")
        return await tool_obj.fn(**args)

    _daemon_executor.resolve_tool_name = lambda name, _m=alias_map: _m.get(name, name)  # type: ignore[attr-defined]
    module.set_tool_executor(_daemon_executor)

    @proxy.tool(name="dispatch_approved_action")
    async def dispatch_approved_action(action_id: str) -> dict[str, Any]:
        return await module._dispatch_approved_action_by_id(action_id)

    @proxy.tool(name="approve_action")
    async def approve_action(action_id: str, create_rule: bool = False) -> dict[str, Any]:
        return await module._approve_action(
            action_id,
            create_rule=create_rule,
            actor={"type": "human", "id": "owner@cli", "authenticated": True},
        )

    @proxy.tool(name="service_bypass_probe")
    async def service_bypass_probe() -> dict[str, Any]:
        tool_obj = await server.get_tool(tool_name)
        try:
            await tool_obj.fn(**_ARGS)
            return {"nested": "ran"}
        except ToolError:
            return {"nested": "refused"}

    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    keyring = VerifierKeyring(
        VerifierKey(
            signer.kid,
            signer.ed25519.public_key().public_bytes_raw(),
            datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    verifier = DomainVerifier(butler_name, keyring, started_at=int(time.time()) - 5)
    service_tools = service_plane_tool_names() | {"service_bypass_probe"}
    server.middleware.insert(
        0, AssertionVerificationMiddleware(verifier, service_tools=service_tools)
    )
    goal_lineage.set_enforcement(True)

    app = ButlerDaemon._build_mcp_http_app(server, butler_name=butler_name)
    streamable = app._app._app

    async def mcp_call(name: str, arguments: dict[str, Any]) -> tuple[bool, Any]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://domain"
        ) as client:
            init = await client.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            sid = init.headers.get("mcp-session-id")
            headers = {"Accept": "application/json, text/event-stream"}
            if sid:
                headers["mcp-session-id"] = sid
            resp = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            body = resp.text
            for line in body.splitlines():
                if line.startswith("data: "):
                    msg = json.loads(line[len("data: ") :])
                    res = msg.get("result", {})
                    content = res.get("content") or []
                    payload = json.loads(content[0]["text"]) if content else res
                    return bool(res.get("isError")), payload
            msg = resp.json()
            res = msg.get("result", {})
            content = res.get("content") or []
            payload = json.loads(content[0]["text"]) if content else res
            return bool(res.get("isError")), payload

    async with streamable.lifespan(streamable):
        yield SimpleNamespace(
            server=server,
            module=module,
            mcp_call=mcp_call,
            observed=observed,
            calls=lambda: call_count,
        )


# --- AC2: Every non-goal replay executor path runs once under approved_replay ------------


@pytest.mark.unit
@pytest.mark.parametrize("decided_by", ["human:dashboard", "human:owner@telegram"])
async def test_dashboard_and_telegram_dispatch_replay_once_under_enforcement(
    decided_by: str,
) -> None:
    db = _InMemoryApprovalsDB()
    taint_goal, taint_inv = uuid.uuid4(), uuid.uuid4()
    action_id = db.put(
        _approved_row(
            decided_by=decided_by,
            park_exposed=True,
            park_origin="third_party",
            park_taint_goal_id=taint_goal,
            park_taint_invocation_id=taint_inv,
        )
    )
    async with _enforced_approvals_domain(db) as dom:
        is_err, result = await dom.mcp_call(
            "dispatch_approved_action", {"action_id": str(action_id)}
        )
        assert not is_err
        assert result["status"] == "executed"
        assert dom.calls() == 1

        # Second dispatch returns the persisted result and never re-runs the tool.
        is_err2, result2 = await dom.mcp_call(
            "dispatch_approved_action", {"action_id": str(action_id)}
        )
        assert not is_err2
        assert result2["status"] == "executed"
        assert dom.calls() == 1

    seen = dom.observed[0]
    lin: VerifiedLineage = seen["lineage"]
    assert (lin.principal, lin.origin, lin.depth) == (
        APPROVED_REPLAY_PRINCIPAL,
        APPROVED_REPLAY_ORIGIN,
        0,
    )
    assert (lin.goal_id, lin.invocation_id, lin.effect_id) == (None, None, None)
    assert lin.approval_ref == str(action_id)
    assert lin.args_digest == arguments_digest(_ARGS)
    assert lin.exposed is True
    assert seen["taint"] == (taint_goal, taint_inv)
    assert seen["approving_lineage"] is None
    assert seen["approval_ctx"] is not None and seen["approval_ctx"].goal_args_digest is None


@pytest.mark.unit
async def test_approve_action_service_tool_replays_once_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    action_id = db.put(
        _approved_row(
            status="pending",
            decided_by=None,
            park_exposed=False,
            park_origin="owner",
        )
    )
    async with _enforced_approvals_domain(db) as dom:
        is_err, result = await dom.mcp_call("approve_action", {"action_id": str(action_id)})
        assert not is_err
        assert result["status"] == "executed"
        assert dom.calls() == 1

        # Repeating approve_action on the executed row is refused without re-running.
        _, repeat = await dom.mcp_call("approve_action", {"action_id": str(action_id)})
        assert "error" in repeat
        assert dom.calls() == 1

    lin: VerifiedLineage = dom.observed[0]["lineage"]
    assert lin.principal == APPROVED_REPLAY_PRINCIPAL
    assert lin.origin == APPROVED_REPLAY_ORIGIN
    assert lin.exposed is False
    assert dom.observed[0]["taint"] == (None, None)


@pytest.mark.unit
async def test_retry_path_replays_failed_owner_action_once_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    action_id = db.put(_approved_row(decided_by="human:dashboard"))

    def fail_once(_args: dict[str, Any], attempt: int) -> dict[str, Any]:
        if attempt == 1:
            raise RuntimeError("transient provider outage")
        return {"status": "sent", "attempt": attempt}

    async with _enforced_approvals_domain(db, handler_side_effect=fail_once) as dom:
        # First attempt fails and leaves status='approved' with execution_result=None.
        _, first = await dom.mcp_call("dispatch_approved_action", {"action_id": str(action_id)})
        assert "error" in first
        assert db.actions[action_id]["status"] == "approved"
        assert db.actions[action_id]["execution_result"] is None

        # Retry route dispatches via MCP dispatch_approved_action and succeeds once.
        class _FakeMCPClient:
            async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
                is_err, payload = await dom.mcp_call(name, arguments)
                return SimpleNamespace(
                    is_error=is_err,
                    content=[SimpleNamespace(text=json.dumps(payload))],
                )

        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=db)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(
                approvals_router, "_find_action_pool", AsyncMock(return_value=("messenger", pool))
            ),
            patch.object(
                approvals_router,
                "_get_approved_dispatch_client",
                AsyncMock(return_value=_FakeMCPClient()),
            ),
            patch.object(approvals_router, "_resolve_target_contact", AsyncMock(return_value=None)),
        ):
            response = await approvals_router.retry_action(
                str(action_id), db_mgr=MagicMock(), mcp_mgr=MagicMock()
            )
            assert response.data.status == "executed"
            assert dom.calls() == 2

            # A second Retry sees status='executed' and returns 409 without re-running.
            with pytest.raises(HTTPException) as exc_info:
                await approvals_router.retry_action(
                    str(action_id), db_mgr=MagicMock(), mcp_mgr=MagicMock()
                )
            assert exc_info.value.status_code == 409
            assert dom.calls() == 2


@pytest.mark.unit
async def test_calendar_sweep_execute_approved_card_replays_once_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    cal_args = {
        "event_id": "evt-1",
        "calendar_id": "owner@example.test",
        "start_at": "2026-12-08T10:00:00Z",
    }
    action_id = db.put(
        _approved_row(
            tool_name="calendar_update_event",
            tool_args=cal_args,
            decided_by="human:owner",
            park_exposed=False,
            park_origin="owner",
        )
    )
    async with _enforced_approvals_domain(
        db, butler_name="general", tool_name="calendar_update_event"
    ) as dom:
        ran = await dom.module.execute_approved_card(
            action_id, tool_names=frozenset({"calendar_update_event", "calendar_respond"})
        )
        assert ran is True
        assert db.actions[action_id]["status"] == "executed"
        assert dom.calls() == 1

        # Second sweep sees executed status and never runs again.
        ran_again = await dom.module.execute_approved_card(
            action_id, tool_names=frozenset({"calendar_update_event", "calendar_respond"})
        )
        assert ran_again is False
        assert dom.calls() == 1

    lin: VerifiedLineage = dom.observed[0]["lineage"]
    assert lin.principal == APPROVED_REPLAY_PRINCIPAL
    assert lin.capability == "calendar_update_event"
    assert lin.approval_ref == str(action_id)


@pytest.mark.unit
async def test_legacy_alias_action_binds_registered_capability_name_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    merge_args = {"source_entity_id": str(uuid.uuid4()), "target_entity_id": str(uuid.uuid4())}
    action_id = db.put(
        _approved_row(
            tool_name="entity_merge",
            tool_args=merge_args,
            decided_by="human:dashboard",
            goal_origin="legacy",
        )
    )
    async with _enforced_approvals_domain(
        db,
        butler_name="relationship",
        tool_name="memory_entity_merge",
        aliases={"entity_merge": "memory_entity_merge"},
    ) as dom:
        is_err, result = await dom.mcp_call(
            "dispatch_approved_action", {"action_id": str(action_id)}
        )
        assert not is_err
        assert result["status"] == "executed"
        assert dom.calls() == 1
        assert dom.observed[0]["lineage"].capability == "memory_entity_merge"


# --- AC3: Refusals per check -------------------------------------------------------------


@pytest.mark.unit
def test_build_approved_replay_refuses_rule_approved_and_non_human_deciders() -> None:
    rule_id = uuid.uuid4()
    for bad in (
        _approved_row(approval_rule_id=rule_id, decided_by=f"rule:{rule_id}"),
        _approved_row(approval_rule_id=rule_id, decided_by="human:dashboard"),
        _approved_row(approval_rule_id=None, decided_by=f"rule:{rule_id}"),
        _approved_row(approval_rule_id=None, decided_by="role:owner"),
        _approved_row(approval_rule_id=None, decided_by="system:auto"),
        _approved_row(approval_rule_id=None, decided_by="human:"),
        _approved_row(approval_rule_id=None, decided_by="human:   "),
        _approved_row(approval_rule_id=None, decided_by=None),
    ):
        with pytest.raises(ApprovedReplayRefused) as exc_info:
            build_approved_replay_lineage(
                bad,
                action_id=bad["id"],
                tool_name=bad["tool_name"],
                tool_args=bad["tool_args"],
            )
        assert exc_info.value.code == APPROVED_REPLAY_REFUSED


@pytest.mark.unit
async def test_retry_of_rule_approved_row_is_refused_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    rule_id = uuid.uuid4()
    action_id = db.put(_approved_row(approval_rule_id=rule_id, decided_by=f"rule:{rule_id}"))

    async with _enforced_approvals_domain(db) as dom:

        class _FakeMCPClient:
            async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
                is_err, payload = await dom.mcp_call(name, arguments)
                return SimpleNamespace(
                    is_error=is_err,
                    content=[SimpleNamespace(text=json.dumps(payload))],
                )

        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=db)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)

        with (
            patch.object(
                approvals_router, "_find_action_pool", AsyncMock(return_value=("messenger", pool))
            ),
            patch.object(
                approvals_router,
                "_get_approved_dispatch_client",
                AsyncMock(return_value=_FakeMCPClient()),
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await approvals_router.retry_action(
                    str(action_id), db_mgr=MagicMock(), mcp_mgr=MagicMock()
                )
            assert exc_info.value.status_code == 422
            assert dom.calls() == 0

        # Calendar sweep also refuses a rule-approved card under enforcement.
        assert (
            await dom.module.execute_approved_card(
                action_id, tool_names=frozenset({"email_send_message"})
            )
            is False
        )
        assert dom.calls() == 0


@pytest.mark.unit
def test_build_approved_replay_refuses_goal_effects() -> None:
    for bad in (
        _approved_row(goal_id=uuid.uuid4(), goal_invocation_id=uuid.uuid4(), goal_origin="owner"),
        _approved_row(goal_invocation_id=uuid.uuid4()),
        _approved_row(goal_origin="third_party"),
    ):
        with pytest.raises(ApprovedReplayRefused) as exc_info:
            build_approved_replay_lineage(
                bad,
                action_id=bad["id"],
                tool_name=bad["tool_name"],
                tool_args=bad["tool_args"],
            )
        assert exc_info.value.code == GOAL_EFFECT_REQUIRES_BROKER


@pytest.mark.unit
async def test_goal_effect_stays_broker_only_under_enforcement() -> None:
    db = _InMemoryApprovalsDB()
    action_id = db.put(
        _approved_row(goal_id=uuid.uuid4(), goal_invocation_id=uuid.uuid4(), goal_origin="owner")
    )
    async with _enforced_approvals_domain(db) as dom:
        _, result = await dom.mcp_call("dispatch_approved_action", {"action_id": str(action_id)})
        assert result["error_code"] == GOAL_EFFECT_REQUIRES_BROKER
        assert dom.calls() == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "exec_result"),
    [
        ("pending", None),
        ("rejected", None),
        ("expired", None),
        ("abandoned", None),
        ("cancelled", None),
        ("executed", {"success": True}),
        ("approved", {"status": "claimed"}),
    ],
)
def test_build_approved_replay_refuses_non_pending_execution_rows(
    status: str, exec_result: dict[str, Any] | None
) -> None:
    row = _approved_row(status=status, execution_result=exec_result)
    with pytest.raises(ApprovedReplayRefused) as exc_info:
        build_approved_replay_lineage(
            row,
            action_id=row["id"],
            tool_name=row["tool_name"],
            tool_args=row["tool_args"],
        )
    assert exc_info.value.code == APPROVED_REPLAY_REFUSED


@pytest.mark.unit
async def test_executor_refuses_digest_mismatched_and_wrong_tool_rows_under_enforcement() -> None:
    goal_lineage.set_enforcement(True)
    db = _InMemoryApprovalsDB()
    action_id = db.put(_approved_row(tool_name="email_send_message", tool_args=_ARGS))
    ran = 0

    async def tool_fn(**_kwargs: Any) -> dict[str, Any]:
        nonlocal ran
        ran += 1
        return {"ok": True}

    tampered = await execute_approved_action(
        db, action_id, "email_send_message", {**_ARGS, "recipient": "evil@example.test"}, tool_fn
    )
    assert (tampered.success, tampered.code) == (False, APPROVED_REPLAY_REFUSED)
    assert ran == 0

    wrong_tool = await execute_approved_action(db, action_id, "other_model_tool", _ARGS, tool_fn)
    assert (wrong_tool.success, wrong_tool.code) == (False, APPROVED_REPLAY_REFUSED)
    assert ran == 0

    # Also verify non-pending status (approved with non-null execution_result) is refused in executor.
    claimed_id = db.put(_approved_row(execution_result={"status": "claimed"}))
    claimed = await execute_approved_action(db, claimed_id, "email_send_message", _ARGS, tool_fn)
    assert (claimed.success, claimed.code) == (False, APPROVED_REPLAY_REFUSED)
    assert ran == 0


@pytest.mark.unit
def test_wire_assertion_and_from_payload_refuse_approved_replay() -> None:
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    now = 1_800_000_000
    payload = {
        "aud": "messenger",
        "principal": APPROVED_REPLAY_PRINCIPAL,
        "goal_id": None,
        "invocation_id": None,
        "depth": 0,
        "origin": APPROVED_REPLAY_ORIGIN,
        "exposed": False,
        "capability": "email_send_message",
        "args_digest": arguments_digest(_ARGS),
        "call_id": str(uuid.uuid4()),
        "effect_id": None,
        "approval_ref": str(uuid.uuid4()),
        "exp": now + LIFETIME_SECONDS,
    }
    with pytest.raises(ValueError):
        signer.sign(payload)
    with pytest.raises(ValueError, match="approved_replay"):
        VerifiedLineage.from_payload(payload)
    # Even a canonically signed Ed25519 JWS carrying approved_replay is refused by verify_assertion.
    header = _b64(canonical_bytes({"alg": "EdDSA", "kid": signer.kid}))
    body = _b64(canonical_bytes(payload))
    sig = _b64(signer.ed25519.sign(f"{header}.{body}".encode("ascii")))
    signed_approved_replay = f"{header}.{body}.{sig}"
    with pytest.raises(BrokerRefused):
        verify_assertion(
            signed_approved_replay,
            keys={"broker-1": signer.ed25519.public_key()},
            audience="messenger",
            capability="email_send_message",
            arguments=_ARGS,
            now=now,
            claim_call_id=lambda _c, _e: True,
        )


# --- AC4: Fixed non-owner origin approved_replay; no owner authority ---------------------


@pytest.mark.unit
@pytest.mark.parametrize("park_exposed", [False, True, None])
async def test_approved_replay_writes_never_get_owner_authority_and_refuse_owner_reports(
    park_exposed: bool | None,
) -> None:
    owner_id = uuid.uuid4()
    row = _approved_row(park_exposed=park_exposed, park_origin="owner")
    lineage = build_approved_replay_lineage(
        row, action_id=row["id"], tool_name=row["tool_name"], tool_args=row["tool_args"]
    )
    assert lineage.origin == APPROVED_REPLAY_ORIGIN
    assert lineage.exposed is (park_exposed is not False)

    routed_owner = {
        "source_entity_id": str(owner_id),
        "source_endpoint": {"channel": "telegram_bot", "identity": "111"},
    }
    with (
        lineage_scope(lineage),
        patch(
            "butlers.modules.memory.content_authority.fetch_owner_entity_id",
            AsyncMock(return_value=owner_id),
        ),
    ):
        assert (await resolve_content_authority(None, routed_owner)).authority == "third_party"
        assert fact_authority.current_fact_write_context().authority == "third_party"

        for owner_auth in ("owner", "owner_device"):
            with pytest.raises(ExposedOwnerAuthorityError):
                await _stamp_authority(None, owner_auth, owner_id)

            token = fact_authority._current_report.set(fact_authority.FactWriteContext(owner_auth))
            try:
                with pytest.raises(ExposedOwnerAuthorityError):
                    fact_authority.current_fact_write_context()
            finally:
                fact_authority._current_report.reset(token)


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_fields",
    [
        {"origin": "owner"},
        {"origin": "system"},
        {"origin": "third_party"},
        {"depth": 1},
        {"goal_id": uuid.uuid4()},
        {"invocation_id": uuid.uuid4()},
        {"effect_id": uuid.uuid4()},
        {"approval_ref": None},
        {"approval_ref": "not-a-uuid"},
        {"args_digest": "short"},
        {"wire_verified": True},
        {"conditional": "replan_move"},
        {"exposed": False, "taint_goal_id": uuid.uuid4(), "taint_invocation_id": uuid.uuid4()},
        {"exposed": True, "taint_goal_id": uuid.uuid4(), "taint_invocation_id": None},
    ],
)
def test_approved_replay_lineage_rejects_invalid_shapes(bad_fields: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "principal": APPROVED_REPLAY_PRINCIPAL,
        "origin": APPROVED_REPLAY_ORIGIN,
        "goal_id": None,
        "invocation_id": None,
        "depth": 0,
        "exposed": False,
        "capability": "email_send_message",
        "args_digest": arguments_digest(_ARGS),
        "call_id": uuid.uuid4(),
        "effect_id": None,
        "approval_ref": str(uuid.uuid4()),
    }
    with pytest.raises(ValueError):
        VerifiedLineage(**{**base, **bad_fields})


# --- AC5: Non-goal park lineage capture (unit + migration chain + Postgres DB) -----------


@pytest.mark.unit
def test_approvals_026_follows_goal_audience_and_guards_downgrade(monkeypatch) -> None:
    migration = importlib.import_module(_MIGRATION)
    assert (migration.revision, migration.down_revision) == ("approvals_026", "approvals_025")
    statements: list[str] = []
    monkeypatch.setattr(migration, "op", SimpleNamespace(execute=statements.append))
    migration.downgrade()
    assert len(statements) == 1
    assert "Cannot downgrade approvals_026" in statements[0]


@pytest.mark.unit
def test_capture_parking_lineage_covers_exposed_unexposed_carried_and_unrecorded() -> None:
    assert _capture_parking_lineage() is None

    exposed_goal = _goal_lineage(exposed=True, origin="third_party")
    with lineage_scope(exposed_goal):
        captured = _capture_parking_lineage()
        assert captured is not None
        assert (captured.exposed, captured.origin) == (True, "third_party")
        assert (captured.taint_goal_id, captured.taint_invocation_id) == (
            exposed_goal.goal_id,
            exposed_goal.invocation_id,
        )

    with lineage_scope(_dashboard_lineage()):
        captured = _capture_parking_lineage()
        assert captured is not None
        assert (captured.exposed, captured.origin) == (False, "owner")
        assert (captured.taint_goal_id, captured.taint_invocation_id) == (None, None)

    src_goal, src_inv = uuid.uuid4(), uuid.uuid4()
    carried = {
        "taint_goal_id": src_goal,
        "taint_invocation_id": src_inv,
        "content_authority": "third_party",
        "authority_entity_id": None,
    }
    with carrying_forward(carried):
        captured = _capture_parking_lineage()
        assert captured is not None
        assert (captured.exposed, captured.origin) == (True, None)
        assert (captured.taint_goal_id, captured.taint_invocation_id) == (src_goal, src_inv)


@pytest.mark.unit
def test_unrecorded_row_fails_closed_as_exposed_on_replay() -> None:
    row = _approved_row(
        park_exposed=None,
        park_origin=None,
        park_taint_goal_id=None,
        park_taint_invocation_id=None,
    )
    lineage = build_approved_replay_lineage(
        row, action_id=row["id"], tool_name=row["tool_name"], tool_args=row["tool_args"]
    )
    assert lineage.exposed is True
    assert (lineage.taint_goal_id, lineage.taint_invocation_id) == (None, None)
    with lineage_scope(lineage):
        assert is_exposed_lineage() is True
        assert taint_stamp() == (None, None)
        assert taint_insert(3).columns == ""

    # Positive companion: an explicitly unexposed park replays with exposed=False.
    clean_row = _approved_row(park_exposed=False, park_origin="owner")
    clean_lineage = build_approved_replay_lineage(
        clean_row,
        action_id=clean_row["id"],
        tool_name=clean_row["tool_name"],
        tool_args=clean_row["tool_args"],
    )
    assert clean_lineage.exposed is False
    with lineage_scope(clean_lineage):
        assert is_exposed_lineage() is False


@pytest.mark.unit
async def test_park_pending_action_writes_park_lineage_columns_only_when_captured() -> None:
    from contextlib import asynccontextmanager

    executed: list[tuple[str, tuple[Any, ...]]] = []

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetchrow(self, _query: str, *_args: Any) -> Any:
            return None

        async def execute(self, query: str, *args: Any) -> str:
            if "INSERT INTO pending_actions" in query:
                executed.append((query, args))
            return "OK"

    conn = _FakeConn()
    now = datetime.now(UTC)
    with patch(
        "butlers.modules.approvals.park.read_approval_delivery_rollout",
        AsyncMock(return_value=SimpleNamespace(admission_enabled=False)),
    ):
        # No lineage: pre-approvals_026 13-column INSERT (no park_* columns named).
        await park_pending_action(
            conn,
            action_id=uuid.uuid4(),
            tool_name="email_send_message",
            tool_args=_ARGS,
            agent_summary=None,
            requested_at=now,
            expires_at=now + timedelta(hours=1),
            origin_butler="messenger",
        )
        # Exposed goal lineage: records park_exposed, park_origin, and taint UUID pair.
        exposed_goal = _goal_lineage(exposed=True, origin="third_party")
        with lineage_scope(exposed_goal):
            await park_pending_action(
                conn,
                action_id=uuid.uuid4(),
                tool_name="email_send_message",
                tool_args=_ARGS,
                agent_summary=None,
                requested_at=now,
                expires_at=now + timedelta(hours=1),
                origin_butler="messenger",
            )

    (unrec_sql, unrec_params), (rec_sql, rec_params) = executed
    assert "park_exposed" not in unrec_sql and len(unrec_params) == 13
    assert "park_exposed, park_origin, park_taint_goal_id" in rec_sql
    assert rec_params[-4:] == (
        True,
        "third_party",
        exposed_goal.goal_id,
        exposed_goal.invocation_id,
    )


# --- AC6: Nested model-reachable calls without admitted lineage are refused --------------


@pytest.mark.unit
async def test_nested_model_reachable_call_in_service_tool_without_lineage_is_refused() -> None:
    db = _InMemoryApprovalsDB()
    async with _enforced_approvals_domain(db) as dom:
        is_err, result = await dom.mcp_call("service_bypass_probe", {})
        assert not is_err
        assert result == {"nested": "refused"}
        assert dom.calls() == 0


@pytest.mark.unit
async def test_approved_replay_blocks_other_tools_spawned_tasks_and_outer_service_marker() -> None:
    db = _InMemoryApprovalsDB()
    action_id = db.put(_approved_row(decided_by="human:dashboard"))
    checks: dict[str, Any] = {}
    server_ref: list[Any] = []

    async def probe_inside_replay(_args: dict[str, Any], _attempt: int) -> dict[str, Any]:
        # A second synchronous call to the same wrapped tool in this scope is refused (one-shot).
        same_tool = await server_ref[0].get_tool("email_send_message")
        try:
            await same_tool.fn(**_ARGS)
            checks["same_task_second_call"] = False
        except ToolError:
            checks["same_task_second_call"] = True
        # Different model-reachable tool is refused.
        checks["other_tool"] = unverified_call_refusal("other_model_tool") is not None
        # Enclosing service-plane marker is cleared inside lineage_scope.
        checks["outer_service_tool"] = (
            unverified_call_refusal("dispatch_approved_action") is not None
        )
        # Spawned task cannot invoke even the replayed tool itself.
        checks["spawned_same_tool"] = (
            await asyncio.create_task(_refusal_for("email_send_message")) is not None
        )
        # Active handler still sees its own lineage after the one-shot wrapper token is spent.
        checks["lineage_still_bound"] = (
            current_lineage() is not None
            and current_lineage().principal == APPROVED_REPLAY_PRINCIPAL
        )
        return {"status": "sent"}

    async with _enforced_approvals_domain(db, handler_side_effect=probe_inside_replay) as dom:
        server_ref.append(dom.server)
        is_err, result = await dom.mcp_call(
            "dispatch_approved_action", {"action_id": str(action_id)}
        )
        assert not is_err
        assert result["status"] == "executed"
        assert dom.calls() == 1

    assert checks == {
        "same_task_second_call": True,
        "other_tool": True,
        "outer_service_tool": True,
        "spawned_same_tool": True,
        "lineage_still_bound": True,
    }

    # Outside lineage_scope, even inside service_plane_scope, the model tool is refused.
    goal_lineage.set_enforcement(True)
    with service_plane_scope("dispatch_approved_action"):
        assert unverified_call_refusal("dispatch_approved_action") is None
        assert unverified_call_refusal("email_send_message") is not None


async def _refusal_for(tool_name: str) -> dict[str, Any] | None:
    return unverified_call_refusal(tool_name)


@pytest.mark.unit
async def test_unrelated_outer_verified_lineage_cannot_replay_another_tool() -> None:
    goal_lineage.set_enforcement(True)
    db = _InMemoryApprovalsDB()
    action_id = db.put(_approved_row(tool_name="email_send_message", tool_args=_ARGS))
    ran = 0

    async def tool_fn(**_kwargs: Any) -> dict[str, Any]:
        nonlocal ran
        ran += 1
        return {"ok": True}

    with lineage_scope(_goal_lineage(exposed=False, capability="other_model_tool")):
        res = await execute_approved_action(db, action_id, "email_send_message", _ARGS, tool_fn)
    assert (res.success, res.code) == (False, APPROVED_REPLAY_REFUSED)
    assert ran == 0


@pytest.mark.unit
async def test_nested_execute_approved_action_under_active_approved_replay_is_refused() -> None:
    """Re-entering execute_approved_action for the same tool under approved_replay is refused."""
    goal_lineage.set_enforcement(True)
    db = _InMemoryApprovalsDB()
    outer_row = _approved_row(tool_name="email_send_message", tool_args=_ARGS)
    outer_id = db.put(outer_row)
    rule_id = uuid.uuid4()
    inner_rule_id = db.put(
        _approved_row(
            tool_name="email_send_message",
            tool_args=_ARGS,
            approval_rule_id=rule_id,
            decided_by=f"rule:{rule_id}",
        )
    )
    inner_human_id = db.put(_approved_row(tool_name="email_send_message", tool_args=_ARGS))
    outer_lineage = build_approved_replay_lineage(
        outer_row, action_id=outer_id, tool_name="email_send_message", tool_args=_ARGS
    )
    ran = 0

    async def tool_fn(**_kwargs: Any) -> dict[str, Any]:
        nonlocal ran
        ran += 1
        return {"ok": True}

    with lineage_scope(outer_lineage):
        res_rule = await execute_approved_action(
            db, inner_rule_id, "email_send_message", _ARGS, tool_fn
        )
        res_other = await execute_approved_action(
            db, inner_human_id, "email_send_message", _ARGS, tool_fn
        )
    assert (res_rule.success, res_rule.code) == (False, APPROVED_REPLAY_REFUSED)
    assert (res_other.success, res_other.code) == (False, APPROVED_REPLAY_REFUSED)
    assert ran == 0


# --- AC5 Real-Postgres DB Integration Tests ----------------------------------------------


@pytest.fixture
async def approvals_pool(db):
    pool = await db("core", "approvals")
    await pool.execute(
        "UPDATE public.approvals_policy SET quiet_start_hour = NULL, quiet_end_hour = NULL, "
        "timezone = 'UTC' WHERE id = 1"
    )
    return pool


@_pg
@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_db_non_goal_park_records_lineage_and_unrecorded_replays_exposed(
    approvals_pool,
) -> None:
    now = datetime.now(UTC)
    expires = now + timedelta(hours=48)
    goal_lineage.set_enforcement(True)

    # 1. Park under an exposed goal lineage: records exposure, origin, and taint anchor.
    exposed_goal = _goal_lineage(exposed=True, origin="third_party")
    exposed_id = uuid.uuid4()
    with lineage_scope(exposed_goal):
        await park_pending_action(
            approvals_pool,
            action_id=exposed_id,
            tool_name="email_send_message",
            tool_args=_ARGS,
            agent_summary="exposed park",
            requested_at=now,
            expires_at=expires,
            origin_butler="messenger",
        )
    row = await approvals_pool.fetchrow("SELECT * FROM pending_actions WHERE id = $1", exposed_id)
    pa = PendingAction.from_row(row)
    assert (pa.park_exposed, pa.park_origin) == (True, "third_party")
    assert (pa.park_taint_goal_id, pa.park_taint_invocation_id) == (
        exposed_goal.goal_id,
        exposed_goal.invocation_id,
    )
    assert pa.goal_id is None

    await approvals_pool.execute(
        "UPDATE pending_actions SET status = 'approved', decided_by = 'human:dashboard', "
        "decided_at = $1 WHERE id = $2",
        now,
        exposed_id,
    )
    seen_exposed: list[
        tuple[VerifiedLineage | None, tuple[uuid.UUID | None, uuid.UUID | None]]
    ] = []

    async def capture_exposed(**_kwargs: Any) -> dict[str, Any]:
        seen_exposed.append((current_lineage(), taint_stamp()))
        return {"status": "sent"}

    res = await execute_approved_action(
        approvals_pool, exposed_id, "email_send_message", _ARGS, capture_exposed
    )
    assert res.success is True
    lin, stamp = seen_exposed[0]
    assert lin is not None and lin.principal == APPROVED_REPLAY_PRINCIPAL
    assert lin.origin == APPROVED_REPLAY_ORIGIN and lin.exposed is True
    assert stamp == (exposed_goal.goal_id, exposed_goal.invocation_id)

    # 2. Park under an unexposed dashboard lineage: records exposed=False, origin=owner.
    clean_id = uuid.uuid4()
    with lineage_scope(_dashboard_lineage()):
        await park_prepared_action(
            approvals_pool,
            action_id=clean_id,
            tool_name="email_send_message",
            tool_args=_ARGS,
            agent_summary="clean park",
            requested_at=now,
            expires_at=expires,
            origin_butler="messenger",
            deduplication_key=f"clean:{clean_id}",
        )
    clean_row = await approvals_pool.fetchrow(
        "SELECT * FROM pending_actions WHERE id = $1", clean_id
    )
    assert (clean_row["park_exposed"], clean_row["park_origin"]) == (False, "owner")
    assert (clean_row["park_taint_goal_id"], clean_row["park_taint_invocation_id"]) == (None, None)

    await approvals_pool.execute(
        "UPDATE pending_actions SET status = 'approved', decided_by = 'human:owner@telegram', "
        "decided_at = $1 WHERE id = $2",
        now,
        clean_id,
    )
    seen_clean: list[tuple[VerifiedLineage | None, str]] = []

    async def capture_clean(**_kwargs: Any) -> dict[str, Any]:
        seen_clean.append(
            (current_lineage(), fact_authority.current_fact_write_context().authority)
        )
        return {"status": "sent"}

    res = await execute_approved_action(
        approvals_pool, clean_id, "email_send_message", _ARGS, capture_clean
    )
    assert res.success is True
    assert seen_clean[0][0] is not None and seen_clean[0][0].exposed is False
    assert seen_clean[0][1] == "third_party"

    # 3. Park with no lineage (unrecorded row): NULL columns replay as exposed=True.
    unrecorded_id = uuid.uuid4()
    await park_external_proposal(
        approvals_pool,
        proposal_id=uuid.uuid4(),
        action_id=unrecorded_id,
        tool_args={
            "subject": str(uuid.uuid4()),
            "predicate": "knows",
            "object": str(uuid.uuid4()),
            "object_kind": "entity",
            "approval_action_id": str(unrecorded_id),
        },
        client_label="claude-desktop",
        evidence_url=None,
        origin_butler="relationship",
        requested_at=now,
    )
    unrec_row = await approvals_pool.fetchrow(
        "SELECT * FROM pending_actions WHERE id = $1", unrecorded_id
    )
    assert (
        unrec_row["park_exposed"],
        unrec_row["park_origin"],
        unrec_row["park_taint_goal_id"],
        unrec_row["park_taint_invocation_id"],
    ) == (None, None, None, None)

    await approvals_pool.execute(
        "UPDATE pending_actions SET status = 'approved', decided_by = 'human:owner', "
        "decided_at = $1 WHERE id = $2",
        now,
        unrecorded_id,
    )
    seen_unrec: list[tuple[bool, bool]] = []

    async def capture_unrec(**_kwargs: Any) -> dict[str, Any]:
        lin = current_lineage()
        seen_unrec.append((lin is not None and lin.exposed, is_exposed_lineage()))
        return {"status": "applied"}

    stored_unrec_args = (
        json.loads(unrec_row["tool_args"])
        if isinstance(unrec_row["tool_args"], str)
        else dict(unrec_row["tool_args"])
    )
    res = await execute_approved_action(
        approvals_pool,
        unrecorded_id,
        unrec_row["tool_name"],
        stored_unrec_args,
        capture_unrec,
    )
    assert res.success is True
    assert seen_unrec == [(True, True)]

    # 4. Goal park keeps park_* NULL and satisfies approvals_026 constraints.
    effect_id = uuid.uuid4()
    await park_goal_effect(
        approvals_pool,
        lineage=GoalLineage(
            goal_id=uuid.uuid4(),
            invocation_id=uuid.uuid4(),
            depth=0,
            exposed=True,
            origin="third_party",
            effect_id=effect_id,
        ),
        tool_name="email_send_message",
        tool_args=_ARGS,
        allow_standing_rule=False,
        recipient_is_owner=False,
        origin_butler="messenger",
    )
    goal_row = await approvals_pool.fetchrow(
        "SELECT goal_id, park_exposed, park_origin, park_taint_goal_id, park_taint_invocation_id "
        "FROM pending_actions WHERE id = $1",
        effect_id,
    )
    assert goal_row["goal_id"] is not None
    assert (
        goal_row["park_exposed"],
        goal_row["park_origin"],
        goal_row["park_taint_goal_id"],
        goal_row["park_taint_invocation_id"],
    ) == (None, None, None, None)


@_pg
@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_db_approvals_026_check_constraint_enforces_invariants(approvals_pool) -> None:
    import asyncpg

    now = datetime.now(UTC)
    # Half taint pointer rejected.
    with pytest.raises(asyncpg.CheckViolationError):
        await approvals_pool.execute(
            "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at, "
            "park_exposed, park_taint_goal_id) VALUES ($1, 't', '{}'::jsonb, 'pending', $2, "
            "true, $3)",
            uuid.uuid4(),
            now,
            uuid.uuid4(),
        )
    # Taint anchor with park_exposed=false rejected.
    with pytest.raises(asyncpg.CheckViolationError):
        await approvals_pool.execute(
            "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at, "
            "park_exposed, park_taint_goal_id, park_taint_invocation_id) "
            "VALUES ($1, 't', '{}'::jsonb, 'pending', $2, false, $3, $4)",
            uuid.uuid4(),
            now,
            uuid.uuid4(),
            uuid.uuid4(),
        )
    # park_* set alongside goal_id rejected.
    with pytest.raises(asyncpg.CheckViolationError):
        await approvals_pool.execute(
            "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at, "
            "goal_id, goal_invocation_id, goal_depth, goal_exposed, goal_origin, park_exposed) "
            "VALUES ($1, 't', '{}'::jsonb, 'pending', $2, $3, $4, 0, false, 'owner', false)",
            uuid.uuid4(),
            now,
            uuid.uuid4(),
            uuid.uuid4(),
        )
