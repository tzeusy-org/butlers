"""sw_093: an owner approval records the wait envelope its card showed (bu-dhloi1.305 T1).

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
        revisions={"switchboard": "sw_093"},  # pinned-revision: owns the envelope digest column
    )


async def _cancel_reasons(url) -> list[str]:
    connection = await asyncpg.connect(url)
    try:
        return [
            row["def"]
            for row in await connection.fetch(
                "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
                "WHERE conrelid = 'switchboard.wake_intents'::regclass AND contype = 'c' "
                "AND pg_get_constraintdef(oid) LIKE '%cancelled_reason = ANY%'"
            )
        ]
    finally:
        await connection.close()


async def _plant_rejected_intent(url) -> None:
    """One intent cancelled as rejected; its foreign keys are dropped first (a whole goal tree)."""
    connection = await asyncpg.connect(url)
    try:
        async with connection.transaction():
            for row in await connection.fetch(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' "
                "AND conrelid = 'switchboard.wake_intents'::regclass"
            ):
                await connection.execute(
                    f'ALTER TABLE switchboard.wake_intents DROP CONSTRAINT "{row["conname"]}"'
                )
            await connection.execute(
                "INSERT INTO switchboard.wake_intents (id, goal_id, envelope_id, generation,"
                " fire_key, fire_event_id, epoch, state, cancelled_reason) VALUES"
                " (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 0, gen_random_uuid(),"
                " gen_random_uuid(), 1, 'cancelled', 'rejected')"
            )
    finally:
        await connection.close()


def test_the_downgrade_refuses_while_an_intent_was_cancelled_as_rejected(postgres_container):
    url = _db(postgres_container)
    asyncio.run(_plant_rejected_intent(url))
    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    with pytest.raises(Exception, match="Cannot discard wake intents cancelled as rejected"):
        command.downgrade(config, "switchboard@sw_092")  # pinned-revision: sw_093 rollback
    (still,) = asyncio.run(_cancel_reasons(url))
    assert "'rejected'" in still


def test_the_cancel_reason_vocabulary_gains_rejected_and_the_downgrade_restores_it(
    postgres_container,
):
    url = _db(postgres_container)
    (widened,) = asyncio.run(_cancel_reasons(url))
    assert "'rejected'" in widened
    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    command.downgrade(config, "switchboard@sw_092")  # pinned-revision: sw_093 rollback
    (restored,) = asyncio.run(_cancel_reasons(url))
    assert "'rejected'" not in restored
    assert "'superseded'" in restored
    command.upgrade(config, "switchboard@sw_093")  # pinned-revision: re-apply
    (again,) = asyncio.run(_cancel_reasons(url))
    assert "'rejected'" in again


def test_the_column_is_additive_and_the_downgrade_and_upgrade_are_clean(postgres_container):
    url = _db(postgres_container)
    assert asyncio.run(_has_column(url))
    config = _build_alembic_config(url, ["switchboard"], target_schema="switchboard")
    command.downgrade(config, "switchboard@sw_092")  # pinned-revision: sw_093 rollback
    assert not asyncio.run(_has_column(url))
    command.upgrade(config, "switchboard@sw_093")  # pinned-revision: re-apply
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
        command.downgrade(config, "switchboard@sw_092")  # pinned-revision: sw_093 rollback
    assert asyncio.run(_has_column(url))


async def _envelope(connection, predicate: str, effect: str | None, digest: str | None) -> None:
    await connection.execute(
        "INSERT INTO switchboard.wait_envelopes (id, goal_id, kind, original_epoch, plan_version,"
        " plan_digest, predicate, predicate_digest, source_set, permitted_sources, grant_snapshot,"
        " grant_digest, label_version, label_instr, label_data, label_sens, deadline, max_wakes,"
        " approval_effect_id, approval_digest) VALUES (gen_random_uuid(), gen_random_uuid(),"
        " 'conditions', 1, 1, repeat('a', 64), $1::jsonb, repeat('b', 64), ARRAY['clock'],"
        " ARRAY['clock'], '[]'::jsonb, repeat('c', 64), 1, ARRAY['owner'], ARRAY['owner'],"
        " ARRAY[]::text[], now() + interval '1 hour', 1, $2::uuid, $3)",
        predicate,
        effect,
        digest,
    )


async def _drop_envelope_fks(connection) -> None:
    for row in await connection.fetch(
        "SELECT conname FROM pg_constraint WHERE contype = 'f' "
        "AND conrelid = 'switchboard.wait_envelopes'::regclass"
    ):
        await connection.execute(
            f'ALTER TABLE switchboard.wait_envelopes DROP CONSTRAINT "{row["conname"]}"'
        )


async def _timer_tap_cases(url) -> None:
    connection = await asyncpg.connect(url)
    try:
        await _drop_envelope_fks(connection)
        effect = "00000000-0000-4000-8000-000000000001"
        nested = '{"tag": "all", "children": [{"tag": "decision"}, {"tag": "at", "zone": "UTC"}]}'
        for predicate in ('{"tag": "at"}', '{"tag": "transition"}', nested):
            for given in ((None, None), (effect, None), (None, "d" * 64)):
                with pytest.raises(asyncpg.CheckViolationError):
                    await _envelope(connection, predicate, *given)
            await _envelope(connection, predicate, effect, "d" * 64)  # the tap is named
        # A goal-own predicate needs none.
        await _envelope(connection, '{"tag": "decision", "subject_id": "x"}', None, None)
    finally:
        await connection.close()


def test_a_timer_predicate_cannot_be_stored_without_its_tap(postgres_container):
    asyncio.run(_timer_tap_cases(_db(postgres_container)))


async def _tap_free_arm(url) -> list[bool]:
    """The wake gate's SQL on synthetic rows: a timer predicate with no effect is never tapped."""
    from butlers.core.wait_approval import TAPPED_SQL

    connection = await asyncpg.connect(url)
    try:
        results = []
        for predicate, effect in (
            ('{"tag": "at"}', None),
            ('{"tag": "all", "children": [{"tag": "transition"}]}', None),
            ('{"tag": "decision"}', None),
        ):
            results.append(
                await connection.fetchval(
                    f"SELECT {TAPPED_SQL} FROM (SELECT 'conditions'::text AS kind, "
                    "gen_random_uuid() AS goal_id, $1::uuid AS approval_effect_id, "
                    "$2::jsonb AS predicate, NULL::text AS approval_digest) e",
                    effect,
                    predicate,
                )
            )
        return results
    finally:
        await connection.close()


def test_the_tap_free_arm_of_the_wake_gate_fails_closed_on_the_predicate(postgres_container):
    assert asyncio.run(_tap_free_arm(_db(postgres_container))) == [False, False, True]
