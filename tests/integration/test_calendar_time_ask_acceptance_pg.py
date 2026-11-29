"""Time-ask acceptance at the real seams (bu-5ii4gj.8 S1): holds are not load, a missing table reads
as unavailable. Real migrated Postgres, synthetic data."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI

from butlers.api.deps import get_db, get_mcp_manager
from butlers.api.read_models.calendar_day_sheet import query_calendar_day_sheet
from butlers.api.read_models.calendar_workspace import (
    query_calendar_conflicts,
    query_calendar_workspace,
)
from butlers.api.routers import calendar_time_asks as route
from butlers.testing.db_manager import db_manager

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

DAY = date(2026, 7, 1)
NINE = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
SELF = {"self": True, "response_status": "accepted"}


async def _source(pool, key: str, *, lane: str, role: str) -> str:
    source_id = await pool.fetchval(
        "INSERT INTO calendar_sources (source_key, source_kind, lane, time_role)"
        " VALUES ($1, 'provider_event', $2, $3) RETURNING id",
        key,
        lane,
        role,
    )
    await pool.execute(
        "INSERT INTO calendar_sync_cursors (source_id, cursor_name, last_synced_at,"
        " last_success_at) VALUES ($1, 'main', now(), now())",
        source_id,
    )
    return source_id


async def _event(
    pool, source_id, ref: str, hour: int, metadata: dict, status: str = "confirmed"
) -> None:
    start = NINE + timedelta(hours=hour - 9)
    event_id = await pool.fetchval(
        "INSERT INTO calendar_events (source_id, origin_ref, title, timezone, starts_at, ends_at,"
        " status, metadata, source_butler) VALUES ($1, $2, $3, 'UTC', $4, $5, $7,"
        " $6::text::jsonb, 'general') RETURNING id",
        source_id,
        ref,
        f"Title {ref}",
        start,
        start + timedelta(hours=1),
        json.dumps(metadata),
        status,
    )
    await pool.execute(
        "INSERT INTO calendar_event_instances (event_id, source_id, origin_instance_ref,"
        " timezone, starts_at, ends_at, status) VALUES ($1, $2, $3, 'UTC', $4, $5, $6)",
        event_id,
        source_id,
        f"{ref}:0",
        start,
        start + timedelta(hours=1),
        status,
    )


def _hold(hour: int) -> dict:
    """Projected metadata of a hold placed at ``hour``: the ask id and the stamped times."""
    start = NINE + timedelta(hours=hour - 9)
    return {
        "butler_generated": True,
        "time_ask_id": "00000000-0000-0000-0000-000000000001",
        "time_ask_start": start.isoformat(),
        "time_ask_end": (start + timedelta(hours=1)).isoformat(),
    }


async def _read(manager):
    window = {"start": NINE - timedelta(hours=9), "end": NINE + timedelta(hours=15)}
    scan = await query_calendar_conflicts(
        manager, **window, display_tz=ZoneInfo("UTC"), now=NINE - timedelta(days=1)
    )
    sheet = await query_calendar_day_sheet(
        manager, local_date=DAY, zone=ZoneInfo("UTC"), now=NINE - timedelta(days=1)
    )
    rows, failed = await query_calendar_workspace(manager, view="user", **window)
    return scan, sheet, rows, failed


async def test_placing_holds_changes_neither_the_conflict_scan_nor_the_day_load(db) -> None:
    general = await db("core")
    owner = await _source(general, "owner", lane="user", role="owner")
    butlers = await _source(general, "butlers", lane="user", role="butler")
    # Two owner meetings that overlap, so the scan has an issue and the day has load.
    await _event(general, owner, "m1", 10, {"attendees": [SELF]})
    await _event(general, owner, "m2", 10, {"attendees": [SELF]})
    manager = db_manager({"general": general}, modules={"general": {"calendar"}})
    before = await _read(manager)

    for slot, hour in enumerate((10, 13, 15), start=1):
        await _event(
            general,
            butlers,
            f"hold-{slot}",
            hour,
            _hold(hour),
            status="tentative",
        )
    after = await _read(manager)

    assert before[0].available and after[0].available
    assert after[0].issues == before[0].issues
    assert before[0].issues  # the comparison is not vacuous
    assert [(i.title, i.kind) for i in after[1].items] == [
        (i.title, i.kind) for i in before[1].items
    ]
    # The hold is drawn by the strip and the hatched block, not listed a second time.
    assert not [r for r in after[2] if (r.origin_ref or "").startswith("hold-")]
    assert len(after[2]) == len(before[2])


async def test_a_hold_the_owner_touched_still_shows_in_the_workspace(db) -> None:
    general = await db("core")
    owner = await _source(general, "owner", lane="user", role="owner")
    butlers = await _source(general, "butlers", lane="user", role="butler")
    # Moved to the owner's own calendar, still carrying the id; and turned into a meeting.
    await _event(general, owner, "moved", 10, _hold(10), status="tentative")
    await _event(general, butlers, "meeting", 13, {**_hold(13), "attendees": [SELF]}, "tentative")
    await _event(general, butlers, "confirmed", 15, _hold(15))
    await _event(general, butlers, "untouched", 17, _hold(17), status="tentative")
    # Dragged to another hour on the Butlers calendar, still tentative and attendee-free: its
    # stamped original times no longer match, so this is the owner's event now.
    await _event(general, butlers, "shifted", 20, _hold(19), status="tentative")
    # No usable stamp: unstamped, or a malformed or out-of-range value. Never hidden, never an
    # error that fails the schema's fan-out.
    plain = {"butler_generated": True, "time_ask_id": "00000000-0000-0000-0000-000000000001"}
    await _event(general, butlers, "unstamped", 21, plain, status="tentative")
    junk = {**plain, "time_ask_start": "2026-13-45T25:61:61Z", "time_ask_end": "not a time"}
    await _event(general, butlers, "junk", 22, junk, status="tentative")
    manager = db_manager({"general": general}, modules={"general": {"calendar"}})
    rows, failed = (await _read(manager))[2:]
    assert failed == []
    shown = {r.origin_ref for r in rows}
    assert {"moved", "meeting", "confirmed", "shifted", "unstamped", "junk"} <= shown
    assert "untouched" not in shown


async def test_an_untouched_hold_is_hidden_in_every_schema_that_projects_it(db) -> None:
    """The same Google event is projected into each butler schema; the ledger lives in one."""
    general = await db("core")
    relationship = await db("core", "relationship", schema="relationship")
    for pool in (general, relationship):
        butlers = await _source(pool, "butlers", lane="user", role="butler")
        await _event(pool, butlers, "untouched", 11, _hold(11), status="tentative")
        await _event(pool, butlers, "shifted", 14, _hold(13), status="tentative")
    manager = db_manager(
        {"general": general, "relationship": relationship},
        modules={"general": {"calendar"}, "relationship": {"calendar"}},
    )

    shown = [r.origin_ref for r in (await _read(manager))[2]]

    assert "untouched" not in shown
    assert "shifted" in shown


async def test_a_missing_ledger_table_reads_as_unavailable_not_a_server_error(db) -> None:
    pool = await db("core", "relationship", schema="relationship")
    await pool.execute("DROP TABLE calendar_time_ask_slots CASCADE")
    await pool.execute("DROP TABLE calendar_time_ask_events CASCADE")
    await pool.execute("DROP TABLE calendar_time_asks CASCADE")
    app = FastAPI()
    app.include_router(route.router)
    manager = db_manager({"relationship": pool}, modules={"relationship": {"calendar"}})
    app.dependency_overrides[get_db] = lambda: manager
    app.dependency_overrides[get_mcp_manager] = lambda: None

    @app.middleware("http")
    async def _owner(request, call_next):
        request.state.owner_authority = object()
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/calendar/workspace/time-asks")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["available"] is False and data["items"] == []
    assert data["sources_degraded"]


async def _stale_world(db):
    """An offered ask whose three slots all went busy, on one migrated schema."""
    from tests.modules.test_calendar_time_ask_sweep import T, _event, _offered

    provider, pool, module, primary, _b, _e, slots = await _offered(db, butlers_synced=None)
    for number, slot in enumerate(slots, start=1):
        await _event(pool, primary, f"meeting-{number}", slot["start_at"], slot["end_at"])
    return provider, pool, module, T


async def _tick(pool, module, now):
    from butlers.jobs import calendar_time_asks as job
    from butlers.modules.calendar import time_ask_sweep

    async def call_tool(butler, tool, arguments):
        assert (butler, tool) == ("relationship", "calendar_time_ask_sweep")
        return await time_ask_sweep.sweep(module, now=now)

    manager = db_manager(
        {"switchboard": pool, "relationship": pool}, modules={"relationship": {"calendar"}}
    )
    return await job.run_calendar_time_asks_check(manager, call_tool)


async def _conditions(pool):
    return await pool.fetch(
        "SELECT state, episode FROM public.owner_conditions WHERE source = $1 ORDER BY episode",
        "calendar:time_ask_stale",
    )


@pytest.mark.parametrize("ending", ["withdrawn", "expired"])
async def test_a_stale_ask_raises_one_condition_and_the_next_complete_tick_resolves_it(
    db, ending
) -> None:
    from butlers.modules.calendar import time_asks
    from tests.modules.test_calendar_time_asks import NOW

    _provider, pool, module, t = await _stale_world(db)

    first = await _tick(pool, module, t)
    again = await _tick(pool, module, t)

    assert first["reconciled"] and again["reconciled"]
    rows = await _conditions(pool)
    assert len(rows) == 1 and rows[0]["episode"] == 1  # exactly one episode, not two
    assert rows[0]["state"] in ("open", "aging")

    if ending == "withdrawn":
        ask = await pool.fetchrow("SELECT id, version FROM calendar_time_asks")
        await time_asks.withdraw(module, ask_id=ask["id"], version=ask["version"])
        later = t
    else:
        later = NOW + timedelta(hours=73)
    resolved = await _tick(pool, module, later)

    assert resolved["complete"] is True
    assert [(r["state"], r["episode"]) for r in await _conditions(pool)] == [("resolved", 1)]
