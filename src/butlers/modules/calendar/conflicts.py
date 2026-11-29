"""Calendar conflicts implementation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg

from butlers.core.temporal.calendar_source_roles import owner_time_roles_sql
from butlers.core.temporal.household_context import (
    HOUSEHOLD_OVERLAP_SQL,
    events_from_overlap_rows,
)
from butlers.core.temporal.invitation_quarantine import quarantined_invitation_sql
from butlers.core.temporal.scheduling import (
    SchedulingPreferences,
    load_scheduling_preferences,
)
from butlers.modules.approvals.execution_context import get_approval_execution_context

from .constants import (
    _SUGGESTION_SEARCH_HORIZON,
    DEFAULT_CONFLICT_SUGGESTION_COUNT,
    SYNC_CURSOR_PROVIDER,
    VALID_CONFLICT_POLICIES,
    CalendarConflictPolicy,
    logger,
    projection_staleness_threshold,
)
from .errors import CalendarAuthError, ConflictCheckUnavailable, _build_structured_error
from .google_mapping import _coerce_zoneinfo
from .invitation_guard import guard_provider_events, pool_of
from .models import BusyWindow, CalendarEvent, CalendarEventCreate
from .provider import CalendarProvider

_SLOT_WEEKDAY_CODES: tuple[str, ...] = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


_PART_OF_DAY_BOUNDS: dict[str, tuple[int, int]] = {
    "morning": (0, 12),
    "afternoon": (12, 17),
    "evening": (17, 24),
}


def _parse_slot_constraints(
    constraints: dict[str, Any] | None,
) -> tuple[str | None, frozenset[str]]:
    """Validate the structured (pre-parsed) finder constraints.

    Returns ``(part_of_day, avoid_weekdays)``. Raises ``ValueError`` on an
    unrecognised part-of-day bucket or weekday code so a bad caller argument
    surfaces as a validation error rather than silently ranking nothing.
    """
    if not constraints:
        return None, frozenset()
    part_of_day = constraints.get("part_of_day")
    if part_of_day is not None:
        part_of_day = str(part_of_day).strip().lower()
        if part_of_day not in _PART_OF_DAY_BOUNDS:
            raise ValueError(
                f"Invalid part_of_day {part_of_day!r}; "
                f"expected one of {sorted(_PART_OF_DAY_BOUNDS)}"
            )
    avoid: set[str] = set()
    for raw in constraints.get("avoid_weekdays") or []:
        code = str(raw).strip().upper()
        if code not in _SLOT_WEEKDAY_CODES:
            raise ValueError(
                f"Invalid weekday {raw!r}; expected one of {list(_SLOT_WEEKDAY_CODES)}"
            )
        avoid.add(code)
    return part_of_day, frozenset(avoid)


def _merge_busy_windows(windows: list[tuple[datetime, datetime]]) -> list[BusyWindow]:
    """Sort and merge overlapping/touching intervals into ``BusyWindow``s."""
    if not windows:
        return []
    ordered = sorted(windows, key=lambda w: (w[0], w[1]))
    merged: list[list[datetime]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [BusyWindow(start_at=s, end_at=e) for s, e in merged]


def _subtract_busy(
    start_at: datetime,
    end_at: datetime,
    busy: list[BusyWindow],
) -> list[tuple[datetime, datetime]]:
    """Return the free gaps in ``[start_at, end_at)`` after removing busy windows.

    ``busy`` is assumed sorted by ``start_at`` and non-overlapping (the shape
    ``get_free_busy`` returns).
    """
    gaps: list[tuple[datetime, datetime]] = []
    cursor = start_at
    for window in busy:
        # ``busy`` is sorted by ``start_at``; once a window opens at/after the
        # search end, every later window does too, so nothing can clip the
        # remaining gap — break before a past-``end_at`` window inflates it.
        if window.start_at >= end_at:
            break
        ws = max(window.start_at, start_at)
        we = min(window.end_at, end_at)
        if we <= cursor:
            continue
        if ws > cursor:
            gaps.append((cursor, ws))
        cursor = we
        if cursor >= end_at:
            break
    if cursor < end_at:
        gaps.append((cursor, end_at))
    return [(s, e) for s, e in gaps if e > s]


def _slot_matches_constraints(
    local_start: datetime,
    *,
    part_of_day: str | None,
    avoid_weekdays: frozenset[str],
) -> bool:
    """Soft-preference check for the structured (pre-parsed) finder constraints."""
    if avoid_weekdays and _SLOT_WEEKDAY_CODES[local_start.weekday()] in avoid_weekdays:
        return False
    if part_of_day is not None:
        bounds = _PART_OF_DAY_BOUNDS.get(part_of_day)
        if bounds is not None and not (bounds[0] <= local_start.hour < bounds[1]):
            return False
    return True


def _ceil_to_boundary(moment: datetime, minutes: int) -> datetime:
    """The first instant at or after ``moment`` on a ``minutes`` boundary, seconds and
    microseconds zero. The boundary is read on the UTC clock."""
    base = moment.replace(second=0, microsecond=0)
    if base < moment:
        base += timedelta(minutes=1)
    return base + timedelta(minutes=(-base.astimezone(UTC).minute) % minutes)


def _compute_free_slots(
    *,
    search_start: datetime,
    search_end: datetime,
    busy: list[BusyWindow],
    duration: timedelta,
    scheduling_preferences: SchedulingPreferences | None = None,
    part_of_day: str | None = None,
    avoid_weekdays: frozenset[str] = frozenset(),
    display_timezone: str | None = None,
    limit: int = 10,
    align_minutes: int | None = None,
) -> list[dict[str, str]]:
    """Turn free/busy data into ranked, duration-sized open slots.

    ``align_minutes`` starts every slot on that boundary with whole seconds (each gap start, and
    the end of each slot, is rounded up); the default tiles from the gap start as before.

    Subtracts ``busy`` from the search window, tiles each free gap into
    ``duration``-sized candidate slots, hard-filters them through the owner's
    scheduling-availability preferences (when configured), and ranks them
    earliest-first with structured-constraint matches preferred. Returns at most
    ``limit`` ``{"start_at", "end_at", "timezone"}`` dicts.
    """
    if duration <= timedelta(0) or limit < 1 or search_end <= search_start:
        return []

    apply_prefs = scheduling_preferences is not None and scheduling_preferences.has_constraints
    tz = display_timezone or (scheduling_preferences.timezone if scheduling_preferences else None)

    def _localize(dt: datetime) -> datetime:
        if tz is None or dt.tzinfo is None:
            return dt
        return dt.astimezone(_coerce_zoneinfo(tz))

    candidates: list[tuple[datetime, datetime, bool]] = []
    for gap_start, gap_end in _subtract_busy(search_start, search_end, busy):
        cursor = _ceil_to_boundary(gap_start, align_minutes) if align_minutes else gap_start
        while cursor + duration <= gap_end:
            slot_end = cursor + duration
            if not apply_prefs or scheduling_preferences.allows(cursor, slot_end):
                matches = _slot_matches_constraints(
                    _localize(cursor),
                    part_of_day=part_of_day,
                    avoid_weekdays=avoid_weekdays,
                )
                candidates.append((cursor, slot_end, matches))
            cursor = _ceil_to_boundary(slot_end, align_minutes) if align_minutes else slot_end

    # Constraint-matching slots first, then earliest-first within each group.
    candidates.sort(key=lambda c: (0 if c[2] else 1, c[0]))
    result_tz = tz or "UTC"
    return [
        {
            "start_at": start.isoformat(),
            "end_at": end.isoformat(),
            "timezone": result_tz,
        }
        for start, end, _ in candidates[:limit]
    ]


DEFAULT_MIN_NOTICE = timedelta(hours=18)
_PART_ORDER: tuple[str, ...] = ("morning", "afternoon", "evening")


@dataclass(frozen=True)
class SlotOffer:
    """The slots chosen for one offer and the digest that binds them to their free/busy read."""

    slots: list[dict[str, str]]
    slot_set_digest: str


def _part_of_day(hour: int) -> str:
    for name in _PART_ORDER:
        low, high = _PART_OF_DAY_BOUNDS[name]
        if low <= hour < high:
            return name
    return "evening"  # unreachable: the bounds cover 0 to 24


def offer_slots(
    free: Sequence[tuple[datetime, datetime]],
    *,
    now: datetime,
    k: int = 3,
    min_notice: timedelta = DEFAULT_MIN_NOTICE,
    display_timezone: str | None = None,
    bucket: str = "",
) -> SlotOffer:
    """Pick at most ``k`` well-spread slots from already-free, duration-sized candidates.

    Pure and deterministic: no provider call, no model. At most one slot per local day; days are
    taken earliest first but skip the day right after a chosen one while a later day exists; within
    the chosen days each slot prefers a part of the day (morning, afternoon, evening) not yet used.
    No slot starts sooner than ``min_notice`` after ``now``. ``bucket`` names the free/busy fetch
    the candidates came from, so the digest changes when either the slots or the read changes.
    """
    zone = _coerce_zoneinfo(display_timezone) if display_timezone else UTC
    earliest = now + min_notice
    by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for start, end in sorted(set(free)):
        if start < earliest:
            continue
        by_day.setdefault(start.astimezone(zone).date(), []).append((start, end))

    days = sorted(by_day)
    chosen_days: list[date] = []
    for day in days:
        if len(chosen_days) >= k:
            break
        if not chosen_days or (day - chosen_days[-1]).days >= 2:
            chosen_days.append(day)
    for day in days:
        if len(chosen_days) >= k:
            break
        if day not in chosen_days:
            chosen_days.append(day)

    used_parts: set[str] = set()
    picked: list[tuple[datetime, datetime]] = []
    for day in sorted(chosen_days):
        candidates = by_day[day]
        fresh = [
            c for c in candidates if _part_of_day(c[0].astimezone(zone).hour) not in used_parts
        ]
        start, end = (fresh or candidates)[0]
        used_parts.add(_part_of_day(start.astimezone(zone).hour))
        picked.append((start, end))

    label = display_timezone or "UTC"
    slots = [
        {"start_at": s.isoformat(), "end_at": e.isoformat(), "timezone": label} for s, e in picked
    ]
    material = json.dumps({"slots": slots, "bucket": bucket}, sort_keys=True)
    return SlotOffer(slots=slots, slot_set_digest=hashlib.sha256(material.encode()).hexdigest())


# Only a failed read may read as "unavailable"; a coding error must surface as itself.
_DB_READ_ERRORS: tuple[type[BaseException], ...] = (
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    OSError,
    TimeoutError,
)


def _as_aware(value: date | datetime, timezone_name: str) -> datetime:
    """An instant for a stored-time comparison, coerced exactly as ``find_conflicts`` does.

    A bare date is midnight in the candidate's timezone and a naive datetime is read in that
    timezone, never in UTC.
    """
    tz = _coerce_zoneinfo(timezone_name)
    if not isinstance(value, datetime):
        return datetime(value.year, value.month, value.day, tzinfo=tz)
    return value if value.tzinfo is not None else value.replace(tzinfo=tz)


def _sync_disabled(metadata: object) -> bool:
    """Whether the sources toggle switched this source off (``metadata.sync_enabled`` false)."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return False
    return isinstance(metadata, dict) and metadata.get("sync_enabled") is False


