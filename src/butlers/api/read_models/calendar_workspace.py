"""Calendar-workspace read-model v1 — versioned read boundary for workspace queries.

Centralises the SQL column projections and fan-out query functions for the
calendar workspace endpoints, which fan out queries across all butler-schema
``calendar_sources``, ``calendar_events``, ``calendar_event_instances``, and
``calendar_sync_cursors`` tables.

A breaking schema change (new required column, renamed column, type change)
should produce a new ``calendar_workspace_v2`` module rather than silently
altering this one.

Public surface
--------------
Column constants:
    SOURCE_COLUMNS
    WORKSPACE_COLUMNS

Row DTOs:
    CalendarSourceRow
    CalendarWorkspaceRow

Query functions (all async):
    query_calendar_sources(db, lane, butlers, sources) -> list[CalendarSourceRow]
    query_calendar_workspace(db, view, start, end, butlers, sources)
        -> tuple[list[CalendarWorkspaceRow], list[str]]  # (rows, failed_butlers)

Version marker:
    READ_MODEL_VERSION
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg

from butlers.api.db import DatabaseManager
from butlers.api.read_models.calendar_resolution import (
    attach_resolution_options,
    resolution_options_live,
)
from butlers.core.identity.attendees import RESOLVER_VERSION
from butlers.core.temporal.calendar_provenance import (
    FOCUS_TIME,
    is_calendar_analysis_candidate,
    is_explicit_butler_generated,
    is_owner_attending,
    is_quarantined_invitation,
    is_status_event,
    is_transparent,
    owner_response_status,
)
from butlers.core.temporal.calendar_source_roles import (
    DEFAULT_ROLE,
    counts_as_owner_time,
    normalize_role,
)
from butlers.core.temporal.conflicts import (
    ConflictCandidate,
    ConflictEventRef,
    DetectedIssue,
    detect_conflict_issues,
    overlap_pair_id,
)
from butlers.core.temporal.household_context import HouseholdEvent, household_events
from butlers.core.temporal.invitation_quarantine import quarantined_invitation_sql
from butlers.core.temporal.scheduling import SchedulingPreferences, load_scheduling_preferences
from butlers.modules.calendar.participants import (
    NAMEABLE_PARTICIPANTS_SQL,
    unavailable_events_sql,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Version marker
# ---------------------------------------------------------------------------

#: Stability contract — bump to ``calendar_workspace_v2`` for breaking changes.
READ_MODEL_VERSION = "calendar_workspace_v1"

# ---------------------------------------------------------------------------
# Cross-source dedup rules + keep-separate overrides (bu-tjo2m1)
# ---------------------------------------------------------------------------
#
# The workspace read-model collapses cross-source duplicate events via a
# two-pass dedup (:func:`_dedup_workspace_rows`, below).  These settings let the
# user steer that collapse: the *match strategy* selects which passes run and how
# aggressively titles are normalised, the *noisy threshold* governs which
# clusters the review surface reports, and the *keep-separate overrides* pin
# specific clusters so the dedup never collapses them.
#
# Persistence lives in two ``public`` tables (migration ``core_144``) because the
# dedup operates on the cross-schema *merge* of the workspace read — the rules
# are workspace-global, not owned by any one butler schema.  Reads/writes go
# through one deterministically-chosen calendar-enabled butler pool (the same
# single-pool pattern used by :func:`query_calendar_overlays`).

#: Allowed dedup match strategies.  ``exact`` runs only the origin-ref identity
#: pass; ``balanced`` (default) adds the title/start collapse pass; ``aggressive``
#: additionally strips non-alphanumerics from titles before comparing.
DEDUP_STRATEGIES: tuple[str, ...] = ("exact", "balanced", "aggressive")
QUARANTINE_LIST_LIMIT = 50
DEDUP_DEFAULT_STRATEGY = "balanced"
DEDUP_DEFAULT_NOISY_THRESHOLD = 2

_DEDUP_RULES_TABLE = "public.calendar_dedup_rules"
_DEDUP_OVERRIDES_TABLE = "public.calendar_dedup_overrides"

# ---------------------------------------------------------------------------
# Cross-source dedup collapse (bu-hmdqz.10)
# ---------------------------------------------------------------------------
#
# Moved here from ``routers/calendar_workspace.py`` so the conflict-radar read
# (:func:`query_calendar_conflicts`, below) can run the SAME collapse pass the
# workspace grid read applies (via the router's ``_fetch_workspace_rows`` ->
# ``_dedup_workspace_rows``) before detecting overlaps. The router re-exports
# these names for its own duplicate-review surface (``GET .../duplicates``) and
# the grid read, so both call sites share one implementation instead of two
# that could silently drift apart.


_UTC_STAMP = r"'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\+00:00|Z)$'"


def _matches_stamp(key: str, instant: str) -> str:
    """SQL: the event's stamped original time equals ``instant``. Compared as text, never cast, so
    a malformed or out-of-range stamp cannot raise: it simply does not match."""
    return (
        f"(e.metadata->>'{key}' ~ {_UTC_STAMP} AND left(e.metadata->>'{key}', 19)"
        f" = to_char({instant} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS'))"
    )


def _coerce_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        normalized = value.strip()
        if not normalized:
            return None
        if normalized.endswith("Z"):
            normalized = f"{normalized[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _starts_epoch_ms(starts_at: datetime | None) -> int:
    """Epoch-millisecond bucket for a start instant (0 when unknown).

    Using epoch-ms instead of the serialized datetime makes the collapse keys
    timezone-serialization agnostic across butler schemas / providers.
    """
    return int(starts_at.timestamp() * 1000) if starts_at else 0


@dataclass
class _DedupCluster:
    """A group of >1 workspace rows the cross-source dedup would collapse.

    ``members`` is keyset-ordered, so ``members[0]`` is the survivor the read
    keeps and ``members[1:]`` are the collapsed-away duplicates.  ``keep_separate``
    is true when the user pinned this cluster so it is NOT collapsed.
    """

    cluster_key: str
    match_pass: str
    members: list[dict[str, Any]]
    keep_separate: bool = False


def _cluster_key(row: Mapping[str, Any], match_pass: str, *, aggressive: bool) -> str:
    """Serialise a row's dedup-cluster identity for the given pass.

    ``origin_ref`` pass keys on ``origin_ref`` **alone** for a non-recurring event
    (one that carries a real ``origin_ref`` and no ``recurrence_rule``), so a
    time-drifted re-sync of the same provider event — the same origin identity
    landing at two different start instants, e.g. an 8h-off window — collapses to
    one row instead of rendering twice. A recurring event legitimately has many
    occurrences sharing one ``origin_ref``, and a row with no ``origin_ref`` (a
    reminder/scheduled task) would over-collapse if keyed on the empty string, so
    both keep the ``(origin_ref, start)`` key to keep distinct instants separate.

    ``title`` pass keys on (normalised title, start).  ``aggressive`` strips
    non-alphanumerics from the title so punctuation/spacing variants collapse
    together.  The SOH (``\\x01``) separator never appears in titles/refs, so the
    key round-trips unambiguously.
    """
    if match_pass == "origin_ref":
        origin = row.get("origin_ref") or ""
        if origin and not row.get("recurrence_rule"):
            return f"{match_pass}\x01{origin}"
        epoch = _starts_epoch_ms(_coerce_datetime(row.get("instance_starts_at")))
        return f"{match_pass}\x01{origin}\x01{epoch}"
    epoch = _starts_epoch_ms(_coerce_datetime(row.get("instance_starts_at")))
    value = (row.get("title") or "").strip().lower()
    if aggressive:
        value = re.sub(r"[^a-z0-9]+", "", value)
    return f"{match_pass}\x01{value}\x01{epoch}"


def _origin_ref_survivor_index(members: list[dict[str, Any]]) -> int:
    """Index of the row that survives an ``origin_ref`` cluster collapse.

    Prefer the most-recently-synced/updated copy: when a provider re-sync drifts
    an event's time it INSERTs a fresh instance (new ``origin_instance_ref``) with
    ``updated_at = now()`` while the stale prior instance keeps its older stamp, so
    the highest ``instance_updated_at`` is the copy that reflects the provider's
    current truth.  ``members`` is pre-sorted in keyset order, so ties (equal or
    missing ``instance_updated_at``) resolve to the lowest-keyset copy — keeping
    the collapse deterministic and matching the ``title`` pass's survivor rule.
    """
    best = 0
    best_stamp = _coerce_datetime(members[0].get("instance_updated_at"))
    for idx in range(1, len(members)):
        stamp = _coerce_datetime(members[idx].get("instance_updated_at"))
        if stamp is not None and (best_stamp is None or stamp > best_stamp):
            best = idx
            best_stamp = stamp
    return best


def _dedup_workspace_rows(
    rows: list[dict[str, Any]],
    *,
    strategy: str | None = None,
    keep_separate: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[_DedupCluster]]:
    """Collapse cross-source duplicate rows; return (deduped_rows, clusters).

    The same Google Calendar event is synced into every butler's projection
    tables, and cross-calendar copies get fresh ``origin_ref`` values, so the read
    must collapse them to one entry.  This runs up to two passes (governed by
    ``strategy``) over the globally-sorted rows, keeping the lowest-keyset copy:

    - **Pass 1** ``origin_ref`` — exact event identity. Keyed on ``origin_ref``
      *alone* for a non-recurring event so a time-drifted re-sync of one provider
      event collapses to a single row (the freshest copy survives — see
      :func:`_origin_ref_survivor_index`); keyed on ``(origin_ref, start)`` for
      recurring events and refless rows so distinct occurrences stay separate.
      ``calendar_id`` is deliberately excluded (Google aliases ``primary`` and the
      explicit address for the same calendar).  Always runs.
    - **Pass 2** ``title`` — cross-calendar copies ``(title, start)``.  Runs for
      ``balanced`` (default) and ``aggressive``; skipped for ``exact``.

    Any cluster whose key is in ``keep_separate`` is **not** collapsed — all its
    members survive and its rows are protected from later passes — but it is still
    reported in the returned clusters (flagged ``keep_separate``).  The returned
    clusters are every group of >1 members the dedup *would* collapse (the data
    the review surface exposes), regardless of whether they were kept separate.

    Callers MUST pre-sort ``rows`` by the global keyset order
    ``(instance_starts_at, instance_id)``. The ``title`` pass keeps the
    lowest-keyset copy per cluster and the ``origin_ref`` pass breaks freshness
    ties by keyset order, so an un-sorted input makes "which copy survives"
    nondeterministic.
    """
    resolved_strategy = strategy if strategy in DEDUP_STRATEGIES else DEDUP_DEFAULT_STRATEGY
    pinned = keep_separate or set()
    passes = ["origin_ref"] if resolved_strategy == "exact" else ["origin_ref", "title"]
    aggressive = resolved_strategy == "aggressive"

    survivors = list(rows)
    clusters: dict[str, _DedupCluster] = {}
    # Instance ids of rows in a kept-separate cluster — protected from collapse in
    # this and every later pass so a keep-separate decision always holds.
    protected: set[Any] = set()

    for match_pass in passes:
        members_by_key: dict[str, list[dict[str, Any]]] = {}
        order: list[str] = []
        for row in survivors:
            if row.get("instance_id") in protected:
                continue
            ck = _cluster_key(row, match_pass, aggressive=aggressive)
            if ck not in members_by_key:
                members_by_key[ck] = []
                order.append(ck)
            members_by_key[ck].append(row)

        # Per-cluster survivor id: the origin_ref pass keeps the freshest copy
        # (most-recently-synced re-sync wins), every other pass keeps the
        # lowest-keyset copy. ``members`` are ordered survivor-first so the
        # returned cluster's ``members[0]`` is the row the read keeps.
        survivor_id_by_key: dict[str, Any] = {}
        for ck in order:
            members = members_by_key[ck]
            if len(members) <= 1:
                continue
            survivor_idx = _origin_ref_survivor_index(members) if match_pass == "origin_ref" else 0
            if survivor_idx != 0:
                survivor = members.pop(survivor_idx)
                members.insert(0, survivor)
            survivor_id_by_key[ck] = members[0].get("instance_id")
            is_pinned = ck in pinned
            clusters[ck] = _DedupCluster(
                cluster_key=ck,
                match_pass=match_pass,
                members=members,
                keep_separate=is_pinned,
            )
            if is_pinned:
                for member in members:
                    protected.add(member.get("instance_id"))

        new_survivors: list[dict[str, Any]] = []
        for row in survivors:
            if row.get("instance_id") in protected:
                new_survivors.append(row)
                continue
            ck = _cluster_key(row, match_pass, aggressive=aggressive)
            members = members_by_key.get(ck, [row])
            if len(members) <= 1:
                new_survivors.append(row)
            elif survivor_id_by_key.get(ck) == row.get("instance_id"):
                new_survivors.append(row)  # keep the chosen survivor
            # else: a collapsed-away duplicate — dropped
        survivors = new_survivors

    return survivors, list(clusters.values())


# ---------------------------------------------------------------------------
# Column projections (v1 schema contract)
# ---------------------------------------------------------------------------

#: Columns projected from ``calendar_sources`` joined with the latest
#: ``calendar_sync_cursors`` row for the source list and meta queries.
#: Changing this list is a breaking change — create ``calendar_workspace_v2``
#: instead.
SOURCE_COLUMNS: str = (
    "s.id AS source_id,"
    " s.source_key,"
    " s.source_kind,"
    " s.lane,"
    " s.provider,"
    " s.calendar_id,"
    " s.butler_name,"
    " s.display_name,"
    " s.writable,"
    " s.metadata AS source_metadata,"
    " s.time_role AS source_time_role,"
    " s.role_basis AS source_role_basis,"
    " c.cursor_name,"
    " c.last_synced_at,"
    " c.last_success_at,"
    " c.last_error_at,"
    " c.last_error,"
    " c.full_sync_required"
)

#: Columns projected from ``calendar_event_proposals`` for the proposals lane
#: (``view=proposals``).  Changing this list is a breaking change — create
#: ``calendar_workspace_v2`` instead.  Adding new NULLABLE columns is safe.
PROPOSAL_COLUMNS: str = (
    "p.id AS proposal_id,"
    " p.butler_name,"
    " p.title,"
    " p.start_at,"
    " p.end_at,"
    " p.description,"
    " p.location,"
    " p.timezone,"
    " p.source_event_id,"
    " p.source_snippet,"
    " p.confidence,"
    " p.entity_ids,"
    " p.status,"
    " p.accepted_event_id,"
    " p.created_at,"
    " p.updated_at"
)

#: ``RETURNING`` projection for ``calendar_event_proposals`` writes — the same
#: columns as :data:`PROPOSAL_COLUMNS` but without the ``p.`` table alias (an
#: UPDATE/INSERT ``RETURNING`` clause has no alias).  Kept derived so the read
#: and write projections can never drift.
PROPOSAL_RETURNING_COLUMNS: str = PROPOSAL_COLUMNS.replace("p.", "")

#: Columns projected for the workspace event-instance view: instances joined
#: to events, sources, and the latest sync cursor per source.
#: Changing this list is a breaking change — create ``calendar_workspace_v2``
#: instead.  Adding new NULLABLE columns from existing DB columns is safe
#: (additive, no existing consumer breaks).
WORKSPACE_COLUMNS: str = (
    "i.id AS instance_id,"
    " i.origin_instance_ref,"
    " i.timezone AS instance_timezone,"
    " i.starts_at AS instance_starts_at,"
    " i.ends_at AS instance_ends_at,"
    " i.status AS instance_status,"
    " i.metadata AS instance_metadata,"
    " i.updated_at AS instance_updated_at,"
    " e.id AS event_id,"
    " e.origin_ref,"
    " e.title,"
    " e.description,"
    " e.location,"
    " e.timezone AS event_timezone,"
    " e.all_day,"
    " e.status AS event_status,"
    " e.visibility,"
    " e.recurrence_rule,"
    " e.metadata AS event_metadata,"
    " e.event_type,"
    " e.etag AS event_etag,"
    " e.source_butler,"
    " e.source_session_id,"
    " s.id AS source_id,"
    " s.source_key,"
    " s.source_kind,"
    " s.lane,"
    " s.provider,"
    " s.calendar_id,"
    " s.butler_name,"
    " s.display_name,"
    " s.writable,"
    " s.metadata AS source_metadata,"
    " s.time_role AS source_time_role,"
    " s.role_subject_entity_id AS source_subject_entity_id,"
    " (SELECT en.canonical_name FROM public.entities en"
    "  WHERE en.id = s.role_subject_entity_id) AS source_subject_label,"
    " c.cursor_name,"
    " c.last_synced_at,"
    " c.last_success_at,"
    " c.last_error_at,"
    " c.last_error,"
    " c.full_sync_required"
)

# ---------------------------------------------------------------------------
# Server-side facet expressions (v1)
# ---------------------------------------------------------------------------
#
# These SQL ``CASE`` expressions mirror the Python ``_source_type`` and
# ``_entry_status`` helpers in ``routers/calendar_workspace.py`` so the workspace
# read can filter on the *computed* entry kind and status **server-side** in the
# fan-out query (before ``LIMIT``), keeping keyset pagination correct.  They MUST
# stay in lock-step with those helpers; the router unit tests assert the same
# enums on both sides.

#: Computed entry source-type, mirroring ``_source_type``.  ``e.metadata`` /
#: ``s.source_kind`` map to one of the four real workspace source types.
SOURCE_TYPE_SQL: str = (
    "CASE"
    " WHEN lower(e.metadata->>'source_type') IN"
    " ('provider_event','scheduled_task','butler_reminder','manual_butler_event')"
    " THEN lower(e.metadata->>'source_type')"
    " WHEN lower(s.source_kind) = 'provider_event' THEN 'provider_event'"
    " WHEN lower(s.source_kind) = 'internal_scheduler' THEN 'scheduled_task'"
    " WHEN lower(s.source_kind) = 'internal_reminders' THEN 'butler_reminder'"
    " ELSE 'manual_butler_event'"
    " END"
)

#: Computed entry status, mirroring ``_entry_status``.  A disabled scheduled task
#: is ``paused``; otherwise the raw instance/event status maps to the workspace
#: status vocabulary (``cancelled``/``error``/``completed``/``active``).
STATUS_SQL: str = (
    "CASE"
    f" WHEN ({SOURCE_TYPE_SQL}) = 'scheduled_task'"
    " AND e.metadata->>'enabled' = 'false' THEN 'paused'"
    " WHEN lower(COALESCE(i.status, e.status)) IN ('cancelled','canceled') THEN 'cancelled'"
    " WHEN lower(COALESCE(i.status, e.status)) IN ('error','failed') THEN 'error'"
    " WHEN lower(COALESCE(i.status, e.status)) IN ('completed','done') THEN 'completed'"
    " ELSE 'active'"
    " END"
)

# ---------------------------------------------------------------------------
# Typed row DTOs
# ---------------------------------------------------------------------------


@dataclass
class CalendarSourceRow:
    """Typed DTO for a ``calendar_sources`` row with its latest sync cursor (v1)."""

    source_id: UUID
    source_key: str
    source_kind: str
    lane: str
    provider: str | None
    calendar_id: str | None
    butler_name: str | None
    display_name: str | None
    writable: bool
    source_metadata: Any  # raw asyncpg value (dict or None)
    cursor_name: str | None
    last_synced_at: datetime | None
    last_success_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None
    full_sync_required: bool
    #: The butler schema this row was fetched from (set by the query function).
    db_butler: str = ""
    time_role: str = "unclassified"
    role_basis: str = "provider_inferred"


@dataclass
class CalendarWorkspaceRow:
    """Typed DTO for a calendar event-instance row (v1).

    Merges columns from ``calendar_event_instances``, ``calendar_events``,
    ``calendar_sources``, and ``calendar_sync_cursors``.
    """

    instance_id: UUID
    origin_instance_ref: str | None
    instance_timezone: str | None
    instance_starts_at: datetime
    instance_ends_at: datetime
    instance_status: str | None
    instance_metadata: Any  # raw asyncpg value (dict or None)
    #: ``calendar_event_instances.updated_at`` — the row's last projection-write
    #: instant. Used by the origin_ref dedup pass to pick the freshest of two
    #: time-drifted re-syncs of one provider event as the survivor.
    instance_updated_at: datetime | None
    event_id: UUID
    origin_ref: str | None
    title: str | None
    description: str | None
    location: str | None
    event_timezone: str | None
    all_day: bool
    event_status: str | None
    visibility: str | None
    recurrence_rule: str | None
    event_metadata: Any  # raw asyncpg value (dict or None)
    # core_076 provenance columns on calendar_events
    source_butler: str | None
    source_session_id: str | None
    source_id: UUID
    source_key: str
    source_kind: str
    lane: str
    provider: str | None
    calendar_id: str | None
    butler_name: str | None
    display_name: str | None
    writable: bool
    source_metadata: Any  # raw asyncpg value (dict or None)
    cursor_name: str | None
    last_synced_at: datetime | None
    last_success_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None
    full_sync_required: bool
    #: The butler schema this row was fetched from (set by the query function).
    db_butler: str = ""
    #: The provider event type (core_341), verbatim; ``default`` when unknown.
    event_type: str = "default"
    #: The source's role (core_360): whose time its events are. Absent reads as ``unclassified``.
    source_time_role: str = "unclassified"
    #: Whose calendar a household source is (core_368): the entity and its display name.
    source_subject_entity_id: UUID | None = None
    source_subject_label: str | None = None
    #: The provider etag of the event row (``calendar_events.etag``), for etag-bound writes.
    event_etag: str | None = None


def shallow_asdict(row: Any) -> dict[str, Any]:
    """Flatten a FLAT dataclass DTO to a dict via a shallow field copy.

    Drop-in replacement for ``dataclasses.asdict`` on the calendar DTOs
    (``CalendarSourceRow`` / ``CalendarWorkspaceRow``), which are flat -- every
    field is a scalar or a raw asyncpg ``*_metadata`` value (dict or None), with
    no nested dataclasses. ``asdict`` recursively type-walks and deep-copies
    every field (including those metadata dicts); this just copies field values
    by reference, producing an identical dict structure far more cheaply.

    Safe because no caller mutates a nested value (e.g. a metadata dict) of the
    returned row in place -- the two metadata consumers (``_normalize_json_object``
    and, through it, ``_normalize_entry``/``_to_source_freshness``) each copy via
    ``dict(value)`` before use, and the dedup/sort paths only read. Verified
    repo-wide for bu-xqidy. If a future caller needs to mutate nested metadata,
    copy that one field explicitly rather than reaching for ``asdict`` again.
    """
    return {f.name: getattr(row, f.name) for f in fields(row)}


@dataclass
class CalendarSearchMatch:
    """A single full-text search hit: a workspace row plus its trigram rank.

    Wraps a :class:`CalendarWorkspaceRow` (the searchable event instance) with
    the ``search_rank`` computed by the query (trigram similarity, or ``0.0``
    when the schema degraded to an ``ILIKE`` fallback).  The wrapping keeps the
    v1 :data:`WORKSPACE_COLUMNS` contract untouched — the rank is carried
    alongside the row rather than added to the frozen DTO.
    """

    row: CalendarWorkspaceRow
    rank: float
    db_butler: str = ""


@dataclass
class CalendarSearchResults:
    """Result envelope for :func:`query_calendar_event_search`.

    Carries the ranked ``matches`` plus an honest ``available`` degraded signal
    so the API can follow the repo's fail-open + explicit-degraded convention:

    - ``available=True`` — the search ran across at least one targeted schema
      (or there were no calendar schemas to search at all); ``matches`` is the
      complete, ranked result set (possibly empty → genuinely no hits).
    - ``available=False`` — every targeted schema failed to respond (pool down,
      or both the trigram and ``ILIKE`` queries raised), so ``matches`` is empty
      because the search could not run, NOT because nothing matched. The UI must
      render "search unavailable" rather than a misleading "no results".
    """

    matches: list[CalendarSearchMatch]
    available: bool = True


@dataclass
class CalendarProposalRow:
    """Typed DTO for a ``calendar_event_proposals`` row (v1).

    Backs the proposals lane (``view=proposals``).  ``status`` is always
    ``'pending'`` for projected rows — accepted/dismissed proposals are
    filtered out at the query boundary.
    """

    proposal_id: UUID
    butler_name: str | None
    title: str | None
    start_at: datetime
    end_at: datetime
    description: str | None
    location: str | None
    timezone: str | None
    source_event_id: str | None
    source_snippet: str | None
    confidence: float | None
    entity_ids: Any  # raw asyncpg value (list[UUID] or None)
    status: str
    accepted_event_id: UUID | None
    created_at: datetime | None
    updated_at: datetime | None
    #: The butler schema this row was fetched from (set by the query function).
    db_butler: str = ""


@dataclass
class CalendarOverlayRow:
    """Typed DTO for a ``calendar.v_overlay_contributions`` row (v1).

    Backs the overlays lane (``view=overlays``).  Each row is one per-date
    contribution envelope: ``butler`` is the view's **hardcoded** source-schema
    literal (RFC 0010 Guardrail #2), ``key`` is the ``calendar/overlay/<date>``
    state key, and ``value`` is the raw envelope JSONB
    (``{butler, date, has_entries, entries:[{kind, label, priority, meta}]}``).
    """

    butler: str | None
    key: str | None
    value: Any  # raw asyncpg value (dict or None)


@dataclass
class CalendarPrepRow:
    """Typed DTO for a ``calendar.v_prep_contributions`` row (v1).

    Backs the meeting-prep rail (``GET /api/calendar/workspace/prep/{event_id}``).
    Each row is one per-event prep envelope: ``butler`` is the view's
    **hardcoded** source-schema literal (RFC 0010 Guardrail #2), ``key`` is the
    ``calendar/prep/<event_id>`` state key, and ``value`` is the raw envelope
    JSONB (``{butler, event_id, event_title, event_starts_at, has_context,
    attendees:[{..., commitments:[...]}]``).  The envelope is deliberately
    retained as raw JSONB here so the API projection can apply the attendee
    response model's backward-compatible defaults and enum validation.
    """

    butler: str | None
    key: str | None
    value: Any  # raw asyncpg value (dict or None), including attendee commitments


# ---------------------------------------------------------------------------
# Row converters
# ---------------------------------------------------------------------------


def row_to_source(row: asyncpg.Record, *, db_butler: str) -> CalendarSourceRow:
    """Convert an asyncpg Record to a :class:`CalendarSourceRow`.

    This is the single place that knows the column names from
    :data:`SOURCE_COLUMNS`.  The ``db_butler`` kwarg carries the schema name
    from the fan-out; callers use it as a fallback for ``butler_name`` when
    the row's own ``butler_name`` is NULL.
    """
    return CalendarSourceRow(
        source_id=row["source_id"],
        source_key=row["source_key"],
        source_kind=row["source_kind"],
        lane=row["lane"],
        provider=row["provider"],
        calendar_id=row["calendar_id"],
        butler_name=row["butler_name"] or db_butler,
        display_name=row["display_name"],
        writable=bool(row["writable"] or False),
        source_metadata=row["source_metadata"],
        cursor_name=row["cursor_name"],
        last_synced_at=row["last_synced_at"],
        last_success_at=row["last_success_at"],
        last_error_at=row["last_error_at"],
        last_error=row["last_error"],
        full_sync_required=bool(row["full_sync_required"] or False),
        db_butler=db_butler,
        time_role=row.get("source_time_role") or "unclassified",
        role_basis=row.get("source_role_basis") or "provider_inferred",
    )


def row_to_workspace(row: asyncpg.Record, *, db_butler: str) -> CalendarWorkspaceRow:
    """Convert an asyncpg Record to a :class:`CalendarWorkspaceRow`.

    This is the single place that knows the column names from
    :data:`WORKSPACE_COLUMNS`.
    """
    return CalendarWorkspaceRow(
        instance_id=row["instance_id"],
        origin_instance_ref=row["origin_instance_ref"],
        instance_timezone=row["instance_timezone"],
        instance_starts_at=row["instance_starts_at"],
        instance_ends_at=row["instance_ends_at"],
        instance_status=row["instance_status"],
        instance_metadata=row["instance_metadata"],
        instance_updated_at=row.get("instance_updated_at"),
        event_id=row["event_id"],
        origin_ref=row["origin_ref"],
        title=row["title"],
        description=row["description"],
        location=row["location"],
        event_timezone=row["event_timezone"],
        all_day=bool(row["all_day"] or False),
        event_status=row["event_status"],
        visibility=row["visibility"],
        recurrence_rule=row["recurrence_rule"],
        event_metadata=row["event_metadata"],
        source_butler=row.get("source_butler") or None,
        source_session_id=row.get("source_session_id") or None,
        source_id=row["source_id"],
        source_key=row["source_key"],
        source_kind=row["source_kind"],
        lane=row["lane"],
        provider=row["provider"],
        calendar_id=row["calendar_id"],
        butler_name=row["butler_name"],
        display_name=row["display_name"],
        writable=bool(row["writable"] or False),
        source_metadata=row["source_metadata"],
        cursor_name=row["cursor_name"],
        last_synced_at=row["last_synced_at"],
        last_success_at=row["last_success_at"],
        last_error_at=row["last_error_at"],
        last_error=row["last_error"],
        full_sync_required=bool(row["full_sync_required"] or False),
        db_butler=db_butler,
        event_type=row.get("event_type") or "default",
        source_time_role=row.get("source_time_role") or "unclassified",
        source_subject_entity_id=row.get("source_subject_entity_id"),
        source_subject_label=row.get("source_subject_label"),
        event_etag=row.get("event_etag"),
    )


def row_to_proposal(row: asyncpg.Record, *, db_butler: str) -> CalendarProposalRow:
    """Convert an asyncpg Record to a :class:`CalendarProposalRow`.

    This is the single place that knows the column names from
    :data:`PROPOSAL_COLUMNS`.
    """
    return CalendarProposalRow(
        proposal_id=row["proposal_id"],
        butler_name=row["butler_name"] or db_butler,
        title=row["title"],
        start_at=row["start_at"],
        end_at=row["end_at"],
        description=row["description"],
        location=row["location"],
        timezone=row["timezone"],
        source_event_id=row["source_event_id"],
        source_snippet=row["source_snippet"],
        confidence=row["confidence"],
        entity_ids=row["entity_ids"],
        status=row["status"],
        accepted_event_id=row["accepted_event_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        db_butler=db_butler,
    )


# ---------------------------------------------------------------------------
# Linked-people resolution (bu-qs64f)
# ---------------------------------------------------------------------------


@dataclass
class CalendarEntryPerson:
    """A person linked to a calendar event, resolved to a display label.

    ``entity_id`` is the identity-layer ``public.entities.id`` (as a string);
    ``display_label`` is the resolved ``canonical_name`` (or ``"Unknown"`` when
    the entity row is missing/tombstoned but the link still exists).
    """

    entity_id: str
    display_label: str


@dataclass
class CalendarEntryPeopleResult:
    """Result envelope for :func:`query_calendar_entry_people`.

    ``by_event`` maps each ``calendar_events.id`` to its ordered linked people.
    ``available`` is the honest degraded signal: ``True`` when every targeted
    schema's resolution query ran (including "no links"), ``False`` when at least
    one targeted schema's query FAILED — so the caller can flag "people
    unavailable" rather than render a misleading empty list. Follows the repo's
    fail-open + explicit-degraded convention.
    """

    by_event: dict[UUID, list[CalendarEntryPerson]]
    available: bool = True
    #: Events whose attendees could not be read or are not resolved yet (never "no one").
    attendees_unavailable: set[UUID] = field(default_factory=set)
    #: Attendees that resolved to no one, or to more than one, per event: a count, never named.
    unresolved: dict[UUID, int] = field(default_factory=dict)


#: Batch resolution of linked people for a set of events. ``$1`` is the event-id
#: array; the join reaches ``public.entities`` (readable from every butler pool)
#: for the display label. Keyed and ordered so avatar rendering is deterministic.
_ENTRY_PEOPLE_SQL: str = f"""
    -- quarantine-exempt: the participant side mints nothing for a quarantined invitation
    SELECT linked.event_id AS event_id,
           linked.entity_id AS entity_id,
           en.canonical_name AS canonical_name
    FROM (
        SELECT ee.event_id, ee.entity_id FROM calendar_event_entities ee
        UNION
        SELECT n.event_id, n.entity_id FROM ({NAMEABLE_PARTICIPANTS_SQL}) n
    ) linked
    LEFT JOIN public.entities en ON en.id = linked.entity_id
    WHERE linked.event_id = ANY($1::uuid[])
    ORDER BY linked.event_id, lower(COALESCE(en.canonical_name, '')), linked.entity_id
"""

#: Per event: whether its attendees are unreadable, or how many resolved to no one. ``$1`` is the
#: event-id array and ``$2`` the resolver version.
_ENTRY_PARTICIPANT_STATE_SQL: str = f"""
    SELECT u.id AS event_id, true AS unavailable, 0 AS unresolved
    FROM ({unavailable_events_sql("e")}) u
    UNION ALL
    SELECT p.event_id, false, count(*)::int
    FROM calendar_event_participants p
    JOIN calendar_events e ON e.id = p.event_id
    WHERE p.event_id = ANY($1::uuid[]) AND p.resolution IN ('ambiguous', 'unresolved')
      AND lower(COALESCE(p.response_status, '')) <> 'declined'
      AND NOT {quarantined_invitation_sql("e")}
    GROUP BY p.event_id
"""


async def query_calendar_entry_people(
    db: DatabaseManager,
    *,
    event_ids: list[UUID],
    butlers: list[str] | None = None,
) -> CalendarEntryPeopleResult:
    """Batch-resolve linked people for workspace events (bu-qs64f).

    Runs ONE fan-out batch-join per targeted schema over
    ``calendar_event_entities`` (per-butler-schema junction) joined to the shared
    ``public.entities`` for the display label — never an N+1 lookup per entry.
    Event ids are globally-unique UUIDs, so passing the whole id array to every
    targeted schema is safe (each schema matches only its own events).

    ``butlers`` should be the exact set of schemas that produced the workspace
    rows being hydrated (their ``db_butler``). Restricting to those schemas keeps
    the target set minimal AND avoids a false degraded signal from a schema that
    simply lacks the junction table (it never produced a row here, so it is not
    targeted). When ``butlers`` is omitted, calendar-enabled butlers are used.

    Degraded contract: uses :meth:`DatabaseManager.fan_out_with_status` so a
    schema whose query FAILS marks ``available=False`` (the FE then shows
    "people unavailable"); a clean run with no links is ``available=True`` with
    an empty map. Any unexpected error degrades to
    ``CalendarEntryPeopleResult({}, available=False)`` rather than raising.
    """
    if not event_ids:
        return CalendarEntryPeopleResult(by_event={})

    query_targets: list[str] | None
    if butlers:
        query_targets = sorted(set(butlers))
    else:
        query_targets = db.butlers_with_module("calendar")

    try:
        results, failed = await db.fan_out_with_status(
            _ENTRY_PEOPLE_SQL, (list(event_ids),), butler_names=query_targets
        )
    except Exception:
        logger.warning(
            "query_calendar_entry_people fan-out failed; degrading (people unavailable)",
            exc_info=True,
        )
        return CalendarEntryPeopleResult(
            by_event={}, available=False, attendees_unavailable=set(event_ids)
        )

    unavailable: set[UUID] = set()
    unresolved: dict[UUID, int] = {}
    try:
        state, state_failed = await db.fan_out_with_status(
            _ENTRY_PARTICIPANT_STATE_SQL,
            (list(event_ids), RESOLVER_VERSION),
            butler_names=query_targets,
        )
    except Exception:
        state, state_failed = {}, ["state"]
    if state_failed:
        # The state of the participants is unknown: say so for every event, never "no one".
        logger.warning("query_calendar_entry_people participant state failed; degrading")
        unavailable = set(event_ids)
    for raw_rows in state.values():
        for row in raw_rows:
            if row["unavailable"]:
                unavailable.add(row["event_id"])
            else:
                unresolved[row["event_id"]] = unresolved.get(row["event_id"], 0) + row["unresolved"]

    if failed:
        # A schema that failed may hold this event's participants: unknown, never "no one".
        unavailable |= set(event_ids)

    by_event: dict[UUID, list[CalendarEntryPerson]] = {}
    for _butler_name, raw_rows in results.items():
        for row in raw_rows:
            event_id = row["event_id"]
            label = row["canonical_name"] or "Unknown"
            by_event.setdefault(event_id, []).append(
                CalendarEntryPerson(entity_id=str(row["entity_id"]), display_label=label)
            )
    return CalendarEntryPeopleResult(
        by_event=by_event,
        available=not failed,
        attendees_unavailable=unavailable,
        unresolved=unresolved,
    )


# ---------------------------------------------------------------------------
# Query functions
# ---------------------------------------------------------------------------


async def query_calendar_sources(
    db: DatabaseManager,
    *,
    lane: str | None = None,
    butlers: list[str] | None = None,
    sources: list[str] | None = None,
) -> tuple[list[CalendarSourceRow], list[str]]:
    """Fan-out query for ``calendar_sources`` across all calendar-enabled butlers.

    Supports optional filtering by lane, butler name(s), and source key(s).
    The query uses a ``LATERAL`` join to the latest ``calendar_sync_cursors``
    row per source.

    Parameters
    ----------
    db:
        The :class:`~butlers.api.db.DatabaseManager` instance.
    lane:
        If provided, only return sources matching this lane (e.g. ``'user'``
        or ``'butler'``).
    butlers:
        If provided, only query these butler schemas (and only return sources
        whose ``butler_name`` matches one of these values).
    sources:
        If provided, only return sources whose ``source_key`` is in this list.

    Returns
    -------
    tuple[list[CalendarSourceRow], list[str]]
        The flat list of source rows from all queried butler schemas, plus the
        names of any targeted schemas whose fan-out query FAILED. ``calendar_sources``
        / ``calendar_sync_cursors`` are core tables present in every calendar-enabled
        butler, so a failure is genuine (never a legitimately-absent table) — callers
        must surface it rather than let an incomplete source list read as a truthful
        all-clear (bu-sn71y).
    """
    conditions: list[str] = []
    args: list[Any] = []
    idx = 1

    if lane is not None:
        conditions.append(f"s.lane = ${idx}")
        args.append(lane)
        idx += 1
    if butlers:
        conditions.append(f"COALESCE(s.butler_name, '') = ANY(${idx}::text[])")
        args.append(butlers)
        idx += 1
    if sources:
        conditions.append(f"s.source_key = ANY(${idx}::text[])")
        args.append(sources)
        idx += 1

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"""
        SELECT {SOURCE_COLUMNS}
        FROM calendar_sources AS s
        LEFT JOIN LATERAL (
            SELECT cursor_name, last_synced_at, last_success_at, last_error_at, last_error,
                   full_sync_required, updated_at
            FROM calendar_sync_cursors
            WHERE source_id = s.id
            ORDER BY updated_at DESC
            LIMIT 1
        ) AS c ON TRUE
        {where}
        ORDER BY s.lane, s.source_kind, s.source_key
    """

    query_targets: list[str] | None
    if butlers:
        query_targets = sorted(set(butlers))
    else:
        query_targets = db.butlers_with_module("calendar")

    results, failed = await db.fan_out_with_status(sql, tuple(args), butler_names=query_targets)
    rows: list[CalendarSourceRow] = []
    for butler_name, raw_rows in results.items():
        for row in raw_rows:
            dto = row_to_source(row, db_butler=butler_name)
            rows.append(dto)
    return rows, failed


async def query_calendar_workspace_entry(
    db: DatabaseManager,
    *,
    entry_id: UUID,
) -> tuple[CalendarWorkspaceRow | None, list[str]]:
    """Fetch a single calendar event-instance by its instance ID.

    Fans out across all calendar-enabled butler schemas and returns the
    first matching row (instance IDs are UUIDs, so at most one exists).

    Returns ``(row, failed_butlers)``. ``row`` is ``None`` when no matching row was
    found. ``failed_butlers`` names any targeted schema whose fan-out query FAILED —
    a non-empty list with ``row is None`` means the lookup was *degraded* (the owning
    schema may have errored), which the caller must distinguish from a genuine
    not-found (a misleading 404 would otherwise mask a 503, bu-sn71y).
    """
    sql = f"""
        -- quarantine-exempt: owner-facing dashboard entry read; no prompt
        SELECT {WORKSPACE_COLUMNS}
        FROM calendar_event_instances AS i
        JOIN calendar_events AS e ON e.id = i.event_id
        JOIN calendar_sources AS s ON s.id = i.source_id
        LEFT JOIN LATERAL (
            SELECT cursor_name, last_synced_at, last_success_at, last_error_at, last_error,
                   full_sync_required, updated_at
            FROM calendar_sync_cursors
            WHERE source_id = s.id
            ORDER BY updated_at DESC
            LIMIT 1
        ) AS c ON TRUE
        WHERE i.id = $1
        LIMIT 1
    """

    query_targets = db.butlers_with_module("calendar")
    results, failed = await db.fan_out_with_status(sql, (entry_id,), butler_names=query_targets)
    for butler_name, raw_rows in results.items():
        for row in raw_rows:
            return row_to_workspace(row, db_butler=butler_name), failed
    return None, failed


async def query_calendar_workspace(
    db: DatabaseManager,
    *,
    view: str,
    start: datetime,
    end: datetime,
    butlers: list[str] | None = None,
    sources: list[str] | None = None,
    status: str | None = None,
    source_type: str | None = None,
    editable: bool | None = None,
    cursor: tuple[datetime, UUID] | None = None,
    limit: int | None = None,
) -> tuple[list[CalendarWorkspaceRow], list[str]]:
    """Fan-out query for calendar event instances in a time range.

    Joins ``calendar_event_instances``, ``calendar_events``,
    ``calendar_sources``, and ``calendar_sync_cursors`` across all
    calendar-enabled butler schemas.  Results are filtered by the ``lane``
    (``view`` param), time range overlap, and non-cancelled status.

    Parameters
    ----------
    db:
        The :class:`~butlers.api.db.DatabaseManager` instance.
    view:
        Lane filter (``'user'`` or ``'butler'``).
    start:
        Inclusive range start; events with ``ends_at > start`` are included.
    end:
        Exclusive range end; events with ``starts_at < end`` are included.
    butlers:
        If provided, restrict to these butler schemas.
    sources:
        If provided, restrict to sources with these ``source_key`` values.
    status:
        If provided, restrict to entries whose *computed* status (see
        :data:`STATUS_SQL`) equals this value, applied server-side.
    source_type:
        If provided, restrict to entries whose *computed* source type (see
        :data:`SOURCE_TYPE_SQL`) equals this value, applied server-side.
    editable:
        If provided, restrict to sources whose ``writable`` flag matches.
    cursor:
        Keyset position ``(starts_at, id)`` — only rows strictly after it (in
        ``(starts_at, id)`` order) are returned. Powers cursor pagination.
    limit:
        If provided, cap the number of rows returned per butler schema (the
        caller typically passes ``page_size + 1`` to detect ``has_more``).

    Returns
    -------
    tuple[list[CalendarWorkspaceRow], list[str]]
        ``(rows, failed_butlers)`` — the flat list of event-instance rows from
        all queried butler schemas (ordered by ``instance_starts_at ASC,
        instance_id ASC``), plus the names of any targeted schemas whose fan-out
        query FAILED. ``calendar_event_instances`` / ``calendar_events`` /
        ``calendar_sources`` are core tables present in every calendar-enabled
        butler, so a name in ``failed_butlers`` is a genuine source failure
        (pool down, permission, timeout) — never a legitimately-absent table —
        and callers MUST surface it (a partial failure silently drops that
        schema's events, so an empty/short result would otherwise read as an
        honest "nothing scheduled" when it is really "one source is down").
    """
    conditions: list[str] = [
        "s.lane = $1",
        "i.starts_at < $2",
        "i.ends_at > $3",
        "COALESCE(i.status, e.status) != 'cancelled'",
        # An untouched time-ask hold is drawn by the "Asked for your time" strip and the hatched
        # grid block (bu-5ii4gj.8), so it is not also listed as an ordinary entry. Only a
        # tentative, attendee-free event on a Butlers-role calendar that still has the original
        # times stamped on it is hidden: a hold the owner moved, took to another calendar,
        # confirmed or turned into a meeting is the owner's event and shows, and so does one with
        # no usable stamp (the check fails open). The test reads the event alone, so every butler
        # schema's copy of the same event is judged alike.
        "NOT (e.metadata ? 'time_ask_id' AND s.time_role = 'butler'"
        " AND COALESCE(i.status, e.status) = 'tentative'"
        " AND COALESCE(jsonb_array_length(CASE WHEN jsonb_typeof(e.metadata->'attendees') = 'array'"
        " THEN e.metadata->'attendees' END), 0) = 0"
        f" AND COALESCE({_matches_stamp('time_ask_start', 'i.starts_at')}"
        f" AND {_matches_stamp('time_ask_end', 'i.ends_at')}, false))",
    ]
    args: list[Any] = [view, end, start]
    idx = 4

    if butlers:
        conditions.append(
            f"COALESCE(s.butler_name, e.metadata->>'butler_name', '') = ANY(${idx}::text[])"
        )
        args.append(butlers)
        idx += 1
    if sources:
        conditions.append(f"s.source_key = ANY(${idx}::text[])")
        args.append(sources)
        idx += 1
    if status is not None:
        conditions.append(f"({STATUS_SQL}) = ${idx}")
        args.append(status)
        idx += 1
    if source_type is not None:
        conditions.append(f"({SOURCE_TYPE_SQL}) = ${idx}")
        args.append(source_type)
        idx += 1
    if editable is not None:
        conditions.append(f"COALESCE(s.writable, false) = ${idx}")
        args.append(editable)
        idx += 1
    if cursor is not None:
        conditions.append(f"(i.starts_at, i.id) > (${idx}, ${idx + 1})")
        args.append(cursor[0])
        args.append(cursor[1])
        idx += 2

    where = " AND ".join(conditions)
    limit_clause = ""
    if limit is not None:
        limit_clause = f"\n        LIMIT ${idx}"
        args.append(limit)
        idx += 1
    sql = f"""
        -- quarantine-exempt: owner-facing dashboard window read; no prompt
        SELECT {WORKSPACE_COLUMNS}
        FROM calendar_event_instances AS i
        JOIN calendar_events AS e ON e.id = i.event_id
        JOIN calendar_sources AS s ON s.id = i.source_id
        LEFT JOIN LATERAL (
            SELECT cursor_name, last_synced_at, last_success_at, last_error_at, last_error,
                   full_sync_required, updated_at
            FROM calendar_sync_cursors
            WHERE source_id = s.id
            ORDER BY updated_at DESC
            LIMIT 1
        ) AS c ON TRUE
        WHERE {where}
        ORDER BY i.starts_at ASC, i.id ASC{limit_clause}
    """

    query_targets: list[str] | None
    if butlers:
        query_targets = sorted(set(butlers))
    else:
        query_targets = db.butlers_with_module("calendar")

    results, failed = await db.fan_out_with_status(sql, tuple(args), butler_names=query_targets)
    rows: list[CalendarWorkspaceRow] = []
    for butler_name, raw_rows in results.items():
        for row in raw_rows:
            dto = row_to_workspace(row, db_butler=butler_name)
            rows.append(dto)
    return rows, failed


# Per-schema deadline for the lane reads. An indexed read answers in milliseconds, and the
# dashboard request itself gives up well after this, so a schema that is silent for 5 seconds is
# treated as unavailable instead of holding the whole workspace response.
SCHEMA_READ_DEADLINE_SECONDS = 5.0


@dataclass
class CalendarProposalScan:
    """Pending proposals plus whether the read actually covered every schema.

    ``available`` is ``False`` when any targeted butler schema's read failed or the fan-out
    raised, so an empty ``rows`` can be told apart from "the read failed" (bu-5ii4gj.4).
    """

    rows: list[CalendarProposalRow]
    available: bool = True
    #: Rows that were read but could not be converted; counted so they are never silent.
    unreadable_rows: int = 0


async def query_calendar_proposals(
    db: DatabaseManager,
    *,
    start: datetime,
    end: datetime,
    butlers: list[str] | None = None,
) -> list[CalendarProposalRow]:
    """Pending proposals in a range; see :func:`scan_calendar_proposals` for the degraded flag.

    Kept for callers (the conflict scan's proposal join) that only need the rows and are
    themselves fail-open.
    """
    return (await scan_calendar_proposals(db, start=start, end=end, butlers=butlers)).rows


async def scan_calendar_proposals(
    db: DatabaseManager,
    *,
    start: datetime,
    end: datetime,
    butlers: list[str] | None = None,
) -> CalendarProposalScan:
    """Fan-out query for **pending** ``calendar_event_proposals`` in a time range.

    Backs the proposals lane (``GET /api/calendar/workspace?view=proposals``).
    Only rows with ``status='pending'`` whose ``start_at`` falls in the
    ``[start, end)`` range are returned; accepted and dismissed proposals are
    excluded at the query boundary.

    **Fail-open contract.** This read MUST NOT raise when the
    ``calendar_event_proposals`` table is absent (calendar module disabled or a
    schema that pre-dates the migration) or when the query otherwise fails.
    :meth:`DatabaseManager.fan_out_with_status` already isolates per-butler
    failures (a failing schema yields an empty result, logged), and the whole function is
    additionally wrapped so an unexpected failure degrades to an empty list
    rather than propagating an HTTP 500.

    Parameters
    ----------
    db:
        The :class:`~butlers.api.db.DatabaseManager` instance.
    start:
        Inclusive range start; proposals with ``start_at >= start`` are included.
    end:
        Exclusive range end; proposals with ``start_at < end`` are included.
    butlers:
        If provided, restrict to these butler schemas.

    Returns
    -------
    CalendarProposalScan
        Flat pending proposal rows from all queried butler schemas, ordered by
        ``start_at ASC, id ASC``, and ``available=False`` on any failure (the read never
        raises, but a failure is no longer indistinguishable from "nothing pending").
    """
    conditions: list[str] = [
        "p.status = 'pending'",
        "p.start_at >= $1",
        "p.start_at < $2",
    ]
    args: list[Any] = [start, end]
    idx = 3

    if butlers:
        conditions.append(f"COALESCE(p.butler_name, '') = ANY(${idx}::text[])")
        args.append(butlers)
        idx += 1

    where = " AND ".join(conditions)
    sql = f"""
        SELECT {PROPOSAL_COLUMNS}
        FROM calendar_event_proposals AS p
        WHERE {where}
        ORDER BY p.start_at ASC, p.id ASC
    """

    query_targets: list[str] | None
    if butlers:
        query_targets = sorted(set(butlers))
    else:
        query_targets = db.butlers_with_module("calendar")

    try:
        results, failed = await db.fan_out_with_status(
            sql,
            tuple(args),
            butler_names=query_targets,
            deadline_seconds=SCHEMA_READ_DEADLINE_SECONDS,
        )
    except Exception:
        logger.warning("scan_calendar_proposals fan-out failed", exc_info=True)
        return CalendarProposalScan(rows=[], available=False)

    rows: list[CalendarProposalRow] = []
    unreadable = 0
    for butler_name, raw_rows in results.items():
        for row in raw_rows:
            try:
                rows.append(row_to_proposal(row, db_butler=butler_name))
            except Exception:
                # One bad row must not wipe the rows already read; it is counted instead.
                unreadable += 1
                logger.warning("proposal row in %s could not be read", butler_name, exc_info=True)
    return CalendarProposalScan(rows=rows, available=not failed, unreadable_rows=unreadable)


@dataclass
class CalendarConflictScan:
    """Result envelope for :func:`query_calendar_conflicts`.

    ``issues`` carries the detected, proposal-joined issues; ``available`` is the
    honest degraded signal, letting the endpoint follow the repo's fail-open +
    explicit-degraded convention.

    ``available`` is ``False`` whenever ANY targeted butler schema's events
    fan-out failed — not only on a *total* scan failure. A partial per-butler
    failure silently drops that schema's events, so a real overlap could go
    undetected; flagging the scan degraded stops the FE from rendering a
    fabricated "all clear". ``issues`` may still be non-empty in that case (the
    conflicts found among the schemas that DID respond) — the flag warns the set
    is incomplete, it does not imply emptiness.
    """

    issues: list[DetectedIssue]
    available: bool = True
    #: ``False`` when the dedup rules or keep-separate pins could not be read and the
    #: collapse fell back to the defaults. The radar ignores it (its fail-open contract);
    #: the overcommitment producer must not treat such a scan as complete, since a
    #: different collapse can change which events exist and so which issues are seen.
    dedup_available: bool = True
    #: ``False`` when the owner's declared meeting hours could not be read: no
    #: ``outside_declared_hours`` issue can then be judged, and a producer that resolves
    #: conditions on a clean scan must not read the missing issues as "all within hours".
    hours_available: bool = True
    #: ``entry_id`` -> provider identity of each scanned entry: the ``origin_ref``
    #: dedup cluster key (non-recurring: ``origin_ref``; recurring: ``origin_ref`` plus
    #: start), or the instance id for a refless row. Unlike ``entry_id``, it does not
    #: change when a resync makes another schema's copy of the same event survive the
    #: collapse. Opaque provider ids only, never a title.
    entry_identity_keys: dict[str, str] = field(default_factory=dict)
    #: Calendars whose events were left out because their source is ``unclassified`` and the owner
    #: is not invited, and how many events that is. A coverage line, so a missing conflict is not
    #: mistaken for a clear window (REQ-calendar-conflict-overcommitment-radar-002).
    unclassified_sources: int = 0
    unclassified_events: int = 0
    #: Other people's events overlapping the window, attributed and opaque
    #: (REQ-module-calendar-038).
    #: Context only: they form no issue and add no hours.
    household_context: list[HouseholdEvent] = field(default_factory=list)
    #: The owner's timed meetings in the window (deduplicated, status events and all-day
    #: excluded): what a zone-aware check reads. Carries titles, so a consumer must not copy them.
    owner_events: list[ConflictEventRef] = field(default_factory=list)


def _household_from_workspace_rows(
    rows: Iterable[Mapping[str, Any]], *, start: datetime, end: datetime
) -> list[HouseholdEvent]:
    """Household context events among flattened workspace rows; only time and subject survive."""
    return household_events(
        (
            {
                "time_role": row.get("source_time_role"),
                # One effective-occurrence rule: an exception's own metadata (its attendees) wins
                # over the series', as the free-slot search and the card do in SQL.
                "metadata": _effective_metadata(row),
                "starts_at": row["instance_starts_at"],
                "ends_at": row["instance_ends_at"],
                "all_day": row.get("all_day"),
                "source_id": row.get("source_id"),
                "subject_entity_id": row.get("source_subject_entity_id"),
                "subject_label": row.get("source_subject_label"),
                "event_type": row.get("event_type"),
            }
            for row in rows
            if "cancelled" not in (row.get("event_status"), row.get("instance_status"))
        ),
        start=start,
        end=end,
    )


def _effective_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """The occurrence's metadata: the series' with the instance's keys laid over it."""
    merged: dict[str, Any] = {}
    for key in ("event_metadata", "instance_metadata"):
        value = row.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        if isinstance(value, dict):
            merged.update(value)
    return merged


@dataclass
class HouseholdTimeRead:
    """Result of :func:`query_household_time`: context events and whether the read was complete."""

    events: list[HouseholdEvent]
    available: bool = True


async def query_household_time(
    db: DatabaseManager,
    *,
    start: datetime,
    end: datetime,
    butlers: list[str] | None = None,
) -> HouseholdTimeRead:
    """Other people's events in ``[start, end)``, attributed and opaque, never owner load.

    Reads the same user-lane window and duplicate collapse as the conflict scan, so a provider
    event synced into several butler schemas appears once. Fail-open: a failed fan-out returns
    ``available=False`` rather than raising, and an empty list then means nothing was checked.
    """
    try:
        rows, failed = await query_calendar_workspace(
            db, view="user", start=start, end=end, butlers=butlers
        )
    except Exception:
        logger.warning("query_household_time workspace fan-out failed", exc_info=True)
        return HouseholdTimeRead([], available=False)
    flattened = [shallow_asdict(row) for row in rows]
    flattened.sort(key=lambda r: (r["instance_starts_at"], r["instance_id"]))
    dedup_rules, _ = await _read_dedup_rules(db)
    keep_separate, _ = await _read_keep_separate_keys(db)
    deduped, _clusters = _dedup_workspace_rows(
        flattened, strategy=dedup_rules.match_strategy, keep_separate=keep_separate
    )
    return HouseholdTimeRead(
        _household_from_workspace_rows(deduped, start=start, end=end), available=not failed
    )


def _entry_identity_key(row: Mapping[str, Any]) -> str:
    """Provider identity of one deduped row; see ``CalendarConflictScan.entry_identity_keys``."""
    if row.get("origin_ref"):
        return _cluster_key(row, "origin_ref", aggressive=False)
    return f"instance\x01{row['instance_id']}"


@dataclass
class CalendarInvitationRead:
    """Eligible current rows and content-blind admission/source uncertainty."""

    rows: list[dict[str, Any]]
    failed_butlers: list[str]
    status_available: bool = True
    #: Unanswered invitations from untrusted organizers (REQ-module-calendar-041), bounded and
    #: never paged; the route exposes their time and verdict only.
    quarantined: list[dict[str, Any]] = field(default_factory=list)


def _invitation_metadata(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, Mapping) else {}


def invitation_status(row: Mapping[str, Any]) -> str:
    """Return eligible/excluded/unknown without inferring the model's default.

    This is invitation admission, deliberately separate from radar attendance:
    an unanswered legacy copy cannot prove provider intent, whereas the radar
    continues to include all events except its existing explicit exclusions.
    """
    if any(
        row.get(key) in ("cancelled", "canceled") for key in ("instance_status", "event_status")
    ):
        return "excluded"
    metadata = _invitation_metadata(row.get("event_metadata"))
    if is_explicit_butler_generated(metadata):
        return "excluded"
    attendees = metadata.get("attendees")
    if not isinstance(attendees, list):
        return "unknown" if not metadata else "excluded"
    own = [
        (index, a)
        for index, a in enumerate(attendees)
        if isinstance(a, Mapping) and a.get("self") is True
    ]
    if not own:
        return "excluded"
    if len(own) != 1:
        return "unknown"
    attendee_index, attendee = own[0]
    if attendee.get("organizer") is True:
        return "excluded"
    email = attendee.get("email")
    own_email = email.strip().casefold() if isinstance(email, str) else ""
    if not own_email:
        return "unknown"
    organizer = metadata.get("organizer")
    external_organizer = (
        isinstance(organizer, str)
        and bool(organizer.strip())
        and organizer.strip().casefold() != own_email
    )
    other_attendee = any(
        isinstance(a, Mapping)
        and a.get("self") is not True
        and isinstance(a.get("email"), str)
        and bool(a["email"].strip())
        and a["email"].strip().casefold() != own_email
        for a in attendees
    )
    if not external_organizer and not other_attendee:
        return "excluded"
    status = attendee.get("response_status", attendee.get("responseStatus"))
    if status in ("accepted", "declined", "tentative"):
        return "excluded"
    provenance = metadata.get("attendee_status_provenance")
    if not isinstance(provenance, list) or len(provenance) != len(attendees):
        return "unknown"
    evidence = provenance[attendee_index]
    if (
        status != "needsAction"
        or not isinstance(evidence, Mapping)
        or evidence.get("email") != email
        or evidence.get("response_status") != status
        or evidence.get("response_status_explicit") is not True
    ):
        return "unknown"
    return "eligible"


async def _query_invitation_copies(
    db: DatabaseManager, *, predicate: str, args: tuple[Any, ...]
) -> tuple[list[CalendarWorkspaceRow], list[str]]:
    """Read only relevant provider copies, without pre-dedup eligibility filters."""
    sql = f"""
        -- quarantine-exempt: split in Python by is_quarantined_invitation into the quarantine panel
        SELECT {WORKSPACE_COLUMNS}
        FROM calendar_event_instances AS i
        JOIN calendar_events AS e ON e.id = i.event_id
        JOIN calendar_sources AS s ON s.id = i.source_id
        LEFT JOIN LATERAL (
            SELECT cursor_name, last_synced_at, last_success_at, last_error_at, last_error,
                   full_sync_required, updated_at
            FROM calendar_sync_cursors
            WHERE source_id = s.id
            ORDER BY updated_at DESC
            LIMIT 1
        ) AS c ON TRUE
        WHERE s.lane = 'user' AND ({SOURCE_TYPE_SQL}) = 'provider_event'
          AND ({predicate})
        ORDER BY i.starts_at ASC, i.id ASC
    """
    try:
        results, failed = await db.fan_out_with_status(
            sql, args, butler_names=db.butlers_with_module("calendar")
        )
    except Exception:
        # A related-copy lookup failure must name uncertainty, while allowing
        # the caller to retain the successfully observed window rows.
        return [], ["calendar events"]
    return [
        row_to_workspace(row, db_butler=name)
        for name, records in results.items()
        for row in records
    ], failed


async def query_calendar_invitations(
    db: DatabaseManager,
    *,
    start: datetime,
    end: datetime,
    cursor: tuple[datetime, UUID] | None = None,
    limit: int = 201,
) -> CalendarInvitationRead:
    """Resolve current copies before window, RSVP and page admission.

    The bounded window discovers candidate identities, including tombstones.
    A second fan-out retrieves their relevant same-origin copies across schemas,
    even when the freshest non-recurring copy moved outside that window. Keep
    recurring identity tied to its original occurrence start as the existing
    workspace dedup does. Browse/radar queries retain their existing predicates.
    """
    try:
        rows, failed = await _query_invitation_copies(
            db, predicate="i.starts_at < $1 AND i.ends_at > $2", args=(end, start)
        )
        origins = sorted(
            {row.origin_ref for row in rows if row.origin_ref and not row.recurrence_rule}
        )
        occurrences = sorted(
            {
                (row.origin_ref, row.instance_starts_at)
                for row in rows
                if row.origin_ref and row.recurrence_rule
            }
        )
        if origins or occurrences:
            related, related_failed = await _query_invitation_copies(
                db,
                predicate="""
                    (NULLIF(e.recurrence_rule, '') IS NULL AND e.origin_ref = ANY($1::text[]))
                    OR (NULLIF(e.recurrence_rule, '') IS NOT NULL AND
                        (e.origin_ref, i.starts_at) IN
                        (SELECT * FROM UNNEST($2::text[], $3::timestamptz[])))
                """,
                args=(
                    origins,
                    [origin for origin, _ in occurrences],
                    [stamp for _, stamp in occurrences],
                ),
            )
            rows = list(
                {(row.db_butler, row.instance_id): row for row in [*rows, *related]}.values()
            )
            failed = sorted(set(failed) | set(related_failed))
    except Exception:
        return CalendarInvitationRead([], ["calendar events"], False)
    flattened = [shallow_asdict(row) for row in rows]
    flattened.sort(key=lambda row: (row["instance_starts_at"], row["instance_id"]))
    rules = await load_dedup_rules(db)
    pins = await load_keep_separate_keys(db)
    deduped, _ = _dedup_workspace_rows(flattened, strategy=rules.match_strategy, keep_separate=pins)
    eligible: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    available = True
    for row in deduped:
        if row["instance_starts_at"] >= end or row["instance_ends_at"] <= start:
            continue
        state = invitation_status(row)
        if state == "unknown":
            available = False
        elif state == "eligible":
            if is_quarantined_invitation(row.get("event_metadata")):
                quarantined.append(row)
            elif cursor is None or (row["instance_starts_at"], row["instance_id"]) > cursor:
                eligible.append(row)
    return CalendarInvitationRead(
        eligible[:limit], failed, available, quarantined[:QUARANTINE_LIST_LIMIT]
    )


async def query_owner_calendar_rows(
    db: DatabaseManager, *, start: datetime, end: datetime
) -> tuple[list[dict[str, Any]], bool]:
    """The owner's own deduped calendar rows in ``[start, end)``, and whether the read was whole.

    The same collapse the radar and the grid use (provider-identity dedup, the persisted strategy
    and keep-separate pins), restricted to the owner's own time. Rows are returned as dicts with the
    workspace columns, so a caller can judge overlap with an event type or the owner's answer. A
    failed or partial read returns ``available=False``: the caller must not treat the rows as the
    whole calendar.
    """
    try:
        rows, failed = await query_calendar_workspace(db, view="user", start=start, end=end)
    except Exception:
        logger.warning("query_owner_calendar_rows workspace fan-out failed", exc_info=True)
        return [], False
    flattened = [shallow_asdict(row) for row in rows]
    flattened.sort(key=lambda r: (r["instance_starts_at"], r["instance_id"]))
    rules, rules_read = await _read_dedup_rules(db)
    pins, pins_read = await _read_keep_separate_keys(db)
    deduped, _ = _dedup_workspace_rows(flattened, strategy=rules.match_strategy, keep_separate=pins)
    owned = [
        row
        for row in deduped
        if row.get("all_day") is not True
        and counts_as_owner_time(row.get("source_time_role"), row.get("event_metadata"))
    ]
    return owned, not failed and rules_read and pins_read


async def query_owner_response_rows(
    db: DatabaseManager, *, start: datetime, end: datetime
) -> tuple[list[dict[str, Any]], bool]:
    """Every calendar copy in ``[start, end)`` with its metadata, and whether the read was whole.

    Unfiltered and not deduplicated: no attendance filter (a self-declined event still shows) and
    every schema's copy is present, so a copy is found by its own instance id. It exists to read the
    owner's own response status for an entry, never to judge time (see
    :func:`query_owner_calendar_rows` for that). A failed or partial read is ``available=False``.
    """
    try:
        rows, failed = await query_calendar_workspace(db, view="user", start=start, end=end)
    except Exception:
        logger.warning("query_owner_response_rows workspace fan-out failed", exc_info=True)
        return [], False
    return [shallow_asdict(row) for row in rows], not failed


async def query_calendar_conflicts(
    db: DatabaseManager,
    *,
    start: datetime,
    end: datetime,
    butlers: list[str] | None = None,
    display_tz: ZoneInfo | None = None,
    back_to_back_gap_minutes: int = 15,
    overloaded_day_hours: float = 6.0,
    now: datetime | None = None,
) -> CalendarConflictScan:
    """Scan the user-lane events in ``[start, end)`` for scheduling issues.

    Reads the synced ``calendar_event_instances`` / ``calendar_events`` tables
    via the windowed fan-out (served by the GIST(tstzrange) index), collapses
    cross-source duplicate rows the SAME way the workspace grid read does
    (:func:`_dedup_workspace_rows`, honoring the persisted match strategy and
    keep-separate pins), applies the shared provenance/all-day candidate filter,
    runs the pure :func:`~butlers.core.temporal.conflicts.detect_conflict_issues`
    detector over the eligible collapsed set, and joins any ``pending``
    ``calendar_event_proposals`` whose ``source_event_id`` equals an overlap
    issue's provider-identity pair id (or its legacy instance-based pair id).

    **Dedup-aware radar (bu-hmdqz.10).** Before this pass, a duplicate cluster
    of N synced copies of one real-world event (the same Google event synced
    into N butler schemas / cross-calendar copies) was scanned raw and paired
    combinatorially — an N=3 cluster alone produces 3 phantom overlap issues
    for a slot the grid renders as a single entry, and duplicate-hour double-
    counting fabricates "overloaded day" verdicts on a normal day. Running the
    router's own collapse here keeps the radar's word matched to exactly what
    the owner can see and act on.

    **Fail-open + honest-partial contract.** A *total* fan-out failure degrades
    to ``CalendarConflictScan(issues=[], available=False)`` rather than raising
    (the endpoint must never return HTTP 500). A *partial* per-butler failure —
    where some schemas answered and others errored — still returns the issues
    detected among the responders but sets ``available=False``, because the
    missing schema's events could have hidden a real conflict. The dedup-rules
    and keep-separate loads are themselves fail-open (see
    :func:`load_dedup_rules` / :func:`load_keep_separate_keys`), so a dedup-
    store outage degrades to the default strategy with no overrides rather than
    failing the whole scan.
    """
    try:
        rows, failed = await query_calendar_workspace(
            db,
            view="user",
            start=start,
            end=end,
            butlers=butlers,
        )
    except Exception:
        logger.warning("query_calendar_conflicts workspace fan-out failed", exc_info=True)
        return CalendarConflictScan(issues=[], available=False)

    # Flatten to dicts and sort by the global keyset order — _dedup_workspace_rows
    # keeps the lowest-keyset copy of each cluster, so this must match the same
    # order the workspace grid read collapses on (_fetch_flattened_workspace_rows)
    # for the radar and the grid to agree on which copy survives.
    flattened = [shallow_asdict(row) for row in rows]
    flattened.sort(key=lambda r: (r["instance_starts_at"], r["instance_id"]))

    dedup_rules, rules_read = await _read_dedup_rules(db)
    keep_separate, pins_read = await _read_keep_separate_keys(db)
    deduped, _clusters = _dedup_workspace_rows(
        flattened, strategy=dedup_rules.match_strategy, keep_separate=keep_separate
    )

    candidates = [
        ConflictCandidate(
            entry_id=str(row["instance_id"]),
            title=row.get("title") or "Untitled",
            start_at=row["instance_starts_at"],
            end_at=row["instance_ends_at"],
            timezone=row.get("instance_timezone") or row.get("event_timezone") or "UTC",
            status=str(row.get("instance_status") or row.get("event_status") or "confirmed"),
            all_day=bool(row.get("all_day")),
            # Out of office and working location are statuses: busy time when opaque
            # (overlap, back to back) but zero day-load hours (bu-s11n0s.4 AC D).
            counts_toward_day_load=not is_status_event(row.get("event_type")),
            # The declared hours govern a meeting the owner attends: not a declared status
            # (out of office, working location, focus time), not a free event, not a declined one.
            hours_apply=(
                not is_status_event(row.get("event_type"))
                and row.get("event_type") != FOCUS_TIME
                and not is_transparent(row.get("event_metadata"))
                and is_owner_attending(row.get("event_metadata"))
            ),
            owner_response=owner_response_status(row.get("event_metadata")),
            recurring=bool(row.get("recurrence_rule")),
            series_key=(
                f"series\x01{row['origin_ref']}"
                if row.get("recurrence_rule") and row.get("origin_ref")
                else None
            ),
        )
        for row in deduped
        if is_calendar_analysis_candidate(
            metadata=row.get("event_metadata"),
            all_day=row.get("all_day") is True,
            starts_at=row["instance_starts_at"],
            ends_at=row["instance_ends_at"],
            timezone=row.get("instance_timezone") or row.get("event_timezone"),
        )
        # Only the owner's own time is analysed (REQ-calendar-conflict-overcommitment-radar-002):
        # another person's calendar stays on the grid as context but adds no conflict or load.
        and counts_as_owner_time(row.get("source_time_role"), row.get("event_metadata"))
    ]

    unclassified = [
        row
        for row in deduped
        if normalize_role(row.get("source_time_role")) == DEFAULT_ROLE
        and is_calendar_analysis_candidate(
            metadata=row.get("event_metadata"),
            all_day=row.get("all_day") is True,
            starts_at=row["instance_starts_at"],
            ends_at=row["instance_ends_at"],
            timezone=row.get("instance_timezone") or row.get("event_timezone"),
        )
        and not counts_as_owner_time(row.get("source_time_role"), row.get("event_metadata"))
        and is_owner_attending(row.get("event_metadata"))
    ]

    preferences, hours_read = await _read_declared_hours(db)
    issues = detect_conflict_issues(
        candidates,
        display_tz=display_tz,
        back_to_back_gap_minutes=back_to_back_gap_minutes,
        overloaded_day_hours=overloaded_day_hours,
        preferences=preferences,
    )

    identity_keys = {str(row["instance_id"]): _entry_identity_key(row) for row in deduped}

    # Re-key each overlap's pair_id onto provider identity (bu-nd32y3). The detector's
    # pair id hashes instance ids, and the surviving instance of a provider event rotates
    # between butler schemas on resync, so anything keyed on it (an acknowledgement) would
    # detach.
    for issue in issues:
        if issue.pair_id is not None and len(issue.events) == 2:
            issue.pair_id = overlap_pair_id(
                *(identity_keys.get(e.entry_id, f"instance\x01{e.entry_id}") for e in issue.events)
            )

    if resolution_options_live():
        await attach_resolution_options(
            db,
            issues,
            {str(row["instance_id"]): row for row in deduped},
            flattened,
            {str(row["instance_id"]): _entry_identity_key(row) for row in flattened},
            now=now or datetime.now(UTC),
            start=start,
            end=end,
            gap_minutes=back_to_back_gap_minutes,
            complete=not failed,
            filtered=bool(butlers),
        )

    # An overlap the owner chose to keep stays quiet until one of its two events changes (etag
    # or time): it is keyed on the events-only state digest, so the passage of time or an
    # unrelated calendar change never revives it. Inert while the options are dark.
    if any(i.state_digest for i in issues):
        acknowledged = await load_conflict_acknowledgements(db)
        issues = [
            i
            for i in issues
            if not (
                i.state_digest
                and i.pair_id is not None
                and acknowledged.get(str(i.pair_id), ("", ""))[1] == i.state_digest
            )
        ]

    # A partial events fan-out failure means we scanned an incomplete event set,
    # so a real conflict could be hidden — degrade honestly even though ``issues``
    # may be non-empty from the schemas that did respond.
    return CalendarConflictScan(
        issues=issues,
        available=not failed,
        dedup_available=rules_read and pins_read,
        hours_available=hours_read,
        entry_identity_keys=identity_keys,
        unclassified_sources=len({str(row.get("source_id")) for row in unclassified}),
        unclassified_events=len(unclassified),
        household_context=_household_from_workspace_rows(deduped, start=start, end=end),
        owner_events=[
            ConflictEventRef(
                entry_id=c.entry_id,
                title=c.title,
                start_at=c.start_at,
                end_at=c.end_at,
                timezone=c.timezone,
                status=c.status,
            )
            for c in candidates
            if not c.all_day and c.counts_toward_day_load and c.status != "cancelled"
        ],
    )


async def query_calendar_proposal_by_id(
    db: DatabaseManager,
    *,
    proposal_id: UUID,
) -> CalendarProposalRow | None:
    """Fetch a single ``calendar_event_proposals`` row by id, any status.

    Backs the accept/dismiss endpoints, which need the proposal regardless of
    its lifecycle status (``pending``/``accepted``/``dismissed``) so they can
    apply idempotency and transition rules.  Fans out across all
    calendar-enabled butler schemas and returns the first matching row (proposal
    ids are UUIDs, so at most one exists).  Returns ``None`` when no row matches
    or on any query failure (fail-open: an absent table must not raise).
    """
    sql = f"""
        SELECT {PROPOSAL_COLUMNS}
        FROM calendar_event_proposals AS p
        WHERE p.id = $1
        LIMIT 1
    """
    query_targets = db.butlers_with_module("calendar")
    try:
        results, _failed = await db.fan_out_with_status(
            sql, (proposal_id,), butler_names=query_targets
        )
    except Exception:
        logger.warning(
            "query_calendar_proposal_by_id fan-out failed; returning None", exc_info=True
        )
        return None

    for butler_name, raw_rows in results.items():
        for row in raw_rows:
            return row_to_proposal(row, db_butler=butler_name)
    return None


async def update_calendar_proposal_status(
    db: DatabaseManager,
    *,
    schema: str,
    proposal_id: UUID,
    status: str,
    accepted_event_id: UUID | None = None,
    only_if_status: str | None = None,
) -> CalendarProposalRow | None:
    """Transition a proposal's lifecycle status, returning the updated row.

    Runs an ``UPDATE ... RETURNING`` on the single ``schema`` pool (proposals
    are per-butler-schema).  When ``only_if_status`` is supplied the update is
    guarded (``AND status = ...``) so a concurrent transition cannot be
    clobbered — the call returns ``None`` (no row updated) in that race.

    Parameters
    ----------
    schema:
        The butler schema holding the proposal (its ``db_butler``).
    proposal_id:
        The proposal's UUID.
    status:
        The target status (``'accepted'`` or ``'dismissed'``).
    accepted_event_id:
        The created butler-event id to record (accept only); ``None`` for
        dismiss.
    only_if_status:
        When set, the update only applies if the row is currently in this
        status (optimistic guard against concurrent transitions).

    Returns
    -------
    CalendarProposalRow | None
        The updated row, or ``None`` when no row matched the (guarded) filter.
    """
    conditions = ["id = $1"]
    args: list[Any] = [proposal_id, status, accepted_event_id]
    idx = 4
    if only_if_status is not None:
        conditions.append(f"status = ${idx}")
        args.append(only_if_status)
        idx += 1

    where = " AND ".join(conditions)
    sql = f"""
        UPDATE calendar_event_proposals
        SET status = $2,
            accepted_event_id = $3,
            updated_at = now()
        WHERE {where}
        RETURNING {PROPOSAL_RETURNING_COLUMNS}
    """

    results, _failed = await db.fan_out_with_status(sql, tuple(args), butler_names=[schema])
    for _butler_name, raw_rows in results.items():
        for row in raw_rows:
            return row_to_proposal(row, db_butler=schema)
    return None


#: The butlers that contribute overlay envelopes. Mirrors ``_SPECIALIST_SCHEMAS`` in migration
#: core_387 (the view's UNION terms, widened from core_140): a new contributor must change both.
OVERLAY_CONTRIBUTORS: tuple[str, ...] = (
    "education",
    "finance",
    "health",
    "relationship",
    "travel",
)
#: Cadence assumed for an envelope that does not state one.
_DEFAULT_OVERLAY_CADENCE_SECONDS = 24 * 60 * 60
#: An envelope older than this many cadences is stale.
_STALE_AFTER_CADENCES = 2


def compute_overlay_freshness(
    overlays: Sequence[CalendarOverlayRow], *, available: bool, now: datetime
) -> list[dict[str, Any]]:
    """Per contributing butler: ``ok``, ``stale``, ``partial``, ``missing`` or ``failed``. Pure.

    ``failed`` for every contributor when the view could not be read (nothing is known, so nothing
    is current). Otherwise the newest ``generated_at`` of a butler's envelopes decides: older than
    twice its cadence is ``stale``, and an envelope that carries no ``generated_at`` (written before
    the stamp) is ``stale`` with no time. A contributor with no envelope at all is ``missing``.
    """
    if not available:
        return [{"butler": b, "state": "failed"} for b in OVERLAY_CONTRIBUTORS]
    newest: dict[str, tuple[datetime | None, int, bool]] = {}
    for row in overlays:
        if row.butler is None:
            continue
        value = row.value if isinstance(row.value, Mapping) else {}
        stamp = value.get("generated_at")
        parsed: datetime | None = None
        if isinstance(stamp, str):
            try:
                parsed = datetime.fromisoformat(stamp)
            except ValueError:
                parsed = None
        if parsed is not None and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        cadence = value.get("cadence_seconds")
        seconds = (
            cadence
            if isinstance(cadence, int) and cadence > 0
            else _DEFAULT_OVERLAY_CADENCE_SECONDS
        )
        partial = value.get("complete") is False
        seen = newest.get(row.butler)
        if seen is None or (parsed is not None and (seen[0] is None or parsed > seen[0])):
            newest[row.butler] = (parsed, seconds, partial)
    out: list[dict[str, Any]] = []
    for butler in sorted(set(OVERLAY_CONTRIBUTORS) | set(newest)):
        if butler not in newest:
            out.append({"butler": butler, "state": "missing"})
            continue
        generated_at, seconds, partial = newest[butler]
        if generated_at is None:
            out.append({"butler": butler, "state": "stale"})
            continue
        stale_since = generated_at + timedelta(seconds=seconds * _STALE_AFTER_CADENCES)
        if now > stale_since:
            out.append(
                {
                    "butler": butler,
                    "state": "stale",
                    "generated_at": generated_at,
                    "stale_since": stale_since,
                }
            )
        else:
            out.append(
                {
                    "butler": butler,
                    "state": "partial" if partial else "ok",
                    "generated_at": generated_at,
                }
            )
    return out


async def query_calendar_overlays(
    db: DatabaseManager,
    *,
    butlers: list[str] | None = None,
) -> list[CalendarOverlayRow]:
    """Overlay rows only; see :func:`scan_calendar_overlays` for the degraded flag."""
    return (await scan_calendar_overlays(db, butlers=butlers))[0]


async def scan_calendar_overlays(
    db: DatabaseManager,
    *,
    butlers: list[str] | None = None,
) -> tuple[list[CalendarOverlayRow], bool]:
    """Read precomputed overlay contributions from ``calendar.v_overlay_contributions``.

    Backs the overlays lane (``GET /api/calendar/workspace?view=overlays``). The
    view is a **single** cross-schema UNION object living in the ``calendar``
    schema (migration ``core_140``), so — unlike the per-schema proposals/event
    reads — it is queried through exactly **one** butler pool rather than fanned
    out across every calendar schema (fanning out would return the same view
    rows once per schema, duplicating every overlay).  The chosen reader is the
    first calendar-enabled butler (deterministic), whose pool can ``SELECT`` the
    fully-qualified view.

    **Fail-open contract.** This read MUST NOT raise. A missing view
    (pre-migration), a missing contributing specialist ``state`` table, or any
    query failure degrades to an empty list (logged at WARNING). The caller maps
    an empty list to ``has_domain_context=false`` and never an HTTP 500.

    Parameters
    ----------
    db:
        The :class:`~butlers.api.db.DatabaseManager` instance.
    butlers:
        Optional explicit reader-schema override (primarily for tests). When
        omitted, the calendar-enabled butlers are used.

    Returns
    -------
    list[CalendarOverlayRow]
        Flat list of overlay-contribution envelope rows, or ``[]`` on any
        failure (fail-open).
    """
    candidates = butlers or db.butlers_with_module("calendar") or db.butler_names
    if not candidates:
        # No reader exists, so nothing could be read: unavailable, not "no context".
        return [], False
    # Read the shared view through a single deterministic pool — never fan out.
    target = sorted(candidates)[0]

    sql = "SELECT butler, key, value FROM calendar.v_overlay_contributions"
    try:
        results, failed = await db.fan_out_with_status(
            sql, (), butler_names=[target], deadline_seconds=SCHEMA_READ_DEADLINE_SECONDS
        )
    except Exception:
        logger.warning(
            "scan_calendar_overlays read failed; returning empty (degraded)",
            exc_info=True,
        )
        return [], False

    rows: list[CalendarOverlayRow] = []
    for _butler, raw_rows in results.items():
        for row in raw_rows:
            rows.append(
                CalendarOverlayRow(
                    butler=row["butler"],
                    key=row["key"],
                    value=row["value"],
                )
            )
    return rows, not failed


async def query_calendar_prep(
    db: DatabaseManager,
    *,
    event_id: UUID,
    butlers: list[str] | None = None,
) -> list[CalendarPrepRow]:
    """Read precomputed prep contributions for one event from ``calendar.v_prep_contributions``.

    Backs the meeting-prep rail (``GET /api/calendar/workspace/prep/{event_id}``).
    Like :func:`query_calendar_overlays`, the view is a **single** cross-schema
    UNION object in the ``calendar`` schema (migration ``core_142``), so it is
    queried through exactly **one** deterministic butler pool rather than fanned
    out across every calendar schema (fanning out would return the same view
    rows once per schema, duplicating every contribution).

    The query filters to the single ``calendar/prep/<event_id>`` key so the read
    is bounded to the requested event — it does NOT scan the whole view and does
    NOT touch ``relationship.*`` / ``health.*`` directly.

    **Fail-open contract.** This read MUST NOT raise. A missing view
    (pre-migration), a missing contributing specialist ``state`` table, or any
    query failure degrades to an empty list (logged at WARNING). The caller maps
    an empty list to a structured empty prep payload and never an HTTP 500.

    Returns
    -------
    list[CalendarPrepRow]
        Prep-contribution envelope rows for the event (one per contributing
        specialist), or ``[]`` on any failure (fail-open).
    """
    candidates = butlers or db.butlers_with_module("calendar") or db.butler_names
    if not candidates:
        return []
    # Read the shared view through a single deterministic pool — never fan out.
    target = sorted(candidates)[0]

    key = f"calendar/prep/{event_id}"
    sql = "SELECT butler, key, value FROM calendar.v_prep_contributions WHERE key = $1"
    try:
        results, _failed = await db.fan_out_with_status(sql, (key,), butler_names=[target])
    except Exception:
        logger.warning(
            "query_calendar_prep read failed; returning empty (fail-open)",
            exc_info=True,
        )
        return []

    rows: list[CalendarPrepRow] = []
    for _butler, raw_rows in results.items():
        for row in raw_rows:
            rows.append(
                CalendarPrepRow(
                    butler=row["butler"],
                    key=row["key"],
                    value=row["value"],
                )
            )
    return rows


def _build_search_sql(
    *,
    butlers: list[str] | None,
    sources: list[str] | None,
    with_similarity: bool,
) -> str:
    """Build the fan-out search SQL for one schema.

    ``$1`` is the (already-stripped) free-text query, ``$2`` is the lane.
    Optional ``butlers`` / ``sources`` filters and the trailing ``LIMIT`` bind
    to subsequent positional params; the param positions are **identical** for
    the trigram and ``ILIKE`` variants so the same args tuple drives both — the
    only difference is the rank expression and ordering, which depend on the
    ``pg_trgm`` ``similarity()`` function being available.

    Matching is always done with ``ILIKE '%q%'`` (index-accelerated by the GIN
    trigram index when present, a plain seq-scan otherwise), so the ``ILIKE``
    fallback does not require the extension at all.
    """
    # $1 = query, $2 = lane.  ILIKE substring match across all three columns.
    conditions: list[str] = [
        "s.lane = $2",
        (
            "(e.title ILIKE '%' || $1 || '%'"
            " OR e.description ILIKE '%' || $1 || '%'"
            " OR e.location ILIKE '%' || $1 || '%')"
        ),
        "COALESCE(i.status, e.status) != 'cancelled'",
    ]
    idx = 3
    if butlers:
        conditions.append(
            f"COALESCE(s.butler_name, e.metadata->>'butler_name', '') = ANY(${idx}::text[])"
        )
        idx += 1
    if sources:
        conditions.append(f"s.source_key = ANY(${idx}::text[])")
        idx += 1
    limit_idx = idx

    if with_similarity:
        rank_expr = (
            "GREATEST("
            "similarity(e.title, $1),"
            " similarity(COALESCE(e.description, ''), $1),"
            " similarity(COALESCE(e.location, ''), $1)"
            ")"
        )
        order_by = "search_rank DESC, i.starts_at ASC, i.id ASC"
    else:
        rank_expr = "0.0"
        order_by = "i.starts_at ASC, i.id ASC"

    where = " AND ".join(conditions)
    return f"""
        -- quarantine-exempt: owner-facing dashboard search; no prompt
        SELECT {WORKSPACE_COLUMNS}, {rank_expr} AS search_rank
        FROM calendar_event_instances AS i
        JOIN calendar_events AS e ON e.id = i.event_id
        JOIN calendar_sources AS s ON s.id = i.source_id
        LEFT JOIN LATERAL (
            SELECT cursor_name, last_synced_at, last_success_at, last_error_at, last_error,
                   full_sync_required, updated_at
            FROM calendar_sync_cursors
            WHERE source_id = s.id
            ORDER BY updated_at DESC
            LIMIT 1
        ) AS c ON TRUE
        WHERE {where}
        ORDER BY {order_by}
        LIMIT ${limit_idx}
    """


def _search_rank(row: asyncpg.Record) -> float:
    """Read the computed ``search_rank`` from a search result row (0.0 fallback)."""
    try:
        value = row["search_rank"]
    except (KeyError, IndexError, TypeError):
        return 0.0
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


async def query_calendar_event_search(
    db: DatabaseManager,
    *,
    q: str,
    view: str,
    butlers: list[str] | None = None,
    sources: list[str] | None = None,
    limit: int = 50,
) -> CalendarSearchResults:
    """Fan-out full-text search over the ``calendar_events`` projection.

    Matches a free-text query ``q`` against event ``title``, ``description``,
    and ``location`` across all calendar-enabled butler schemas (or the
    ``butlers`` subset), honoring the ``view`` lane and optional ``sources``
    scoping — the same semantics as the workspace read.  Each hit carries the
    matching event instance's date(s) so callers can group by day and jump-to.

    Ranking & degradation
    ----------------------
    Results are ranked by trigram ``similarity()`` (highest first), then by
    ``(starts_at, id)``.  The search is **fail-open**: a per-schema trigram
    query failure (e.g. the ``pg_trgm`` extension or GIN index is absent in that
    schema) is caught and retried with an ``ILIKE``-only fallback; if even that
    fails the schema is skipped.  Schemas where the index is present still
    return their ranked matches.  A missing/blank ``q`` returns ``[]`` (the whole
    projection is never returned).

    Parameters
    ----------
    db:
        The :class:`~butlers.api.db.DatabaseManager` instance.
    q:
        Free-text query.  Leading/trailing whitespace is stripped; blank → ``[]``.
    view:
        Lane filter (``'user'`` or ``'butler'``).
    butlers:
        If provided, restrict to these butler schemas.
    sources:
        If provided, restrict to sources with these ``source_key`` values.
    limit:
        Maximum number of matches to return (applied per-schema in SQL and
        globally after the cross-schema merge + rank sort).

    Returns
    -------
    CalendarSearchResults
        Ranked matches (highest trigram relevance first), capped at ``limit``,
        plus an ``available`` flag that is ``False`` only when every targeted
        schema failed to respond (fail-open degraded signal).
    """
    query = (q or "").strip()
    if not query:
        return CalendarSearchResults(matches=[])

    query_targets: list[str] | None
    if butlers:
        query_targets = sorted(set(butlers))
    else:
        query_targets = db.butlers_with_module("calendar")
    if not query_targets:
        return CalendarSearchResults(matches=[])

    trgm_sql = _build_search_sql(butlers=butlers, sources=sources, with_similarity=True)
    ilike_sql = _build_search_sql(butlers=butlers, sources=sources, with_similarity=False)

    args: list[Any] = [query, view]
    if butlers:
        args.append(sorted(set(butlers)))
    if sources:
        args.append(sources)
    args.append(limit)
    bind = tuple(args)

    async def _search_one(name: str) -> tuple[str, list[CalendarSearchMatch], bool]:
        try:
            pool = db.pool(name)
        except Exception:
            logger.warning("calendar search: no pool for butler %s; skipping", name, exc_info=True)
            return (name, [], False)
        try:
            rows = await pool.fetch(trgm_sql, *bind)
        except Exception:
            # Fail-open: pg_trgm / the GIN index is unavailable in this schema.
            logger.warning(
                "calendar search: trigram query failed for %s; falling back to ILIKE",
                name,
                exc_info=True,
            )
            try:
                rows = await pool.fetch(ilike_sql, *bind)
            except Exception:
                logger.warning(
                    "calendar search: ILIKE fallback failed for %s; skipping", name, exc_info=True
                )
                return (name, [], False)
        matches = [
            CalendarSearchMatch(
                row=row_to_workspace(row, db_butler=name),
                rank=_search_rank(row),
                db_butler=name,
            )
            for row in rows
        ]
        return (name, matches, True)

    results = await asyncio.gather(*[_search_one(n) for n in query_targets])

    merged: list[CalendarSearchMatch] = []
    any_ok = False
    for _name, matches, ok in results:
        any_ok = any_ok or ok
        merged.extend(matches)

    merged.sort(key=lambda m: (-m.rank, m.row.instance_starts_at, str(m.row.instance_id)))
    # Degraded only when EVERY targeted schema failed to respond; a partial
    # failure still returns whatever matched with ``available=True``.
    return CalendarSearchResults(matches=merged[:limit], available=any_ok)


# ---------------------------------------------------------------------------
# Dedup rules + keep-separate override store (bu-tjo2m1)
# ---------------------------------------------------------------------------


@dataclass
class CalendarDedupRules:
    """The active cross-source dedup rules (workspace-global singleton)."""

    match_strategy: str = DEDUP_DEFAULT_STRATEGY
    noisy_threshold: int = DEDUP_DEFAULT_NOISY_THRESHOLD


def _dedup_pool(db: DatabaseManager) -> asyncpg.Pool | None:
    """Pick the deterministic butler pool used for the workspace-global dedup tables.

    The rules/overrides live in ``public`` and govern the cross-schema merge, so a
    single reader/writer pool is correct (fanning out would touch the same
    ``public`` rows once per schema).  The chosen pool is the first
    calendar-enabled butler (deterministic), falling back to any butler.  Returns
    ``None`` when no pool is available (fail-open at the callers).
    """
    candidates = db.butlers_with_module("calendar") or db.butler_names
    if not candidates:
        return None
    try:
        return db.pool(sorted(candidates)[0])
    except Exception:
        logger.warning("dedup store: no pool available; degrading", exc_info=True)
        return None


async def load_dedup_rules(db: DatabaseManager) -> CalendarDedupRules:
    """Load the active dedup rules, fail-open to defaults.

    A missing ``public.calendar_dedup_rules`` table (pre-migration), an empty
    table (never configured), or any query failure degrades to the defaults
    (``balanced`` strategy, threshold ``2``) rather than raising.
    """
    rules, _read = await _read_dedup_rules(db)
    return rules


async def _read_declared_hours(db: DatabaseManager) -> tuple[SchedulingPreferences | None, bool]:
    """The owner's declared meeting hours and whether the store was actually read.

    No row is a genuine read (nothing declared, nothing to flag); no pool, a failed query or a
    row that cannot be parsed is not.
    """
    pool = _dedup_pool(db)
    if pool is None:
        return None, False
    try:
        return await load_scheduling_preferences(pool), True
    except Exception:
        logger.warning("declared meeting hours unreadable; none are checked", exc_info=True)
        return None, False


async def _read_dedup_rules(db: DatabaseManager) -> tuple[CalendarDedupRules, bool]:
    """:func:`load_dedup_rules` plus whether the store was actually read.

    An empty table is a genuine read (never configured); no pool or a failed
    query is not.
    """
    pool = _dedup_pool(db)
    if pool is None:
        return CalendarDedupRules(), False
    try:
        row = await pool.fetchrow(
            f"SELECT match_strategy, noisy_threshold FROM {_DEDUP_RULES_TABLE} WHERE id = TRUE"
        )
    except Exception:
        logger.warning("load_dedup_rules failed; returning defaults (fail-open)", exc_info=True)
        return CalendarDedupRules(), False
    if row is None:
        return CalendarDedupRules(), True
    strategy = row["match_strategy"]
    if strategy not in DEDUP_STRATEGIES:
        strategy = DEDUP_DEFAULT_STRATEGY
    rules = CalendarDedupRules(match_strategy=strategy, noisy_threshold=int(row["noisy_threshold"]))
    return rules, True


async def load_keep_separate_keys(db: DatabaseManager) -> set[str]:
    """Load the set of cluster keys the user pinned as keep-separate, fail-open.

    A missing ``public.calendar_dedup_overrides`` table or any query failure
    degrades to an empty set (no overrides) rather than raising.
    """
    keys, _read = await _read_keep_separate_keys(db)
    return keys


async def _read_keep_separate_keys(db: DatabaseManager) -> tuple[set[str], bool]:
    """:func:`load_keep_separate_keys` plus whether the store was actually read."""
    pool = _dedup_pool(db)
    if pool is None:
        return set(), False
    try:
        rows = await pool.fetch(f"SELECT cluster_key FROM {_DEDUP_OVERRIDES_TABLE}")
    except Exception:
        logger.warning("load_keep_separate_keys failed; returning empty (fail-open)", exc_info=True)
        return set(), False
    return {row["cluster_key"] for row in rows}, True


_ACK_TABLE = "public.calendar_conflict_acknowledgements"


async def load_conflict_acknowledgements(db: DatabaseManager) -> dict[str, tuple[str, str]]:
    """``{pair_id: (issue_digest, state_digest)}`` of kept overlaps, fail-open (empty)."""
    pool = _dedup_pool(db)
    if pool is None:
        return {}
    try:
        rows = await pool.fetch(f"SELECT pair_id, issue_digest, state_digest FROM {_ACK_TABLE}")
    except Exception:
        logger.warning("load_conflict_acknowledgements failed; none suppressed", exc_info=True)
        return {}
    return {
        str(row["pair_id"]): (str(row["issue_digest"]), str(row["state_digest"])) for row in rows
    }


async def record_conflict_acknowledgement(
    db: DatabaseManager, *, pair_id: str, issue_digest: str, state_digest: str, option_id: str
) -> bool:
    """Persist "keep both" for one overlap. Returns False when no store is reachable."""
    pool = _dedup_pool(db)
    if pool is None:
        return False
    await pool.execute(
        f"""
        INSERT INTO {_ACK_TABLE} (pair_id, issue_digest, state_digest, option_id)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (pair_id) DO UPDATE
        SET issue_digest = EXCLUDED.issue_digest, state_digest = EXCLUDED.state_digest,
            option_id = EXCLUDED.option_id,
            acknowledged_at = now()
        """,
        pair_id,
        issue_digest,
        state_digest,
        option_id,
    )
    return True


async def query_scheduler_mirror_counts(
    db: DatabaseManager, *, butlers: list[str] | None = None
) -> dict[str, tuple[int, int]]:
    """Per-butler ``(failed, retiring)`` counts of scheduled-task calendar mirrors (bu-5ii4gj.4).

    A mirror row that could not be created, updated or deleted on the provider is retried by its
    butler; the dashboard shows the internal scheduler source as failed while any is outstanding.
    A butler whose read fails, or whose schema lacks the columns, is left out (no claim either
    way) rather than reported as clean.
    """
    targets = butlers or db.butlers_with_module("calendar")
    if not targets:
        return {}
    sql = (
        "SELECT count(*) FILTER (WHERE mirror_state = 'failed') AS failed, "
        "count(*) FILTER (WHERE mirror_state = 'retiring') AS retiring "
        "FROM scheduled_tasks"
    )
    try:
        results, _failed = await db.fan_out_with_status(sql, (), butler_names=list(targets))
    except Exception:
        logger.warning("query_scheduler_mirror_counts read failed", exc_info=True)
        return {}
    counts: dict[str, tuple[int, int]] = {}
    for butler, raw_rows in results.items():
        for row in raw_rows:
            counts[butler] = (int(row["failed"] or 0), int(row["retiring"] or 0))
    return counts
