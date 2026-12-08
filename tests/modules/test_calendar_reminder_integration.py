"""Integration tests — calendar-native reminder lifecycle.

These tests exercise CalendarModule native reminder methods directly against a
real PostgreSQL database (testcontainers), including provider mirroring to the
dedicated Butlers calendar.

[bu-hws35]
"""

from __future__ import annotations

import shutil
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import FastMCP

from butlers.modules.calendar import (
    CalendarEvent,
    CalendarEventCreate,
    CalendarEventUpdate,
    CalendarProvider,
)
from butlers.modules.calendar.errors import CalendarRequestError
from butlers.testing.mcp import tool_fn

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not shutil.which("docker"), reason="Docker not available"),
]

# Every test runs on ``db_pool``: the core chain creates the calendar projection
# tables (core_003, core_076, core_194) and the public.entities they link to.


async def _add_entity(pool) -> uuid.UUID:
    """calendar_event_entities.entity_id references public.entities."""
    return await pool.fetchval(
        "INSERT INTO public.entities (canonical_name) VALUES ($1) RETURNING id",
        f"reminder-entity-{uuid.uuid4().hex[:8]}",
    )


def _make_module(pool, *, butler_name: str = "relationship") -> object:
    """Return a CalendarModule wired to a real pool, skipping startup."""
    from butlers.modules.calendar import CalendarModule

    mod = CalendarModule()
    db = SimpleNamespace(pool=pool, db_schema=butler_name, db_name="butlers")
    mod._db = db
    mod._butler_name = butler_name
    return mod


class _ReminderProviderDouble(CalendarProvider):
    """Stateful provider double for native reminder mirror reconciliation."""

    def __init__(self) -> None:
        self.events: dict[str, CalendarEvent] = {}
        self.create_calls: list[CalendarEventCreate] = []
        self.update_calls: list[tuple[str, CalendarEventUpdate]] = []
        self.delete_calls: list[str] = []
        # Deleted on Google: a cancelled tombstone that keeps its id, like the real provider.
        self.cancelled: dict[str, CalendarEvent] = {}
        # The Butlers calendar's ACL: just the owner by default (synthetic addresses).
        self.acl: list[dict] | Exception = [
            {"role": "owner", "scope": {"type": "user", "value": "owner@example.test"}}
        ]
        self.acl_reads = 0

    async def get_calendar_acl(self, *, calendar_id):
        self.acl_reads += 1
        if isinstance(self.acl, Exception):
            raise self.acl
        return list(self.acl)

    def google_delete(self, event_id: str) -> None:
        self.cancelled[event_id] = self.events.pop(event_id)

    @property
    def name(self) -> str:
        return "google"

    async def list_events(self, *, calendar_id, start_at=None, end_at=None, limit=50):
        return list(self.events.values())

    async def get_event(self, *, calendar_id, event_id):
        return self.events.get(event_id)

    async def create_event(self, *, calendar_id, payload):
        self.create_calls.append(payload)
        event_id = f"provider-{uuid.uuid4()}"
        event = CalendarEvent(
            event_id=event_id,
            title=payload.title,
            start_at=payload.start_at,
            end_at=payload.end_at,
            timezone=payload.timezone or "UTC",
            description=payload.description,
            location=payload.location,
            recurrence_rule=payload.recurrence_rule,
            butler_generated=True,
            butler_name=payload.private_metadata.get("butler_name"),
        )
        self.events[event_id] = event
        return event

    async def update_event(self, *, calendar_id, event_id, patch):
        self.update_calls.append((event_id, patch))
        if event_id in self.cancelled:
            if patch.status != "confirmed":
                raise CalendarRequestError(
                    status_code=200, message="Google Calendar returned a cancelled event"
                )
            self.events[event_id] = self.cancelled.pop(event_id)
        existing = self.events[event_id]
        updated = existing.model_copy(
            update={
                key: value
                for key, value in {
                    "title": patch.title,
                    "start_at": patch.start_at,
                    "end_at": patch.end_at,
                    "timezone": patch.timezone,
                    "description": patch.description,
                    "location": patch.location,
                    "recurrence_rule": patch.recurrence_rule,
                }.items()
                if value is not None
            }
        )
        self.events[event_id] = updated
        return updated

    async def delete_event(self, *, calendar_id, event_id):
        self.delete_calls.append(event_id)
        self.events.pop(event_id, None)

    async def add_attendees(
        self, *, calendar_id, event_id, attendees, optional=False, send_updates="none"
    ):
        raise NotImplementedError

    async def remove_attendees(self, *, calendar_id, event_id, attendees, send_updates="none"):
        raise NotImplementedError

    async def get_free_busy(self, *, calendar_ids, start_at, end_at, timezone=None):
        return []

    async def find_conflicts(self, *, calendar_id, candidate):
        return []

    async def sync_incremental(self, *, calendar_id, sync_token, full_sync_window_days=30):
        return [], [], "token"

    async def shutdown(self):
        return None


