"""The time-ask sweep on real Postgres (bu-5ii4gj.8 S2, REQ-calendar-time-asks-008/009/010).

Expiry and release, lost detection gated on sync freshness, booked elsewhere and the stale-ask list.
Synthetic people and addresses throughout.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from butlers.modules.calendar import time_ask_sweep, time_asks
from butlers.modules.calendar.errors import CalendarRequestError
from butlers.modules.calendar.models import AttendeeInfo
from tests.modules.test_calendar_time_asks import (
    BUTLERS,
    NOW,
    _person,
    _preview,
    _Provider,
    _world,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PRIMARY = "owner@example.test"
# The sweep instant is pinned; cursors and placement times are seeded around it.
T = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


async def _source(
    pool, key: str, calendar_id: str, role: str, *, synced: datetime | None
) -> uuid.UUID:
    source_id = await pool.fetchval(
        "INSERT INTO calendar_sources (source_key, source_kind, lane, provider, calendar_id,"
        " time_role) VALUES ($1, 'provider_event', 'user', 'double', $2, $3) RETURNING id",
        key,
        calendar_id,
        role,
    )
    if synced:
        await pool.execute(
            "INSERT INTO calendar_sync_cursors (source_id, cursor_name, last_synced_at,"
            " last_success_at) VALUES ($1, 'provider_sync', $2, $2)",
            source_id,
            synced,
        )
    return source_id


async def _event(pool, source_id, ref, start, end, *, attendees=None) -> None:
    event_id = await pool.fetchval(
        "INSERT INTO calendar_events (source_id, origin_ref, title, timezone, starts_at, ends_at,"
        " status, metadata, source_butler) VALUES ($1, $2, 'Busy', 'UTC', $3, $4, 'confirmed',"
        " $5::text::jsonb, 'relationship') RETURNING id",
        source_id,
        ref,
        start,
        end,
        json.dumps({"attendees": attendees or []}),
    )
    await pool.execute(
        "INSERT INTO calendar_event_instances (event_id, source_id, origin_instance_ref,"
        " timezone, starts_at, ends_at) VALUES ($1, $2, $3, 'UTC', $4, $5)",
        event_id,
        source_id,
        f"{ref}:0",
        start,
        end,
    )


async def _offered(
    db, *, primary_synced=T - timedelta(minutes=1), butlers_synced=T - timedelta(minutes=1)
):
    provider = _Provider()
    pool, module = await _world(db, provider)
    module._primary_calendar_id = PRIMARY
    module._all_provider_calendar_ids = [BUTLERS, PRIMARY]
    primary = await _source(pool, "primary", PRIMARY, "owner", synced=primary_synced)
    butlers = await _source(pool, "butlers", BUTLERS, "butler", synced=butlers_synced)
    entity = await _person(pool)
    preview = await _preview(module, entity)
    await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )
    # The holds were placed ten minutes before the pinned instant.
    await pool.execute(
        "UPDATE calendar_time_ask_slots SET updated_at = $1", T - timedelta(minutes=10)
    )
    slots = await pool.fetch(
        "SELECT slot_no, start_at, end_at, hold_provider_event_id FROM calendar_time_ask_slots"
        " ORDER BY slot_no"
    )
    return provider, pool, module, primary, butlers, entity, slots


async def _states(pool):
    return [
        (r["hold_state"], r["lost_reason"])
        for r in await pool.fetch(
            "SELECT hold_state, lost_reason FROM calendar_time_ask_slots ORDER BY slot_no"
        )
    ]


async def test_an_expired_ask_is_closed_and_its_holds_are_deleted(db) -> None:
    provider, pool, module, *_ = await _offered(db)

    early = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=71))
    assert early["expired"] == 0 and len(provider.events) == 3

    late = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=73))

    assert late["complete"] is True and late["expired"] == 1 and late["released"] == 3
    assert provider.events == {}
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "expired"
    assert {s for s, _ in await _states(pool)} == {"released"}


async def test_a_failed_delete_stays_placed_and_is_retried(db) -> None:
    provider, pool, module, *_ = await _offered(db)
    provider.delete_fails = True

    first = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=73))

    assert first["pending"] == 3 and first["released"] == 0
    assert {s for s, _ in await _states(pool)} == {"placed"}
    assert len(provider.events) == 3

    provider.delete_fails = False
    second = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=74))

    assert second["released"] == 3 and second["pending"] == 0 and provider.events == {}


async def test_a_new_event_over_a_held_slot_loses_it_and_all_three_make_it_stale(db) -> None:
    provider, pool, module, primary, butlers, _e, slots = await _offered(db)
    now = T
    for slot in slots:  # the sync has mirrored the holds, so none reads as deleted
        await _event(
            pool, butlers, slot["hold_provider_event_id"], slot["start_at"], slot["end_at"]
        )

    await _event(pool, primary, "meeting-1", slots[0]["start_at"], slots[0]["end_at"])
    one = await time_ask_sweep.sweep(module, now=now)
    assert one["lost"] == 1 and one["stale_ask_ids"] == []
    assert (await _states(pool))[0] == ("lost", "now_busy")
    assert len(provider.events) == 2  # the lost hold was deleted, the others stay

    await _event(pool, primary, "meeting-2", slots[1]["start_at"], slots[1]["end_at"])
    await _event(pool, primary, "meeting-3", slots[2]["start_at"], slots[2]["end_at"])
    all_lost = await time_ask_sweep.sweep(module, now=now)

    assert all_lost["lost"] == 2 and len(all_lost["stale_ask_ids"]) == 1
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "offered"
    assert provider.events == {}


async def test_a_missing_or_moved_hold_is_lost_only_on_a_fresh_sync(db) -> None:
    provider, pool, module, _p, butlers, *_ = await _offered(db)
    slots = await pool.fetch("SELECT * FROM calendar_time_ask_slots ORDER BY slot_no")
    # Slot 2 was moved by the owner; slot 1 and 3 are absent from the projection.
    await _event(
        pool,
        butlers,
        slots[1]["hold_provider_event_id"],
        slots[1]["start_at"] + timedelta(hours=1),
        slots[1]["end_at"] + timedelta(hours=1),
    )
    now = T

    stale = await time_ask_sweep.sweep(module, now=now + timedelta(hours=2))
    assert stale["lost"] == 0 and {s for s, _ in await _states(pool)} == {"placed"}

    fresh = await time_ask_sweep.sweep(module, now=now)

    assert fresh["lost"] == 3
    assert await _states(pool) == [
        ("lost", "owner_deleted"),
        ("lost", "owner_moved"),
        ("lost", "owner_deleted"),
    ]


async def test_a_sync_older_than_the_hold_concludes_nothing(db) -> None:
    _prov, pool, module, *_ = await _offered(db, butlers_synced=T - timedelta(hours=1))

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["lost"] == 0 and {s for s, _ in await _states(pool)} == {"placed"}


async def test_an_event_listing_the_counterparty_closes_the_ask_and_releases_the_holds(db) -> None:
    provider, pool, module, primary, _b, entity, _slots = await _offered(db)
    await pool.execute(
        "INSERT INTO public.entity_info (entity_id, type, value) VALUES ($1, 'email', $2)",
        entity,
        "Priya@Example.test",
    )
    ask = await pool.fetchrow("SELECT window_start, window_end FROM calendar_time_asks")
    await _event(
        pool,
        primary,
        "booked-by-owner",
        ask["window_start"] + timedelta(hours=30),
        ask["window_start"] + timedelta(hours=31),
        attendees=[{"email": "priya@example.test"}],
    )

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["booked_elsewhere"] == 1 and result["released"] == 3
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "booked_elsewhere"
    assert provider.events == {}
    assert {s for s, _ in await _states(pool)} == {"released"}


async def test_a_withdrawn_ask_with_a_pending_hold_is_released_by_the_next_pass(db) -> None:
    provider, pool, module, *_ = await _offered(db)
    ask = await pool.fetchrow("SELECT id, version FROM calendar_time_asks")
    provider.delete_fails = True
    await time_asks.withdraw(module, ask_id=ask["id"], version=ask["version"])
    assert len(provider.events) == 3

    provider.delete_fails = False
    result = await time_ask_sweep.sweep(module, now=NOW)

    assert result["released"] == 3 and provider.events == {}


async def _duplicate(provider, pool, *, age: timedelta) -> str:
    """A second event for slot 1, as a crash between the provider create and the ledger write
    followed by a retry leaves behind: the ledger records only the retry's event."""
    recorded = await pool.fetchval(
        "SELECT hold_provider_event_id FROM calendar_time_ask_slots WHERE slot_no = 1"
    )
    calendar_id, payload = provider.events[recorded]
    provider.events["evt-orphan"] = (calendar_id, payload)
    provider.created["evt-orphan"] = T - age
    return "evt-orphan"


