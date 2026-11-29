"""The time-ask sweep: expiry, release, lost detection and booked elsewhere (bu-5ii4gj.8 S2).

One deterministic pass over the ledger, run inside the butler that owns it because deleting a hold
needs that butler's provider. The dashboard-api job ``jobs/calendar_time_asks`` calls it through the
owner-authority tool ``calendar_time_ask_sweep`` and turns the answer into owner conditions and tick
health. No model, no message, no write to the primary calendar.

Each step is independent: a read that fails marks the pass ``complete=False`` and the other steps
still run, so the job never reconciles from a partial scan.

* Expiry: an ask past ``hold_expires_at`` becomes ``expired``, and so does a draft older than
  ``time_asks.hold_hours`` since it was created.
* Booked elsewhere: a projected owner event in the ask's window that lists the counterparty's email
  closes the ask as ``booked_elsewhere``. A stale projection only misses; it never invents one.
* Lost: a placed slot is ``lost(now_busy)`` when another owner event now overlaps it. It is
  ``lost(owner_deleted)`` or ``lost(owner_moved)`` only when the hold's calendar synced after the
  hold was placed and within the staleness grace; a stale or partial sync concludes nothing.
* Orphans: a time-ask hold on the Butlers calendar that no placed slot records (a duplicate left by
  a crash between the provider create and the ledger write) is deleted once it is older than
  ``time_asks.orphan_grace_minutes``. A listing that failed or may be truncated deletes nothing and
  marks the pass incomplete.
* Release: every placed hold of an ask in a closing state is deleted; a failed delete stays
  ``placed`` (release pending) and is retried on the next pass.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from butlers.core.temporal.invitation_quarantine import quarantined_invitation_sql

from .constants import SYNC_CURSOR_PROVIDER, projection_staleness_threshold
from .errors import CalendarAuthError, CalendarRequestError, ConflictCheckUnavailable
from .invitation_guard import pool_of
from .time_asks import OPEN_STATES, RELEASING_STATES, _cas_state, _receipt, release_holds

if TYPE_CHECKING:
    from . import CalendarModule

logger = logging.getLogger(__name__)

_DB_ERRORS: tuple[type[BaseException], ...] = (
    asyncpg.PostgresError,
    OSError,
    ConflictCheckUnavailable,
)

_PLACED_SQL = (
    "SELECT s.ask_id, s.offer_revision, s.slot_no, s.start_at, s.end_at, s.hold_calendar_id,"
    " s.hold_provider_event_id, s.updated_at AS placed_at"
    " FROM calendar_time_ask_slots s JOIN calendar_time_asks a ON a.id = s.ask_id"
    " WHERE a.state = 'offered' AND s.offer_revision = a.offer_revision"
    " AND s.hold_state = 'placed'"
)

_BUSY_SQL = (
    "SELECT 1 FROM calendar_event_instances i"
    " JOIN calendar_events e ON e.id = i.event_id AND e.source_id = i.source_id"
    " JOIN calendar_sources src ON src.id = i.source_id"
    " WHERE src.provider = $1 AND src.calendar_id = ANY($2::text[])"
    " AND i.status <> 'cancelled' AND e.status <> 'cancelled'"
    " AND i.starts_at < $4 AND i.ends_at > $3"
    " AND COALESCE(e.metadata ->> 'transparency', '') <> 'transparent'"
    " AND e.origin_ref IS DISTINCT FROM $5"
    f" AND NOT {quarantined_invitation_sql('e')} LIMIT 1"
)

_HOLD_ROW_SQL = (
    "-- quarantine-exempt: the butler's own hold event, never a provider invitation\n"
    "SELECT e.status, e.starts_at, e.ends_at FROM calendar_events e"
    " JOIN calendar_sources src ON src.id = e.source_id"
    " WHERE src.provider = $1 AND src.calendar_id = $2 AND e.origin_ref = $3"
)

_SYNCED_SQL = (
    "SELECT max(c.last_success_at) FROM calendar_sources src"
    " JOIN calendar_sync_cursors c ON c.source_id = src.id AND c.cursor_name = $3"
    " WHERE src.provider = $1 AND src.calendar_id = $2"
)

_BOOKED_SQL = (
    "SELECT 1 FROM calendar_event_instances i"
    " JOIN calendar_events e ON e.id = i.event_id AND e.source_id = i.source_id"
    " WHERE i.status <> 'cancelled' AND e.status <> 'cancelled'"
    " AND i.starts_at < $2 AND i.ends_at > $1"
    " AND e.origin_ref <> ALL($3::text[])"
    " AND EXISTS (SELECT 1 FROM jsonb_array_elements("
    "CASE WHEN jsonb_typeof(e.metadata -> 'attendees') = 'array'"
    " THEN e.metadata -> 'attendees' ELSE '[]'::jsonb END) att"
    " WHERE lower(att ->> 'email') = ANY($4::text[]))"
    f" AND NOT {quarantined_invitation_sql('e')} LIMIT 1"
)


async def _expire(pool: Any, now: datetime, draft_hours: int) -> int:
    """Close asks past ``hold_expires_at``, and drafts older than their lifetime."""
    asks = await pool.fetch(
        "SELECT * FROM calendar_time_asks WHERE state = ANY($1::text[]) AND"
        " ((hold_expires_at IS NOT NULL AND hold_expires_at <= $2)"
        " OR (state = 'draft' AND created_at <= $2::timestamptz - make_interval(hours => $3)))",
        list(OPEN_STATES),
        now,
        draft_hours,
    )
    expired = 0
    for ask in asks:
        async with pool.acquire() as conn, conn.transaction():
            if await _cas_state(conn, ask, "expired", actor="job", kind="expired") is not None:
                expired += 1
    return expired


async def _booked_elsewhere(pool: Any) -> int:
    asks = await pool.fetch(
        "SELECT a.*, array(SELECT lower(value) FROM public.entity_info"
        " WHERE entity_id = a.counterparty_entity_id AND type = 'email') AS emails,"
        " array(SELECT hold_provider_event_id FROM calendar_time_ask_slots"
        " WHERE ask_id = a.id AND hold_provider_event_id IS NOT NULL) AS hold_ids"
        " FROM calendar_time_asks a WHERE a.state = 'offered'"
    )
    closed = 0
    for ask in asks:
        if not ask["emails"]:
            continue
        hit = await pool.fetchval(
            _BOOKED_SQL, ask["window_start"], ask["window_end"], ask["hold_ids"], ask["emails"]
        )
        if not hit:
            continue
        async with pool.acquire() as conn, conn.transaction():
            if (
                await _cas_state(
                    conn, ask, "booked_elsewhere", actor="job", kind="booked_elsewhere"
                )
                is not None
            ):
                closed += 1
    return closed


async def _mark_lost(module: CalendarModule, pool: Any, slot: Any, reason: str) -> bool:
    """Record a lost slot, deleting a hold the owner did not already delete.

    A hold that cannot be deleted now is not marked lost, so the next pass retries and no tentative
    event is left behind on the Butlers calendar.
    """
    if reason != "owner_deleted":
        try:
            await module._require_provider().delete_event(
                calendar_id=slot["hold_calendar_id"],
                event_id=slot["hold_provider_event_id"],
                send_updates="none",
            )
        except CalendarRequestError as exc:
            if exc.status_code not in (404, 410):
                logger.warning("time-ask lost hold delete failed (%s)", exc.status_code)
                return False
        except CalendarAuthError:
            logger.warning("time-ask lost hold delete refused", exc_info=True)
            return False
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "UPDATE calendar_time_ask_slots SET hold_state = 'lost', lost_reason = $4,"
            " updated_at = now() WHERE ask_id = $1 AND offer_revision = $2 AND slot_no = $3"
            " AND hold_state = 'placed'",
            slot["ask_id"],
            slot["offer_revision"],
            slot["slot_no"],
            reason,
        )
        await _receipt(
            conn,
            slot["ask_id"],
            "slot_lost",
            from_state=None,
            to_state=None,
            actor="job",
            revision=slot["offer_revision"],
        )
    return True


async def _detect_lost(module: CalendarModule, pool: Any, now: datetime) -> int:
    provider_name = module._require_provider().name
    config = module._require_config()
    threshold = projection_staleness_threshold(getattr(config.sync, "interval_minutes", None))
    lost = 0
    for slot in await pool.fetch(_PLACED_SQL):
        calendar_id = slot["hold_calendar_id"]
        others, _skipped = await module._other_owner_calendar_ids(calendar_id)
        busy = bool(others) and await pool.fetchval(
            _BUSY_SQL,
            provider_name,
            others,
            slot["start_at"],
            slot["end_at"],
            slot["hold_provider_event_id"],
        )
        if busy:
            lost += await _mark_lost(module, pool, slot, "now_busy")
            continue
        synced = await pool.fetchval(_SYNCED_SQL, provider_name, calendar_id, SYNC_CURSOR_PROVIDER)
        if synced is None or now - synced > threshold or synced <= slot["placed_at"]:
            continue  # a stale or partial sync, or one older than the hold, concludes nothing
        row = await pool.fetchrow(
            _HOLD_ROW_SQL, provider_name, calendar_id, slot["hold_provider_event_id"]
        )
        if row is None or row["status"] == "cancelled":
            lost += await _mark_lost(module, pool, slot, "owner_deleted")
        elif row["starts_at"] != slot["start_at"] or row["ends_at"] != slot["end_at"]:
            lost += await _mark_lost(module, pool, slot, "owner_moved")
    return lost


#: The provider lists at most this many events per call; a full page may be truncated.
_LIST_LIMIT = 250
_ORPHAN_WINDOW_BACK = timedelta(days=1)
_ORPHAN_WINDOW_AHEAD = timedelta(days=31)
_ORPHAN_STEP = timedelta(days=7)


class _ListingIncomplete(Exception):
    """The Butlers-calendar listing failed or may be truncated: nothing may be deleted from it."""


async def _list_holds(module: CalendarModule, calendar_id: str, now: datetime) -> dict[str, Any]:
    """Every time-ask hold in the open-ask horizon by event id; raises if the listing is partial."""
    provider = module._require_provider()
    found: dict[str, Any] = {}
    start = now - _ORPHAN_WINDOW_BACK
    horizon = now + _ORPHAN_WINDOW_AHEAD
    while start < horizon:
        end = min(start + _ORPHAN_STEP, horizon)
        try:
            events = await provider.list_events(
                calendar_id=calendar_id, start_at=start, end_at=end, limit=_LIST_LIMIT
            )
        except (CalendarAuthError, CalendarRequestError) as exc:
            raise _ListingIncomplete from exc
        if len(events) >= _LIST_LIMIT:
            raise _ListingIncomplete
        for event in events:
            if event.time_ask_id:
                found[event.event_id] = event
        start = end
    return found


async def _delete_orphans(module: CalendarModule, pool: Any, now: datetime) -> dict[str, int]:
    calendar_id = module._resolve_role_calendar_id("butlers")
    if not calendar_id:
        return {"orphans_deleted": 0, "orphans_pending": 0}
    holds = await _list_holds(module, calendar_id, now)
    recorded = {
        row["hold_provider_event_id"]
        for row in await pool.fetch(
            "SELECT s.hold_provider_event_id FROM calendar_time_ask_slots s"
            " JOIN calendar_time_asks a ON a.id = s.ask_id"
            " WHERE s.hold_provider_event_id IS NOT NULL AND ("
            "s.hold_state = 'placed'"
            " OR (s.hold_state = 'lost' AND s.lost_reason = 'owner_moved')"
            " OR a.state = ANY($1::text[]))",
            list(OPEN_STATES),
        )
    }
    grace = timedelta(minutes=module._require_config().time_asks.orphan_grace_minutes)
    deleted = pending = 0
    for event_id, event in holds.items():
        if event_id in recorded:
            continue
        if event.created_at is None or now - event.created_at <= grace:
            continue  # young or of unknown age: its ledger write may be in flight
        try:
            await module._require_provider().delete_event(
                calendar_id=calendar_id, event_id=event_id, send_updates="none"
            )
        except CalendarRequestError as exc:
            if exc.status_code not in (404, 410):
                pending += 1
                continue
        except CalendarAuthError:
            pending += 1
            continue
        deleted += 1
    return {"orphans_deleted": deleted, "orphans_pending": pending}


async def _stale_asks(pool: Any) -> list[str]:
    """Offered asks whose every slot in the current offer is lost."""
    rows = await pool.fetch(
        "SELECT a.id FROM calendar_time_asks a WHERE a.state = 'offered'"
        " AND EXISTS (SELECT 1 FROM calendar_time_ask_slots s WHERE s.ask_id = a.id"
        " AND s.offer_revision = a.offer_revision)"
        " AND NOT EXISTS (SELECT 1 FROM calendar_time_ask_slots s WHERE s.ask_id = a.id"
        " AND s.offer_revision = a.offer_revision AND s.hold_state <> 'lost')"
    )
    return [str(row["id"]) for row in rows]


async def _release_closed(module: CalendarModule, pool: Any) -> dict[str, int]:
    asks = await pool.fetch(
        "SELECT DISTINCT a.id FROM calendar_time_asks a JOIN calendar_time_ask_slots s"
        " ON s.ask_id = a.id WHERE a.state = ANY($1::text[]) AND s.hold_state = 'placed'",
        list(RELEASING_STATES),
    )
    released = pending = 0
    for ask in asks:
        outcome = await release_holds(module, ask["id"])
        released += outcome["released"]
        pending += outcome["pending"]
    return {"released": released, "pending": pending}


async def sweep(module: CalendarModule, *, now: datetime | None = None) -> dict[str, Any]:
    """One pass. Never raises on a database or provider failure: it reports ``complete=False``."""
    pool = pool_of(module)
    now = now or datetime.now(UTC)
    summary: dict[str, Any] = {
        "complete": True,
        "expired": 0,
        "booked_elsewhere": 0,
        "lost": 0,
        "released": 0,
        "pending": 0,
        "orphans_deleted": 0,
        "orphans_pending": 0,
        "stale_ask_ids": [],
    }
    steps = (
        ("expired", lambda: _expire(pool, now, module._require_config().time_asks.hold_hours)),
        ("booked_elsewhere", lambda: _booked_elsewhere(pool)),
        ("lost", lambda: _detect_lost(module, pool, now)),
    )
    for key, step in steps:
        try:
            summary[key] = await step()
        except _DB_ERRORS:
            logger.warning("time-ask sweep step %s failed", key, exc_info=True)
            summary["complete"] = False
    try:
        summary.update(await _release_closed(module, pool))
    except _DB_ERRORS:
        logger.warning("time-ask sweep release failed", exc_info=True)
        summary["complete"] = False
    try:
        summary.update(await _delete_orphans(module, pool, now))
    except (_ListingIncomplete, *_DB_ERRORS):
        logger.warning("time-ask orphan listing incomplete; nothing deleted", exc_info=True)
        summary["complete"] = False
    try:
        summary["stale_ask_ids"] = await _stale_asks(pool)
    except _DB_ERRORS:
        logger.warning("time-ask sweep stale read failed", exc_info=True)
        summary["complete"] = False
    return summary