async def test_calendar_native_butler_reminder_lifecycle(db_pool):
    """A native reminder can be resolved, updated, toggled, and deleted."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
    end_at = start_at + timedelta(minutes=15)

    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Review renewal",
        body=None,
        description="Cancel if unused",
        location="Online",
        starts_at=start_at,
        ends_at=end_at,
        timezone="UTC",
        recurrence_rule=None,
        entity_ids=[],
    )

    assert await mod._find_native_reminder_target(str(event_id)) == event_id

    updated = await mod._update_native_reminder_event(
        reminder_id=event_id,
        title="Review subscription",
        body="Check the latest invoice",
        start_at=None,
        end_at=None,
        timezone=None,
        until_at=None,
        recurrence_rule=None,
        enabled=None,
    )
    assert updated["title"] == "Review subscription"
    assert updated["body"] == "Check the latest invoice"

    paused = await mod._toggle_native_reminder_event(event_id, enabled=False)
    assert paused["status"] == "cancelled"
    resumed = await mod._toggle_native_reminder_event(event_id, enabled=True)
    assert resumed["status"] == "confirmed"

    assert await mod._delete_native_reminder_event(event_id) is True
    assert await pool.fetchrow("SELECT id FROM calendar_events WHERE id = $1", event_id) is None


async def test_native_reminder_provider_mirror_is_durable_idempotent_and_orphan_safe(
    db_pool,
):
    """Native reminders create/update/delete one durable provider mirror."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    provider = _ReminderProviderDouble()
    mod._provider = provider
    mod._resolved_calendar_id = "butlers-calendar"

    starts_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Review insurance renewal",
        body="Compare the latest quote",
        description="Bring the renewal letter",
        location="Home office",
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=30),
        timezone="Asia/Singapore",
        recurrence_rule="RRULE:FREQ=MONTHLY",
        entity_ids=[],
    )

    await mod._push_internal_events_to_provider()

    assert len(provider.create_calls) == 1
    created = provider.create_calls[0]
    assert created.description == "Bring the renewal letter"
    assert created.location == "Home office"
    assert created.recurrence_rule == "RRULE:FREQ=MONTHLY"
    provider_event_id = await pool.fetchval(
        "SELECT metadata->>'provider_event_id' FROM calendar_events WHERE id = $1",
        event_id,
    )
    assert provider_event_id is not None
    assert provider.delete_calls == []

    await mod._update_native_reminder_event(
        reminder_id=event_id,
        title="Review insurance options",
        body=None,
        start_at=None,
        end_at=None,
        timezone=None,
        until_at=None,
        recurrence_rule="RRULE:FREQ=YEARLY",
        enabled=None,
    )
    await mod._push_internal_events_to_provider()

    assert len(provider.create_calls) == 1
    assert len(provider.update_calls) == 1
    updated_id, patch = provider.update_calls[0]
    assert updated_id == provider_event_id
    assert patch.title == "Review insurance options"
    assert patch.description == "Bring the renewal letter"
    assert patch.location == "Home office"
    assert patch.recurrence_rule == "RRULE:FREQ=YEARLY"
    assert provider.delete_calls == []

    assert await mod._delete_native_reminder_event(event_id) is True
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM calendar_events WHERE id = $1",
            event_id,
        )
        == 0
    )
    assert provider.delete_calls == [provider_event_id]
    await mod._push_internal_events_to_provider()

    assert provider.delete_calls == [provider_event_id]


async def test_public_native_reminder_update_replaces_entity_links(db_pool):
    """The public update tool writes entity links against the native event ID."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    mcp = FastMCP("calendar-test-tools")
    await mod.register_tools(
        mcp=mcp,
        config={"provider": "google"},
        db=mod._db,
        butler_name="finance",
    )
    mod._prepare_workspace_mutation = AsyncMock(return_value=("test-key", None))
    mod._refresh_butler_projection = AsyncMock(return_value={"available": True})
    mod._finalize_workspace_mutation = AsyncMock()

    old_entity_id = await _add_entity(pool)
    new_entity_id = await _add_entity(pool)
    start_at = datetime.now(UTC) + timedelta(days=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Review renewal",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule=None,
        entity_ids=[old_entity_id],
    )

    result = await (await tool_fn(mcp, "calendar_update_butler_event"))(
        event_id=str(event_id),
        title="Review subscription",
        entity_ids=[new_entity_id],
        source_hint="butler_reminder",
    )

    assert result["status"] == "updated"
    rows = await pool.fetch(
        """
        SELECT entity_id
        FROM calendar_event_entities
        WHERE event_id = $1
        ORDER BY entity_id
        """,
        event_id,
    )
    assert [row["entity_id"] for row in rows] == [new_entity_id]


async def test_native_recurring_reminder_refreshes_rolling_window(db_pool):
    """Create and periodic refresh both materialize multiple future instances."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC) + timedelta(days=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Weekly renewal review",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )

    initial_rows = await pool.fetch(
        """
        SELECT source_id, timezone
        FROM calendar_event_instances
        WHERE event_id = $1
        ORDER BY starts_at
        """,
        event_id,
    )
    assert len(initial_rows) >= 10
    assert all(row["source_id"] is not None for row in initial_rows)
    assert all(row["timezone"] == "UTC" for row in initial_rows)

    await pool.execute("DELETE FROM calendar_event_instances WHERE event_id = $1", event_id)
    mod._projection_tables_available_cache = True
    await mod._project_native_reminder_instances()

    refreshed_count = await pool.fetchval(
        "SELECT count(*) FROM calendar_event_instances WHERE event_id = $1",
        event_id,
    )
    assert refreshed_count >= 10


