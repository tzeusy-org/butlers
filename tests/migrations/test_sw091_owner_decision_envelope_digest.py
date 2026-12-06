"""sw_091: an owner approval records the wait envelope its card showed (bu-dhloi1.305 T1).

Real PostgreSQL. The column is additive and checked as a SHA-256 hex digest; the downgrade drops
it while no receipt holds one and refuses otherwise.
"""

import asyncio

import asyncpg
import pytest

from alembic import command
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migrated_test_db, migration_db_name

pytestmark = pytest.mark.integration


async def _has_column(url) -> bool:
    connection = await asyncpg.connect(url)
    try:
        return bool(
            await connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE "
                "table_schema = 'switchboard' AND table_name = 'owner_decision_items' "
                "AND column_name = 'envelope_digest')"
            )
        )
    finally:
        await connection.close()


async def _plant(url, digest: str) -> None:
    """One receipt item; its foreign keys are dropped first (it would need a whole goal tree)."""
    connection = await asyncpg.connect(url)
    try:
        async with connection.transaction():
            for row in await connection.fetch(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' "
                "AND conrelid = 'switchboard.owner_decision_items'::regclass"
            ):
                await connection.execute(
                    f'ALTER TABLE switchboard.owner_decision_items DROP CONSTRAINT "{row["conname"]}"'
                )
            await connection.execute(
                "INSERT INTO switchboard.owner_decision_items (decision_id, goal_id, effect_id,"
                " approval_ref, args_digest, outcome, envelope_digest) VALUES (gen_random_uuid(),"
                " gen_random_uuid(), gen_random_uuid(), 'ref', repeat('a', 64), 'approved', $1)",
                digest,
            )
    finally:
        await connection.close()


def _db(postgres_container):
    return create_migrated_test_db(
        postgres_container,
        migration_db_name(),
        ["core", "switchboard"],
        schemas={"core": "switchboard", "switchboard": "switchboard"},
        revisions={"switchboard": "sw_091"},  # pinned-revision: owns the envelope digest column
    )


def test_the_column_is_additive_and_the_downgrade_and_upgrade_are_clean(postgres_container):
    url = _db(postgres_container)
    assert asyncio.run(_has_column(url))
    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    command.downgrade(config, "switchboard@sw_090")  # pinned-revision: sw_091 rollback
    assert not asyncio.run(_has_column(url))
    command.upgrade(config, "switchboard@sw_091")  # pinned-revision: re-apply
    assert asyncio.run(_has_column(url))


def test_only_a_sha256_hex_digest_is_recorded(postgres_container):
    url = _db(postgres_container)
    with pytest.raises(asyncpg.CheckViolationError):
        asyncio.run(_plant(url, "not-a-digest"))
    asyncio.run(_plant(url, "b" * 64))


def test_the_downgrade_refuses_while_a_receipt_holds_a_digest(postgres_container):
    url = _db(postgres_container)
    asyncio.run(_plant(url, "c" * 64))
    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    with pytest.raises(Exception, match="Cannot discard the envelope digests"):
        command.downgrade(config, "switchboard@sw_090")  # pinned-revision: sw_091 rollback
    assert asyncio.run(_has_column(url))
