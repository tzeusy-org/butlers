"""A goal-approved calendar mutation runs once, or fails as an error (bu-m1u7zy.18).

The broker parks the call with its raw wire arguments and no party receipt; the
handler's own arguments are default-filled and calendar-bound, so the stored
action is judged by the lineage's wire digest. A refusal is raised so the broker
records the effect failed, never committed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp.exceptions import ToolError

from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import VerifiedLineage, lineage_scope
from butlers.modules.calendar.party import gate_calendar_party_mutation

pytestmark = pytest.mark.unit

TOOL = "calendar_update_event"
WIRE = {"event_id": "e1", "start_at": "2026-03-01T09:00:00Z"}
COERCED = {"event_id": "e1", "start_at": datetime(2026, 3, 1, 9, tzinfo=UTC)}


def _lineage(action_id, wire=WIRE) -> VerifiedLineage:
    return VerifiedLineage(
        goal_id=uuid.uuid4(),
        invocation_id=uuid.uuid4(),
        depth=0,
        origin="owner",
        exposed=False,
        capability=TOOL,
        args_digest=arguments_digest(wire),
        call_id=uuid.uuid4(),
        effect_id=action_id,
        approval_ref=str(action_id),
        wire_verified=True,
    )


def _module(stored, *, status="approved", tool=TOOL):
    pool = SimpleNamespace(
        fetchrow=AsyncMock(return_value={"tool_name": tool, "tool_args": stored, "status": status})
    )
    return SimpleNamespace(
        _db=SimpleNamespace(pool=pool),
        _finalize_workspace_mutation=AsyncMock(),
        _approval_enqueuer=AsyncMock(),
    )


async def _gate(module, action_id, *, owner_only, wire=WIRE):
    with (
        patch(
            "butlers.modules.calendar.party.parties_are_owner", AsyncMock(return_value=owner_only)
        ),
        lineage_scope(_lineage(action_id, wire)),
    ):
        return await gate_calendar_party_mutation(
            module,
            tool_name=TOOL,
            tool_args=COERCED,
            attendees=["guest@example.test"],
            calendar_id="cal-1",
            action_type="update",
            request_id=None,
            idempotency_key="k1",
            action_payload={},
            source_id=None,
            origin_ref=None,
            snapshot_etag="etag",
        )


async def test_owner_only_goal_approved_update_with_a_datetime_runs():
    action = uuid.uuid4()
    module = _module(WIRE)

    assert await _gate(module, action, owner_only=True) is None
    module._finalize_workspace_mutation.assert_not_awaited()
    module._approval_enqueuer.assert_not_awaited()


async def test_non_owner_goal_approved_update_neither_reparks_nor_reports_committed():
    action = uuid.uuid4()
    module = _module(WIRE)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, action, owner_only=False)

    module._approval_enqueuer.assert_not_awaited()  # Never parks again.
    module._finalize_workspace_mutation.assert_awaited_once()  # The key is settled as a noop.


@pytest.mark.parametrize("flaw", ["changed_args", "other_tool", "unapproved", "missing_row"])
async def test_a_genuinely_changed_goal_approval_is_refused_as_an_error(flaw):
    action = uuid.uuid4()
    module = _module(
        {**WIRE, "event_id": "other"} if flaw == "changed_args" else WIRE,
        status="pending" if flaw == "unapproved" else "approved",
        tool="calendar_delete_event" if flaw == "other_tool" else TOOL,
    )
    if flaw == "missing_row":
        module._db.pool.fetchrow = AsyncMock(return_value=None)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, action, owner_only=True)


def _prepare_stub(*, existing):
    return SimpleNamespace(
        _mutation_idempotency_key=lambda action_type, request_id: "k1",
        _load_projection_action=AsyncMock(return_value=existing),
        _load_party_approval_receipt=AsyncMock(return_value=None),
        _record_projection_action=AsyncMock(),
        _normalize_request_id=lambda request_id: request_id,
        _db=SimpleNamespace(
            pool=SimpleNamespace(
                fetchrow=AsyncMock(return_value={"status": "approved", "agent_summary": None})
            )
        ),
    )


async def _prepare(stub, action_id):
    from butlers.modules.calendar.mutations import MutationsMixin

    with lineage_scope(_lineage(action_id)):
        return await MutationsMixin._prepare_workspace_mutation(
            stub,
            action_type="update",
            request_id=None,
            action_payload={},
            tool_name=TOOL,
            tool_args=COERCED,
        )


async def test_a_goal_approval_never_resumes_a_legacy_party_receipt():
    legacy = (
        "pending",
        {"party_binding": {"calendar_id": "cal-1"}, "args_digest": "0" * 64, "action_id": "x"},
        None,
    )
    stub = _prepare_stub(existing=legacy)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _prepare(stub, uuid.uuid4())

    stub._record_projection_action.assert_not_awaited()  # Nothing resumed or recorded.


async def test_a_goal_approval_with_no_receipt_prepares_normally():
    stub = _prepare_stub(existing=None)

    key, refusal = await _prepare(stub, uuid.uuid4())

    assert (key, refusal) == ("k1", None)
    stub._record_projection_action.assert_awaited_once()
