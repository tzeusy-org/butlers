"""A goal-approved calendar mutation runs once, or fails as an error (bu-m1u7zy.18, .23).

The broker parks the call with its raw wire arguments and no party receipt; the
handler's own arguments are default-filled and calendar-bound, so the stored
action is judged by the lineage's wire digest. The owner's approval covers the
parties the call names; the domain claims the approved action once, so a
duplicate dispatch is refused. A refusal is raised so the broker records the
effect failed, never committed.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError

from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import VerifiedLineage, lineage_scope
from butlers.modules.approvals.goal_claim import GOAL_CLAIM_RESULT
from butlers.modules.calendar.party import gate_calendar_party_mutation

pytestmark = pytest.mark.unit

TOOL = "calendar_update_event"
GUEST = "guest@example.test"
OWNER = "owner@example.test"
WIRE = {"event_id": "e1", "start_at": "2026-03-01T09:00:00Z", "attendees": [GUEST]}
COERCED = {
    "event_id": "e1",
    "start_at": datetime(2026, 3, 1, 9, tzinfo=UTC),
    "attendees": [GUEST],
}


def _lineage(action_id, goal_id, wire=WIRE) -> VerifiedLineage:
    return VerifiedLineage(
        goal_id=goal_id,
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


class _Actions:
    """The domain's pending_actions row with the claim's conditional UPDATE."""

    def __init__(self, stored, *, status="approved", tool=TOOL, audience=None, rule=None):
        self.row = {
            "tool_name": tool,
            "tool_args": stored,
            "status": status,
            "goal_audience": audience,
            "approval_rule_id": rule,
            "decided_by": f"rule:{rule}" if rule else "owner",
        }
        self.execution_result = None
        self.claims = 0

    async def fetchrow(self, sql, *args):
        if sql.startswith("UPDATE"):
            if self.execution_result is not None or self.row["status"] != "approved":
                return None
            self.execution_result = args[0]
            self.claims += 1
            return {"id": args[1]}
        if sql.startswith("SELECT tool_args"):
            return None if self.execution_result is not None else self.row
        return self.row


def _module(actions):
    return SimpleNamespace(
        _db=SimpleNamespace(pool=actions),
        _finalize_workspace_mutation=AsyncMock(),
        _approval_enqueuer=AsyncMock(),
    )


async def _owner_only(pool, parties):
    return all(identifier == OWNER for _, identifier in parties)


@pytest.fixture(autouse=True)
def _owner_resolution(monkeypatch):
    # Patched once per test, never inside a concurrent call: overlapping patch contexts
    # restore each other's replacement and leak it into later tests.
    monkeypatch.setattr("butlers.modules.calendar.party.parties_are_owner", _owner_only)


async def _gate(module, action_id, goal_id, *, attendees=(GUEST,), wire=WIRE):
    with lineage_scope(_lineage(action_id, goal_id, wire)):
        return await gate_calendar_party_mutation(
            module,
            tool_name=TOOL,
            tool_args=COERCED,
            attendees=list(attendees),
            calendar_id="cal-1",
            action_type="update",
            request_id=None,
            idempotency_key="k1",
            action_payload={},
            source_id=None,
            origin_ref=None,
            snapshot_etag="etag",
        )


async def test_owner_only_goal_approved_update_with_a_datetime_runs_once():
    actions = _Actions({**WIRE, "attendees": [OWNER]})
    module = _module(actions)
    wire = {**WIRE, "attendees": [OWNER]}

    assert await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(OWNER,), wire=wire) is None

    assert actions.execution_result == GOAL_CLAIM_RESULT
    module._finalize_workspace_mutation.assert_not_awaited()
    module._approval_enqueuer.assert_not_awaited()


async def test_owner_approved_update_naming_a_non_owner_attendee_runs_once_without_reparking():
    actions = _Actions(WIRE)
    module = _module(actions)

    assert await _gate(module, uuid.uuid4(), uuid.uuid4()) is None

    assert actions.execution_result == GOAL_CLAIM_RESULT and actions.claims == 1
    module._approval_enqueuer.assert_not_awaited()  # Never parks again.
    module._finalize_workspace_mutation.assert_not_awaited()


async def test_a_non_owner_the_call_reaches_without_naming_is_refused_unclaimed():
    # The update reaches an existing attendee the approved arguments never named.
    actions = _Actions(WIRE)
    module = _module(actions)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(GUEST, "other@example.test"))

    assert actions.execution_result is None  # Nothing claimed.
    module._approval_enqueuer.assert_not_awaited()
    module._finalize_workspace_mutation.assert_awaited_once()  # The key is settled as a noop.


@pytest.mark.parametrize("flaw", ["changed_args", "other_tool", "unapproved", "missing_row"])
@pytest.mark.parametrize("attendees", [(GUEST,), (OWNER,)])
async def test_a_changed_unapproved_or_other_tool_goal_approval_is_refused_as_an_error(
    flaw, attendees
):
    actions = _Actions(
        {**WIRE, "event_id": "other"} if flaw == "changed_args" else WIRE,
        status="pending" if flaw == "unapproved" else "approved",
        tool="calendar_delete_event" if flaw == "other_tool" else TOOL,
    )
    if flaw == "missing_row":
        actions.row = None
    module = _module(actions)
    wire = WIRE if attendees == (GUEST,) else {**WIRE, "attendees": [OWNER]}
    if flaw != "changed_args":
        actions.row = actions.row and {**actions.row, "tool_args": wire}

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=attendees, wire=wire)

    assert actions.execution_result is None
    module._approval_enqueuer.assert_not_awaited()
    # The calendar's own judgement refused it (a claim failure would not settle the key).
    module._finalize_workspace_mutation.assert_awaited_once()


async def test_a_named_attendee_matches_an_existing_one_regardless_of_case_and_spacing():
    actions = _Actions({**WIRE, "attendees": [" Guest@Example.test "]})
    module = _module(actions)
    wire = {**WIRE, "attendees": [" Guest@Example.test "]}

    # The update reaches the same address as the existing attendee, spelled in lower case.
    assert await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(GUEST,), wire=wire) is None

    assert actions.claims == 1


EXISTING = "existing@example.test"
ROOM = "room1@resource.calendar.google.com"


async def test_a_recorded_existing_attendee_the_owner_approved_is_notified_once():
    # The owner approved the update with its park-time audience: the event's other attendees.
    actions = _Actions(WIRE, audience=[EXISTING, " Organizer@Example.test ", ROOM, GUEST])
    module = _module(actions)

    assert (
        await _gate(
            module,
            uuid.uuid4(),
            uuid.uuid4(),
            attendees=(EXISTING.upper(), "organizer@example.test", ROOM, GUEST),
        )
        is None
    )

    assert actions.claims == 1
    module._approval_enqueuer.assert_not_awaited()


async def test_a_party_added_since_park_is_refused_unclaimed():
    actions = _Actions(WIRE, audience=[EXISTING, GUEST])
    module = _module(actions)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(
            module,
            uuid.uuid4(),
            uuid.uuid4(),
            attendees=(EXISTING, GUEST, "added-later@example.test"),
        )

    assert actions.execution_result is None
    module._finalize_workspace_mutation.assert_awaited_once()


async def test_a_standing_rule_never_widens_the_audience_beyond_the_named_parties():
    # A rule judged the arguments; the recorded audience is the owner's decision alone.
    actions = _Actions(WIRE, audience=[EXISTING, GUEST], rule=str(uuid.uuid4()))
    module = _module(actions)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(EXISTING, GUEST))
    assert actions.execution_result is None

    # The same rule-approved action still runs for the parties its arguments name.
    assert await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(GUEST,)) is None


async def test_an_action_with_no_recorded_audience_reaches_only_the_named_parties():
    actions = _Actions(WIRE, audience=None)
    module = _module(actions)

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, uuid.uuid4(), uuid.uuid4(), attendees=(EXISTING, GUEST))


async def test_a_duplicate_dispatch_runs_the_mutation_exactly_once():
    actions = _Actions(WIRE)
    module = _module(actions)
    action, goal = uuid.uuid4(), uuid.uuid4()

    results = await asyncio.gather(
        *(asyncio.create_task(_gate(module, action, goal)) for _ in range(3)),
        return_exceptions=True,
    )

    assert results.count(None) == 1
    assert sum(isinstance(r, ToolError) for r in results) == 2
    assert actions.claims == 1
    # The duplicates leave the first run's mutation record alone.
    module._finalize_workspace_mutation.assert_not_awaited()


async def test_a_second_assertion_after_the_run_is_refused():
    actions = _Actions(WIRE)
    module = _module(actions)
    action, goal = uuid.uuid4(), uuid.uuid4()
    assert await _gate(module, action, goal) is None

    with pytest.raises(ToolError, match="approval_unavailable"):
        await _gate(module, action, goal)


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

    with lineage_scope(_lineage(action_id, uuid.uuid4())):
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
