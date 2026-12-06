"""A goal-approved calendar mutation naming a non-owner runs once on the real row (bu-m1u7zy.23).

The calendar party gate claims the domain's approved ``pending_actions`` row with the same
atomic UPDATE the approval gate uses; the broker's write-back then settles it ``executed``.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError

from butlers.core.goal_lineage import lineage_scope
from butlers.modules.approvals.goal_park import record_goal_outcome
from butlers.modules.calendar.party import gate_calendar_party_mutation
from tests.capability_broker.test_domain_gate_claim import (
    TOOL as _UNUSED,  # noqa: F401
)
from tests.capability_broker.test_domain_gate_claim import (
    _approved,
    _BothReadFirst,
    _lineage,
    _pool,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

CAL_TOOL = "calendar_update_event"
GUEST = "guest@example.test"
WIRE = {"event_id": "e1", "start_at": "2026-03-01T09:00:00Z", "attendees": [GUEST]}
COERCED = {"event_id": "e1", "start_at": datetime(2026, 3, 1, 9, tzinfo=UTC), "attendees": [GUEST]}


async def _dispatch(pool, goal_id, action_id):
    module = SimpleNamespace(
        # Every dispatch reads the open action before any of them claims it.
        _db=SimpleNamespace(pool=pool),
        _finalize_workspace_mutation=AsyncMock(),
        _approval_enqueuer=AsyncMock(),
    )
    lineage = _lineage(goal_id, action_id, WIRE)
    object.__setattr__(lineage, "capability", CAL_TOOL)
    with lineage_scope(lineage):
        return await gate_calendar_party_mutation(
            module,
            tool_name=CAL_TOOL,
            tool_args=COERCED,
            attendees=[GUEST],
            calendar_id="cal-1",
            action_type="update",
            request_id=None,
            idempotency_key="k1",
            action_payload={},
            source_id=None,
            origin_ref=None,
            snapshot_etag="etag",
        )


@pytest.fixture(autouse=True)
def _non_owner(monkeypatch):
    # Patched once, never inside a concurrent dispatch (overlapping patches leak).
    monkeypatch.setattr(
        "butlers.modules.calendar.party.parties_are_owner", AsyncMock(return_value=False)
    )


async def test_duplicate_dispatch_runs_once_and_the_write_back_settles_the_action(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id = uuid.uuid4()
        action_id = await _approved(pool, goal_id, WIRE, tool=CAL_TOOL)

        racing = _BothReadFirst(pool, 3)  # one barrier: all three read before any claims
        results = await asyncio.gather(
            *(_dispatch(racing, goal_id, action_id) for _ in range(3)), return_exceptions=True
        )

        assert results.count(None) == 1
        assert sum(isinstance(r, ToolError) for r in results) == 2
        assert await record_goal_outcome(
            pool, goal_id, action_id, status="committed", receipt_ref="r-1"
        )
        row = await pool.fetchrow("SELECT status FROM pending_actions WHERE id = $1", action_id)
        assert row["status"] == "executed"