@pytest.mark.pg_clock
async def test_native_refresh_retains_and_dispatches_overdue_unnotified_instance(
    db_pool,
):
    """Projection refresh cannot drop an occurrence before tick delivers it."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Overdue renewal review",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )
    due_before_refresh = await pool.fetchval(
        """
        SELECT count(*)
        FROM calendar_event_instances
        WHERE event_id = $1
          AND starts_at <= now()
          AND status = 'confirmed'
          AND metadata->>'notified_at' IS NULL
        """,
        event_id,
    )
    assert due_before_refresh == 1

    mod._projection_tables_available_cache = True
    await mod._project_native_reminder_instances()

    due_after_refresh = await pool.fetchval(
        """
        SELECT count(*)
        FROM calendar_event_instances
        WHERE event_id = $1
          AND starts_at <= now()
          AND status = 'confirmed'
          AND metadata->>'notified_at' IS NULL
        """,
        event_id,
    )
    assert due_after_refresh == 1

    notify = AsyncMock()
    assert await mod.tick("finance", notify_fn=notify) == 1
    notify.assert_awaited_once()
    assert await mod.tick("finance", notify_fn=notify) == 0
    notify.assert_awaited_once()


@pytest.mark.pg_clock
async def test_native_tick_suppresses_cancelled_due_recurring_instance(db_pool):
    """Only a due confirmed sibling dispatches and is marked notified."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Overdue renewal review",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )

    cancelled_instance = await pool.fetchrow(
        """
        SELECT id, source_id, starts_at, ends_at
        FROM calendar_event_instances
        WHERE event_id = $1
          AND starts_at <= now()
          AND metadata->>'notified_at' IS NULL
        ORDER BY starts_at
        LIMIT 1
        """,
        event_id,
    )
    assert cancelled_instance is not None
    cancelled_instance_id = cancelled_instance["id"]
    await pool.execute(
        """
        UPDATE calendar_event_instances
        SET status = 'cancelled'
        WHERE id = $1
        """,
        cancelled_instance_id,
    )

    confirmed_instance_id = uuid.uuid4()
    confirmed_starts_at = cancelled_instance["starts_at"] - timedelta(minutes=1)
    confirmed_ends_at = cancelled_instance["ends_at"] - timedelta(minutes=1)
    await pool.execute(
        """
        INSERT INTO calendar_event_instances (
            id, event_id, source_id, origin_instance_ref, timezone,
            starts_at, ends_at, status, metadata
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, 'confirmed', '{}'::jsonb)
        """,
        confirmed_instance_id,
        event_id,
        cancelled_instance["source_id"],
        f"test:confirmed-sibling:{confirmed_instance_id}",
        "UTC",
        confirmed_starts_at,
        confirmed_ends_at,
    )

    notify = AsyncMock()
    assert await mod.tick("finance", notify_fn=notify) == 1
    notify.assert_awaited_once()
    envelope = notify.await_args.args[0]
    assert envelope == {
        "schema_version": "notify.v1",
        "origin_butler": "finance",
        "delivery": {
            "intent": "send",
            "message": "Reminder: Overdue renewal review",
        },
        "reminder_event_id": str(event_id),
        "reminder_instance_id": str(confirmed_instance_id),
        "due_at": confirmed_starts_at.isoformat(),
    }

    cancelled_state = await pool.fetchrow(
        """
        SELECT status, metadata->>'notified_at' AS notified_at
        FROM calendar_event_instances
        WHERE id = $1
        """,
        cancelled_instance_id,
    )
    assert cancelled_state["status"] == "cancelled"
    assert cancelled_state["notified_at"] is None

    confirmed_state = await pool.fetchrow(
        """
        SELECT status, metadata->>'notified_at' AS notified_at
        FROM calendar_event_instances
        WHERE id = $1
        """,
        confirmed_instance_id,
    )
    assert confirmed_state["status"] == "confirmed"
    assert confirmed_state["notified_at"] is not None

    assert await mod.tick("finance", notify_fn=notify) == 0
    notify.assert_awaited_once()


async def test_native_recurring_update_preserves_cancelled_and_notified_instances(
    db_pool,
):
    """Changing recurrence replaces only future undispatched occurrence rows."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    end_at = start_at + timedelta(minutes=15)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Weekly renewal review",
        body=None,
        starts_at=start_at,
        ends_at=end_at,
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )
    instances = await pool.fetch(
        """
        SELECT id, starts_at
        FROM calendar_event_instances
        WHERE event_id = $1
        ORDER BY starts_at
        LIMIT 3
        """,
        event_id,
    )
    assert len(instances) == 3
    cancelled, notified, replaceable = instances
    await pool.execute(
        """
        UPDATE calendar_event_instances
        SET status = 'cancelled'
        WHERE id = $1
        """,
        cancelled["id"],
    )
    await pool.execute(
        """
        UPDATE calendar_event_instances
        SET metadata = metadata || '{"notified_at":"2026-01-01T00:00:00Z"}'::jsonb
        WHERE id = $1
        """,
        notified["id"],
    )

    shifted_start = start_at + timedelta(hours=1)
    await mod._update_native_reminder_event(
        reminder_id=event_id,
        title=None,
        body=None,
        start_at=shifted_start,
        end_at=end_at + timedelta(hours=1),
        timezone=None,
        until_at=None,
        recurrence_rule="RRULE:FREQ=DAILY",
        enabled=None,
    )

    cancelled_after = await pool.fetchrow(
        """
        SELECT status
        FROM calendar_event_instances
        WHERE id = $1
        """,
        cancelled["id"],
    )
    notified_after = await pool.fetchrow(
        """
        SELECT metadata->>'notified_at' AS notified_at
        FROM calendar_event_instances
        WHERE id = $1
        """,
        notified["id"],
    )
    assert cancelled_after["status"] == "cancelled"
    assert notified_after["notified_at"] == "2026-01-01T00:00:00Z"
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM calendar_event_instances WHERE id = $1",
            replaceable["id"],
        )
        == 0
    )
    assert (
        await pool.fetchval(
            """
            SELECT count(*)
            FROM calendar_event_instances
            WHERE event_id = $1
              AND starts_at = $2
              AND status = 'confirmed'
            """,
            event_id,
            shifted_start,
        )
        == 1
    )


async def test_native_recurring_update_rolls_back_event_and_instances_on_refresh_failure(
    db_pool,
):
    """Event and occurrence replacement commit atomically."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    end_at = start_at + timedelta(minutes=15)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Weekly renewal review",
        body=None,
        starts_at=start_at,
        ends_at=end_at,
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )
    initial_count = await pool.fetchval(
        "SELECT count(*) FROM calendar_event_instances WHERE event_id = $1",
        event_id,
    )
    mod._materialize_native_reminder_instances = AsyncMock(
        side_effect=RuntimeError("synthetic materialization failure")
    )

    with pytest.raises(RuntimeError, match="synthetic materialization failure"):
        await mod._update_native_reminder_event(
            reminder_id=event_id,
            title="Changed title",
            body=None,
            start_at=start_at + timedelta(hours=1),
            end_at=end_at + timedelta(hours=1),
            timezone=None,
            until_at=None,
            recurrence_rule="RRULE:FREQ=DAILY",
            enabled=None,
        )

    event = await pool.fetchrow(
        "SELECT title, starts_at, recurrence_rule FROM calendar_events WHERE id = $1",
        event_id,
    )
    assert event["title"] == "Weekly renewal review"
    assert event["starts_at"] == start_at
    assert event["recurrence_rule"] == "RRULE:FREQ=WEEKLY"
    assert (
        await pool.fetchval(
            "SELECT count(*) FROM calendar_event_instances WHERE event_id = $1",
            event_id,
        )
        == initial_count
    )


