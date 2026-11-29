"""sw_088: a goal's invite attendees and their closed-enum echoes.

Real PostgreSQL. The runtime role writes an attendee once and may not change or delete it; an echo
may change only its response, revision and change time, and only to the closed values. The
downgrade refuses while an attendee exists.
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
VERSION = "0123abcd"


def _ledger(container):
    return create_migrated_test_db(
        container,
        migration_db_name(),
        ["core", "switchboard"],
        schemas={"core": "switchboard", "switchboard": "switchboard"},
        revisions={"switchboard": "sw_088"},  # pinned-revision: owns the attendee tables
    )


async def _runtime_try(runtime, sql, *args) -> bool:
    try:
        await runtime.execute(sql, *args)
    except (asyncpg.InsufficientPrivilegeError, asyncpg.CheckViolationError):
        return False
    return True


async def _exercise(url):
    async with pools(url) as (owner, runtime):
        await configure(owner, limits())
        goal = await admit(runtime, Evidence("message", "owner", owner=True))
        _, eff = await effect(owner, goal.goal_id)
        insert = (
            "INSERT INTO switchboard.effect_attendees (effect_id, goal_id, attendee_index,"
            " attendee_ref, key_version, event_ref, calendar_ref)"
            " VALUES ($1, $2, $3, $4, $5, 'evt', 'cal')"
        )
        assert await _runtime_try(runtime, insert, eff, goal.goal_id, 0, REF, VERSION)
        # An address-shaped ref, or an index outside the cap, is refused.
        assert not await _runtime_try(
            runtime, insert, eff, goal.goal_id, 1, "sarah@example.test", VERSION
        )
        assert not await _runtime_try(runtime, insert, eff, goal.goal_id, 50, REF, VERSION)
        # An attendee is written once: no change, no delete.
        assert not await _runtime_try(runtime, insert, eff, goal.goal_id, 2, REF, "not-a-version")
        assert not await _runtime_try(
            runtime, "UPDATE switchboard.effect_attendees SET attendee_ref = $1", "b" * 64
        )
        assert not await _runtime_try(runtime, "DELETE FROM switchboard.effect_attendees")
        echo = (
            "INSERT INTO switchboard.effect_echoes (effect_id, attendee_index, goal_id, response,"
            " revision) VALUES ($1, 0, $2, $3, 1)"
        )
        assert not await _runtime_try(runtime, echo, eff, goal.goal_id, "bogus")
        assert await _runtime_try(runtime, echo, eff, goal.goal_id, "accepted")
        assert await _runtime_try(
            runtime, "UPDATE switchboard.effect_echoes SET response = 'reset', revision = 2"
        )
        assert not await _runtime_try(
            runtime, "UPDATE switchboard.effect_echoes SET goal_id = gen_random_uuid()"
        )
        return eff


def test_the_attendee_and_echo_tables_are_narrowly_writable_and_the_downgrade_is_fenced(
    postgres_container,
):
    url = _ledger(postgres_container)
    asyncio.run(_exercise(url))

    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    with pytest.raises(Exception, match="recorded invite attendees"):
        command.downgrade(config, "switchboard@sw_087")  # pinned-revision: sw_088 fence
