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
