"""The domain approval gate claims a goal approval once (bu-m1u7zy.16, bu-m1u7zy.18).

A broker-forwarded approved effect runs when its verified ``approval_ref`` names an
approved, unsettled action of this goal and tool whose stored arguments digest to the
call's digest, and the gate claims that action atomically. A second assertion for the
same ref is refused, never parked again; arguments that differ from the approved ones
leave the approval unspent. The digest match the middleware made over the raw wire
arguments is carried, so a tool taking a datetime runs once as approved.
"""

from __future__ import annotations

import asyncio
import shutil
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastmcp.exceptions import ToolError

from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import VerifiedLineage, lineage_scope
from butlers.modules.approvals.gate import (
    GOAL_APPROVAL_REFUSED,
    GOAL_CLAIM_RESULT,
    _claim_goal_approval,
    _make_gate_wrapper,
)
from butlers.modules.approvals.goal_park import record_goal_outcome
from tests.capability_broker.helpers import BROKER_DOMAIN
from tests.switchboard.goal_ledger_fixtures import codec

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

TOOL = "calendar_move_event"
RAW = {"event_id": "evt-1", "start": "2026-03-01T09:00:00Z"}


@asynccontextmanager
async def _pool(url):
    async with asyncpg.create_pool(
        url,
        server_settings={"search_path": f"{BROKER_DOMAIN},public"},
        init=codec,
        min_size=1,
        max_size=4,
    ) as pool:
        yield pool


async def _approved(pool, goal_id: UUID, args=RAW, *, tool=TOOL) -> UUID:
    action_id = uuid4()
    await pool.execute(
        "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at, goal_id, "
        "goal_invocation_id, goal_depth, goal_exposed, goal_origin) "
        "VALUES ($1, $2, $3, 'approved', now(), $4, $5, 0, false, 'owner')",
        action_id,
        tool,
        args,
        goal_id,
        uuid4(),
    )
    return action_id


def _lineage(goal_id: UUID, action_id: UUID, args=RAW, *, wire_verified=True) -> VerifiedLineage:
    return VerifiedLineage(
        goal_id=goal_id,
        invocation_id=uuid4(),
        depth=0,
        origin="owner",
        exposed=False,
        capability=TOOL,
        args_digest=arguments_digest(args),
        call_id=uuid4(),
        effect_id=action_id,
        approval_ref=str(action_id),
        wire_verified=wire_verified,
    )


def _gate_target(calls: list):
    async def move_event(event_id: str, start: datetime) -> dict:
        calls.append((event_id, start))
        return {"moved": event_id}

    return move_event


def _gate(pool, calls: list):
    return _make_gate_wrapper(
        tool_name=TOOL,
        original_fn=_gate_target(calls),
        pool=pool,
        expiry_hours=1,
        risk_tier=MagicMock(value="medium"),
        rule_precedence=("contact_role", "standing_rule"),
        butler_name=BROKER_DOMAIN,
    )


async def _call(gate, lineage, **kwargs):
    with lineage_scope(lineage):
        return await gate(**kwargs)


COERCED = {"event_id": "evt-1", "start": datetime(2026, 3, 1, 9, tzinfo=UTC)}


