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


async def _placed(pool, ask_id, revision: int, ref: str, hour: int) -> None:
    """The ledger's placed slot for a hold event: its recorded id and original times."""
    start = NINE + timedelta(hours=hour - 9)
    await pool.execute(
        "INSERT INTO calendar_time_ask_slots (ask_id, offer_revision, slot_no, start_at, end_at,"
        " timezone, hold_calendar_id, hold_provider_event_id, hold_state)"
        " VALUES ($1, $2, 1, $3, $4, 'UTC', 'butlers-cal', $5, 'placed')",
        ask_id,
        revision,
        start,
        start + timedelta(hours=1),
        ref,
    )


async def _ask(pool) -> str:
    entity = await pool.fetchval(
        "INSERT INTO public.entities (canonical_name) VALUES ('Priya Example') RETURNING id"
    )
    return await pool.fetchval(
        "INSERT INTO calendar_time_asks (origin, channel, counterparty_entity_id,"
        " duration_minutes, window_start, window_end, state, offer_revision)"
        " VALUES ('owner_dashboard', 'email', $1, 60, $2, $3, 'offered', 1) RETURNING id",
        entity,
        NINE - timedelta(hours=9),
        NINE + timedelta(days=1),
    )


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

    ask_id = await _ask(general)
    for slot, hour in enumerate((10, 13, 15), start=1):
        await _placed(general, ask_id, slot, f"hold-{slot}", hour)
        await _event(
            general,
            butlers,
            f"hold-{slot}",
            hour,
            {"butler_generated": True, "time_ask_id": "00000000-0000-0000-0000-000000000001"},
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
    ask = {"butler_generated": True, "time_ask_id": "00000000-0000-0000-0000-000000000001"}
    ask_id = await _ask(general)
    for no, (ref, hour) in enumerate(
        (("moved", 10), ("meeting", 13), ("confirmed", 15), ("untouched", 17), ("shifted", 19)),
        start=1,
    ):
        await _placed(general, ask_id, no, ref, hour)
    # Moved to the owner's own calendar, still carrying the id; and turned into a meeting.
    await _event(general, owner, "moved", 10, ask, status="tentative")
    await _event(general, butlers, "meeting", 13, {**ask, "attendees": [SELF]}, status="tentative")
    await _event(general, butlers, "confirmed", 15, ask)
    await _event(general, butlers, "untouched", 17, ask, status="tentative")
    # Dragged to another hour on the Butlers calendar, still tentative and attendee-free: the
    # placed slot records the original times, so this is the owner's event now.
    await _event(general, butlers, "shifted", 20, ask, status="tentative")
    manager = db_manager({"general": general}, modules={"general": {"calendar"}})
    rows = (await _read(manager))[2]
    shown = {r.origin_ref for r in rows}
    assert {"moved", "meeting", "confirmed", "shifted"} <= shown
    assert "untouched" not in shown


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
