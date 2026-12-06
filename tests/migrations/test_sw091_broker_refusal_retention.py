"""sw_091: unauthenticated broker refusals are bounded and only the owner may prune them.

Real PostgreSQL. A flood of unauthenticated refusals, concurrent and across connections, leaves
one row per reason per UTC hour; authenticated refusals are not deduplicated. The owner prunes
old unauthenticated rows through ``switchboard.prune_broker_refusals``; the runtime role still
cannot UPDATE, DELETE or TRUNCATE, even with table DML re-granted and the sanction set.
"""

import asyncio
from datetime import timedelta

import asyncpg
import pytest

from butlers.capability_broker.contracts import Reason
from butlers.capability_broker.ledger import BrokerLedger
from tests.switchboard.goal_ledger_fixtures import admit, effect

pytest_plugins = ("tests.switchboard.goal_ledger_fixtures",)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

RUNTIME = "butler_switchboard_rw"


async def _refuse(runtime, reason, capability="messenger__send"):
    async with runtime.acquire() as connection, connection.transaction():
        await BrokerLedger(connection).record_refusal(None, capability, reason)


async def _unauthenticated(owner):
    return await owner.fetch(
        "SELECT reason, capability FROM switchboard.broker_refusals WHERE goal_id IS NULL "
        "ORDER BY reason"
    )


async def test_a_flood_of_unauthenticated_refusals_is_bounded(ledger):
    owner, runtime = ledger
    flood = [
        _refuse(runtime, reason, capability)
        for _ in range(100)
        for reason in (Reason.AUTHENTICATION, Reason.UNAVAILABLE)
        for capability in ("messenger__send", "<unpublished>", "free text from a stranger")
    ]
    await asyncio.gather(*flood)
    rows = await _unauthenticated(owner)
    assert sorted(r["reason"] for r in rows) == ["authentication_refused", "broker_unavailable"]


async def test_authenticated_refusals_are_still_recorded_per_call(ledger):
    owner, runtime = ledger
    goal = (await admit(runtime)).goal_id
    invocation, _ = await effect(owner, goal)
    for _ in range(3):
        await owner.execute(
            "INSERT INTO switchboard.broker_refusals (goal_id, invocation_id, capability, reason) "
            "VALUES ($1, $2, 'messenger__send', 'capability_not_granted')",
            goal,
            invocation,
        )
    assert (
        await owner.fetchval(
            "SELECT count(*) FROM switchboard.broker_refusals WHERE goal_id = $1", goal
        )
        == 3
    )


async def _seed_old(owner, goal, invocation, age):
    await owner.execute(
        "INSERT INTO switchboard.broker_refusals (capability, reason, created_at) "
        "VALUES ('<unpublished>', 'authentication_refused', clock_timestamp() - $1::interval)",
        age,
    )
    await owner.execute(
        "INSERT INTO switchboard.broker_refusals "
        "(goal_id, invocation_id, capability, reason, created_at) "
        "VALUES ($1, $2, 'messenger__send', 'policy_refused', clock_timestamp() - $3::interval)",
        goal,
        invocation,
        age,
    )


async def test_the_owner_prunes_only_old_unauthenticated_refusals(ledger):
    owner, runtime = ledger
    goal = (await admit(runtime)).goal_id
    invocation, _ = await effect(owner, goal)
    await _seed_old(owner, goal, invocation, timedelta(days=90))
    await _refuse(runtime, Reason.AUTHENTICATION)  # fresh: kept
    with pytest.raises(asyncpg.InvalidParameterValueError, match="at least 30 days"):
        await owner.fetchval("SELECT switchboard.prune_broker_refusals('1 day')")
    assert await owner.fetchval("SELECT switchboard.prune_broker_refusals('30 days')") == 1
    rows = await owner.fetch(
        "SELECT goal_id IS NULL AS unauthenticated, created_at < now() - interval '30 days' AS old "
        "FROM switchboard.broker_refusals ORDER BY 1, 2"
    )
    # The authenticated old row (goal lineage) and the fresh unauthenticated one remain.
    assert [tuple(r) for r in rows] == [(False, True), (True, False)]
    # The sanction ended with the function: a bare owner DELETE is refused again.
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await owner.execute("DELETE FROM switchboard.broker_refusals WHERE goal_id IS NULL")


async def _refused_even_when_sanctioned(pool, statement):
    """Setting the transaction-local sanction by hand does not help anyone but the owner's DELETE."""
    async with pool.acquire() as connection:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with connection.transaction():
                await connection.execute(
                    "SELECT set_config('switchboard.refusal_retention', 'sanctioned', true)"
                )
                await connection.execute(statement)


async def test_the_runtime_still_cannot_update_delete_or_truncate(ledger):
    owner, runtime = ledger
    await _refuse(runtime, Reason.AUTHENTICATION)
    # A re-grant (core_001 / a stale init-db replay) hands the runtime table DML.
    await owner.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON switchboard.broker_refusals TO {RUNTIME}"
    )
    try:
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="ledger owner"):
            await runtime.fetchval("SELECT switchboard.prune_broker_refusals('30 days')")
        for statement in (
            "DELETE FROM switchboard.broker_refusals",
            "UPDATE switchboard.broker_refusals SET reason = 'policy_refused'",
            "TRUNCATE switchboard.broker_refusals CASCADE",
        ):
            await _refused_even_when_sanctioned(runtime, statement)
        # The owner too: UPDATE and TRUNCATE are never sanctioned.
        for statement in (
            "UPDATE switchboard.broker_refusals SET reason = 'policy_refused'",
            "TRUNCATE switchboard.broker_refusals CASCADE",
        ):
            await _refused_even_when_sanctioned(owner, statement)
    finally:
        await owner.execute("SELECT switchboard.apply_ledger_grants()")
    assert len(await _unauthenticated(owner)) == 1