async def test_a_duplicate_left_by_a_crash_is_deleted_after_the_grace_window(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(minutes=16))

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 1 and result["complete"] is True
    assert orphan not in provider.events and len(provider.events) == 3
    assert {s for s, _ in await _states(pool)} == {"placed"}


async def test_a_hold_inside_the_grace_window_is_kept(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(minutes=14))

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 0 and orphan in provider.events


async def test_a_recorded_hold_is_never_an_orphan(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    provider.default_created = T - timedelta(days=2)

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 0 and len(provider.events) == 3


async def test_a_failed_or_endless_listing_deletes_nothing(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(hours=2))

    provider.list_error = CalendarRequestError(status_code=500, message="boom")
    failed = await time_ask_sweep.sweep(module, now=T)
    assert failed["orphans_complete"] is False and failed["orphans_deleted"] == 0

    provider.list_error = None
    provider.endless = True  # never reaches a last page
    endless = await time_ask_sweep.sweep(module, now=T)
    assert endless["orphans_complete"] is False and endless["orphans_deleted"] == 0
    assert orphan in provider.events


async def test_a_listing_longer_than_one_page_is_read_to_the_end(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(hours=2))
    provider.page_size = 1  # four events, one per page

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_complete"] is True and result["orphans_deleted"] == 1
    assert orphan not in provider.events and len(provider.events) == 3


async def test_a_listing_failure_does_not_stop_the_stale_condition(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    await pool.execute(
        "UPDATE calendar_time_ask_slots SET hold_state = 'lost', lost_reason = 'now_busy'"
    )
    ask_id = str(await pool.fetchval("SELECT id FROM calendar_time_asks"))
    provider.list_error = CalendarRequestError(status_code=500, message="boom")

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["complete"] is True and result["orphans_complete"] is False
    assert result["stale_ask_ids"] == [ask_id]


async def test_an_orphan_the_owner_touched_is_not_deleted(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(hours=2))
    provider.touch(orphan, attendees=[AttendeeInfo(email="guest@example.test")])

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 0 and orphan in provider.events


async def test_the_hold_of_an_unrecorded_slot_of_an_open_ask_is_kept(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    event_id = await pool.fetchval(
        "SELECT hold_provider_event_id FROM calendar_time_ask_slots WHERE slot_no = 2"
    )
    provider.created[event_id] = T - timedelta(days=1)
    # The create timed out, so the ledger holds no id for the slot, yet the event exists.
    await pool.execute(
        "UPDATE calendar_time_ask_slots SET hold_state = 'unknown', hold_provider_event_id = NULL"
        " WHERE slot_no = 2"
    )

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 0 and event_id in provider.events


async def test_an_expiring_hold_the_owner_added_an_attendee_to_is_not_deleted(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    mine = await pool.fetchval(
        "SELECT hold_provider_event_id FROM calendar_time_ask_slots WHERE slot_no = 1"
    )
    provider.touch(mine, attendees=[AttendeeInfo(email="guest@example.test")])
    expiry = await pool.fetchval("SELECT hold_expires_at FROM calendar_time_asks")

    result = await time_ask_sweep.sweep(module, now=expiry + timedelta(minutes=1))

    assert result["expired"] == 1 and result["released"] == 2 and result["converted"] == 1
    assert list(provider.events) == [mine]
    states = {
        r["slot_no"]: r["hold_state"]
        for r in await pool.fetch("SELECT slot_no, hold_state FROM calendar_time_ask_slots")
    }
    assert states == {1: "converted", 2: "released", 3: "released"}


async def test_a_refused_orphan_delete_is_retried_next_pass(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    orphan = await _duplicate(provider, pool, age=timedelta(hours=2))
    provider.delete_fails = True

    first = await time_ask_sweep.sweep(module, now=T)
    assert first["orphans_pending"] == 1 and orphan in provider.events

    provider.delete_fails = False
    second = await time_ask_sweep.sweep(module, now=T)
    assert second["orphans_deleted"] == 1 and orphan not in provider.events


async def test_a_draft_expires_72_hours_after_it_was_created(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    await _preview(module, await _person(pool))  # created_at is pinned to NOW

    early = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=71))
    late = await time_ask_sweep.sweep(module, now=NOW + timedelta(hours=73))

    assert early["expired"] == 0 and late["expired"] == 1
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "expired"


async def test_an_event_the_owner_moved_on_purpose_is_never_deleted_as_an_orphan(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    event_id = await pool.fetchval(
        "SELECT hold_provider_event_id FROM calendar_time_ask_slots WHERE slot_no = 1"
    )
    await pool.execute(
        "UPDATE calendar_time_ask_slots SET hold_state = 'lost', lost_reason = 'owner_moved'"
        " WHERE slot_no = 1"
    )
    await pool.execute("UPDATE calendar_time_asks SET state = 'declined'")  # no longer open

    result = await time_ask_sweep.sweep(module, now=T)

    assert event_id in provider.events and result["orphans_deleted"] == 0


async def test_an_event_recorded_on_a_slot_of_an_open_ask_is_kept(db) -> None:
    provider, pool, module, *_ = await _offered(db, butlers_synced=None)
    await pool.execute(
        "UPDATE calendar_time_ask_slots SET hold_state = 'unknown' WHERE slot_no = 2"
    )

    result = await time_ask_sweep.sweep(module, now=T)

    assert result["orphans_deleted"] == 0 and len(provider.events) == 3
