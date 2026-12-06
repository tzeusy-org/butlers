"""The park-time audience is stamped on the real row and cannot be changed after (bu-m1u7zy.24)."""

from __future__ import annotations

import shutil
from uuid import uuid4

import asyncpg
import pytest

from butlers.modules.approvals.goal_park import GoalLineage, park_goal_effect
from butlers.modules.approvals.lineage_facts import lineage_facts
from butlers.modules.approvals.models import PendingAction
from tests.capability_broker.test_domain_gate_claim import _pool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

AUDIENCE = ["existing@example.test", "guest@example.test"]
ARGS = {"event_id": "e1", "attendees": ["guest@example.test"]}


async def _park(pool, audience):
    effect = uuid4()
    await park_goal_effect(
        pool,
        lineage=GoalLineage(uuid4(), uuid4(), 0, False, "owner", effect),
        tool_name="calendar_update_event",
        tool_args=ARGS,
        allow_standing_rule=False,
        recipient_is_owner=False,
        origin_butler="calendar",
        audience=audience,
    )
    return effect


async def _row(pool, effect):
    return await pool.fetchrow("SELECT * FROM pending_actions WHERE id = $1", effect)


async def test_the_park_stamps_the_audience_and_the_owner_is_shown_it(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, AUDIENCE)

        row = await _row(pool, effect)
        assert row["goal_audience"] == AUDIENCE and row["tool_args"] == ARGS  # Not in the args.
        facts = lineage_facts(PendingAction.from_row(row))
        assert facts is not None and facts.audience == tuple(AUDIENCE)
        assert ("Also reaches", "2 on the event today: " + ", ".join(AUDIENCE)) in [
            (f.label, f.value) for f in facts.facts
        ]


async def test_a_call_that_reaches_no_one_extra_records_nothing(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)

        assert (await _row(pool, effect))["goal_audience"] is None


async def test_a_recorded_audience_cannot_be_changed_or_cleared(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, AUDIENCE)

        for value in (["extra@example.test"], [], None):
            with pytest.raises(asyncpg.RaiseError, match="write-once"):
                await pool.execute(
                    "UPDATE pending_actions SET goal_audience = $2 WHERE id = $1", effect, value
                )
        await pool.execute(  # Unchanged is not a change.
            "UPDATE pending_actions SET goal_audience = $2, status = 'approved' WHERE id = $1",
            effect,
            AUDIENCE,
        )
        assert (await _row(pool, effect))["goal_audience"] == AUDIENCE


async def test_an_audience_cannot_be_recorded_once_the_action_is_decided(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)
        await pool.execute("UPDATE pending_actions SET status = 'approved' WHERE id = $1", effect)

        with pytest.raises(asyncpg.RaiseError, match="only while the action is pending"):
            await pool.execute(
                "UPDATE pending_actions SET goal_audience = $2 WHERE id = $1", effect, AUDIENCE
            )


async def test_an_audience_needs_a_goal_and_an_array(broker_db_url):
    async with _pool(broker_db_url) as pool:
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at,"
                " goal_audience) VALUES ($1, 't', '{}'::jsonb, 'pending', now(), '[]'::jsonb)",
                uuid4(),
            )
