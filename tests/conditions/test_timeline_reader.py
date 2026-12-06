"""The perception timeline reader feeds transition leaves with no floor (bu-dhloi1.305, gate H3).

Real PostgreSQL. ``timeline.created_at`` is the insert-time ``clock_timestamp()``, not a commit
order, so a row inserted early can commit after one inserted later. The reader reads the whole
real-time window by the row's own ``at`` and the instance it feeds has no floor, so that late
commit is still evidence at the next batch.
"""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest

from butlers.conditions import ConditionEvaluator, Grant, Snapshot
from butlers.conditions.memory import InMemoryConditionStore
from butlers.conditions.timeline_reader import (
    MAX_PAGES,
    PAGE,
    read_window,
    unmeasurable_event,
)
from butlers.core.goal_labels import Label
from butlers.perception import PerceptionStore
from tests.perception.factories import AT, OWNER, request
from tests.perception.test_perception_postgres import prepared_database

pytestmark = [pytest.mark.integration, pytest.mark.db, pytest.mark.asyncio(loop_scope="session")]

NOW = AT + timedelta(minutes=5)
KIND = "home.sensing"  # two slots of one kind, so one source: the owner's and the unscoped one
SOURCE = "perception:home.sensing"
EXPIRES = NOW + timedelta(hours=1)
REGISTERED = Label.owner()


def leaf(subject: UUID | None) -> dict:
    return {
        "tag": "transition",
        "kind": KIND,
        "subject": None if subject is None else str(subject),
        "from": "unknown",
        "to": "known",
    }


STREAMS = [(KIND, None), (KIND, OWNER)]
BOTH = {"tag": "all", "children": [leaf(None), leaf(OWNER)]}


@pytest.fixture(scope="module")
def dsn(postgres_container):
    with prepared_database(postgres_container) as (_, engine):
        yield engine.url.render_as_string(hide_password=False).replace("+psycopg2", "")


async def writer(dsn: str) -> asyncpg.Connection:
    connection = await asyncpg.connect(dsn)
    return connection


async def write_row(connection: asyncpg.Connection, key: str, subject: UUID | None) -> None:
    body = request(key=key, kind=KIND)
    body["subject"] = None if subject is None else str(subject)
    await connection.execute("SET LOCAL ROLE perception_sensing_writer")
    await connection.fetchval("SELECT public.perception_write($1::jsonb)", json.dumps(body))
    await connection.execute("RESET ROLE")


async def reader_store(dsn: str):
    connection = await asyncpg.connect(dsn)
    await connection.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )
    return connection


async def read(connection: asyncpg.Connection, streams, now=NOW):
    async with connection.transaction():
        await connection.execute("SET LOCAL ROLE perception_owner_reader")
        return await read_window(PerceptionStore(connection), streams, now=now)


def grant(*subjects: UUID | None) -> Grant:
    return Grant(
        goal_id="g1",
        sources=frozenset({SOURCE, "clock"}),
        subjects=frozenset(None if s is None else str(s) for s in subjects),
    )


async def registered(evaluator, *, cursors=None):
    return await evaluator.register(
        instance_id="c1",
        predicate=BOTH,
        grant=grant(None, OWNER),
        goal_id="g1",
        cursors=cursors or {},
        label=REGISTERED,
        snapshot=Snapshot(now=NOW),
        expires_at=EXPIRES,
    )


async def test_a_row_that_commits_after_an_earlier_read_still_counts(dsn):
    early = late = reader = None
    try:
        early = await writer(dsn)  # inserts first, commits last
        late = await writer(dsn)
        tx = early.transaction()
        await tx.start()
        await write_row(early, "owner-row", OWNER)  # inserted first
        async with late.transaction():
            await write_row(late, "unscoped-row", None)  # created_at later, commits first
        reader = await reader_store(dsn)

        evaluator = ConditionEvaluator(InMemoryConditionStore())
        registration = await registered(evaluator)
        assert registration.instance.floor == {}  # no floor: nothing is dropped by position

        first = await read(reader, STREAMS)
        out = await evaluator.evaluate("c1", first.events, now=NOW)
        assert [e.data["subject"] for e in first.events] == [None]
        # The unscoped leaf latched; the owner's has not committed.
        assert out.intent is None

        await tx.commit()  # the earlier insert commits now, behind the position already read
        second = await read(reader, STREAMS)
        assert {e.data["subject"] for e in second.events} == {None, str(OWNER)}
        out = await evaluator.evaluate("c1", second.events, now=NOW)
        assert out.intent is not None and out.intent.reason == "fired:event"
    finally:
        for connection in (early, late, reader):
            if connection is not None:
                await connection.close()


async def test_a_reader_that_floored_on_position_would_have_dropped_it(dsn):
    """The hazard the floor-free reader avoids, shown on the same two rows."""
    early = late = reader = None
    try:
        early = await writer(dsn)
        late = await writer(dsn)
        tx = early.transaction()
        await tx.start()
        await write_row(early, "owner-row-2", OWNER)
        async with late.transaction():
            await write_row(late, "unscoped-row-2", None)
        reader = await reader_store(dsn)

        first = await read(reader, STREAMS)
        floor = {SOURCE: max(e.position for e in first.events)}
        evaluator = ConditionEvaluator(InMemoryConditionStore())
        await registered(evaluator, cursors=floor)
        await tx.commit()
        second = await read(reader, STREAMS)
        out = await evaluator.evaluate("c1", second.events, now=NOW)

        assert out.intent is None  # both rows sit at or below the floor: the late one is lost
    finally:
        for connection in (early, late, reader):
            if connection is not None:
                await connection.close()


async def test_a_stream_that_cannot_be_paged_out_is_incomplete_not_empty(dsn, monkeypatch):
    reader = await reader_store(dsn)
    full = [{"id": str(UUID(int=i + 1)), "class": "record"} for i in range(PAGE)]
    calls = 0

    class Always:
        async def timeline(self, **_):
            nonlocal calls
            calls += 1
            return full

    result = await read_window(Always(), [(KIND, OWNER)], now=NOW)  # type: ignore[arg-type]
    assert result.incomplete == {(KIND, OWNER)} and calls == MAX_PAGES
    await reader.close()


async def test_an_incomplete_stream_makes_the_leaf_unknown_never_false(dsn):
    evaluator = ConditionEvaluator(InMemoryConditionStore())
    await registered(evaluator)
    stream = (KIND, None)
    out = await evaluator.evaluate("c1", [unmeasurable_event(stream, NOW)], now=NOW)
    assert out.intent is None
    # The unreadable stream's leaf is unknown; the other stream's, never fed, is still false.
    assert out.instance.leaves["0"].value == "unknown"