async def test_approved_effect_with_a_datetime_arg_runs_once_without_reparking(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        action_id = await _approved(pool, goal_id)
        gate = _gate(pool, calls)
        before = await pool.fetchval("SELECT count(*) FROM pending_actions")

        # The wrapper sees coerced kwargs; the digest was matched over the raw wire args.
        first = await _call(gate, _lineage(goal_id, action_id), **COERCED)

        assert first == {"moved": "evt-1"}
        assert calls == [("evt-1", COERCED["start"])]
        assert await pool.fetchval("SELECT count(*) FROM pending_actions") == before
        row = await pool.fetchrow(
            "SELECT status, execution_result FROM pending_actions WHERE id = $1", action_id
        )
        assert row["status"] == "approved" and row["execution_result"] == GOAL_CLAIM_RESULT


async def test_a_second_assertion_on_a_claimed_ref_is_refused(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        action_id = await _approved(pool, goal_id)
        gate = _gate(pool, calls)
        await _call(gate, _lineage(goal_id, action_id), **COERCED)

        with pytest.raises(ToolError, match=GOAL_APPROVAL_REFUSED):
            await _call(gate, _lineage(goal_id, action_id), **COERCED)
        assert len(calls) == 1


class _BothReadFirst:
    """A pool whose claim reads wait for each other, so both race to the UPDATE."""

    def __init__(self, pool, readers: int):
        self._pool, self._barrier = pool, asyncio.Barrier(readers)

    async def fetchrow(self, sql, *args):
        row = await self._pool.fetchrow(sql, *args)
        if sql.startswith("SELECT tool_args"):
            await self._barrier.wait()
        return row


async def test_of_two_assertions_that_both_read_the_open_action_one_claims_it(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id = uuid4()
        action_id = await _approved(pool, goal_id)
        racing = _BothReadFirst(pool, 2)

        claims = await asyncio.gather(
            *(_claim_goal_approval(racing, _lineage(goal_id, action_id), TOOL) for _ in range(2))
        )

        assert sorted(claims) == [False, True]


async def test_racing_gate_calls_run_the_effect_exactly_once(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        action_id = await _approved(pool, goal_id)
        gate = _gate(pool, calls)

        results = await asyncio.gather(
            *(
                asyncio.create_task(_call(gate, _lineage(goal_id, action_id), **COERCED))
                for _ in range(4)
            ),
            return_exceptions=True,
        )

        assert len(calls) == 1
        assert sum(isinstance(r, ToolError) for r in results) == 3


async def test_stored_arguments_that_differ_from_the_call_refuse_and_keep_the_approval(
    broker_db_url,
):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        approved = {**RAW, "event_id": "evt-other"}
        action_id = await _approved(pool, goal_id, approved)
        gate = _gate(pool, calls)

        # A verified call for RAW cannot spend an approval stored for other arguments.
        with pytest.raises(ToolError):
            await _call(gate, _lineage(goal_id, action_id, RAW), **COERCED)
        assert calls == []
        row = await pool.fetchrow(
            "SELECT execution_result FROM pending_actions WHERE id = $1", action_id
        )
        assert row["execution_result"] is None  # Nothing was claimed; the gate left the row alone.
        ok = await _call(
            gate,
            _lineage(goal_id, action_id, approved),
            event_id="evt-other",
            start=COERCED["start"],
        )
        assert ok == {"moved": "evt-other"}


@pytest.mark.parametrize("flaw", ["goal", "tool", "status", "settled", "malformed_ref"])
async def test_an_approval_that_is_not_this_goals_open_action_refuses(broker_db_url, flaw):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        action_id = await _approved(
            pool,
            uuid4() if flaw == "goal" else goal_id,
            tool="other_tool" if flaw == "tool" else TOOL,
        )
        if flaw == "status":
            await pool.execute(
                "UPDATE pending_actions SET status = 'rejected' WHERE id = $1", action_id
            )
        if flaw == "settled":
            await pool.execute(
                "UPDATE pending_actions SET execution_result = '{\"success\": true}' WHERE id = $1",
                action_id,
            )
        lineage = _lineage(goal_id, action_id)
        if flaw == "malformed_ref":
            lineage = VerifiedLineage(**{**_fields(lineage), "approval_ref": "not-a-uuid"})

        with pytest.raises(ToolError, match=GOAL_APPROVAL_REFUSED):
            await _call(_gate(pool, calls), lineage, **COERCED)
        assert calls == []


def _fields(lineage: VerifiedLineage) -> dict:
    return {name: getattr(lineage, name) for name in lineage.__dataclass_fields__}


async def test_the_brokers_write_back_replaces_the_claim(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id = uuid4()
        action_id = await _approved(pool, goal_id)
        await _call(_gate(pool, []), _lineage(goal_id, action_id), **COERCED)

        assert await record_goal_outcome(
            pool, goal_id, action_id, status="committed", receipt_ref="r-1"
        )

        row = await pool.fetchrow(
            "SELECT status, execution_result FROM pending_actions WHERE id = $1", action_id
        )
        assert row["status"] == "executed"
        assert row["execution_result"]["receipt_ref"] == "r-1"
        # Recorded once: a settled action is never overwritten.
        assert not await record_goal_outcome(
            pool, goal_id, action_id, status="failed", receipt_ref=None
        )


async def test_a_tool_with_a_canonical_preparer_is_never_run_on_a_goal_approval(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id, calls = uuid4(), []
        action_id = await _approved(pool, goal_id)
        gate = _make_gate_wrapper(
            tool_name=TOOL,
            original_fn=_gate_target(calls),
            pool=pool,
            expiry_hours=1,
            risk_tier=MagicMock(value="medium"),
            rule_precedence=("contact_role", "standing_rule"),
            canonical_preparer=MagicMock(),
        )

        with pytest.raises(ToolError, match=GOAL_APPROVAL_REFUSED):
            await _call(gate, _lineage(goal_id, action_id), **COERCED)

        assert calls == []
        row = await pool.fetchrow(
            "SELECT execution_result FROM pending_actions WHERE id = $1", action_id
        )
        assert row["execution_result"] is None  # Not claimed either.


async def test_a_failed_outcome_replaces_the_claim_and_leaves_the_action_approved(broker_db_url):
    async with _pool(broker_db_url) as pool:
        goal_id = uuid4()
        action_id = await _approved(pool, goal_id)
        await _call(_gate(pool, []), _lineage(goal_id, action_id), **COERCED)

        assert await record_goal_outcome(
            pool, goal_id, action_id, status="failed", receipt_ref=None
        )

        row = await pool.fetchrow(
            "SELECT status, execution_result FROM pending_actions WHERE id = $1", action_id
        )
        assert row["status"] == "approved"
        assert row["execution_result"]["status"] == "failed"
