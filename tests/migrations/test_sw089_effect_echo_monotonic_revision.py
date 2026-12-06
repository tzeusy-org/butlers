"""sw_089: an invite echo's revision only rises, and only with its answer.

Real PostgreSQL. The runtime role may change an echo's answer only by raising its revision, may
not move the revision without changing the answer, and may update the end instant on its own. The
downgrade restores the sw_088 key guard.
"""

import asyncio

import asyncpg
import pytest

from alembic import command
from butlers.core.goal_admission import Evidence
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migrated_test_db, migration_db_name
from tests.switchboard.goal_admission_fixtures import limits
from tests.switchboard.goal_ledger_fixtures import admit, configure, effect, pools

pytestmark = pytest.mark.integration

REF = "a" * 64
UPDATE = "UPDATE switchboard.effect_echoes SET "


async def _runtime_try(runtime, sql) -> bool:
    try:
        await runtime.execute(sql)
    except asyncpg.InsufficientPrivilegeError:
        return False
    return True


async def _exercise(url):
    async with pools(url) as (owner, runtime):
        await configure(owner, limits())
        goal = await admit(runtime, Evidence("message", "owner", owner=True))
        _, eff = await effect(owner, goal.goal_id)
        await runtime.execute(
            "INSERT INTO switchboard.effect_attendees (effect_id, goal_id, attendee_index,"
            " attendee_ref, key_version, event_ref, calendar_ref)"
            " VALUES ($1, $2, 0, $3, '0123abcd', 'evt', 'cal')",
            eff,
            goal.goal_id,
            REF,
        )
        await runtime.execute(
            "INSERT INTO switchboard.effect_echoes (effect_id, attendee_index, goal_id, response,"
            " revision) VALUES ($1, 0, $2, 'accepted', 1)",
            eff,
            goal.goal_id,
        )
        # A new answer must raise the revision.
        assert not await _runtime_try(runtime, UPDATE + "response = 'declined'")
        assert not await _runtime_try(runtime, UPDATE + "response = 'declined', revision = 1")
        assert await _runtime_try(runtime, UPDATE + "response = 'declined', revision = 2")
        # The revision never falls, and never moves without an answer.
        assert not await _runtime_try(runtime, UPDATE + "response = 'accepted', revision = 1")
        assert not await _runtime_try(runtime, UPDATE + "revision = 3")
        assert not await _runtime_try(runtime, UPDATE + "revision = 1")
        # The end instant and change time are free to move on their own.
        assert await _runtime_try(runtime, UPDATE + "event_ends_at = now()")
        assert await _runtime_try(runtime, UPDATE + "changed_at = clock_timestamp()")
        return await owner.fetchrow("SELECT response, revision FROM switchboard.effect_echoes")


def test_the_revision_only_rises_with_its_answer_and_the_downgrade_restores_the_old_guard(
    postgres_container,
):
    url = create_migrated_test_db(
        postgres_container,
        migration_db_name(),
        ["core", "switchboard"],
        schemas={"core": "switchboard", "switchboard": "switchboard"},
        revisions={"switchboard": "sw_089"},  # pinned-revision: owns the revision guard
    )
    row = asyncio.run(_exercise(url))
    assert tuple(row) == ("declined", 2)

    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    command.downgrade(config, "switchboard@sw_088")  # pinned-revision: sw_089 rollback

    async def after_downgrade():
        async with pools(url) as (_, runtime):
            # Back at sw_088, only the key columns are guarded.
            assert await _runtime_try(runtime, UPDATE + "revision = 1")

    asyncio.run(after_downgrade())
