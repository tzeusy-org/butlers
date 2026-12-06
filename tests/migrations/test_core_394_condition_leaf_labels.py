"""core_394: per-leaf provenance on condition instances (bu-dhloi1.305 PR5c, gate T).

Real PostgreSQL. The column installs and replays per schema, the last schema to leave drops it,
and the downgrade refuses while an instance holds recorded provenance.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from alembic import command
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migration_db, migration_db_name

pytestmark = [pytest.mark.integration, pytest.mark.db]

_BELOW = "core_393"


def _config(db_url: str, schema: str):
    return _build_alembic_config(db_url, chains=["core"], target_schema=schema)


@pytest.fixture
def db(postgres_container):
    db_url = create_migration_db(postgres_container, migration_db_name())
    engine = create_engine(db_url, isolation_level="AUTOCOMMIT")
    yield db_url, engine
    engine.dispose()


def _has_column(engine) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'condition_instances' "
                    "AND column_name = 'leaf_labels')"
                )
            ).scalar()
        )


def _instance(conn, leaf_labels: str = "{}") -> None:
    conn.execute(
        text(
            "INSERT INTO public.condition_instances (id, goal_id, predicate, predicate_digest, "
            "grant_digest, source_boundary, starts_at, expires_at, generation, result, leaves, "
            "floor, label_version, label_instr, label_data, label_sens, leaf_labels) VALUES "
            "('i1', 'g1', '{\"tag\":\"owner_input\"}'::jsonb, repeat('a', 64), repeat('b', 64), "
            "ARRAY['goal.inbox'], now(), now() + interval '1 hour', 1, 'false', '{}'::jsonb, "
            "'{}'::jsonb, 1, ARRAY['owner'], ARRAY['owner'], ARRAY[]::text[], "
            "CAST(:labels AS jsonb))"
        ),
        {"labels": leaf_labels},
    )


def test_two_schemas_install_replay_and_the_last_one_drops_the_column(db) -> None:
    db_url, engine = db
    first, second = _config(db_url, "relationship"), _config(db_url, "general")
    command.upgrade(first, "core_394")
    command.upgrade(second, "core_394")
    command.upgrade(second, "core_394")  # a replay changes nothing
    assert _has_column(engine)
    command.downgrade(first, _BELOW)
    assert _has_column(engine)  # the other schema still depends on it
    command.downgrade(second, _BELOW)
    assert not _has_column(engine)


def test_the_column_is_a_json_object_defaulting_to_empty(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_394")
    with engine.connect() as conn:
        _instance(conn)
        stored = conn.execute(text("SELECT leaf_labels::text FROM public.condition_instances"))
        assert stored.scalar() == "{}"
    with engine.connect() as conn, pytest.raises(IntegrityError):
        conn.execute(
            text(
                "UPDATE public.condition_instances SET leaf_labels = '[]'::jsonb, "
                "version = version + 1"
            )
        )


def test_the_downgrade_refuses_while_an_instance_holds_provenance(db) -> None:
    db_url, engine = db
    config = _config(db_url, "relationship")
    command.upgrade(config, "core_394")
    with engine.connect() as conn:
        _instance(conn, '{"0": {"v": 1, "i": ["world"], "d": ["world"], "c": []}}')
    with pytest.raises((DBAPIError, Exception), match="core_394 cannot drop leaf labels"):
        command.downgrade(config, _BELOW)
    assert _has_column(engine)


def _update(conn, labels: str) -> None:
    conn.execute(
        text(
            "UPDATE public.condition_instances SET leaf_labels = CAST(:l AS jsonb), "
            "version = version + 1"
        ),
        {"l": labels},
    )


def test_recorded_provenance_only_widens(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_394")
    recorded = '{"0": {"v": 1, "i": ["a"], "d": ["a"], "c": ["x"]}}'
    with engine.connect() as conn:
        _instance(conn, recorded)
        _update(conn, '{"0": {"v": 1, "i": ["a", "b"], "d": ["a"], "c": ["x", "y"]}}')  # widens
        _update(
            conn,
            '{"0": {"v": 1, "i": ["a", "b"], "d": ["a"], "c": ["x", "y"]}, "1": {"v": 1,'
            ' "i": [], "d": [], "c": []}}',
        )  # a new path
    for narrowed in (
        '{"0": {"v": 1, "i": ["b"], "d": ["a"], "c": ["x", "y"]}, "1": {"v": 1, "i": [], "d": [], "c": []}}',
        '{"0": {"v": 1, "i": ["a", "b"], "d": ["a"], "c": ["x"]}, "1": {"v": 1, "i": [], "d": [], "c": []}}',
        '{"1": {"v": 1, "i": [], "d": [], "c": []}}',  # a dropped path
        # a changed version, even with wider sets
        '{"0": {"v": 2, "i": ["a", "b"], "d": ["a"], "c": ["x", "y"]}, '
        '"1": {"v": 1, "i": [], "d": [], "c": []}}',
        "{}",
    ):
        with engine.connect() as conn, pytest.raises(DBAPIError, match="only widen"):
            _update(conn, narrowed)


def test_the_downgrade_drops_the_guard_with_the_column(db) -> None:
    db_url, engine = db
    config = _config(db_url, "relationship")
    command.upgrade(config, "core_394")
    command.downgrade(config, _BELOW)
    with engine.connect() as conn:
        assert not conn.execute(
            text("SELECT to_regprocedure('public.condition_leaf_labels_guard()') IS NOT NULL")
        ).scalar()
