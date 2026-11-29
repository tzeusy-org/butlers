"""core_391: the time-ask ledger on migrated PostgreSQL (bu-5ii4gj.8 S1).

REQ-calendar-time-asks-001: closed vocabularies, no free text, a unique ingestion event,
append-only receipts, and a per-schema install that replays and downgrades cleanly.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from alembic import command
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migration_db, migration_db_name

pytestmark = [pytest.mark.integration, pytest.mark.db]

_BELOW = "core_390"
_TABLES = ("calendar_time_asks", "calendar_time_ask_slots", "calendar_time_ask_events")


def _config(db_url: str, schema: str):
    return _build_alembic_config(db_url, chains=["core"], target_schema=schema)


@pytest.fixture
def db(postgres_container):
    db_url = create_migration_db(postgres_container, migration_db_name())
    engine = create_engine(db_url, isolation_level="AUTOCOMMIT")
    yield db_url, engine
    engine.dispose()


def _present(engine, schema: str, table: str) -> bool:
    with engine.connect() as conn:
        return bool(
            conn.execute(text("SELECT to_regclass(:n)"), {"n": f"{schema}.{table}"}).scalar()
        )


def _entity(conn) -> uuid.UUID:
    entity_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO public.entities (id, canonical_name) VALUES (:i, 'Priya Example')"),
        {"i": entity_id},
    )
    return entity_id


def _ask(conn, entity_id, **over):
    values = {
        "i": uuid.uuid4(),
        "e": entity_id,
        "origin": "owner_dashboard",
        "channel": "other",
        "duration": 30,
        "ws": "2026-12-07T00:00:00+00",
        "we": "2026-12-14T00:00:00+00",
        "mode": "unspecified",
        "constraints": "{}",
        "state": "draft",
    }
    values.update(over)
    conn.execute(
        text(
            "INSERT INTO relationship.calendar_time_asks (id, origin, channel, "
            "counterparty_entity_id, duration_minutes, window_start, window_end, mode, "
            "constraints, state) VALUES (:i, :origin, :channel, :e, :duration, :ws, :we, "
            ":mode, CAST(:constraints AS jsonb), :state)"
        ),
        values,
    )
    return values["i"]


def test_two_schemas_install_replay_and_downgrade_independently(db) -> None:
    db_url, engine = db
    first, second = _config(db_url, "relationship"), _config(db_url, "general")
    command.upgrade(first, "core_391")
    command.upgrade(second, "core_391")
    command.upgrade(second, "core_391")  # a replay changes nothing
    for schema in ("relationship", "general"):
        assert all(_present(engine, schema, t) for t in _TABLES)
    command.downgrade(first, _BELOW)
    assert not any(_present(engine, "relationship", t) for t in _TABLES)
    assert all(_present(engine, "general", t) for t in _TABLES)  # the other schema keeps its own
    command.downgrade(second, _BELOW)
    assert not any(_present(engine, "general", t) for t in _TABLES)


@pytest.mark.parametrize(
    "bad",
    [
        {"origin": "stranger"},
        {"channel": "carrier_pigeon"},
        {"duration": 25},
        {"mode": "hologram"},
        {"state": "negotiating"},
        {"constraints": '{"note": "free text"}'},
        {"constraints": "[]"},
        {"we": "2026-12-06T00:00:00+00"},  # end before start
        {"we": "2027-01-20T00:00:00+00"},  # span over 30 days
    ],
)
def test_the_closed_vocabularies_refuse_anything_else(db, bad) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_391")
    with engine.connect() as conn:
        entity = _entity(conn)
        with pytest.raises(IntegrityError):
            _ask(conn, entity, **bad)


def test_a_counterparty_must_be_a_known_entity(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_391")
    with engine.connect() as conn, pytest.raises(IntegrityError):
        _ask(conn, uuid.uuid4())


def test_an_ingestion_event_opens_one_ask(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_391")
    event = uuid.uuid4()
    with engine.connect() as conn:
        entity = _entity(conn)
        for attempt in range(2):
            try:
                conn.execute(
                    text(
                        "INSERT INTO relationship.calendar_time_asks (origin, "
                        "origin_ingestion_event_id, channel, counterparty_entity_id, "
                        "duration_minutes, window_start, window_end) VALUES "
                        "('inbound_message', :ev, 'email', :e, 30, now(), now() + interval '2 days')"
                    ),
                    {"ev": event, "e": entity},
                )
            except IntegrityError:
                assert attempt == 1
            else:
                assert attempt == 0


def test_slots_are_keyed_by_revision_and_numbered_one_to_three(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_391")
    with engine.connect() as conn:
        ask = _ask(conn, _entity(conn))
        insert = (
            "INSERT INTO relationship.calendar_time_ask_slots "
            "(ask_id, offer_revision, slot_no, start_at, end_at, timezone) "
            "VALUES (:a, :r, :n, '2026-12-08T10:00:00+00', '2026-12-08T10:30:00+00', 'UTC')"
        )
        conn.execute(text(insert), {"a": ask, "r": 1, "n": 1})
        conn.execute(text(insert), {"a": ask, "r": 2, "n": 1})  # a new revision reuses slot 1
        with pytest.raises(IntegrityError):
            conn.execute(text(insert), {"a": ask, "r": 1, "n": 1})
        with pytest.raises(IntegrityError):
            conn.execute(text(insert), {"a": ask, "r": 1, "n": 4})


def test_the_receipts_are_append_only(db) -> None:
    db_url, engine = db
    command.upgrade(_config(db_url, "relationship"), "core_391")
    with engine.connect() as conn:
        ask = _ask(conn, _entity(conn))
        conn.execute(
            text(
                "INSERT INTO relationship.calendar_time_ask_events (ask_id, kind, to_state, actor) "
                "VALUES (:a, 'opened', 'draft', 'owner')"
            ),
            {"a": ask},
        )
        with pytest.raises(DBAPIError):
            conn.execute(text("UPDATE relationship.calendar_time_ask_events SET kind = 'x'"))
        with pytest.raises(DBAPIError):
            conn.execute(text("DELETE FROM relationship.calendar_time_ask_events"))
