"""sw_090: the settle marker, the relied echo and the ``settled`` fire answer.

Real PostgreSQL. The migration adds three narrow columns and one allowed reason; the downgrade
drops them while no settle record exists and the upgrade then re-applies cleanly.
"""

import asyncio

import asyncpg
import pytest

from alembic import command
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migrated_test_db, migration_db_name

pytestmark = pytest.mark.integration

_COLUMNS = (
    ("wait_envelopes", "settle_reply_effect_id"),
    ("goal_outcomes", "relied_echo_revision"),
    ("goal_outcomes", "relied_echo_index"),
)


async def _present(url) -> dict:
    connection = await asyncpg.connect(url)
    try:
        columns = {
            (r["table_name"], r["column_name"])
            for r in await connection.fetch(
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = 'switchboard'"
            )
        }
        reason = await connection.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'wake_intents_not_admitted_reason_check'"
        )
    finally:
        await connection.close()
    return {"columns": {c for c in _COLUMNS if c in columns}, "settled": "'settled'" in reason}


def test_the_columns_and_reason_exist_and_the_downgrade_and_upgrade_are_clean(postgres_container):
    url = create_migrated_test_db(
        postgres_container,
        migration_db_name(),
        ["core", "switchboard"],
        schemas={"core": "switchboard", "switchboard": "switchboard"},
        revisions={"switchboard": "sw_090"},  # pinned-revision: owns the settle columns
    )
    assert asyncio.run(_present(url)) == {"columns": set(_COLUMNS), "settled": True}

    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    command.downgrade(config, "switchboard@sw_089")  # pinned-revision: sw_090 rollback
    assert asyncio.run(_present(url)) == {"columns": set(), "settled": False}

    command.upgrade(config, "switchboard@sw_090")  # pinned-revision: re-apply
    assert asyncio.run(_present(url)) == {"columns": set(_COLUMNS), "settled": True}


async def _plant_settle_record(url) -> None:
    """One settle record; its foreign keys are dropped first (it would need a whole goal tree)."""
    connection = await asyncpg.connect(url)
    try:
        async with connection.transaction():
            for row in await connection.fetch(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' "
                "AND conrelid = 'switchboard.goal_outcomes'::regclass"
            ):
                await connection.execute(
                    f'ALTER TABLE switchboard.goal_outcomes DROP CONSTRAINT "{row["conname"]}"'
                )
            await connection.execute(
                "INSERT INTO switchboard.goal_outcomes (goal_id, invocation_id, outcome,"
                " relied_effects, reply_effect_id, relied_echo_revision, relied_echo_index)"
                " VALUES (gen_random_uuid(), gen_random_uuid(), 'completed', ARRAY[]::uuid[],"
                " gen_random_uuid(), 1, 0)"
            )
    finally:
        await connection.close()


def test_the_downgrade_refuses_while_a_settle_record_exists(postgres_container):
    url = create_migrated_test_db(
        postgres_container,
        migration_db_name(),
        ["core", "switchboard"],
        schemas={"core": "switchboard", "switchboard": "switchboard"},
        revisions={"switchboard": "sw_090"},  # pinned-revision: owns the settle columns
    )
    asyncio.run(_plant_settle_record(url))

    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    with pytest.raises(Exception, match="Cannot discard invite settle records"):
        command.downgrade(config, "switchboard@sw_089")  # pinned-revision: sw_090 rollback

    assert asyncio.run(_present(url)) == {"columns": set(_COLUMNS), "settled": True}