async def test_native_recurring_delete_supports_this_and_following_scopes(
    db_pool,
):
    """Occurrence deletion keeps the series row and preserves earlier instances."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Weekly renewal review",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )
    instances = await pool.fetch(
        """
        SELECT id, starts_at
        FROM calendar_event_instances
        WHERE event_id = $1
        ORDER BY starts_at
        LIMIT 4
        """,
        event_id,
    )
    assert len(instances) == 4

    assert await mod._delete_native_reminder_event(
        event_id,
        scope="this",
        instance_start_at=instances[0]["starts_at"],
    )
    first = await pool.fetchrow(
        "SELECT status, is_exception FROM calendar_event_instances WHERE id = $1",
        instances[0]["id"],
    )
    second = await pool.fetchrow(
        "SELECT status, is_exception FROM calendar_event_instances WHERE id = $1",
        instances[1]["id"],
    )
    assert dict(first) == {"status": "cancelled", "is_exception": True}
    assert dict(second) == {"status": "confirmed", "is_exception": False}

    boundary = instances[2]["starts_at"]
    assert await mod._delete_native_reminder_event(
        event_id,
        scope="following",
        instance_start_at=boundary,
    )
    event = await pool.fetchrow(
        "SELECT recurrence_rule FROM calendar_events WHERE id = $1",
        event_id,
    )
    before_boundary = await pool.fetchrow(
        "SELECT status, is_exception FROM calendar_event_instances WHERE id = $1",
        instances[1]["id"],
    )
    following = await pool.fetch(
        """
        SELECT status, is_exception
        FROM calendar_event_instances
        WHERE event_id = $1 AND starts_at >= $2
        """,
        event_id,
        boundary,
    )
    assert "UNTIL=" in event["recurrence_rule"]
    assert dict(before_boundary) == {"status": "confirmed", "is_exception": False}
    assert following
    assert all(row["status"] == "cancelled" and row["is_exception"] for row in following)


async def test_native_following_delete_rejects_non_occurrence_boundary_without_mutation(
    db_pool,
):
    """An arbitrary timestamp cannot silently truncate a recurring reminder."""
    pool = db_pool
    mod = _make_module(pool, butler_name="finance")
    start_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    event_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Weekly renewal review",
        body=None,
        starts_at=start_at,
        ends_at=start_at + timedelta(minutes=15),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )

    assert (
        await mod._delete_native_reminder_event(
            event_id,
            scope="following",
            instance_start_at=start_at + timedelta(days=2),
        )
        is False
    )
    event = await pool.fetchrow(
        "SELECT recurrence_rule FROM calendar_events WHERE id = $1",
        event_id,
    )
    assert event["recurrence_rule"] == "RRULE:FREQ=WEEKLY"
    assert (
        await pool.fetchval(
            """
            SELECT count(*)
            FROM calendar_event_instances
            WHERE event_id = $1 AND status = 'cancelled'
            """,
            event_id,
        )
        == 0
    )


async def _mirrored_reminder(pool, provider):
    mod = _make_module(pool, butler_name="finance")
    mod._provider = provider
    mod._resolved_calendar_id = "butlers-calendar"
    starts_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    reminder_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Synthetic reminder",
        body=None,
        description=None,
        location=None,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=30),
        timezone="UTC",
        recurrence_rule=None,
        entity_ids=[],
    )
    await mod._push_internal_events_to_provider()
    provider_event_id = await pool.fetchval(
        "SELECT metadata->>'provider_event_id' FROM calendar_events WHERE id = $1", reminder_id
    )
    return mod, reminder_id, provider_event_id, starts_at


def _forget_checks() -> None:
    from butlers.modules.calendar import internal_projection

    internal_projection._MIRROR_CHECKED_AT.clear()


async def _receipt_statuses(pool) -> list[str]:
    rows = await pool.fetch(
        "SELECT action_status FROM calendar_action_log WHERE action_type = 'mirror_revert' "
        "ORDER BY created_at"
    )
    return [r["action_status"] for r in rows]


async def test_a_native_reminder_edited_on_google_is_put_back_with_a_receipt(db_pool, monkeypatch):
    from butlers.modules.calendar import mirror_drift

    taken: list[str] = []

    async def _broker(pool, receipt_id, payload, origin, now):
        taken.append(payload["kind"])
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, _reminder_id, event_id, starts_at = await _mirrored_reminder(db_pool, provider)
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={
            "start_at": starts_at + timedelta(hours=4),
            "end_at": starts_at + timedelta(hours=5),
        }
    )

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert provider.events[event_id].start_at == starts_at
    assert await _receipt_statuses(db_pool) == ["applied"]
    assert taken == ["reminder"]

    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert await _receipt_statuses(db_pool) == ["applied"] and taken == ["reminder"]


async def test_a_native_reminder_deleted_on_google_is_restored_each_time(db_pool, monkeypatch):
    from butlers.modules.calendar import mirror_drift

    taken: list[str] = []

    async def _broker(pool, receipt_id, payload, origin, now):
        taken.append(str(receipt_id))
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, _starts_at = await _mirrored_reminder(db_pool, provider)

    for _ in range(2):
        provider.google_delete(event_id)
        _forget_checks()
        await mod._push_internal_events_to_provider()
        assert event_id in provider.events and event_id not in provider.cancelled

    assert len(provider.create_calls) == 1, "restored in place, never recreated under a new id"
    assert await _receipt_statuses(db_pool) == ["applied", "applied"]
    assert len(taken) == 2
    assert (
        await db_pool.fetchval(
            "SELECT metadata->>'provider_event_id' FROM calendar_events WHERE id = $1", reminder_id
        )
        == event_id
    )


async def test_an_edit_between_read_backs_survives_until_the_next_one_finds_it(
    db_pool, monkeypatch
):
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, _reminder_id, event_id, starts_at = await _mirrored_reminder(db_pool, provider)
    _forget_checks()
    await mod._push_internal_events_to_provider()  # a clean read-back: the check is stamped
    updates = len(provider.update_calls)

    provider.events[event_id] = provider.events[event_id].model_copy(update={"title": "By hand"})
    await mod._push_internal_events_to_provider()  # inside the interval: nothing is sent
    assert provider.events[event_id].title == "By hand", "the edit is not overwritten unseen"
    assert len(provider.update_calls) == updates
    assert await _receipt_statuses(db_pool) == []

    _forget_checks()  # the interval has passed
    await mod._push_internal_events_to_provider()
    assert provider.events[event_id].title == "Synthetic reminder"
    assert await _receipt_statuses(db_pool) == ["applied"]


async def test_an_unchanged_reminder_sends_nothing_and_a_change_sends_one_update(db_pool):
    provider = _ReminderProviderDouble()
    mod, reminder_id, _event_id, _starts_at = await _mirrored_reminder(db_pool, provider)
    for _ in range(3):
        _forget_checks()
        await mod._push_internal_events_to_provider()
    assert provider.update_calls == []

    await mod._update_native_reminder_event(
        reminder_id=reminder_id,
        title="Renamed",
        body=None,
        start_at=None,
        end_at=None,
        timezone=None,
        until_at=None,
        recurrence_rule=None,
        enabled=None,
    )
    await mod._push_internal_events_to_provider()
    assert len(provider.update_calls) == 1
    await mod._push_internal_events_to_provider()
    assert len(provider.update_calls) == 1


async def test_a_due_reminder_push_reads_first_and_receipts_an_unseen_edit(db_pool, monkeypatch):
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at = await _mirrored_reminder(db_pool, provider)
    _forget_checks()
    await mod._push_internal_events_to_provider()  # a clean read: the throttle window is open
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={
            "start_at": starts_at + timedelta(hours=5),
            "end_at": starts_at + timedelta(hours=6),
        }
    )
    # The owner changes the reminder in Butlers, so a push is due inside the throttle window.
    await mod._update_native_reminder_event(
        reminder_id=reminder_id,
        title="Renamed in Butlers",
        body=None,
        start_at=None,
        end_at=None,
        timezone=None,
        until_at=None,
        recurrence_rule=None,
        enabled=None,
    )

    await mod._push_internal_events_to_provider()

    assert await _receipt_statuses(db_pool) == ["applied"], "the edit was seen before the push"
    assert provider.events[event_id].title == "Renamed in Butlers"
    assert provider.events[event_id].start_at == starts_at


async def test_a_reminder_deleted_on_google_with_no_stored_fingerprint_is_receipted(
    db_pool, monkeypatch
):
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, _starts_at = await _mirrored_reminder(db_pool, provider)
    # First pass after a deploy, or after a failed store: nothing says what was last sent.
    await db_pool.execute(
        "UPDATE calendar_events SET metadata = metadata - 'mirror_fingerprint' - 'mirror_view' "
        "WHERE id = $1",
        reminder_id,
    )
    provider.google_delete(event_id)

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert await _receipt_statuses(db_pool) == ["applied"], "put back with a receipt, not silently"
    assert event_id in provider.events and event_id not in provider.cancelled


_WRITER = {"role": "writer", "scope": {"type": "user", "value": "other@example.test"}}


async def _butlers_source(pool) -> None:
    await pool.execute(
        "INSERT INTO calendar_sources (source_key, source_kind, lane, provider, calendar_id, "
        "metadata) VALUES ('provider:google:butlers-calendar', 'provider_sync', 'user', "
        "'google', 'butlers-calendar', $1::text::jsonb) ON CONFLICT (source_key) DO NOTHING",
        '{"account_email": "owner@example.test"}',
    )


async def _kinds(pool) -> list[tuple[str, str]]:
    rows = await pool.fetch(
        "SELECT action_type, action_status FROM calendar_action_log "
        "WHERE action_type IN ('mirror_revert', 'owner_edit_adopted') ORDER BY created_at"
    )
    return [(r["action_type"], r["action_status"]) for r in rows]


async def _drag(pool, provider, hours: int = 4):
    mod, reminder_id, event_id, starts_at = await _mirrored_reminder(pool, provider)
    moved = starts_at + timedelta(hours=hours)
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={"start_at": moved, "end_at": moved + timedelta(minutes=30)}
    )
    return mod, reminder_id, event_id, starts_at, moved


async def test_the_owners_drag_on_a_sole_writer_calendar_is_adopted(approvals_pool, monkeypatch):
    """REQ-module-calendar-065: a sole-writer owner's drag is adopted with a receipt."""
    from butlers.modules.calendar import mirror_drift

    taken: list[dict] = []

    async def _broker(pool, receipt_id, payload, origin, now):
        taken.append(payload)
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at, moved = await _drag(approvals_pool, provider)
    updates_before = len(provider.update_calls)

    _forget_checks()
    await mod._push_internal_events_to_provider()

    row = await approvals_pool.fetchrow(
        "SELECT starts_at, ends_at FROM calendar_events WHERE id = $1", reminder_id
    )
    assert row["starts_at"] == moved and row["ends_at"] == moved + timedelta(minutes=30)
    assert len(provider.update_calls) == updates_before, "nothing reverted the owner's drag"
    assert provider.events[event_id].start_at == moved
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]
    receipt = await approvals_pool.fetchrow(
        "SELECT action_payload FROM calendar_action_log WHERE action_type = 'owner_edit_adopted'"
    )
    payload = receipt["action_payload"]
    if isinstance(payload, str):
        import json

        payload = json.loads(payload)
    assert payload["pre_state"]["start"] == starts_at.isoformat()
    assert payload["post_state"]["start"] == moved.isoformat()
    assert len(payload["acl_snapshot_hash"]) == 64
    assert len(taken) == 1 and taken[0]["adopted"] is True
    cached = await approvals_pool.fetchval(
        "SELECT metadata -> 'acl_sole_writer' ->> 'sole_writer' FROM calendar_sources "
        "WHERE source_key = 'provider:google:butlers-calendar'"
    )
    assert cached == "true"

    # A replay adds nothing: the row already follows Google.
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]
    assert len(taken) == 1