class ConflictsMixin:
    """Existing Calendar conflicts behavior on the owning module instance."""

    def _resolve_conflict_policy(
        self, policy_override: CalendarConflictPolicy | str | None
    ) -> CalendarConflictPolicy:
        if policy_override is None:
            return self._require_config().conflicts.policy

        normalized = policy_override.strip().lower()
        if normalized not in VALID_CONFLICT_POLICIES:
            supported = ", ".join(sorted(VALID_CONFLICT_POLICIES))
            raise ValueError(f"conflict_policy must be one of: {supported}")
        return normalized  # type: ignore[return-value]

    async def _gate_overlap_approval(
        self,
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        conflicts: list[dict[str, str]],
        provider_name: str,
        resolved_calendar_id: str,
    ) -> dict[str, Any] | None:
        """Gate an overlap override through the approval queue when configured.

        Returns a structured ``approval_required`` response when approval is
        needed, or ``None`` to let the caller proceed with the write.

        When ``require_approval_for_overlap`` is False the method always returns
        ``None`` (write-through).  When it is True and the approval enqueuer is
        not wired (approvals module disabled), returns explicit fallback
        guidance instead.
        """
        # The approvals executor replaying this exact approved call opens the
        # gate; anything else (another tool, other arguments) still parks.
        if get_approval_execution_context(tool_name=tool_name, tool_args=tool_args) is not None:
            return None
        config = self._require_config()
        if not config.conflicts.require_approval_for_overlap:
            return None

        if self._approval_enqueuer is None:
            # Approvals module is not enabled -- return fallback guidance.
            return {
                "status": "approval_unavailable",
                "policy": "allow_overlap",
                "provider": provider_name,
                "calendar_id": resolved_calendar_id,
                "conflicts": conflicts,
                "message": (
                    "Overlap override requires approval but the approvals module "
                    "is not enabled on this butler. Enable the approvals module or "
                    "set require_approval_for_overlap=false in calendar config to "
                    "allow direct overlap writes."
                ),
            }

        agent_summary = (
            f"Calendar overlap override: {tool_name} with {len(conflicts)} "
            f"conflicting event(s) on calendar '{resolved_calendar_id}'"
        )
        action_id = await self._approval_enqueuer(tool_name, tool_args, agent_summary)
        logger.info(
            "Overlap override queued for approval (action=%s, tool=%s, conflicts=%d)",
            action_id,
            tool_name,
            len(conflicts),
        )
        return {
            "status": "approval_required",
            "action_id": action_id,
            "policy": "allow_overlap",
            "provider": provider_name,
            "calendar_id": resolved_calendar_id,
            "conflicts": conflicts,
            "message": (
                f"Overlap detected with {len(conflicts)} existing event(s). "
                "The write has been queued for approval before execution."
            ),
        }

    async def _check_conflicts(
        self,
        *,
        provider: CalendarProvider,
        calendar_id: str,
        candidate: CalendarEventCreate,
        conflict_policy: CalendarConflictPolicy,
        ignore_start_at: datetime | None = None,
        ignore_end_at: datetime | None = None,
        ignore_event_id: str | None = None,
    ) -> dict[str, Any]:
        if candidate.end_at <= candidate.start_at:
            raise ValueError("end_at must be after start_at")

        # The target calendar is read through the provider, as it always was. Every other
        # owner calendar is read from the stored projection (quarantined invitations excluded,
        # so an outsider's invite cannot veto a write), and only while that calendar's sync is
        # fresh; otherwise the check is unavailable rather than silently narrower.
        skipped = 0
        try:
            try:
                conflicts = list(
                    await provider.find_conflicts(calendar_id=calendar_id, candidate=candidate)
                )
            except (CalendarAuthError, ValueError):
                raise
            except Exception as exc:
                raise ConflictCheckUnavailable() from exc
            if ignore_start_at is not None and ignore_end_at is not None:
                conflicts = [
                    c
                    for c in conflicts
                    if not (c.start_at == ignore_start_at and c.end_at == ignore_end_at)
                ]
            stored, skipped = await self._stored_owner_busy(
                calendar_id, candidate, ignore_event_id=ignore_event_id
            )
            conflicts.extend(stored)
        except ConflictCheckUnavailable:
            if conflict_policy != "allow_overlap":
                raise
            # The owner chose to allow overlap: a check that cannot run does not block the write,
            # and nothing is claimed about conflicts (no approval is queued from a blind check).
            logger.warning("Overlap check unavailable; proceeding under allow_overlap")
            return {
                "status": "clear",
                "conflicts": [],
                "suggested_slots": [],
                "conflict_check": "unavailable",
            }
        # A source the owner switched off was left out: the check ran, but on fewer calendars.
        partial: dict[str, Any] = (
            {"conflict_check": "partial", "skipped_calendars": skipped} if skipped else {}
        )
        conflict_payload = await guard_provider_events(
            pool_of(self), conflicts, self._conflict_to_payload
        )
        if not conflict_payload:
            return {"status": "clear", "conflicts": [], "suggested_slots": [], **partial}

        if conflict_policy == "allow_overlap":
            return {
                "status": "allow_overlap",
                "conflicts": conflict_payload,
                "suggested_slots": [],
                **partial,
            }

        suggested_slots: list[dict[str, str]] = []
        if conflict_policy == "suggest":
            scheduling_preferences = await self._load_scheduling_preferences()
            suggested_slots = self._build_suggested_slots(
                candidate,
                conflicts,
                count=DEFAULT_CONFLICT_SUGGESTION_COUNT,
                scheduling_preferences=scheduling_preferences,
            )
        return {
            "status": "conflict",
            "conflicts": conflict_payload,
            "suggested_slots": suggested_slots,
            **partial,
        }

    @staticmethod
    def _time_window_changed(
        *,
        existing_event: CalendarEvent,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> bool:
        if start_at is not None and start_at != existing_event.start_at:
            return True
        if end_at is not None and end_at != existing_event.end_at:
            return True
        return False

    @staticmethod
    def _conflict_to_payload(conflict: CalendarEvent) -> dict[str, Any]:
        return {
            "event_id": conflict.event_id,
            "title": conflict.title,
            "start_at": conflict.start_at.isoformat(),
            "end_at": conflict.end_at.isoformat(),
            "timezone": conflict.timezone,
        }

    async def _load_scheduling_preferences(self) -> SchedulingPreferences | None:
        """Load the owner's scheduling-availability preferences for slot ranking.

        Returns None when the store is unavailable or unconfigured, in which case
        slot suggestions apply no life-availability filtering (back-compat).
        """
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return None
        try:
            return await load_scheduling_preferences(pool)
        except Exception:  # fail-open: never block conflict resolution on prefs
            logger.warning("Failed to load owner scheduling preferences", exc_info=True)
            return None

    def _resolve_free_busy_calendar_ids(self, calendar_ids: list[str] | None) -> list[str]:
        """Resolve which calendars an availability query should span.

        An explicit list is validated through ``_resolve_calendar_id`` (rejecting
        unknown ids). With no list this is the unfiltered set of connected calendars;
        ``_find_free_slots`` uses ``_default_free_busy_calendar_ids`` instead, which
        keeps only the owner's.
        """
        if calendar_ids:
            return [self._resolve_calendar_id(calendar_id) for calendar_id in calendar_ids]
        if self._all_provider_calendar_ids:
            return list(self._all_provider_calendar_ids)
        return [self._resolve_calendar_id(None)]

    async def _other_owner_calendar_ids(self, calendar_id: str) -> tuple[list[str], int]:
        """The owner calendars a write is also checked against, besides the target.

        Every source whose stored role is ``owner`` or ``butler`` (never another person's shared
        calendar) plus the primary calendar even when it has no source row yet: a calendar that
        should count but cannot be read makes the check unavailable instead of being skipped.
        An unreadable role ledger raises ``ConflictCheckUnavailable``. Also returns how many
        owner calendars were skipped because the owner switched their sync off.
        """
        known: list[str] = list(getattr(self, "_all_provider_calendar_ids", ()))
        pool = getattr(getattr(self, "_db", None), "pool", None)
        primary = getattr(self, "_primary_calendar_id", None)
        owner_ids: list[str] = []
        disabled: set[str] = set()
        if known and pool is not None:
            try:
                rows = await pool.fetch(
                    "SELECT calendar_id, metadata FROM calendar_sources "
                    "WHERE provider = $1 AND calendar_id = ANY($2::text[]) "
                    f"AND time_role IN {owner_time_roles_sql()}",
                    getattr(self, "_require_provider")().name,  # noqa: B009
                    known,
                )
            except _DB_READ_ERRORS as exc:
                logger.warning("Failed to read calendar source roles for a write", exc_info=True)
                raise ConflictCheckUnavailable() from exc
            disabled = {row["calendar_id"] for row in rows if _sync_disabled(row["metadata"])}
            granted = {row["calendar_id"] for row in rows} - disabled
            owner_ids = [cid for cid in known if cid in granted]
            if disabled:
                # A source the owner switched off is never synced, so it would read as stale
                # forever; it holds no time the owner asked us to protect.
                logger.warning(
                    "Owner calendars %s have sync disabled; left out of the overlap check",
                    sorted(disabled),
                )
        if primary and primary not in owner_ids and primary not in disabled:
            owner_ids.append(primary)
        ids = [cid for cid in dict.fromkeys(owner_ids) if cid != calendar_id]
        return ids, len(disabled - {calendar_id})

    async def _stored_owner_busy(
        self,
        calendar_id: str,
        candidate: CalendarEventCreate,
        *,
        ignore_event_id: str | None,
    ) -> tuple[list[CalendarEvent], int]:
        """Busy windows on the other owner calendars, from the stored projection.

        Returns ``(busy, skipped)``; ``skipped`` counts owner calendars left out because their
        sync is switched off, so the caller can say the check was partial.

        Quarantined invitations are excluded (REQ-module-calendar-041) and the event being
        updated is excluded by its event id, not its time window. A calendar with no source row
        or no successful sync within ``PROJECTION_STALENESS_MULTIPLIER`` poll intervals (the same
        grace the sync deadman uses) makes the check unavailable.
        """
        others, skipped = await self._other_owner_calendar_ids(calendar_id)
        if not others:
            return [], skipped
        pool = getattr(getattr(self, "_db", None), "pool", None)
        if pool is None:
            raise ConflictCheckUnavailable()
        provider_name = getattr(self, "_require_provider")().name  # noqa: B009
        config = getattr(self, "_config", None)
        sync_config = getattr(config, "sync", None)
        threshold = projection_staleness_threshold(getattr(sync_config, "interval_minutes", None))
        tz_name = candidate.timezone or getattr(config, "timezone", None) or "UTC"
        window_start = _as_aware(candidate.start_at, tz_name)
        window_end = _as_aware(candidate.end_at, tz_name)
        try:
            fresh = await pool.fetch(
                "SELECT s.calendar_id, max(c.last_success_at) AS last_success_at "
                "FROM calendar_sources s LEFT JOIN calendar_sync_cursors c "
                "ON c.source_id = s.id AND c.cursor_name = $3 "
                "WHERE s.provider = $1 AND s.calendar_id = ANY($2::text[]) "
                "GROUP BY s.calendar_id",
                provider_name,
                others,
                SYNC_CURSOR_PROVIDER,
            )
            synced = {row["calendar_id"]: row["last_success_at"] for row in fresh}
            now = datetime.now(UTC)
            for other in others:
                last = synced.get(other)
                if last is None or now - last > threshold:
                    logger.warning("Owner calendar %s has no fresh sync; check unavailable", other)
                    raise ConflictCheckUnavailable()
            rows = await pool.fetch(
                "SELECT i.starts_at, i.ends_at "
                "FROM calendar_event_instances i "
                "JOIN calendar_events e ON e.id = i.event_id AND e.source_id = i.source_id "
                "JOIN calendar_sources s ON s.id = i.source_id "
                "WHERE s.provider = $1 AND s.calendar_id = ANY($2::text[]) "
                "AND i.status <> 'cancelled' AND e.status <> 'cancelled' "
                "AND i.starts_at < $4 AND i.ends_at > $3 "
                "AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements("
                "CASE WHEN jsonb_typeof(e.metadata -> 'attendees') = 'array' "
                "THEN e.metadata -> 'attendees' ELSE '[]'::jsonb END) AS me "
                "WHERE me ->> 'self' = 'true' AND lower(btrim(COALESCE("
                "me ->> 'response_status', me ->> 'responseStatus', ''))) = 'declined') "
                "AND COALESCE(e.metadata ->> 'transparency', '') <> 'transparent' "
                "AND ($5::text IS NULL OR e.origin_ref IS DISTINCT FROM $5) "
                f"AND NOT {quarantined_invitation_sql('e')}",
                provider_name,
                others,
                window_start,
                window_end,
                ignore_event_id,
            )
        except ConflictCheckUnavailable:
            raise
        except _DB_READ_ERRORS as exc:
            logger.warning("Failed to read stored owner busy time", exc_info=True)
            raise ConflictCheckUnavailable() from exc
        timezone = tz_name
        events = [
            CalendarEvent(
                event_id=f"busy-stored-{index + 1}",
                title="(busy)",
                start_at=row["starts_at"],
                end_at=row["ends_at"],
                timezone=timezone,
            )
            for index, row in enumerate(rows)
        ]
        return events, skipped

    async def _default_free_busy_calendar_ids(self) -> list[str]:
        """The calendars a default availability query spans: owner-time sources only.

        Another person's calendar must not remove the owner's free slot, so the default
        spans only the sources whose stored role is ``owner`` or ``butler`` (the Butlers
        calendar holds the butler's own holds). The role is read each call, so an owner
        reclassification applies without a resync. When the ledger is unreadable or names
        none of the discovered calendars, the default-target calendar is used instead.
        """
        # getattr: this mixin's host attributes are untyped here, and a typed access would grow
        # the pyright baseline for no gain.
        known: list[str] = list(getattr(self, "_all_provider_calendar_ids", ()))
        pool = getattr(getattr(self, "_db", None), "pool", None)
        if known and pool is not None:
            try:
                rows = await pool.fetch(
                    "SELECT calendar_id FROM calendar_sources "
                    "WHERE provider = $1 AND calendar_id = ANY($2::text[]) "
                    f"AND time_role IN {owner_time_roles_sql()}",
                    getattr(self, "_require_provider")().name,  # noqa: B009
                    known,
                )
            except Exception:
                logger.warning("Failed to read calendar source roles", exc_info=True)
                rows = []
            owner_ids = {row["calendar_id"] for row in rows}
            ordered = [calendar_id for calendar_id in known if calendar_id in owner_ids]
            if ordered:
                return ordered
        return [getattr(self, "_resolve_calendar_id")(None)]  # noqa: B009

    async def _find_free_slots(
        self,
        *,
        duration_minutes: int,
        search_start: datetime,
        search_end: datetime,
        calendar_ids: list[str] | None = None,
        constraints: dict[str, Any] | None = None,
        limit: int = 10,
        align_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Rank open slots over a window; backs ``calendar_find_free_slots``.

        Read-only: queries the provider's free/busy, subtracts busy windows,
        clips to owner scheduling preferences, and ranks the duration-sized open
        slots. Raises ``ValueError`` on invalid duration/window/constraints;
        returns a structured provider error dictionary (rather than a successful
        empty result) when a free/busy authentication/request failure occurs.
        The workspace API maps that error to its fixed content-blind unavailable
        reason.
        """
        if duration_minutes <= 0:
            raise ValueError("duration_minutes must be a positive integer")
        if limit <= 0:
            raise ValueError("limit must be a positive integer")
        if search_end <= search_start:
            raise ValueError("search_end must be after search_start")

        part_of_day, avoid_weekdays = _parse_slot_constraints(constraints)
        provider = self._require_provider()
        resolved_ids = (
            self._resolve_free_busy_calendar_ids(calendar_ids)
            if calendar_ids
            else await self._default_free_busy_calendar_ids()
        )

        try:
            busy = await provider.get_free_busy(
                calendar_ids=resolved_ids,
                start_at=search_start,
                end_at=search_end,
            )
        except CalendarAuthError as exc:
            logger.warning(
                "calendar_find_free_slots free/busy lookup failed: %s", exc, exc_info=True
            )
            error_dict = _build_structured_error(
                exc, provider=provider.name, calendar_id=",".join(resolved_ids)
            )
            error_dict["slots"] = []
            error_dict["duration_minutes"] = duration_minutes
            error_dict["calendar_ids"] = resolved_ids
            return error_dict

        scheduling_preferences = await self._load_scheduling_preferences()
        slots = _compute_free_slots(
            search_start=search_start,
            search_end=search_end,
            busy=busy,
            duration=timedelta(minutes=duration_minutes),
            scheduling_preferences=scheduling_preferences,
            part_of_day=part_of_day,
            avoid_weekdays=avoid_weekdays,
            limit=limit,
            align_minutes=align_minutes,
        )
        return {
            "slots": slots,
            "duration_minutes": duration_minutes,
            "calendar_ids": resolved_ids,
            "household_context": await self._household_context(search_start, search_end),
        }

    async def _household_context(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Other people's events in the window as time-and-subject context, never busy time.

        They do not remove a slot (free/busy spans owner calendars only); this lists them beside
        the slots so a proposal can say whose calendar a window sits next to. No title, location
        or attendee leaves this read (REQ-module-calendar-038). Fail-open: an unreadable ledger
        gives an empty list.
        """
        pool = getattr(getattr(self, "_db", None), "pool", None)
        if pool is None:
            return []
        try:
            rows = await pool.fetch(HOUSEHOLD_OVERLAP_SQL, start, end)
        except Exception:
            logger.warning("Failed to read household context", exc_info=True)
            return []
        events = events_from_overlap_rows(rows)
        return [
            {
                "role": e.role,
                "subject_entity_id": e.subject_entity_id,
                "subject_label": e.subject_label,
                "start_at": e.starts_at.isoformat(),
                "end_at": e.ends_at.isoformat(),
                "all_day": e.all_day,
            }
            for e in events
        ]

    @staticmethod
    def _build_suggested_slots(
        candidate: CalendarEventCreate,
        conflicts: list[CalendarEvent],
        *,
        count: int,
        scheduling_preferences: SchedulingPreferences | None = None,
    ) -> list[dict[str, str]]:
        if count < 1:
            return []
        duration = candidate.end_at - candidate.start_at
        if duration <= timedelta(0):
            return []

        last_conflict_end = max(conflict.end_at for conflict in conflicts)
        cursor = max(candidate.start_at, last_conflict_end)

        # When the owner has scheduling-availability preferences, skip candidate
        # slots that start before the earliest meeting time, end after the latest,
        # fall on a disallowed weekday, or overlap a no-meeting block. Stepping in
        # 15-minute increments is bounded by a search horizon so an unsatisfiable
        # constraint set terminates rather than looping forever.
        apply_prefs = scheduling_preferences is not None and scheduling_preferences.has_constraints
        search_deadline = cursor + _SUGGESTION_SEARCH_HORIZON if apply_prefs else None
        step = timedelta(minutes=15)

        suggestions: list[dict[str, str]] = []
        while len(suggestions) < count:
            suggestion_start = cursor
            suggestion_end = suggestion_start + duration
            if apply_prefs:
                if suggestion_start > search_deadline:
                    break
                if not scheduling_preferences.allows(suggestion_start, suggestion_end):
                    cursor = suggestion_start + step
                    continue
            suggestions.append(
                {
                    "start_at": suggestion_start.isoformat(),
                    "end_at": suggestion_end.isoformat(),
                    "timezone": candidate.timezone or "UTC",
                }
            )
            cursor = suggestion_end + step
        return suggestions