async def test_a_second_writer_means_the_drag_is_reverted_with_a_receipt(approvals_pool):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    provider.acl = [*provider.acl, _WRITER]
    mod, reminder_id, event_id, starts_at, _moved = await _drag(approvals_pool, provider)

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert provider.events[event_id].start_at == starts_at
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == starts_at
    )
    assert await _kinds(approvals_pool) == [("mirror_revert", "applied")]


@pytest.mark.parametrize(
    "unknown",
    [CalendarRequestError(status_code=403, message="forbidden"), RuntimeError("network")],
)
async def test_an_unknown_acl_never_adopts(approvals_pool, unknown):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    provider.acl = unknown
    mod, _reminder_id, event_id, starts_at, _moved = await _drag(approvals_pool, provider)

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert provider.events[event_id].start_at == starts_at
    assert await _kinds(approvals_pool) == [("mirror_revert", "applied")]
    assert (
        await approvals_pool.fetchval(
            "SELECT metadata ? 'acl_sole_writer' FROM calendar_sources "
            "WHERE source_key = 'provider:google:butlers-calendar'"
        )
        is False
    )


async def test_the_acl_is_read_once_inside_its_hour_and_the_cache_is_persisted(approvals_pool):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, _reminder_id, event_id, _starts_at, moved = await _drag(approvals_pool, provider)
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert provider.acl_reads == 1

    again = moved + timedelta(hours=2)
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={"start_at": again, "end_at": again + timedelta(minutes=30)}
    )
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert provider.acl_reads == 1, "the cached read under an hour old is used"
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")] * 2


async def test_the_owners_delete_on_a_sole_writer_calendar_is_adopted(approvals_pool):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, _starts_at = await _mirrored_reminder(approvals_pool, provider)
    provider.google_delete(event_id)
    updates_before = len(provider.update_calls)

    _forget_checks()
    await mod._push_internal_events_to_provider()

    row = await approvals_pool.fetchrow(
        "SELECT status, metadata ? 'provider_event_id' AS linked FROM calendar_events "
        "WHERE id = $1",
        reminder_id,
    )
    assert row["status"] == "cancelled" and row["linked"] is False
    assert len(provider.update_calls) == updates_before and provider.delete_calls == []
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]

    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]


async def test_a_recurring_reminder_is_never_adopted(approvals_pool):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod = _make_module(approvals_pool, butler_name="finance")
    mod._provider = provider
    mod._resolved_calendar_id = "butlers-calendar"
    starts_at = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    reminder_id, _ = await mod._insert_reminder_to_calendar_events(
        title="Synthetic recurring",
        body=None,
        description=None,
        location=None,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=30),
        timezone="UTC",
        recurrence_rule="RRULE:FREQ=WEEKLY",
        entity_ids=[],
    )
    await mod._push_internal_events_to_provider()
    event_id = await approvals_pool.fetchval(
        "SELECT metadata->>'provider_event_id' FROM calendar_events WHERE id = $1", reminder_id
    )
    moved = starts_at + timedelta(hours=3)
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={"start_at": moved, "end_at": moved + timedelta(minutes=30)}
    )

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert provider.events[event_id].start_at == starts_at
    assert await _kinds(approvals_pool) == [("mirror_revert", "applied")]
    assert provider.acl_reads == 0, "a recurring item never even asks the ACL"


async def test_a_pass_inside_the_throttle_window_leaves_the_owners_drag_alone(approvals_pool):
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at = await _mirrored_reminder(approvals_pool, provider)
    _forget_checks()
    await mod._push_internal_events_to_provider()  # a clean read opens the throttle window
    moved = starts_at + timedelta(hours=4)
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={"start_at": moved, "end_at": moved + timedelta(minutes=30)}
    )
    updates = len(provider.update_calls)

    await mod._push_internal_events_to_provider()  # inside the window, nothing due

    assert len(provider.update_calls) == updates, "no PATCH went over the drag"
    assert provider.events[event_id].start_at == moved
    assert await _kinds(approvals_pool) == [], "not read yet, so neither adopted nor reverted"


async def test_a_drag_and_a_butlers_change_in_one_pass_adopt_once_without_overwriting(
    approvals_pool, monkeypatch
):
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at, moved = await _drag(approvals_pool, provider)
    await mod._update_native_reminder_event(
        reminder_id=reminder_id,
        title="Renamed in Butlers",
        body=None,
        start_at=None,
        end_at=None,
        timezone=None,
        until_at=None,
        recurrence_rule=None,
        enabled=None,
    )
    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == moved
    )
    _forget_checks()
    await mod._push_internal_events_to_provider()  # the rename goes out; the drag stands
    assert provider.events[event_id].start_at == moved
    assert provider.events[event_id].title == "Renamed in Butlers"
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]


async def test_a_crash_after_the_row_write_leaves_neither_half_and_the_next_pass_finishes(
    approvals_pool, monkeypatch
):
    from butlers.modules.calendar import owner_edit

    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at, moved = await _drag(approvals_pool, provider)
    real = owner_edit.mark_applied

    async def _crash(pool, receipt_id):
        raise RuntimeError("crash after the row write")

    monkeypatch.setattr(owner_edit, "mark_applied", _crash)
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == starts_at
    ), "the row write rolled back with the receipt"
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "pending")]

    monkeypatch.setattr(owner_edit, "mark_applied", real)
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")]
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == moved
    )


# G3b: the undo card of an adopted edit (REQ-module-calendar-065).


async def _broker_ok(monkeypatch) -> None:
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)


async def _adopted(approvals_pool, monkeypatch, *, delete: bool = False):
    await _broker_ok(monkeypatch)
    await _butlers_source(approvals_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at, moved = await _drag(approvals_pool, provider)
    if delete:
        provider.google_delete(event_id)
    _forget_checks()
    await mod._push_internal_events_to_provider()
    receipt = await approvals_pool.fetchrow(
        "SELECT id, action_result FROM calendar_action_log WHERE action_type = 'owner_edit_adopted'"
    )
    return provider, mod, reminder_id, event_id, starts_at, moved, receipt


async def _approved_undo(mod, receipt_id):
    import asyncio

    from butlers.modules.approvals.execution_context import (
        ApprovalExecutionContext,
        approval_tool_args_digest,
        reset_approval_execution_context,
        set_approval_execution_context,
    )
    from butlers.modules.calendar.owner_edit_undo import undo_owner_edit

    args = {"receipt_id": str(receipt_id)}
    token = set_approval_execution_context(
        ApprovalExecutionContext(
            action_id=uuid.uuid4(),
            session_id=None,
            actor="owner",
            tool_name="calendar_undo_owner_edit",
            tool_args_digest=approval_tool_args_digest(args),
            authorized_task=asyncio.current_task(),  # type: ignore[arg-type]
        )
    )
    try:
        return await undo_owner_edit(mod, "finance", receipt_id=str(receipt_id))
    finally:
        reset_approval_execution_context(token)


async def test_an_adoption_parks_exactly_one_undo_card_bound_to_its_receipt(
    approvals_pool, monkeypatch
):
    provider, mod, reminder_id, _event_id, _s, _m, receipt = await _adopted(
        approvals_pool, monkeypatch
    )

    cards = await approvals_pool.fetch(
        "SELECT id, tool_name, tool_args, status FROM pending_actions "
        "WHERE tool_name = 'calendar_undo_owner_edit'"
    )
    assert len(cards) == 1 and cards[0]["status"] == "pending"
    import json

    args = cards[0]["tool_args"]
    args = json.loads(args) if isinstance(args, str) else args
    assert args == {"receipt_id": str(receipt["id"])}
    result = receipt["action_result"]
    result = json.loads(result) if isinstance(result, str) else result
    assert result["action_id"] == str(cards[0]["id"])

    _forget_checks()
    await mod._push_internal_events_to_provider()  # a replay parks no second card
    assert (
        await approvals_pool.fetchval(
            "SELECT count(*) FROM pending_actions WHERE tool_name = 'calendar_undo_owner_edit'"
        )
        == 1
    )


async def test_calling_the_undo_tool_without_an_approval_only_parks_the_card(
    approvals_pool, monkeypatch
):
    from butlers.modules.calendar.owner_edit_undo import undo_owner_edit

    _p, mod, reminder_id, _e, _s, moved, receipt = await _adopted(approvals_pool, monkeypatch)

    result = await undo_owner_edit(mod, "finance", receipt_id=str(receipt["id"]))

    assert result["status"] == "pending"
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == moved
    ), "nothing was written without an approval"
    assert (
        await approvals_pool.fetchval(
            "SELECT count(*) FROM pending_actions WHERE tool_name = 'calendar_undo_owner_edit'"
        )
        == 1
    ), "the card already parked is the one returned"


async def test_an_approved_undo_of_a_move_restores_the_row_and_google_follows(
    approvals_pool, monkeypatch
):
    provider, mod, reminder_id, event_id, starts_at, moved, receipt = await _adopted(
        approvals_pool, monkeypatch
    )

    result = await _approved_undo(mod, receipt["id"])

    assert result["status"] == "undone"
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == starts_at
    )
    _forget_checks()
    await mod._push_internal_events_to_provider()
    assert provider.events[event_id].start_at == starts_at, "the mirror carried the undo to Google"
    assert await _kinds(approvals_pool) == [("owner_edit_adopted", "applied")], (
        "no receipt for our own undo"
    )
    again = await _approved_undo(mod, receipt["id"])
    assert again["status"] == "already_undone"


async def test_an_approved_undo_declines_when_the_reminder_changed_since(
    approvals_pool, monkeypatch
):
    _p, mod, reminder_id, _e, _s, moved, receipt = await _adopted(approvals_pool, monkeypatch)
    later = moved + timedelta(hours=2)
    await mod._update_native_reminder_event(
        reminder_id=reminder_id,
        title=None,
        body=None,
        start_at=later,
        end_at=later + timedelta(minutes=30),
        timezone=None,
        until_at=None,
        recurrence_rule=None,
        enabled=None,
    )

    result = await _approved_undo(mod, receipt["id"])

    assert result["status"] == "undo_declined" and result["reason"] == "changed_since_adoption"
    assert result["error"], "the executor must record a decline as failed, not executed"
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == later
    )


async def test_an_approved_undo_of_a_delete_brings_the_reminder_back_with_a_new_copy(
    approvals_pool, monkeypatch
):
    provider, mod, reminder_id, event_id, starts_at, _m, receipt = await _adopted(
        approvals_pool, monkeypatch, delete=True
    )
    assert (
        await approvals_pool.fetchval(
            "SELECT status FROM calendar_events WHERE id = $1", reminder_id
        )
        == "cancelled"
    )

    result = await _approved_undo(mod, receipt["id"])

    assert result["status"] == "undone"
    assert (
        await approvals_pool.fetchval(
            "SELECT status FROM calendar_events WHERE id = $1", reminder_id
        )
        == "confirmed"
    )
    _forget_checks()
    await mod._push_internal_events_to_provider()
    new_id = await approvals_pool.fetchval(
        "SELECT metadata->>'provider_event_id' FROM calendar_events WHERE id = $1", reminder_id
    )
    assert new_id and provider.events[new_id].start_at == starts_at


async def test_a_reminder_move_is_caught_with_a_fingerprint_but_no_stored_view(
    db_pool, monkeypatch
):
    from butlers.modules.calendar import mirror_drift

    async def _broker(pool, receipt_id, payload, origin, now):
        return "accepted"

    monkeypatch.setattr(mirror_drift, "announce", _broker)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at = await _mirrored_reminder(db_pool, provider)
    await db_pool.execute(
        "UPDATE calendar_events SET metadata = metadata - 'mirror_view' WHERE id = $1", reminder_id
    )
    provider.events[event_id] = provider.events[event_id].model_copy(
        update={
            "start_at": starts_at + timedelta(hours=3),
            "end_at": starts_at + timedelta(hours=4),
        }
    )

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert provider.events[event_id].start_at == starts_at
    assert await _receipt_statuses(db_pool) == ["applied"]


async def test_an_undone_receipt_parks_no_new_card_and_a_late_one_is_closed(
    approvals_pool, monkeypatch
):
    from butlers.modules.calendar.owner_edit_undo import undo_owner_edit

    _p, mod, _r, _e, _s, _m, receipt = await _adopted(approvals_pool, monkeypatch)
    assert (await _approved_undo(mod, receipt["id"]))["status"] == "undone"
    cards = "SELECT count(*) FROM pending_actions WHERE tool_name = 'calendar_undo_owner_edit'"
    before = await approvals_pool.fetchval(cards)

    again = await undo_owner_edit(mod, "finance", receipt_id=str(receipt["id"]))

    assert again["status"] == "already_undone"
    assert await approvals_pool.fetchval(cards) == before, "no card re-parked for an undone receipt"


async def test_a_receipt_older_than_the_undo_window_parks_nothing_and_runs_nothing(
    approvals_pool, monkeypatch
):
    from butlers.modules.calendar.owner_edit_undo import undo_owner_edit

    _p, mod, reminder_id, _e, _s, moved, receipt = await _adopted(approvals_pool, monkeypatch)
    await approvals_pool.execute(
        "UPDATE calendar_action_log SET applied_at = now() - interval '8 days' WHERE id = $1",
        receipt["id"],
    )
    await approvals_pool.execute("DELETE FROM pending_actions")

    parked = await undo_owner_edit(mod, "finance", receipt_id=str(receipt["id"]))
    approved = await _approved_undo(mod, receipt["id"])

    assert parked["status"] == approved["status"] == "undo_window_closed"
    assert await approvals_pool.fetchval("SELECT count(*) FROM pending_actions") == 0
    assert (
        await approvals_pool.fetchval(
            "SELECT starts_at FROM calendar_events WHERE id = $1", reminder_id
        )
        == moved
    )


async def test_without_an_approvals_queue_a_sole_writer_drag_is_reverted_with_a_receipt(
    db_pool, monkeypatch
):
    await _broker_ok(monkeypatch)
    await _butlers_source(db_pool)
    provider = _ReminderProviderDouble()
    mod, reminder_id, event_id, starts_at, _moved = await _drag(db_pool, provider)
    assert not await db_pool.fetchval("SELECT to_regclass('pending_actions') IS NOT NULL")

    _forget_checks()
    await mod._push_internal_events_to_provider()

    assert await _kinds(db_pool) == [("mirror_revert", "applied")]
    assert provider.events[event_id].start_at == starts_at
