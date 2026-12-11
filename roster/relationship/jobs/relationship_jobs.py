"""Scheduled job handlers for the Relationship butler.

Each job handler:
- Takes db_pool: asyncpg.Pool as first parameter
- Returns a dict with a summary of work done
- Uses the relationship schema tables (contacts, important_dates, facts, etc.)
- Is a no-op (returns early with zeros) when no matching data exists
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import asyncpg

from butlers.core.approvals_hooks import park_pending_action
from butlers.core.state import state_get, state_set
from butlers.core.temporal.calendar_provenance import is_owner_attending
from butlers.core.temporal.calendar_source_roles import asserts_owner_time
from butlers.core.tool_call_capture import (
    get_current_approval_push_runtime,
    get_current_runtime_session_id,
)
from butlers.identity import resolve_contacts_by_channel_bulk
from butlers.modules.approvals.command_contracts import MEMORY_RECLASSIFY_COMMAND
from butlers.modules.approvals.park import park_prepared_action
from butlers.modules.calendar.participants import (
    EncounterCandidates,
    read_encounter_candidates,
)

logger = logging.getLogger(__name__)


async def run_loan_cost_claim_backfill(db_pool: asyncpg.Pool) -> dict[str, int]:
    """Repair missing loan projections; idempotence makes scheduled retries safe."""
    from butlers.tools.relationship.loans import backfill_loan_cost_claims

    return await backfill_loan_cost_claims(db_pool)


# Every pending_actions row these curation jobs park belongs to the
# relationship butler -- they only ever run inside this daemon (bu-g27ib).
_ORIGIN_BUTLER = "relationship"

# ---------------------------------------------------------------------------
# Memory curation constants
# ---------------------------------------------------------------------------

# State key for recording the last backfill run timestamp (observability only;
# the backfill is idempotent so re-running is safe even without the checkpoint).
_CURATION_STATE_KEY = "memory_curation.last_backfill_at"

# Alias predicate names (underscore / legacy forms) that relationship_assert_fact
# already normalises via its internal _PREDICATE_ALIAS_MAP.  We include them here
# so that prose facts stored with the legacy name are also picked up by the sweep.
_ALIAS_PREDICATES: frozenset[str] = frozenset(
    {
        "works_at",
        "friend_of",
        "child_of",
        "parent_of",
        "colleague_of",
        "family_of",
        "partner_of",
        "member_of",
        "sibling_of",
        "married_to",
        "managed_by",
        "manages_property",
        "participant_of",
        "invited_by",
        "rental_agent",
        "rental_location",
    }
)

# Canonical relational predicates registered in entity_predicate_registry.
_DIRECT_RELATIONAL_PREDICATES: frozenset[str] = frozenset(
    {
        "partner-of",
        "child-of",
        "parent-of",
        "family-of",
        "friend-of",
        "colleague-of",
        "knows",
        "works-at",
        "member-of",
        "managed-by",
        "manages-property",
        "participant-of",
        "invited-by",
        "rental-agent",
        "rental-location",
    }
)

# All predicates (direct + alias) that can be passed directly to
# relationship_assert_fact without any content analysis.  The writer normalises
# aliases itself, so we just forward them.
_DIRECT_OR_ALIAS_PREDICATES: frozenset[str] = _DIRECT_RELATIONAL_PREDICATES | _ALIAS_PREDICATES

# Prose predicates that carry relational meaning in their *content* text.
# These require keyword analysis to determine the target edge predicate.
_PROSE_PREDICATE_SET: frozenset[str] = frozenset(
    {
        "living_arrangement",
        "relationship_status",
        "relationship_type",
        "family_relationship",
    }
)

# Keyword sets for content analysis — matched case-insensitively.
_PARTNER_KEYWORDS: frozenset[str] = frozenset(
    {
        "partner",
        "cohabit",
        "spouse",
        "married",
        "wife",
        "husband",
        "boyfriend",
        "girlfriend",
        "dating",
        "fiancé",
        "fiancée",
        "fiance",
        "engaged",
    }
)
_PARENT_KEYWORDS: frozenset[str] = frozenset(
    {
        "mother",
        "mom",
        "mum",
        "mummy",
        "mommy",
        "father",
        "dad",
        "daddy",
        "papa",
        "parent",
        "parents",
    }
)
_CHILD_KEYWORDS: frozenset[str] = frozenset(
    {
        "son",
        "daughter",
        "child",
        "kid",
    }
)
_SIBLING_KEYWORDS: frozenset[str] = frozenset(
    {
        "sibling",
        "sister",
        "brother",
    }
)


def _infer_predicate_from_prose(predicate: str, content: str) -> tuple[str, float] | None:
    """Infer a registry predicate from a prose fact predicate + content.

    Returns ``(registry_predicate, confidence)`` or ``None`` if no safe mapping
    can be determined.

    Confidence is set conservatively:
    - ``partner-of``: 0.9 — explicit partner/cohabiting content (NOT a kinship
      predicate, so the family confidence gate does not apply).
    - Kinship predicates (``parent-of``, ``child-of``, ``family-of``): 0.7 —
      deliberately below the 0.8 family-gate threshold so they are always routed
      to ``pending_approval`` for owner review before any hard edge is written.
    """
    content_lower = content.lower()

    if predicate in ("living_arrangement", "relationship_status", "relationship_type"):
        for kw in _PARTNER_KEYWORDS:
            if kw in content_lower:
                return ("partner-of", 0.9)
        return None  # Cannot safely determine the edge type without more context

    if predicate == "family_relationship":
        # Parent keywords — the subject is likely the *child* (child-of the object).
        for kw in _PARENT_KEYWORDS:
            if kw in content_lower:
                # Low confidence: the directionality may be wrong; route to review.
                return ("child-of", 0.7)
        # Child keywords — the subject is likely the *parent* (parent-of the object).
        for kw in _CHILD_KEYWORDS:
            if kw in content_lower:
                return ("parent-of", 0.7)
        # Sibling keywords — undirected family relationship.
        for kw in _SIBLING_KEYWORDS:
            if kw in content_lower:
                return ("family-of", 0.7)
        # Generic family relationship — undirected, conservative confidence.
        return ("family-of", 0.7)

    return None


# ---------------------------------------------------------------------------
# Upcoming date insight constants
# ---------------------------------------------------------------------------

_DATE_WINDOW_DAYS = 7  # Scan window for upcoming birthdays/anniversaries

_DATE_CRITICAL_DAYS = 1  # <= 1 day → priority 95
_DATE_URGENT_DAYS = 3  # <= 3 days → priority 80
# anything within 7 days → priority 70

_DATE_PRIORITY_CRITICAL = 95
_DATE_PRIORITY_URGENT = 80
_DATE_PRIORITY_INFO = 70

_DATE_COOLDOWN_CRITICAL = 1
_DATE_COOLDOWN_URGENT = 3
_DATE_COOLDOWN_INFO = 7

# ---------------------------------------------------------------------------
# Stale contact insight constants
# ---------------------------------------------------------------------------

_STALE_PRIORITY_SEVERE = 45  # overdue by > 2x cadence
_STALE_PRIORITY_MODERATE = 35  # overdue by 1–2x cadence
_STALE_EXPIRES_DAYS = 7  # expires 7 days from generation

# ---------------------------------------------------------------------------
# Pending gift insight constants
# ---------------------------------------------------------------------------

_GIFT_WINDOW_DAYS = 14  # Look for upcoming dates within 14 days
_GIFT_PRIORITY = 60
_GIFT_STATUSES = ("idea", "purchased")

# ---------------------------------------------------------------------------
# Interaction milestone insight constants
# ---------------------------------------------------------------------------

_MILESTONE_PRIORITY = 30
_MILESTONE_COOLDOWN_DAYS = 30
_MILESTONE_EXPIRES_DAYS = 7
_MILESTONE_COUNTS = (10, 25, 50, 100, 250, 500)


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _parse_date_from_db(value: Any) -> date | None:
    """Parse a date value that may be a date, datetime, or ISO string."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# Main insight scan job
# ---------------------------------------------------------------------------


async def run_insight_scan(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Generate proactive insight candidates for the relationship domain.

    Covers four categories:
    1. Upcoming dates   — birthdays/anniversaries in the next 7 days
    2. Stale contacts   — overdue contacts by tier-aware cadence
    3. Pending gifts    — gifts (idea/purchased) for contacts with upcoming dates
    4. Interaction milestones — notable interaction count/anniversary events

    Each candidate is submitted via ``propose_insight_candidate()`` from the
    shared insight broker.  If the broker returns ``{"status": "filtered"}``
    (verbosity=off), no further candidates in that category are submitted and
    the job exits early.

    Every category reads only ``posture = 'active'`` people: nobody the owner
    marked memorial, quiet or no_contact is ever the subject of an insight, and a
    failed posture read fails the scan instead of defaulting to active.

    Args:
        db_pool: Database connection pool.

    Returns:
        Dictionary with keys: candidates_proposed, candidates_accepted,
        candidates_filtered, candidates_errored, early_exit.
    """
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info("Running relationship insight scan job")

    now_utc = datetime.now(UTC)
    today = now_utc.date()

    stats: dict[str, Any] = {
        "candidates_proposed": 0,
        "candidates_accepted": 0,
        "candidates_filtered": 0,
        "candidates_errored": 0,
        "early_exit": False,
    }

    async def _submit(
        *,
        priority: int,
        category: str,
        dedup_key: str,
        message: str,
        expires_at: datetime,
        cooldown_days: int | None = None,
        metadata: dict[str, Any] | None = None,
        prepared_action_id: uuid.UUID | None = None,
    ) -> bool:
        """Submit one candidate; return False if verbosity=off (early-exit signal)."""
        stats["candidates_proposed"] += 1
        result = await propose_insight_candidate(
            db_pool,
            origin_butler="relationship",
            priority=priority,
            category=category,
            dedup_key=dedup_key,
            message=message,
            expires_at=expires_at,
            cooldown_days=cooldown_days,
            metadata=metadata,
            prepared_action_id=prepared_action_id,
        )
        status = result.get("status", "error")
        if status == "accepted":
            stats["candidates_accepted"] += 1
        elif status == "filtered":
            stats["candidates_filtered"] += 1
            reason = result.get("reason", "")
            if "verbosity is off" in reason:
                return False  # signal early exit
        else:
            stats["candidates_errored"] += 1
            logger.warning(
                "Relationship insight scan: propose_insight_candidate error: %s",
                result.get("reason", "unknown"),
            )
        return True  # continue submitting

    # -----------------------------------------------------------------------
    # 1. Upcoming date insights (birthdays/anniversaries within 7 days)
    # -----------------------------------------------------------------------
    window_end = today + timedelta(days=_DATE_WINDOW_DAYS)

    date_rows = await db_pool.fetch(
        """
        SELECT
            d.id         AS date_id,
            d.contact_id,
            d.label,
            d.month,
            d.day,
            COALESCE(e.canonical_name, 'Unknown') AS contact_name,
            cem.entity_id
        FROM important_dates d
        JOIN contact_entity_map cem ON cem.contact_id = d.contact_id
        JOIN public.entities e ON e.id = cem.entity_id
        WHERE e.listed = true
          AND e.posture = 'active'
        ORDER BY d.month, d.day
        """
    )

    for row in date_rows:
        label = (row["label"] or "").lower()
        month = row["month"]
        day = row["day"]
        contact_name = row["contact_name"]
        contact_id = row["contact_id"]
        entity_id = row["entity_id"]

        # Try current year first, then next year for date wrapping
        upcoming_date: date | None = None
        for try_year in [today.year, today.year + 1]:
            try:
                candidate = date(try_year, month, day)
                if today <= candidate <= window_end:
                    upcoming_date = candidate
                    break
            except ValueError:
                # Invalid date (e.g., Feb 29 in non-leap year)
                continue

        if upcoming_date is None:
            continue

        days_until = (upcoming_date - today).days

        if days_until <= _DATE_CRITICAL_DAYS:
            priority = _DATE_PRIORITY_CRITICAL
            cooldown = _DATE_COOLDOWN_CRITICAL
        elif days_until <= _DATE_URGENT_DAYS:
            priority = _DATE_PRIORITY_URGENT
            cooldown = _DATE_COOLDOWN_URGENT
        else:
            priority = _DATE_PRIORITY_INFO
            cooldown = _DATE_COOLDOWN_INFO

        # Determine category (birthday vs anniversary vs other)
        # Dedup key uses shared namespace per spec for cross-butler dedup
        if "birthday" in label or "birth" in label:
            category = "birthday"
            entity_key = str(entity_id) if entity_id else str(contact_id)
            dedup_key = f"birthday:{entity_key}:{upcoming_date.year}"
            message = f"{contact_name}'s birthday is " + (
                "today!" if days_until == 0 else f"in {days_until} day(s)."
            )
        elif "anniversary" in label:
            category = "anniversary"
            entity_key = str(entity_id) if entity_id else str(contact_id)
            dedup_key = f"anniversary:{entity_key}:{upcoming_date.year}"
            message = f"{contact_name}'s anniversary ({label}) is " + (
                "today!" if days_until == 0 else f"in {days_until} day(s)."
            )
        else:
            category = "upcoming-date"
            entity_key = str(entity_id) if entity_id else str(contact_id)
            dedup_key = f"relationship:upcoming-date:{entity_key}:{upcoming_date.isoformat()}"
            message = f"{contact_name} has an upcoming date ({label}) " + (
                "today!" if days_until == 0 else f"in {days_until} day(s)."
            )

        expires_at = datetime(
            upcoming_date.year, upcoming_date.month, upcoming_date.day, tzinfo=UTC
        )
        # expires_at must be in the future; if the date is today add a day buffer
        if expires_at <= now_utc:
            expires_at = now_utc + timedelta(hours=12)

        should_continue = await _submit(
            priority=priority,
            category=category,
            dedup_key=dedup_key,
            message=message,
            expires_at=expires_at,
            cooldown_days=cooldown,
            metadata={
                "entity_id": str(entity_id),
                "event_date": upcoming_date.isoformat(),
            },
        )
        if not should_continue:
            logger.info(
                "Relationship insight scan: verbosity=off, exiting early after upcoming-dates"
            )
            stats["early_exit"] = True
            return stats

    # -----------------------------------------------------------------------
    # 2. Stale contact insights (tier-aware cadence)
    # -----------------------------------------------------------------------
    from butlers.tools.relationship.dunbar import (
        TIER_CADENCES,
        _fetch_overrides,
        compute_dunbar_scores,
        get_tier_ranking,
    )
    from butlers.tools.relationship.stale_contacts import evaluate_stale_contact_signal

    # Build dunbar tier map for entity-linked contacts (for tier-based cadences)
    all_scores = await compute_dunbar_scores(db_pool)
    overrides = await _fetch_overrides(db_pool)
    tier_ranking = get_tier_ranking(all_scores, overrides)
    dunbar_by_entity: dict = {entry["entity_id"]: entry for entry in tier_ranking}

    # Query all identified, listed, active contacts with interaction info.
    # Explicitly exclude unidentified/placeholder entities (e.g. "Unknown WhatsApp sender <uuid>")
    # as well as merged or soft-deleted entities so they never generate check-in reminders
    # or prepared reach-out approval cards.
    stale_rows = await db_pool.fetch(
        """
        SELECT
            cem.contact_id AS id,
            cem.entity_id,
            e.stay_in_touch_days,
            COALESCE(e.canonical_name, 'Unknown') AS contact_name,
            MAX(f.valid_at) AS last_interaction_at,
            CASE
                WHEN MAX(f.valid_at) IS NULL THEN NULL
                ELSE EXTRACT(EPOCH FROM (now() - MAX(f.valid_at))) / 86400.0
            END AS days_since_last
        FROM contact_entity_map cem
        JOIN public.entities e ON e.id = cem.entity_id
        LEFT JOIN facts f
            ON f.entity_id = cem.entity_id
           AND f.predicate LIKE 'interaction_%'
           AND f.scope = 'relationship'
           AND f.validity = 'active'
        WHERE e.listed = true
          AND e.posture = 'active'
          AND COALESCE(e.metadata->>'unidentified', 'false') <> 'true'
          AND e.metadata->>'merged_into' IS NULL
          AND e.metadata->>'deleted_at' IS NULL
          AND COALESCE(e.canonical_name, '') !~* '^(unknown|unidentified)\\b'
        GROUP BY cem.contact_id, cem.entity_id, e.stay_in_touch_days, e.canonical_name
        ORDER BY e.canonical_name
        """
    )

    # Compute year-week for dedup key granularity
    iso_year, iso_week, _ = today.isocalendar()
    year_week = f"{iso_year}-W{iso_week:02d}"
    stale_expires_at = now_utc + timedelta(days=_STALE_EXPIRES_DAYS)

    for row in stale_rows:
        contact_id = row["id"]
        entity_id = row["entity_id"]
        stay_in_touch = row["stay_in_touch_days"]
        contact_name = row["contact_name"]

        # Defensive guard for mock-pool tests and placeholder names without metadata flags.
        lowered_name = (contact_name or "").strip().lower()
        if (
            not lowered_name
            or lowered_name == "unknown"
            or lowered_name.startswith("unknown ")
            or lowered_name.startswith("unidentified ")
            or lowered_name == "unidentified"
        ):
            continue

        # Determine effective cadence:
        # 1. Explicit stay_in_touch_days override
        # 2. Tier-based cadence from dunbar scoring (requires entity_id)
        # 3. Tier 1500 → excluded (no cadence)
        if stay_in_touch is not None:
            effective_cadence: int | None = stay_in_touch
        elif entity_id is not None and entity_id in dunbar_by_entity:
            dunbar_tier = dunbar_by_entity[entity_id]["dunbar_tier"]
            effective_cadence = TIER_CADENCES.get(dunbar_tier)
        else:
            # No entity_id or not in dunbar ranking → skip (tier 1500 excluded per spec)
            continue

        # Tier 1500 without stay_in_touch_days → excluded per spec
        if effective_cadence is None:
            continue

        signal = await evaluate_stale_contact_signal(
            db_pool,
            contact_id=contact_id,
            entity_id=entity_id,
            expected_cadence=timedelta(days=effective_cadence),
            last_observed_at=row["last_interaction_at"],
            now=now_utc,
        )
        if not signal.is_overdue:
            continue

        days_since = row["days_since_last"]
        if days_since is None:
            # No interactions ever — treat as fully overdue
            days_since = float(effective_cadence) + 1

        days_since = float(days_since)
        if days_since <= effective_cadence:
            continue  # Not yet overdue

        days_overdue = days_since - effective_cadence

        if days_overdue > effective_cadence:
            priority = _STALE_PRIORITY_SEVERE  # > 2x cadence
        else:
            priority = _STALE_PRIORITY_MODERATE  # 1–2x cadence

        dedup_key = f"relationship:stale-contact:{contact_id}:{year_week}"
        why = (
            f"{contact_name} is overdue for a check-in "
            f"({int(days_since)} days since last interaction, "
            f"cadence: {effective_cadence} days)."
        )

        # bu-2jtfw.11: park a prepared reach-out alongside the informational
        # candidate, so the digest can offer a door instead of only stating
        # the fact. Deliberately silent (park_prepared_action never pushes) --
        # the owner sees it only through this candidate's door.
        #
        # Idempotent by design: the shared admission transaction resolves the
        # durable winner for a concurrent or repeated semantic key.
        prepared_dedup_key = f"relationship:prepared-reach-out:{contact_id}:{year_week}"
        prepared_action_id = uuid.uuid4()
        draft_message = (
            f"Hey {contact_name}, it's been a while since we caught up -- how have you been?"
        )
        admission = await park_prepared_action(
            db_pool,
            action_id=prepared_action_id,
            tool_name="notify",
            tool_args={
                "entity_id": str(entity_id),
                "message": draft_message,
                "intent": "send",
            },
            agent_summary=f"Prepared reach-out to {contact_name} (overdue check-in)",
            requested_at=now_utc,
            expires_at=stale_expires_at,
            why=why,
            origin_butler="relationship",
            deduplication_key=prepared_dedup_key,
        )
        prepared_action_id = admission.action_id

        should_continue = await _submit(
            priority=priority,
            category="stale-contact",
            dedup_key=dedup_key,
            message=why,
            expires_at=stale_expires_at,
            # A stale-contact candidate concerns this entity, but its weekly
            # scan boundary is not an event date and must not drive clustering.
            metadata={"entity_id": str(entity_id)},
            prepared_action_id=prepared_action_id,
        )
        if not should_continue:
            logger.info(
                "Relationship insight scan: verbosity=off, exiting early after stale-contacts"
            )
            stats["early_exit"] = True
            return stats

    # -----------------------------------------------------------------------
    # 3. Pending gift insights (gifts for contacts with upcoming dates)
    # -----------------------------------------------------------------------
    gift_window_end = today + timedelta(days=_GIFT_WINDOW_DAYS)

    # Fetch pending gifts (idea or purchased status) from the facts table
    gift_rows = await db_pool.fetch(
        """
        SELECT
            f.id AS gift_id,
            f.subject,
            f.content AS description,
            f.metadata,
            -- extract contact_id from subject: 'contact:{uuid}:gift:{slug}'
            (regexp_match(f.subject, '^contact:([0-9a-f-]{36}):'))[1]::uuid AS contact_id
        FROM facts f
        WHERE f.predicate = 'gift'
          AND f.scope = 'relationship'
          AND f.validity = 'active'
          AND f.valid_at IS NULL
          AND (f.metadata->>'status' = 'idea' OR f.metadata->>'status' = 'purchased')
        ORDER BY f.created_at ASC
        """
    )

    if gift_rows:
        # Get contact names for these gift recipients
        gift_contact_ids = [row["contact_id"] for row in gift_rows if row["contact_id"]]
        if gift_contact_ids:
            gift_contact_rows = await db_pool.fetch(
                """
                SELECT
                    cem.contact_id AS id,
                    cem.entity_id,
                    COALESCE(e.canonical_name, 'Unknown') AS contact_name
                FROM contact_entity_map cem
                JOIN public.entities e ON e.id = cem.entity_id
                WHERE cem.contact_id = ANY($1::uuid[])
                """,
                gift_contact_ids,
            )
            gift_contact_name_map = {row["id"]: row["contact_name"] for row in gift_contact_rows}
            gift_contact_entity_map = {
                row["id"]: str(row["entity_id"]) for row in gift_contact_rows
            }

            # Find contacts with upcoming important dates within 14 days
            contacts_with_upcoming = await db_pool.fetch(
                """
                SELECT DISTINCT d.contact_id, d.month, d.day, d.label
                FROM important_dates d
                JOIN contact_entity_map cem ON cem.contact_id = d.contact_id
                JOIN public.entities e ON e.id = cem.entity_id
                WHERE e.listed = true
                  AND e.posture = 'active'
                  AND d.contact_id = ANY($1::uuid[])
                ORDER BY d.month, d.day
                """,
                gift_contact_ids,
            )

            # Build map of contact_id → upcoming date info
            contact_upcoming_date: dict = {}
            for row in contacts_with_upcoming:
                cid = row["contact_id"]
                if cid in contact_upcoming_date:
                    continue
                month = row["month"]
                day = row["day"]
                for try_year in [today.year, today.year + 1]:
                    try:
                        candidate = date(try_year, month, day)
                        if today <= candidate <= gift_window_end:
                            contact_upcoming_date[cid] = {
                                "date": candidate,
                                "label": row["label"],
                            }
                            break
                    except ValueError:
                        continue

            for row in gift_rows:
                contact_id = row["contact_id"]
                if contact_id is None:
                    continue

                upcoming_info = contact_upcoming_date.get(contact_id)
                if upcoming_info is None:
                    continue  # No upcoming date for this contact

                entity_id = gift_contact_entity_map.get(contact_id)
                if entity_id is None:
                    continue  # Do not invent an entity association for the gift

                gift_id = str(row["gift_id"])
                description = row["description"] or "gift"
                contact_name = gift_contact_name_map.get(contact_id, "Unknown")
                upcoming_date = upcoming_info["date"]
                date_label = upcoming_info["label"]

                dedup_key = f"relationship:pending-gift:{gift_id}"
                expires_at = datetime(
                    upcoming_date.year, upcoming_date.month, upcoming_date.day, tzinfo=UTC
                )
                if expires_at <= now_utc:
                    expires_at = now_utc + timedelta(hours=12)

                days_until = (upcoming_date - today).days
                message = (
                    f"Pending gift for {contact_name}: '{description}' — "
                    f"{contact_name}'s {date_label} is "
                    + ("today!" if days_until == 0 else f"in {days_until} day(s).")
                )

                event_date_iso = upcoming_date.isoformat()

                should_continue = await _submit(
                    priority=_GIFT_PRIORITY,
                    category="pending-gift",
                    dedup_key=dedup_key,
                    message=message,
                    expires_at=expires_at,
                    metadata={
                        "entity_id": entity_id,
                        "event_date": event_date_iso,
                        # Two pending gifts for one person and date are exclusive
                        # options; the broker turns that tension into one question.
                        "choice": {
                            "key": f"gift:{entity_id}:{event_date_iso}",
                            "option": description[:80],
                        },
                    },
                )
                if not should_continue:
                    logger.info(
                        "Relationship insight scan: verbosity=off, "
                        "exiting early after pending-gifts"
                    )
                    stats["early_exit"] = True
                    return stats

    # -----------------------------------------------------------------------
    # 4. Interaction milestone insights
    # -----------------------------------------------------------------------
    milestone_expires_at = now_utc + timedelta(days=_MILESTONE_EXPIRES_DAYS)

    # Count interactions per contact, look for contacts hitting notable milestones
    # Also check for 1-year anniversary of first interaction
    interaction_stats_rows = await db_pool.fetch(
        """
        SELECT
            cem.contact_id AS contact_id,
            cem.entity_id,
            COALESCE(e.canonical_name, 'Unknown') AS contact_name,
            COUNT(f.id)  AS interaction_count,
            MIN(f.valid_at) AS first_interaction_at
        FROM contact_entity_map cem
        JOIN public.entities e ON e.id = cem.entity_id
        LEFT JOIN facts f
            ON f.entity_id = cem.entity_id
           AND f.predicate LIKE 'interaction_%'
           AND f.scope = 'relationship'
           AND f.validity = 'active'
        WHERE e.listed = true
          AND e.posture = 'active'
        GROUP BY cem.contact_id, cem.entity_id, e.canonical_name
        HAVING COUNT(f.id) > 0
        ORDER BY e.canonical_name
        """
    )

    for row in interaction_stats_rows:
        contact_id = row["contact_id"]
        entity_id = str(row["entity_id"])
        contact_name = row["contact_name"]
        interaction_count = int(row["interaction_count"])
        first_interaction_at = row["first_interaction_at"]

        # Check notable interaction count milestones
        if interaction_count in _MILESTONE_COUNTS:
            dedup_key = f"relationship:milestone:{contact_id}:count-{interaction_count}"
            message = (
                f"{interaction_count}th interaction with {contact_name} — "
                "a notable connection milestone!"
            )
            should_continue = await _submit(
                priority=_MILESTONE_PRIORITY,
                category="milestone",
                dedup_key=dedup_key,
                message=message,
                expires_at=milestone_expires_at,
                cooldown_days=_MILESTONE_COOLDOWN_DAYS,
                # Interaction counts are entity-scoped, but are not a dated
                # occasion; preserve only the proven contact identity.
                metadata={"entity_id": entity_id},
            )
            if not should_continue:
                logger.info(
                    "Relationship insight scan: verbosity=off, exiting early after milestones"
                )
                stats["early_exit"] = True
                return stats

        # Check 1-year anniversary of first interaction
        if first_interaction_at is not None:
            first_at = first_interaction_at
            if hasattr(first_at, "tzinfo") and first_at.tzinfo is None:
                first_at = first_at.replace(tzinfo=UTC)
            first_date = first_at.date() if hasattr(first_at, "date") else None
            if first_date is not None:
                # Check if today is the anniversary (same month/day, different year)
                try:
                    anniversary_this_year = date(today.year, first_date.month, first_date.day)
                    years_elapsed = today.year - first_date.year
                    if anniversary_this_year == today and years_elapsed > 0:
                        dedup_key = (
                            f"relationship:milestone:{contact_id}:first-interaction-anniversary"
                        )
                        message = (
                            f"{years_elapsed}-year anniversary of your first interaction "
                            f"with {contact_name}!"
                        )
                        should_continue = await _submit(
                            priority=_MILESTONE_PRIORITY,
                            category="milestone",
                            dedup_key=dedup_key,
                            message=message,
                            expires_at=milestone_expires_at,
                            cooldown_days=_MILESTONE_COOLDOWN_DAYS,
                            metadata={"entity_id": entity_id},
                        )
                        if not should_continue:
                            logger.info(
                                "Relationship insight scan: verbosity=off, "
                                "exiting early after milestones"
                            )
                            stats["early_exit"] = True
                            return stats
                except ValueError:
                    pass  # Feb 29 on non-leap year

    logger.info(
        "Relationship insight scan complete: proposed=%d, accepted=%d, "
        "filtered=%d, errored=%d, early_exit=%s",
        stats["candidates_proposed"],
        stats["candidates_accepted"],
        stats["candidates_filtered"],
        stats["candidates_errored"],
        stats["early_exit"],
    )
    return stats


# ---------------------------------------------------------------------------
# Interaction sync constants
# ---------------------------------------------------------------------------

# Channels to monitor; maps source_channel → channel type used for lookup.
_INTERACTION_SYNC_CHANNEL_MAP: dict[str, str] = {
    "telegram_user_client": "telegram_chat_id",
    "whatsapp_user_client": "whatsapp_jid",
    "email": "email",
}

# Per-channel incoming hour offset within a day to ensure unique occurred_at timestamps.
# store_fact() derives its idempotency key from (entity_id, scope, predicate, valid_at).
# Two channels for the same contact on the same day would collide on that key unless
# occurred_at differs.  Using stable hour offsets ensures each (contact, channel, day)
# triple maps to a distinct timestamp.
_INTERACTION_SYNC_CHANNEL_HOUR_OFFSET: dict[str, int] = {
    "telegram_user_client": 0,
    "whatsapp_user_client": 1,
    "email": 2,
}

# Per-channel outgoing hour offset (+12 from incoming) so that both an incoming and
# an outgoing interaction fact can coexist for the same contact on the same day.
# RFC 0013 D4: incoming and outgoing share the same metadata->>'type', so they would
# otherwise collide under the interaction_log() deduplication guard.
_INTERACTION_SYNC_CHANNEL_HOUR_OFFSET_OUTGOING: dict[str, int] = {
    "telegram_user_client": 12,
    "whatsapp_user_client": 13,
    "email": 14,
}

# Maximum number of participants in a chat for interaction tracking.
# Chats exceeding this threshold are skipped entirely (RFC 0013 D3).
_INTERACTION_SYNC_MAX_GROUP_SIZE = 20

# Checkpoint key for scan window persistence.
_INTERACTION_SYNC_STATE_KEY = "interaction_sync.last_scan_at"

# Maximum lookback window (prevents unbounded backfill after long outages).
_INTERACTION_SYNC_MAX_WINDOW_DAYS = 30

# Minimum interaction_* fact count within _KNOWS_WINDOW_DAYS to derive a 'knows' edge.
_KNOWS_THRESHOLD = 3

# Lookback window (days) for counting interactions when deriving 'knows' edges.
# Wider than _INTERACTION_SYNC_MAX_WINDOW_DAYS so occasional contacts still qualify.
_KNOWS_WINDOW_DAYS = 90


# ---------------------------------------------------------------------------
# Interaction sync job
# ---------------------------------------------------------------------------


async def run_interaction_sync(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Sync interactions from messages and calendar events to interaction facts.

    **Message-based sync (group-aware):** Queries ``switchboard.message_inbox``
    for recent inbound messages on user-to-person channels
    (``telegram_user_client``, ``whatsapp_user_client``, ``email``).

    Groups by ``(external_conversation_id, source_channel,
    source_endpoint_identity, DATE(received_at))``
    — a chat-centric view — rather than by individual sender.  Per RFC 0013 D4:

    1. Messages where ``request_context->>'interaction_eligible'`` is ``'false'``
       are skipped entirely before grouping.
    2. For each (chat, channel, date) group the distinct set of senders is
       collected.  ``participant_count`` is read from ``request_context`` if
       present; otherwise it falls back to the count of distinct senders.
    3. Groups with ``participant_count > 20`` are skipped (D3 gate).
    4. The owner's sender identity is identified via ``public.entities.roles``
       (joined through ``public.contacts.entity_id``).
       If the owner sent at least one message in the chat on that day, each
       non-owner contact in the group receives both an **incoming** fact (they
       messaged) and an **outgoing** fact (owner engaged).  If the owner did
       not send, only an incoming fact is logged.
    5. Both fact kinds carry ``group_size`` in metadata.  Outgoing facts use
       an hour offset of +12 relative to the incoming offset so that the two
       facts coexist without colliding under the ``interaction_log()`` dedup
       guard (which checks ``valid_at::date + direction``).

    The scan window is checkpoint-based:
    - ``scan_window_start``: read from state key ``interaction_sync.last_scan_at``.
      If absent (first run), defaults to ``now() - 30 days``. Capped to at most
      30 days ago to prevent unbounded backfill after outages.
    - ``scan_window_end``: ``now()`` at job start.

    On successful completion the job writes ``scan_window_end`` back to the state
    store so the next run continues from where this one left off.

    **Calendar-based sync:** Queries ``relationship.calendar_events`` for confirmed
    events within the scan window that carry attendees, and reads each event's
    ``calendar_event_participants`` rows (never the invitation's addresses). INTERIM
    (bu-5ii4gj.3 E1, until the encounter ledger exists): an occurrence counts when the owner's
    own row says ``accepted``; its guests count when resolved ``exact`` or ``manual``, not a
    resource and not ``declined``. Each counted guest gets ``interaction_log()`` with
    ``type='calendar_event'``. Events the owner declined, a quarantined invitation, an occurrence
    the owner did not accept (``calendar_events_not_encounters``) and one whose participants are
    not resolved yet log nothing; a not-yet-resolved event (``calendar_participants_pending``) and
    a failed participant read stop the checkpoint just before the earliest affected event.

    Args:
        db_pool: Database connection pool (relationship butler pool).

    Returns:
        Dictionary with keys: scan_window_start (ISO8601), scan_window_end
        (ISO8601), processed, logged, skipped_unresolved, skipped_owner,
        skipped_ineligible, skipped_group_too_large,
        calendar_events_scanned, calendar_events_not_encounters,
        calendar_participants_pending, errors.
    """
    from butlers.tools.relationship.interactions import interaction_log
    from butlers.tools.relationship.stale_contacts import interaction_sync_attestation

    logger.info("Running relationship interaction sync job")

    now_utc = datetime.now(UTC)
    max_lookback = now_utc - timedelta(days=_INTERACTION_SYNC_MAX_WINDOW_DAYS)

    # Fail-open on checkpoint I/O: this is a periodic job whose 30-day max_lookback
    # bounds the cost of a missed checkpoint, and interaction_log() already dedups
    # re-scanned windows; raising would trigger scheduler retry storms and hide the
    # work the job did complete. Failures are surfaced via stats["errors"] and
    # WARNING logs because the scan can still complete using the bounded fallback.
    checkpoint_errors = 0
    try:
        last_scan_at_raw = await state_get(db_pool, _INTERACTION_SYNC_STATE_KEY)
    except Exception:
        logger.warning(
            "interaction_sync: failed to read checkpoint key=%s; falling back to %d-day lookback",
            _INTERACTION_SYNC_STATE_KEY,
            _INTERACTION_SYNC_MAX_WINDOW_DAYS,
            exc_info=True,
        )
        last_scan_at_raw = None
        checkpoint_errors += 1
    if last_scan_at_raw is not None:
        try:
            scan_window_start = datetime.fromisoformat(str(last_scan_at_raw))
            # Ensure timezone-aware.
            if scan_window_start.tzinfo is None:
                scan_window_start = scan_window_start.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            logger.warning(
                "interaction_sync: invalid checkpoint value key=%s value=%r; "
                "falling back to %d-day lookback",
                _INTERACTION_SYNC_STATE_KEY,
                last_scan_at_raw,
                _INTERACTION_SYNC_MAX_WINDOW_DAYS,
            )
            scan_window_start = max_lookback
    else:
        scan_window_start = max_lookback

    # Cap to at most 30 days ago.
    if scan_window_start < max_lookback:
        scan_window_start = max_lookback

    scan_window_end = now_utc

    # Clamp checkpoints in the future so the scan window remains ordered.
    if scan_window_start > now_utc:
        logger.warning(
            "interaction_sync: checkpoint %s is in the future relative to now %s — clamping to now",
            scan_window_start.isoformat(),
            now_utc.isoformat(),
        )
        scan_window_start = now_utc

    logger.info(
        "interaction_sync: window [%s, %s]",
        scan_window_start.isoformat(),
        scan_window_end.isoformat(),
    )

    stats: dict[str, Any] = {
        "scan_window_start": scan_window_start.isoformat(),
        "scan_window_end": scan_window_end.isoformat(),
        "processed": 0,
        "logged": 0,
        "skipped_unresolved": 0,
        "skipped_owner": 0,
        "calendar_events_not_encounters": 0,
        "calendar_participants_pending": 0,
        "skipped_ineligible": 0,
        "skipped_group_too_large": 0,
        "calendar_events_scanned": 0,
        "co_attended_edges_minted": 0,
        "knows_edges_minted": 0,
        # True when sender resolution returned nothing for a non-empty lookup
        # set, which the fail-open resolver cannot distinguish from a genuine
        # "no known contacts" result. Callers must not read a zero-fact run as
        # an all-clear while this is set.
        "resolution_degraded": False,
        "errors": checkpoint_errors,
    }

    channels = list(_INTERACTION_SYNC_CHANNEL_MAP.keys())

    # -----------------------------------------------------------------------
    # Step 1: Query switchboard.message_inbox grouped by chat identity.
    #
    # RFC 0013 D4: group by (chat identity, source_channel, date) and collect
    # the distinct set of senders per group.  Messages flagged as
    # interaction_eligible=false are excluded before grouping.
    #
    # The chat identity is external_conversation_id: source_thread_identity is
    # the per-message reply target (bu-7exe4.2), so grouping on it would make
    # every message its own chat.  Rows without either fall back to
    # source_sender_identity so that each sender forms its own "chat" group
    # rather than being merged into a NULL mega-group.
    # -----------------------------------------------------------------------
    try:
        rows = await db_pool.fetch(
            """
            SELECT
                COALESCE(
                    request_context ->> 'external_conversation_id',
                    request_context ->> 'source_thread_identity',
                    request_context ->> 'source_sender_identity'
                )                                              AS thread_identity,
                request_context ->> 'source_channel'           AS source_channel,
                request_context ->> 'source_endpoint_identity' AS source_endpoint_identity,
                (received_at AT TIME ZONE 'UTC')::date         AS interaction_date,
                array_agg(DISTINCT sender.identity)             AS sender_identities,
                MAX(request_context ->> 'owner_sender_identity')
                                                               AS owner_sender_identity,
                -- DISTINCT over the inbox row identity: the lateral unnest
                -- below fans out one row per (message x sender), so a plain
                -- COUNT(*) would report sender-pairs and inflate the
                -- message_count written into permanent fact metadata.
                COUNT(DISTINCT (id, received_at))              AS message_count,
                MAX(
                    CASE
                        WHEN request_context ->> 'participant_count' IS NOT NULL
                        THEN (request_context ->> 'participant_count')::int
                        ELSE NULL
                    END
                )                                              AS participant_count
            FROM switchboard.message_inbox
            -- Buffered/batch envelopes collapse source_sender_identity to the
            -- literal 'multiple' and carry the real per-sender identities in
            -- source_sender_identities.  Prefer that list; fall back to the
            -- scalar for single-message envelopes (spec passive-interaction-sync).
            CROSS JOIN LATERAL (
                SELECT COALESCE(
                    (
                        SELECT array_agg(value)
                        FROM jsonb_array_elements_text(
                            request_context -> 'source_sender_identities'
                        ) AS t(value)
                    ),
                    ARRAY[request_context ->> 'source_sender_identity']
                ) AS identities
            ) AS batch
            CROSS JOIN LATERAL unnest(batch.identities) AS sender(identity)
            WHERE direction = 'inbound'
              AND received_at >= $1
              AND request_context ->> 'source_channel' = ANY($2::text[])
              AND sender.identity IS NOT NULL
              AND sender.identity NOT IN ('unknown', 'multiple')
              AND COALESCE(request_context ->> 'interaction_eligible', 'true') != 'false'
              -- Out-of-office replies, bounces and other automated mail are not the
              -- contact reaching out.  Ingest classifies them and persists only
              -- raw_payload.control.automated_kind, so read it from there.
              AND COALESCE(raw_payload -> 'control' ->> 'automated_kind', '') = ''
            GROUP BY
                COALESCE(
                    request_context ->> 'external_conversation_id',
                    request_context ->> 'source_thread_identity',
                    request_context ->> 'source_sender_identity'
                ),
                request_context ->> 'source_channel',
                request_context ->> 'source_endpoint_identity',
                (received_at AT TIME ZONE 'UTC')::date
            ORDER BY interaction_date DESC
            """,
            scan_window_start,
            channels,
        )
    except Exception:
        logger.exception("interaction_sync: failed to query switchboard.message_inbox")
        stats["errors"] += 1
        return stats

    if not rows:
        logger.info("interaction_sync: no recent inbound messages found")

    # -----------------------------------------------------------------------
    # Step 2: Batch-resolve all sender identities to contact_ids in one query.
    #
    # Build the full set of (ci_type, sender_identity) pairs across all groups,
    # then resolve them in a single UNNEST-based join.  Owner contacts are
    # identified by roles and tracked separately.
    # -----------------------------------------------------------------------
    lookup_pairs: list[tuple[str, str]] = []
    for row in rows:
        source_channel = row["source_channel"]
        ci_type = _INTERACTION_SYNC_CHANNEL_MAP.get(source_channel)
        if not ci_type:
            continue
        for sender_identity in row["sender_identities"] or []:
            if sender_identity:
                lookup_pairs.append((ci_type, sender_identity))

    # Resolve (ci_type, value) → entity_id via the canonical channel resolver.
    # A bespoke exact-equality join used to live here; it silently missed every
    # telegram handle (stored canonically as "telegram:<bare>") and every
    # WhatsApp sender (matched by phone, stored in mixed formats).
    # resolve_contacts_by_channel_bulk walks the same fallback chain the rest
    # of the system uses, in one batched pass.
    resolved: dict[tuple[str, str], uuid.UUID] = {}  # (ci_type, value) -> entity_id
    owner_entity_ids: set[uuid.UUID] = set()

    if lookup_pairs:
        try:
            resolved_contacts = await resolve_contacts_by_channel_bulk(db_pool, lookup_pairs)
        except Exception:
            logger.exception("interaction_sync: failed to resolve contact identities")
            stats["errors"] += 1
            return stats

        for key, contact in resolved_contacts.items():
            if contact is None or contact.entity_id is None:
                continue
            resolved[key] = contact.entity_id
            if "owner" in (contact.roles or []):
                owner_entity_ids.add(contact.entity_id)

        if not resolved:
            # resolve_contacts_by_channel_bulk is fail-open by contract: a DB
            # error returns all-unresolved rather than raising. Without this
            # signal a total resolution outage is indistinguishable from
            # "none of these senders is a known contact" — a silent zero-fact
            # run, which is the failure mode this job exists to prevent.
            logger.error(
                "interaction_sync: resolved 0 of %d sender identities — "
                "treating as a resolution failure, not an empty result",
                len(lookup_pairs),
            )
            stats["errors"] += 1
            stats["resolution_degraded"] = True

    # -----------------------------------------------------------------------
    # Step 3: For each (chat, channel, date) group apply the group-aware logic:
    #   a. Determine participant_count; skip groups above the gate threshold.
    #   b. Detect owner presence to determine direction.
    #   c. For each non-owner sender: log incoming (and optionally outgoing) facts.
    # -----------------------------------------------------------------------
    for row in rows:
        source_channel = row["source_channel"]
        source_endpoint_identity = row.get("source_endpoint_identity")
        thread_identity = row["thread_identity"]
        interaction_date = row["interaction_date"]
        sender_identities: list[str] = [s for s in (row["sender_identities"] or []) if s]
        message_count: int = int(row["message_count"])

        ci_type = _INTERACTION_SYNC_CHANNEL_MAP.get(source_channel)
        if not ci_type:
            continue

        # Resolve each sender_identity → entity_id (may include owner).
        sender_entities: list[uuid.UUID] = []
        for si in sender_identities:
            eid = resolved.get((ci_type, si))
            if eid is not None:
                sender_entities.append(eid)

        # --- participant count ---
        # Prefer the envelope-reported participant_count from request_context;
        # fall back to distinct sender count for backward compatibility.
        raw_participant_count = row["participant_count"]
        if raw_participant_count is not None:
            participant_count = int(raw_participant_count)
        else:
            participant_count = len(sender_identities)

        if participant_count > _INTERACTION_SYNC_MAX_GROUP_SIZE:
            logger.debug(
                "interaction_sync: skipping group thread=%s channel=%s date=%s "
                "(participant_count=%d > %d)",
                thread_identity,
                source_channel,
                interaction_date,
                participant_count,
                _INTERACTION_SYNC_MAX_GROUP_SIZE,
            )
            stats["skipped_group_too_large"] += 1
            continue

        # --- owner presence and group_size ---
        # The connector tags the owner's own sender id on batch envelopes
        # (WhatsApp reads it straight off the bridge's is_from_me flag), which
        # is authoritative even when the owner entity carries no handle fact
        # for this channel. Fall back to role-based detection otherwise.
        owner_sender_identity = row["owner_sender_identity"]
        owner_sent = (
            owner_sender_identity in sender_identities
            if owner_sender_identity
            else any(e in owner_entity_ids for e in sender_entities)
        )

        # group_size = participant_count for group chats.
        # For DMs (only one non-owner participant), clamp to 1 so the
        # interaction receives full weight (RFC 0013 D2, D4).
        #
        # participant_count covers both owner and non-owner participants.
        # A DM has at most 2 participants (owner + 1 contact), so:
        # participant_count <= 2 → treat as DM → group_size = 1.
        # This correctly handles bidirectional DMs where the owner also sent
        # (participant_count=2 should still yield group_size=1, not 2).
        if participant_count <= 2:
            group_size = 1
        else:
            group_size = max(participant_count, 1)

        incoming_hour = _INTERACTION_SYNC_CHANNEL_HOUR_OFFSET.get(source_channel, 0)
        outgoing_hour = _INTERACTION_SYNC_CHANNEL_HOUR_OFFSET_OUTGOING.get(source_channel, 12)

        # --- per-sender logging ---
        for si in sender_identities:
            stats["processed"] += 1

            if owner_sender_identity and si == owner_sender_identity:
                # Owner's presence drives direction; never log a self-interaction.
                stats["skipped_owner"] += 1
                continue

            eid = resolved.get((ci_type, si))

            if eid is None:
                logger.debug(
                    "interaction_sync: unresolved sender %s (channel=%s)",
                    si,
                    source_channel,
                )
                stats["skipped_unresolved"] += 1
                continue

            if eid in owner_entity_ids:
                # Owner's presence is used for direction detection, not logged as a contact.
                stats["skipped_owner"] += 1
                continue

            # Build shared metadata for both directions.
            fact_metadata: dict[str, Any] = {
                "source": "interaction_sync",
                "message_count": message_count,
                "group_size": group_size,
            }
            expected_signal_source = interaction_sync_attestation(
                source_channel=source_channel,
                source_endpoint_identity=source_endpoint_identity,
                source_identity=si,
            )

            # --- incoming interaction ---
            incoming_occurred_at = datetime(
                interaction_date.year,
                interaction_date.month,
                interaction_date.day,
                incoming_hour,
                0,
                0,
                tzinfo=UTC,
            )
            try:
                result = await interaction_log(
                    db_pool,
                    entity_id=eid,
                    type=source_channel,
                    direction="incoming",
                    occurred_at=incoming_occurred_at,
                    summary=None,
                    metadata=fact_metadata,
                    _expected_signal_source=expected_signal_source,
                )
                if result.get("skipped") == "duplicate":
                    logger.debug(
                        "interaction_sync: duplicate incoming skipped entity=%s channel=%s date=%s",
                        eid,
                        source_channel,
                        interaction_date,
                    )
                else:
                    stats["logged"] += 1
                    logger.debug(
                        "interaction_sync: logged incoming entity=%s channel=%s date=%s",
                        eid,
                        source_channel,
                        interaction_date,
                    )
            except Exception:
                logger.exception(
                    "interaction_sync: error logging incoming for entity=%s channel=%s",
                    eid,
                    source_channel,
                )
                stats["errors"] += 1

            # --- outgoing interaction (only when owner also sent in this chat) ---
            if owner_sent:
                outgoing_occurred_at = datetime(
                    interaction_date.year,
                    interaction_date.month,
                    interaction_date.day,
                    outgoing_hour,
                    0,
                    0,
                    tzinfo=UTC,
                )
                try:
                    result = await interaction_log(
                        db_pool,
                        entity_id=eid,
                        type=source_channel,
                        direction="outgoing",
                        occurred_at=outgoing_occurred_at,
                        summary=None,
                        metadata=fact_metadata,
                        _expected_signal_source=expected_signal_source,
                    )
                    if result.get("skipped") == "duplicate":
                        logger.debug(
                            "interaction_sync: duplicate outgoing skipped "
                            "entity=%s channel=%s date=%s",
                            eid,
                            source_channel,
                            interaction_date,
                        )
                    else:
                        stats["logged"] += 1
                        logger.debug(
                            "interaction_sync: logged outgoing entity=%s channel=%s date=%s",
                            eid,
                            source_channel,
                            interaction_date,
                        )
                except Exception:
                    logger.exception(
                        "interaction_sync: error logging outgoing for entity=%s channel=%s",
                        eid,
                        source_channel,
                    )
                    stats["errors"] += 1

    # -----------------------------------------------------------------------
    # Step 4: Scan relationship.calendar_events for confirmed events within the
    # scan window, extract attendees, and log interactions.
    # -----------------------------------------------------------------------
    calendar_query_succeeded = False
    try:
        cal_rows = await db_pool.fetch(
            """
            -- quarantine-exempt: asserts_owner_time and is_owner_attending filter it in Python
            SELECT
                ce.id,
                ce.title,
                ce.starts_at,
                ce.metadata,
                cs.time_role AS source_time_role
            FROM relationship.calendar_events ce
            LEFT JOIN relationship.calendar_sources cs ON cs.id = ce.source_id
            WHERE ce.status = 'confirmed'
              AND ce.starts_at >= $1
              AND ce.starts_at <= now()
              AND ce.metadata->'attendees' IS NOT NULL
            ORDER BY ce.starts_at DESC
            """,
            scan_window_start,
        )
        calendar_query_succeeded = True
    except asyncpg.exceptions.UndefinedTableError:
        logger.warning(
            "interaction_sync: relationship.calendar_events unavailable (UndefinedTableError); "
            "calendar scan incomplete"
        )
        stats["errors"] += 1
        cal_rows = []
    except Exception as exc:
        logger.exception(
            "interaction_sync: failed to query relationship.calendar_events (%s)",
            type(exc).__name__,
        )
        stats["errors"] += 1
        cal_rows = []

    # -----------------------------------------------------------------------
    # Pre-process all calendar rows: parse metadata, skip declined/no-attendee
    # events, collect attendee emails, and batch-resolve all emails at once.
    # -----------------------------------------------------------------------

    # event_tasks: list of (event_id, event_title, event_starts_at, is_provider_event)
    # for events that pass the owner-declined and attendee checks.
    event_tasks: list[tuple[str, str, datetime, bool]] = []
    pending: dict[str, datetime] = {}

    for cal_row in cal_rows:
        event_id = str(cal_row["id"])
        event_title: str = cal_row["title"] or ""
        event_starts_at: datetime = cal_row["starts_at"]

        raw_meta = cal_row["metadata"]
        if isinstance(raw_meta, str):
            try:
                meta = json.loads(raw_meta)
            except (ValueError, TypeError):
                logger.warning(
                    "interaction_sync: failed to parse metadata JSON for event %s",
                    event_id,
                )
                meta = {}
        elif isinstance(raw_meta, dict):
            meta = raw_meta
        else:
            meta = {}

        attendees_raw = meta.get("attendees")
        if not isinstance(attendees_raw, list) or not attendees_raw:
            continue

        # An event on a partner or shared calendar is not the owner's own time (the role gate), and
        # one the owner declined or an unanswered invitation from an untrusted organizer is not
        # attended. Free (transparent) is deliberately not tested: a coffee marked free is still a
        # meeting that happened, so transparency is not attendance.
        if not (asserts_owner_time(cal_row["source_time_role"], meta) and is_owner_attending(meta)):
            logger.debug(
                "interaction_sync: skipping calendar event %s — not the owner's time "
                "(partner calendar, declined or quarantined invitation)",
                event_id,
            )
            continue

        # Count all confirmed, non-declined events as scanned.
        stats["calendar_events_scanned"] += 1

        # The people are read from the occurrence's participant records, not from the invitation's
        # addresses: an invitation lists who was asked, not who came.
        event_tasks.append(
            (event_id, event_title, event_starts_at, meta.get("source_type") == "provider_event")
        )

    # INTERIM (bu-5ii4gj.3 E1, REQ-passive-interaction-sync-001): an occurrence counts
    # when the owner accepted it and it has started, until the encounter ledger records what
    # happened. An occurrence whose participants are not resolved yet counts for nothing and is
    # retried by the next run; the invitation's addresses are never a fallback.
    candidates: dict[uuid.UUID, EncounterCandidates] = {}
    if event_tasks:
        try:
            candidates = await read_encounter_candidates(
                db_pool, [uuid.UUID(task[0]) for task in event_tasks]
            )
        except Exception:
            logger.exception("interaction_sync: failed to read calendar participants")
            stats["errors"] += 1
            pending = {task[0]: task[2] for task in event_tasks}

    # Collects resolved non-owner entity IDs per event for co-attended edge derivation.
    event_to_entities: dict[str, list[uuid.UUID]] = {}

    for event_id, event_title, event_starts_at, is_provider_event in event_tasks:
        resolved_for_event: list[uuid.UUID] = []
        found = candidates.get(uuid.UUID(event_id))
        if found is None and is_provider_event:
            # Not resolved yet: the checkpoint stops before it so the next run sees it again.
            pending[event_id] = event_starts_at
        if found is None or not found.counted:
            stats["calendar_events_not_encounters"] += 1
            continue
        stats["skipped_unresolved"] += found.unresolved
        stats["skipped_owner"] += found.owner_rows
        for entity_id in found.entity_ids:
            resolved_for_event.append(entity_id)

            try:
                result = await interaction_log(
                    db_pool,
                    entity_id=entity_id,
                    type="calendar_event",
                    direction="mutual",
                    occurred_at=event_starts_at,
                    summary=event_title,
                    metadata={
                        "source": "interaction_sync",
                        "event_id": event_id,
                        "event_title": event_title,
                    },
                )
                if result.get("skipped") == "duplicate":
                    logger.debug(
                        "interaction_sync: duplicate calendar event skipped entity=%s event=%s",
                        entity_id,
                        event_id,
                    )
                else:
                    stats["logged"] += 1
                    logger.debug(
                        "interaction_sync: logged calendar_event interaction entity=%s event=%s",
                        entity_id,
                        event_id,
                    )
            except Exception:
                logger.exception(
                    "interaction_sync: error logging calendar interaction entity=%s event=%s",
                    entity_id,
                    event_id,
                )
                stats["errors"] += 1

        if len(resolved_for_event) >= 2:
            event_to_entities[event_id] = resolved_for_event

    # -----------------------------------------------------------------------
    # Step 5: Derive co-attended edges from calendar event co-attendance.
    #
    # For each event where ≥ 2 non-owner attendees were resolved to entities,
    # emit a ``co-attended`` edge in both directions for every pair. Writing
    # both (A→B) and (B→A) makes the edge symmetric for graph traversal.
    # ``relationship_assert_fact`` deduplicates on (subject, predicate, object)
    # with validity='active', so repeated runs are idempotent.
    # -----------------------------------------------------------------------
    if event_to_entities:
        from butlers.tools.relationship.relationship_assert_fact import (
            AssertOutcome,
            relationship_assert_fact,
        )

        for _co_event_id, _entity_ids in event_to_entities.items():
            for _i, _entity_a in enumerate(_entity_ids):
                for _entity_b in _entity_ids[_i + 1 :]:
                    for _subj, _obj in ((_entity_a, _entity_b), (_entity_b, _entity_a)):
                        try:
                            _assert_result = await relationship_assert_fact(
                                db_pool,
                                _subj,
                                "co-attended",
                                str(_obj),
                                src="interaction_sync",
                                object_kind="entity",
                            )
                            if _assert_result.outcome in (
                                AssertOutcome.inserted,
                                AssertOutcome.superseded,
                            ):
                                stats["co_attended_edges_minted"] += 1
                        except Exception:
                            logger.exception(
                                "interaction_sync: error minting co-attended edge "
                                "subject=%s object=%s event=%s",
                                _subj,
                                _obj,
                                _co_event_id,
                            )
                            stats["errors"] += 1

    # -----------------------------------------------------------------------
    # Step 6: Derive 'knows' edges from cumulative interaction count.
    #
    # For each entity whose interaction_* fact count within the last
    # _KNOWS_WINDOW_DAYS meets or exceeds _KNOWS_THRESHOLD, mint a
    # bidirectional 'knows' edge with the owner entity.  Writing both
    # (contact→owner) and (owner→contact) makes the edge symmetric for graph
    # traversal.  relationship_assert_fact deduplicates on
    # (subject, predicate, object) with validity='active', so repeated runs
    # are idempotent.  The (owner→contact) direction is subject to the owner
    # carve-out (RFC 0017 §2.3) and may park in pending_actions.
    # -----------------------------------------------------------------------
    _knows_window_start = now_utc - timedelta(days=_KNOWS_WINDOW_DAYS)
    try:
        _knows_count_rows = await db_pool.fetch(
            """
            SELECT
                f.entity_id,
                COUNT(f.id) AS interaction_count
            FROM facts f
            WHERE f.predicate LIKE 'interaction_%'
              AND f.scope = 'relationship'
              AND f.validity = 'active'
              AND f.valid_at >= $1
            GROUP BY f.entity_id
            HAVING COUNT(f.id) >= $2
            """,
            _knows_window_start,
            _KNOWS_THRESHOLD,
        )
    except Exception:
        logger.exception("interaction_sync: failed to query interaction counts for knows edges")
        stats["errors"] += 1
        _knows_count_rows = []

    if _knows_count_rows:
        try:
            _owner_row = await db_pool.fetchrow(
                "SELECT id FROM public.entities WHERE 'owner' = ANY(roles) LIMIT 1"
            )
        except Exception:
            logger.exception("interaction_sync: failed to fetch owner entity for knows edges")
            _owner_row = None
            stats["errors"] += 1

        if _owner_row is not None:
            _owner_eid: uuid.UUID = _owner_row["id"]
            if not isinstance(_owner_eid, uuid.UUID):
                _owner_eid = uuid.UUID(str(_owner_eid))

            from butlers.tools.relationship.relationship_assert_fact import (
                AssertOutcome as _KnowsOutcome,
            )
            from butlers.tools.relationship.relationship_assert_fact import (
                relationship_assert_fact as _knows_assert,
            )

            for _kr in _knows_count_rows:
                _contact_eid = _kr["entity_id"]
                if not isinstance(_contact_eid, uuid.UUID):
                    try:
                        _contact_eid = uuid.UUID(str(_contact_eid))
                    except (ValueError, AttributeError):
                        continue

                if _contact_eid == _owner_eid:
                    continue

                for _subj, _obj in (
                    (_contact_eid, _owner_eid),
                    (_owner_eid, _contact_eid),
                ):
                    try:
                        _kassert = await _knows_assert(
                            db_pool,
                            _subj,
                            "knows",
                            str(_obj),
                            src="interaction_sync",
                            object_kind="entity",
                        )
                        if _kassert.outcome in (
                            _KnowsOutcome.inserted,
                            _KnowsOutcome.superseded,
                        ):
                            stats["knows_edges_minted"] += 1
                    except Exception:
                        logger.exception(
                            "interaction_sync: error minting knows edge subject=%s object=%s",
                            _subj,
                            _obj,
                        )
                        stats["errors"] += 1

    # A failed calendar read is not an empty successful scan. Preserve the
    # bounded interval; committed message work deduplicates on the next run.
    stats["calendar_participants_pending"] = len(pending)
    if calendar_query_succeeded:
        # Events whose participants are not resolved yet are seen again: the checkpoint advances
        # only to just before the earliest of them (bounded below by this window's start).
        checkpoint_at = scan_window_end
        if pending:
            checkpoint_at = max(
                scan_window_start, min(pending.values()) - timedelta(microseconds=1)
            )
        next_checkpoint = checkpoint_at.isoformat()
        try:
            await state_set(db_pool, _INTERACTION_SYNC_STATE_KEY, next_checkpoint)
        except Exception:
            logger.warning(
                "interaction_sync: failed to write checkpoint key=%s value=%s",
                _INTERACTION_SYNC_STATE_KEY,
                next_checkpoint,
                exc_info=True,
            )
            stats["errors"] += 1
    else:
        logger.warning(
            "interaction_sync: calendar scan or participants incomplete; checkpoint not advanced"
        )
    logger.info(
        "Interaction sync complete: processed=%d, logged=%d, "
        "skipped_unresolved=%d, skipped_owner=%d, "
        "skipped_ineligible=%d, skipped_group_too_large=%d, "
        "calendar_events_scanned=%d, co_attended_edges_minted=%d, "
        "knows_edges_minted=%d, errors=%d",
        stats["processed"],
        stats["logged"],
        stats["skipped_unresolved"],
        stats["skipped_owner"],
        stats["skipped_ineligible"],
        stats["skipped_group_too_large"],
        stats["calendar_events_scanned"],
        stats["co_attended_edges_minted"],
        stats["knows_edges_minted"],
        stats["errors"],
    )
    return stats


# ---------------------------------------------------------------------------
# Automated email evidence job (bu-s11n0s.14, slice S2b)
# ---------------------------------------------------------------------------

# The inverse of interaction_sync's automated_kind filter: only the rows it skips, and only
# when ingest persisted the connector's typed evidence object.
_AUTOMATED_EVIDENCE_INBOX_SQL = """
SELECT id,
       received_at,
       request_context ->> 'source_sender_identity'    AS sender,
       raw_payload -> 'control' ->> 'automated_kind'    AS automated_kind,
       raw_payload -> 'control' -> 'automated_evidence' AS automated_evidence
FROM   switchboard.message_inbox
WHERE  direction = 'inbound'
  AND  received_at >= $1
  AND  request_context ->> 'source_channel' = 'email'
  AND  raw_payload -> 'control' ->> 'automated_kind' IN ('auto_reply', 'bounce')
  AND  jsonb_typeof(raw_payload -> 'control' -> 'automated_evidence') = 'object'
ORDER  BY received_at, id
"""


# Newest inbound email per exact sender address (bu-s11n0s.90): the same table, the same SELECT
# grant. The sender is stripped and lower-cased the way the dead-address fact was keyed.
_LATEST_INBOUND_BY_SENDER_SQL = """
SELECT DISTINCT ON (sender) sender, id, received_at
FROM (
    SELECT lower(btrim(request_context ->> 'source_sender_identity')) AS sender,
           id,
           received_at
    FROM   switchboard.message_inbox
    WHERE  direction = 'inbound'
      AND  received_at > $1
      AND  request_context ->> 'source_channel' = 'email'
      AND  lower(btrim(request_context ->> 'source_sender_identity')) = ANY($2::text[])
      AND  COALESCE(raw_payload -> 'control' ->> 'automated_kind', '') <> 'bounce'
) latest
ORDER  BY sender, received_at DESC, id DESC
"""


async def run_automated_evidence_sync(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Away-until and dead-address facts from bound Gmail auto-replies and bounces.

    Deterministic and model-free. Reads ``switchboard.message_inbox`` here, beside
    ``run_interaction_sync``, with the same SELECT grant; the claim rules and fact writes live
    in ``tools/automated_evidence_facts.py``. The result holds counts only.
    """
    from butlers.roster_imports import roster_module

    facts = roster_module("relationship", "tools/automated_evidence_facts")

    async def read_inbox(since: datetime) -> list[asyncpg.Record]:
        return await db_pool.fetch(_AUTOMATED_EVIDENCE_INBOX_SQL, since)

    async def read_senders(
        addresses: list[str], since: datetime
    ) -> dict[str, tuple[Any, datetime]]:
        rows = await db_pool.fetch(_LATEST_INBOUND_BY_SENDER_SQL, since, list(addresses))
        return {row["sender"]: (row["id"], row["received_at"]) for row in rows}

    return await facts.sync(db_pool, read_inbox=read_inbox, read_senders=read_senders)


# ---------------------------------------------------------------------------
# Memory curation: object_entity_id authoring backfill
# ---------------------------------------------------------------------------
#
# Relational facts in ``relationship.facts`` must carry ``object_entity_id``
# for the edge-promotion sweep (``run_memory_curation``) to pick them up.
# Historically, some callers stored direct relational predicates as plain
# property facts (content = entity name, no ``object_entity_id``), bypassing
# the resolver. This helper finds those facts and, where the content matches
# exactly one entity by ``canonical_name``, writes the missing
# ``object_entity_id``. The subsequent promotion sweep then treats them as
# normal edge-fact candidates.
#
# Resolution is conservative: ambiguous content (> 1 entity match) and
# unresolved content (0 matches) are skipped and counted. The update is
# guarded on ``object_entity_id IS NULL`` so re-runs are idempotent.


async def _backfill_object_entity_ids(db_pool: asyncpg.Pool) -> dict[str, int]:
    """Resolve missing object_entity_id on relational facts from content.

    Scans active ``relationship.facts`` rows whose predicate is in
    ``_DIRECT_OR_ALIAS_PREDICATES`` and whose ``object_entity_id`` is ``NULL``.
    For each such fact, the ``content`` field is treated as an entity name and
    matched against ``public.entities.canonical_name`` (case-insensitive exact
    match). When exactly one entity is found the fact's ``object_entity_id``
    is updated in place; this makes the row visible to the edge-promotion sweep
    that runs immediately afterwards in :func:`run_memory_curation`.

    Args:
        db_pool: Database connection pool.

    Returns:
        Dictionary with keys: backfill_scanned, backfill_resolved,
        backfill_ambiguous, backfill_unresolved.
    """
    stats: dict[str, int] = {
        "backfill_scanned": 0,
        "backfill_resolved": 0,
        "backfill_ambiguous": 0,
        "backfill_unresolved": 0,
    }

    candidate_predicates = sorted(_DIRECT_OR_ALIAS_PREDICATES)

    try:
        rows = await db_pool.fetch(
            """
            SELECT id, content
            FROM facts
            WHERE validity        = 'active'
              AND scope           = 'relationship'
              AND object_entity_id IS NULL
              AND predicate        = ANY($1::text[])
              AND TRIM(content)   != ''
            ORDER BY created_at ASC NULLS LAST
            """,
            candidate_predicates,
        )
    except Exception:
        logger.exception("memory_curation backfill: failed to query candidate facts")
        return stats

    stats["backfill_scanned"] = len(rows)
    if not rows:
        logger.debug("memory_curation backfill: no candidate facts — nothing to backfill")
        return stats

    logger.info(
        "memory_curation backfill: resolving object_entity_id for %d relational facts",
        len(rows),
    )

    for row in rows:
        content: str = (row["content"] or "").strip()
        fact_id = row["id"]

        try:
            matches = await db_pool.fetch(
                """
                SELECT id FROM public.entities
                WHERE LOWER(TRIM(canonical_name)) = LOWER($1)
                """,
                content,
            )
        except Exception:
            logger.exception(
                "memory_curation backfill: entity lookup failed for fact %s content=%r",
                fact_id,
                content[:60],
            )
            stats["backfill_unresolved"] += 1
            continue

        if len(matches) == 1:
            object_entity_id = matches[0]["id"]
            try:
                await db_pool.execute(
                    """
                    UPDATE facts
                    SET object_entity_id = $1
                    WHERE id              = $2
                      AND object_entity_id IS NULL
                    """,
                    object_entity_id,
                    fact_id,
                )
                stats["backfill_resolved"] += 1
                logger.debug(
                    "memory_curation backfill: fact %s content=%r → entity %s",
                    fact_id,
                    content[:60],
                    object_entity_id,
                )
            except Exception:
                logger.exception("memory_curation backfill: failed to update fact %s", fact_id)
                stats["backfill_unresolved"] += 1
        elif len(matches) > 1:
            logger.debug(
                "memory_curation backfill: skipping fact %s — ambiguous name %r (%d entities)",
                fact_id,
                content[:60],
                len(matches),
            )
            stats["backfill_ambiguous"] += 1
        else:
            logger.debug(
                "memory_curation backfill: no entity found for fact %s content=%r",
                fact_id,
                content[:60],
            )
            stats["backfill_unresolved"] += 1

    logger.info(
        "memory_curation backfill: scanned=%d resolved=%d ambiguous=%d unresolved=%d",
        stats["backfill_scanned"],
        stats["backfill_resolved"],
        stats["backfill_ambiguous"],
        stats["backfill_unresolved"],
    )
    return stats


# ---------------------------------------------------------------------------
# Memory curation job (behavior #1: backfill structured edges from prose facts)
# ---------------------------------------------------------------------------


async def run_memory_curation(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Backfill structured entity edges from existing prose facts.

    Scans ``relationship.facts`` for active rows that have a non-NULL
    ``object_entity_id`` and a predicate that can be mapped to a registered
    relational predicate in ``relationship.entity_predicate_registry``.  For
    each fact that has no corresponding active triple in
    ``relationship.entity_facts``, the job proposes the edge via
    :func:`~butlers.tools.relationship.relationship_assert_fact.relationship_assert_fact`.

    **Mutation policy**: every edge is proposed through ``relationship_assert_fact``.
    This means:
    - Owner-entity subjects: always routed to ``pending_actions`` for approval
      (RFC 0017 §2.3 owner carve-out).
    - Non-owner kinship edges (``parent-of``, ``child-of``, ``family-of``) with
      ``conf < 0.8``: also routed to ``pending_actions`` (family confidence gate).
    - All other non-owner edges with ``conf ≥ 0.8``: written directly.

    The job is idempotent: repeated runs skip edges that are already active.

    Behavior #1 of the memory-curation task (bead bu-34dvk).  Deferred
    behaviors (entity dedup/merge, fact retraction, RFC-0017 surfacing,
    episodic predicate detection) are tracked as separate follow-up beads.

    Args:
        db_pool: Database connection pool.

    Returns:
        Dictionary with keys: facts_scanned, edges_proposed, edges_inserted,
        edges_pending_approval, edges_unchanged, edges_skipped_no_mapping,
        edges_skipped_already_exists, errors.
    """
    from butlers.tools.relationship.relationship_assert_fact import (
        AssertOutcome,
        relationship_assert_fact,
    )

    logger.info("Running memory_curation job (backfill structured edges from prose facts)")

    stats: dict[str, Any] = {
        # object_entity_id authoring backfill phase
        "backfill_scanned": 0,
        "backfill_resolved": 0,
        "backfill_ambiguous": 0,
        "backfill_unresolved": 0,
        # edge-promotion phase
        "facts_scanned": 0,
        "edges_proposed": 0,
        "edges_inserted": 0,
        "edges_pending_approval": 0,
        "edges_unchanged": 0,
        "edges_skipped_no_mapping": 0,
        "edges_skipped_already_exists": 0,
        "errors": 0,
    }

    # -----------------------------------------------------------------------
    # Step 0: Authoring backfill — resolve object_entity_id for relational
    # facts stored without it (content = entity name, direct predicate).
    #
    # This runs BEFORE the promotion sweep so that facts resolved here are
    # immediately available to the promotion loop below (same invocation).
    # -----------------------------------------------------------------------
    backfill_stats = await _backfill_object_entity_ids(db_pool)
    stats.update(backfill_stats)

    # -----------------------------------------------------------------------
    # Step 1: Fetch candidate prose facts that carry an object_entity_id.
    #
    # Scope to: validity='active', object_entity_id IS NOT NULL, predicate in
    # our known set (_DIRECT_OR_ALIAS_PREDICATES | _PROSE_PREDICATE_SET).
    # We include both the direct/alias predicates and the prose predicates so
    # a single query fetches everything we need.
    # -----------------------------------------------------------------------
    candidate_predicates = sorted(_DIRECT_OR_ALIAS_PREDICATES | _PROSE_PREDICATE_SET)

    try:
        rows = await db_pool.fetch(
            """
            SELECT
                f.id            AS fact_id,
                f.entity_id     AS subject_entity_id,
                f.object_entity_id,
                f.predicate,
                f.content,
                f.scope
            FROM facts f
            WHERE f.validity = 'active'
              AND f.object_entity_id IS NOT NULL
              AND f.predicate = ANY($1::text[])
            ORDER BY f.created_at ASC NULLS LAST
            """,
            candidate_predicates,
        )
    except Exception:
        logger.exception("memory_curation: failed to query candidate facts")
        stats["errors"] += 1
        return stats

    stats["facts_scanned"] = len(rows)
    logger.info("memory_curation: found %d candidate facts to inspect", len(rows))

    if not rows:
        logger.info("memory_curation: no candidate facts found — nothing to backfill")
        _stamp_checkpoint(db_pool)
        return stats

    # -----------------------------------------------------------------------
    # Step 2: For each candidate fact, determine the target edge predicate.
    #
    # Predicates in _DIRECT_OR_ALIAS_PREDICATES are forwarded to
    # relationship_assert_fact directly (it handles alias normalisation).
    # Predicates in _PROSE_PREDICATE_SET require content keyword analysis.
    # -----------------------------------------------------------------------
    for row in rows:
        subject_entity_id: uuid.UUID | None = row["subject_entity_id"]
        object_entity_id: uuid.UUID = row["object_entity_id"]
        predicate: str = row["predicate"]
        content: str = row["content"] or ""
        fact_id = row["fact_id"]

        if subject_entity_id is None:
            # No subject entity — cannot assert a triple without a subject.
            logger.debug(
                "memory_curation: skipping fact %s — subject_entity_id is NULL",
                fact_id,
            )
            stats["edges_skipped_no_mapping"] += 1
            continue

        # Determine target predicate and confidence.
        if predicate in _DIRECT_OR_ALIAS_PREDICATES:
            # Pass through; relationship_assert_fact normalises aliases internally.
            target_predicate = predicate
            conf = 1.0
        elif predicate in _PROSE_PREDICATE_SET:
            inferred = _infer_predicate_from_prose(predicate, content)
            if inferred is None:
                logger.debug(
                    "memory_curation: no mapping for prose predicate=%r content=%r — skipping",
                    predicate,
                    content[:80],
                )
                stats["edges_skipped_no_mapping"] += 1
                continue
            target_predicate, conf = inferred
        else:
            # Unreachable because of the SQL filter, but defensive.
            stats["edges_skipped_no_mapping"] += 1
            continue

        # -----------------------------------------------------------------------
        # Step 3: Propose the edge through the central writer.
        #
        # relationship_assert_fact handles:
        # - Predicate validation against entity_predicate_registry
        # - Idempotency (unchanged outcome if the triple already exists)
        # - Owner carve-out (pending_approval for owner-entity subjects)
        # - Family confidence gate (pending_approval for kinship at low conf)
        # -----------------------------------------------------------------------
        stats["edges_proposed"] += 1
        why = (
            f"Memory curation backfill: found an active `{predicate}` prose fact "
            f"(id={fact_id}) with a linked entity but no corresponding structured "
            f"edge in `relationship.entity_facts`. Approve to create the "
            f"`{target_predicate}` edge so the entity graph reflects this "
            f"relationship. Rejecting will cause this proposal to recur on the "
            f"next curation run until a matching active edge exists."
        )
        evidence = [
            {"type": "text", "ref": item, "note": "Memory curation backfill evidence."}
            for item in (
                "source=memory_curation_backfill",
                f"prose_fact.id={fact_id}",
                f"prose_predicate={predicate}",
                f"inferred_edge_predicate={target_predicate}",
                f"conf={conf}",
                f"content_preview={content[:120]}",
            )
        ]

        try:
            result = await relationship_assert_fact(
                db_pool,
                subject_entity_id,
                target_predicate,
                str(object_entity_id),
                src="memory_curation",
                object_kind="entity",
                conf=conf,
                verified=False,
                why=why,
                evidence=evidence,
            )

            if result.outcome == AssertOutcome.pending_approval:
                stats["edges_pending_approval"] += 1
                logger.debug(
                    "memory_curation: pending_approval for subject=%s predicate=%s object=%s",
                    subject_entity_id,
                    target_predicate,
                    object_entity_id,
                )
            elif result.outcome in (AssertOutcome.inserted, AssertOutcome.superseded):
                stats["edges_inserted"] += 1
                logger.debug(
                    "memory_curation: %s subject=%s predicate=%s object=%s fact_id=%s",
                    result.outcome.value,
                    subject_entity_id,
                    target_predicate,
                    object_entity_id,
                    result.fact_id,
                )
            elif result.outcome == AssertOutcome.unchanged:
                stats["edges_unchanged"] += 1
                logger.debug(
                    "memory_curation: unchanged (already active) subject=%s predicate=%s object=%s",
                    subject_entity_id,
                    target_predicate,
                    object_entity_id,
                )
            else:
                logger.warning(
                    "memory_curation: unexpected outcome=%s for fact %s",
                    result.outcome,
                    fact_id,
                )
        except ValueError as exc:
            # Unregistered predicate or invalid conf — log and skip.
            logger.warning(
                "memory_curation: skipping fact %s — relationship_assert_fact rejected: %s",
                fact_id,
                exc,
            )
            stats["edges_skipped_no_mapping"] += 1
        except Exception:
            logger.exception(
                "memory_curation: error proposing edge for fact %s subject=%s predicate=%s",
                fact_id,
                subject_entity_id,
                target_predicate,
            )
            stats["errors"] += 1

    # Persist checkpoint timestamp (best-effort).
    try:
        await state_set(db_pool, _CURATION_STATE_KEY, datetime.now(UTC).isoformat())
    except Exception:
        logger.warning(
            "memory_curation: failed to write checkpoint key=%s",
            _CURATION_STATE_KEY,
            exc_info=True,
        )

    logger.info(
        "memory_curation complete: "
        "backfill_scanned=%d backfill_resolved=%d backfill_ambiguous=%d backfill_unresolved=%d "
        "scanned=%d proposed=%d inserted=%d "
        "pending_approval=%d unchanged=%d skipped_no_mapping=%d "
        "skipped_already_exists=%d errors=%d",
        stats["backfill_scanned"],
        stats["backfill_resolved"],
        stats["backfill_ambiguous"],
        stats["backfill_unresolved"],
        stats["facts_scanned"],
        stats["edges_proposed"],
        stats["edges_inserted"],
        stats["edges_pending_approval"],
        stats["edges_unchanged"],
        stats["edges_skipped_no_mapping"],
        stats["edges_skipped_already_exists"],
        stats["errors"],
    )
    return stats


# ---------------------------------------------------------------------------
# Pending-actions curation job (behavior #4: RFC-0017 owner carve-out expiry)
# ---------------------------------------------------------------------------

# Surface pending_actions whose expires_at is within this many hours of now.
_PENDING_ACTIONS_WARN_HOURS = 24

# State key for recording last surface timestamp (observability only; job is
# idempotent — the insight broker deduplication prevents double-notification).
_PENDING_ACTIONS_CURATION_STATE_KEY = "memory_curation.last_pending_actions_surface_at"

# Priority for pending-action expiry insights (high urgency: owner must act).
_PENDING_ACTIONS_PRIORITY = 85


def _pending_action_tool_args_for_display(value: Any) -> Any:
    """Normalize pending_actions.tool_args JSONB for operator-facing display."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


async def run_pending_actions_curation(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Surface owner carve-out pending_actions approaching expiry to the owner.

    Scans the ``pending_actions`` table for rows with ``status='pending'``
    whose ``expires_at`` is within the next 24 hours.  For each such row,
    proposes an insight candidate via the durable insight broker so the owner
    receives a Telegram notification and has a second chance to review before
    the action silently expires.

    Aligns with RFC-0017 §2.3 intent: owner-contact mutations are queued as
    pending_actions rather than applied directly, but they expire silently after
    72 h if never reviewed.  This curation pass surfaces the ones about to expire.

    Args:
        db_pool: Database connection pool (relationship schema context).

    Returns:
        Dictionary with keys: scanned, surfaced, skipped_no_expiry,
        skipped_not_approaching, errors.
    """
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info(
        "Running pending_actions_curation job (RFC-0017 §2.3 expiry surface, warn_hours=%d)",
        _PENDING_ACTIONS_WARN_HOURS,
    )

    stats: dict[str, Any] = {
        "scanned": 0,
        "surfaced": 0,
        "skipped_no_expiry": 0,
        "skipped_not_approaching": 0,
        "skipped_already_expired": 0,
        "errors": 0,
    }

    now_utc = datetime.now(UTC)
    warn_cutoff = now_utc + timedelta(hours=_PENDING_ACTIONS_WARN_HOURS)

    # Fetch all pending actions regardless of expires_at (we filter in Python so
    # we can increment skipped_no_expiry accurately for observability).
    try:
        rows = await db_pool.fetch(
            """
            SELECT
                id,
                tool_name,
                tool_args,
                agent_summary,
                why,
                requested_at,
                expires_at
            FROM pending_actions
            WHERE status = 'pending'
            ORDER BY expires_at ASC NULLS LAST
            """
        )
    except Exception:
        logger.exception("pending_actions_curation: failed to query pending_actions")
        stats["errors"] += 1
        return stats

    stats["scanned"] = len(rows)
    logger.info("pending_actions_curation: found %d pending rows to inspect", len(rows))

    if not rows:
        logger.info("pending_actions_curation: no pending actions found — nothing to surface")
        return stats

    for row in rows:
        action_id = row["id"]
        tool_name: str = row["tool_name"]
        expires_at = row["expires_at"]  # datetime | None

        # Skip rows with no expiry — they cannot silently expire.
        if expires_at is None:
            logger.debug("pending_actions_curation: skipping action %s — no expires_at", action_id)
            stats["skipped_no_expiry"] += 1
            continue

        # Normalise to UTC-aware if the DB returns a naive datetime.
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)

        # Skip rows that have already expired — the insight broker requires a
        # future expires_at, and there is nothing actionable the owner can do.
        if expires_at <= now_utc:
            logger.warning(
                "pending_actions_curation: action %s (tool=%s) already expired at %s — skipping",
                action_id,
                tool_name,
                expires_at.isoformat(),
            )
            stats["skipped_already_expired"] += 1
            continue

        # Skip rows that are not yet approaching expiry.
        if expires_at > warn_cutoff:
            logger.debug(
                "pending_actions_curation: skipping action %s — expires_at %s "
                "is beyond warn cutoff %s",
                action_id,
                expires_at.isoformat(),
                warn_cutoff.isoformat(),
            )
            stats["skipped_not_approaching"] += 1
            continue

        # Calculate human-readable time remaining (expires_at > now is guaranteed here).
        delta = expires_at - now_utc
        hours_left = int(delta.total_seconds() // 3600)
        minutes_left = int((delta.total_seconds() % 3600) // 60)
        if hours_left > 0:
            time_remaining = f"{hours_left}h {minutes_left}m"
        else:
            time_remaining = f"{minutes_left}m"

        try:
            why_text = row["why"] or row["agent_summary"] or "(no reason recorded)"
            tool_args_display = json.dumps(
                _pending_action_tool_args_for_display(row["tool_args"]),
                ensure_ascii=False,
            )

            message = (
                f"Pending action expiring soon ({time_remaining} remaining):\n"
                f"Tool: {tool_name}\n"
                f"Args: {tool_args_display}\n"
                f"Reason: {why_text}\n"
                f"Action ID: {action_id}\n\n"
                "This was queued for your review (RFC-0017 owner carve-out). "
                "Approve or reject it before it expires."
            )

            dedup_key = f"relationship:pending-action-expiry:{action_id}"

            result = await propose_insight_candidate(
                db_pool,
                origin_butler="relationship",
                priority=_PENDING_ACTIONS_PRIORITY,
                category="pending-action-expiry",
                dedup_key=dedup_key,
                message=message,
                expires_at=expires_at,
                cooldown_days=None,  # No cooldown: each expiry window is a unique event
            )
            status = result.get("status", "error")
            if status == "accepted":
                stats["surfaced"] += 1
                logger.info(
                    "pending_actions_curation: surfaced action %s (tool=%s, "
                    "expires=%s, time_remaining=%s)",
                    action_id,
                    tool_name,
                    expires_at.isoformat(),
                    time_remaining,
                )
            elif status == "filtered":
                # Verbosity off or cooldown active — still counts as an attempt.
                logger.debug(
                    "pending_actions_curation: action %s filtered: %s",
                    action_id,
                    result.get("reason", "unknown"),
                )
                stats["surfaced"] += 1  # We tried; dedup/budget gated it
            else:
                logger.warning(
                    "pending_actions_curation: propose_insight_candidate error for action %s: %s",
                    action_id,
                    result.get("reason", "unknown"),
                )
                stats["errors"] += 1
        except Exception:
            logger.exception(
                "pending_actions_curation: error surfacing action %s (tool=%s)",
                action_id,
                tool_name,
            )
            stats["errors"] += 1

    # Persist checkpoint timestamp (best-effort).
    try:
        await state_set(db_pool, _PENDING_ACTIONS_CURATION_STATE_KEY, now_utc.isoformat())
    except Exception:
        logger.warning(
            "pending_actions_curation: failed to write checkpoint key=%s",
            _PENDING_ACTIONS_CURATION_STATE_KEY,
            exc_info=True,
        )

    logger.info(
        "pending_actions_curation complete: scanned=%d surfaced=%d "
        "skipped_no_expiry=%d skipped_not_approaching=%d "
        "skipped_already_expired=%d errors=%d",
        stats["scanned"],
        stats["surfaced"],
        stats["skipped_no_expiry"],
        stats["skipped_not_approaching"],
        stats["skipped_already_expired"],
        stats["errors"],
    )
    return stats


# ---------------------------------------------------------------------------
# Fact retraction curation job (behavior #3: contradicted + low-confidence facts)
# ---------------------------------------------------------------------------

# Facts with confidence below this threshold are flagged for owner review.
# Deliberately conservative (0.6) — genuine uncertainty, not "needs cleanup".
_RETRACTION_LOW_CONF_THRESHOLD: float = 0.6

# The ``relationship.facts`` store is predominantly an APPEND-ONLY, multi-valued
# memory/log store: predicates such as ``activity`` and ``interaction_*`` carry
# many active rows per (entity, predicate) by design (a person has many
# interactions; an entity accumulates many activity-log entries). "Contradiction"
# — two active rows on the same (entity, predicate) with differing content — is
# only meaningful for FUNCTIONAL (single-valued) predicates, where at most one
# value can be true at a time.
#
# Treating multi-valued predicates as contradictions produced thousands of false
# retraction proposals overnight (one ``pending_actions`` row per log entry).
# Contradiction detection is therefore GATED to this explicit allowlist of
# functional property predicates. Any predicate NOT listed here (logs,
# interactions, notes, and every unregistered predicate) is never treated as a
# contradiction. Add a predicate here ONLY when it holds at most one true value
# per entity at a time.
#
# IMPORTANT — scope of this fail-safe:
# This allowlist guards CONTRADICTION DETECTION only (the "two active rows with
# differing content" check).  The LOW-CONFIDENCE scan in
# ``run_fact_retraction_curation()`` is entirely predicate-agnostic: it flags any
# active fact whose ``confidence`` is below ``_RETRACTION_LOW_CONF_THRESHOLD``
# (0.6) regardless of predicate.  A connector that writes many low-confidence
# multi-valued rows (e.g. log rows extracted with low certainty) could refill the
# pending_actions queue even though those predicates are not listed here.  The
# two scans are independent; this allowlist does not protect against the
# low-confidence path.
_CONTRADICTION_FUNCTIONAL_PREDICATES: frozenset[str] = frozenset(
    {
        "workplace",
        "employer",
        "job_title",
        "current_role",
        "relationship_status",
        "marital_status",
        "birthday",
        "home_city",
        "home_location",
        "nationality",
    }
)

# State key for the checkpoint timestamp (observability; job is idempotent via
# pending_actions dedup — re-running is safe).
_RETRACTION_CURATION_STATE_KEY = "memory_curation.last_retraction_curation_at"

# Priority for retraction-review insights (lower than pending-action expiry but
# higher than stale-contact, since contradictions imply data integrity issues).
_RETRACTION_PRIORITY_CONTRADICTION = 75
_RETRACTION_PRIORITY_LOW_CONF = 50

# Insight expires after this many days (owner has a week to review).
_RETRACTION_INSIGHT_EXPIRES_DAYS = 7


async def run_fact_retraction_curation(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Flag contradicted and low-confidence facts for owner review.

    Scans ``relationship.facts`` (the prose-fact / property-fact store) for:

    **Contradictions:** Two or more active rows for the same ``(entity_id,
    predicate)`` pair but with differing ``content`` — restricted to FUNCTIONAL
    (single-valued) predicates in :data:`_CONTRADICTION_FUNCTIONAL_PREDICATES`.
    The ``facts`` store is predominantly multi-valued log data (``activity``,
    ``interaction_*``), where many active rows per (entity, predicate) is normal;
    those predicates are never treated as contradictions.

    **Low confidence:** Active rows whose ``confidence`` column is below
    :data:`_RETRACTION_LOW_CONF_THRESHOLD` (0.6 by default).  Such facts
    were flagged as uncertain at extraction time and may represent
    mis-extractions (the live example: 'has a son' inferred as a parent-of
    edge when the owner has no son).

    **Mutation policy:**

    * NON-owner flagged facts park a ``pending_actions`` row
      (``tool_name='memory_forget'``, ``fact_id`` as the argument) plus an
      insight candidate; the owner explicitly approves each retraction. Dedup:
      a new row is skipped when a ``status='pending'`` row already exists for the
      same ``fact_id``.
    * OWNER-entity flagged facts are auto-resolved by soft retraction
      (``validity='retracted'``) without parking — this job is a trusted
      internal source operating only on the owner's own stored data (RFC 0017
      §2.3 parks owner writes only from UNtrusted sources). For contradiction
      groups the highest-confidence row is kept and the losers retracted; a
      single summary insight is surfaced. Retraction is reversible.

    Args:
        db_pool: Database connection pool (relationship butler schema context).

    Returns:
        Dictionary with keys: facts_scanned_contradiction, facts_scanned_low_conf,
        contradictions_found, low_conf_found, flagged_new, skipped_already_pending,
        owner_auto_retracted, errors.
    """
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info(
        "Running fact_retraction_curation job "
        "(contradiction + low-confidence facts, threshold=%.2f)",
        _RETRACTION_LOW_CONF_THRESHOLD,
    )

    stats: dict[str, Any] = {
        "facts_scanned_contradiction": 0,
        "facts_scanned_low_conf": 0,
        "contradictions_found": 0,
        "low_conf_found": 0,
        "flagged_new": 0,
        "skipped_already_pending": 0,
        "owner_auto_retracted": 0,
        "errors": 0,
    }

    now_utc = datetime.now(UTC)
    expires_at = now_utc + timedelta(days=_RETRACTION_INSIGHT_EXPIRES_DAYS)

    # The owner's own facts are auto-resolved by this trusted-internal job rather
    # than parked (see _RETRACTION_CURATION_SOURCE). Resolve the owner entity once;
    # on any error treat as "no owner" so every flag falls back to the safe
    # park-for-approval path.
    owner_entity_id: uuid.UUID | None = None
    try:
        owner_entity_id = await db_pool.fetchval(
            "SELECT id FROM public.entities WHERE 'owner' = ANY(roles) LIMIT 1"
        )
    except Exception:
        logger.warning(
            "fact_retraction_curation: owner-entity lookup failed; "
            "owner facts will park for approval instead of auto-resolving",
            exc_info=True,
        )

    # -----------------------------------------------------------------------
    # Step 1: Detect contradictions.
    #
    # A contradiction is: two or more active rows on the same (entity_id,
    # predicate) with different content.  We flag ALL active rows in such
    # groups — the owner decides which (if any) to retract.  Rows without an
    # entity_id are ignored (they cannot be reliably deduped across contacts).
    # -----------------------------------------------------------------------
    try:
        contradiction_rows = await db_pool.fetch(
            """
            SELECT
                f.id        AS fact_id,
                f.entity_id,
                f.predicate,
                f.content,
                f.confidence,
                f.metadata,
                COUNT(*) OVER (
                    PARTITION BY f.entity_id, f.predicate
                ) AS group_size
            FROM facts f
            WHERE f.validity  = 'active'
              AND f.scope     = 'relationship'
              AND f.entity_id IS NOT NULL
              AND f.predicate = ANY($1::text[])
              AND EXISTS (
                  SELECT 1 FROM facts f2
                  WHERE f2.entity_id  = f.entity_id
                    AND f2.predicate  = f.predicate
                    AND f2.validity   = 'active'
                    AND f2.scope      = 'relationship'
                    AND f2.content   <> f.content
                    AND f2.id        <> f.id
              )
            ORDER BY f.entity_id, f.predicate, f.confidence ASC NULLS LAST
            """,
            sorted(_CONTRADICTION_FUNCTIONAL_PREDICATES),
        )
    except Exception:
        logger.exception("fact_retraction_curation: failed to query contradiction facts")
        stats["errors"] += 1
        return stats

    stats["facts_scanned_contradiction"] = len(contradiction_rows)
    stats["contradictions_found"] = len(contradiction_rows)
    logger.info(
        "fact_retraction_curation: found %d contradiction-group rows",
        len(contradiction_rows),
    )

    # -----------------------------------------------------------------------
    # Step 2: Detect low-confidence facts.
    #
    # Active facts whose confidence is below the threshold but are NOT already
    # in a contradiction group (to avoid double-flagging the same row).
    # -----------------------------------------------------------------------
    # Collect the UUIDs already surfaced by the contradiction query so we can
    # avoid issuing duplicate pending_actions for the same fact.
    contradiction_fact_ids: set[uuid.UUID] = {row["fact_id"] for row in contradiction_rows}

    try:
        low_conf_rows = await db_pool.fetch(
            """
            SELECT
                f.id        AS fact_id,
                f.entity_id,
                f.predicate,
                f.content,
                f.confidence,
                f.metadata
            FROM facts f
            WHERE f.validity   = 'active'
              AND f.scope      = 'relationship'
              AND f.confidence IS NOT NULL
              AND f.confidence  < $1
            ORDER BY f.confidence ASC NULLS LAST
            """,
            _RETRACTION_LOW_CONF_THRESHOLD,
        )
    except Exception:
        logger.exception("fact_retraction_curation: failed to query low-confidence facts")
        stats["errors"] += 1
        return stats

    # Exclude facts already picked up by the contradiction scan.
    low_conf_rows = [row for row in low_conf_rows if row["fact_id"] not in contradiction_fact_ids]

    stats["facts_scanned_low_conf"] = len(low_conf_rows)
    stats["low_conf_found"] = len(low_conf_rows)
    logger.info(
        "fact_retraction_curation: found %d low-confidence facts (threshold=%.2f)",
        len(low_conf_rows),
        _RETRACTION_LOW_CONF_THRESHOLD,
    )

    # -----------------------------------------------------------------------
    # Step 3: Resolve each flagged fact.
    #
    # POLICY:
    #   • NON-owner facts: park a pending_actions row (deduped) + surface an
    #     insight candidate. The owner decides which (if any) to retract.
    #   • OWNER-entity facts: auto-resolve (soft, reversible retraction) without
    #     parking — this job is a trusted internal source operating only on the
    #     owner's own stored data (RFC 0017 §2.3 parks owner writes only from
    #     UNtrusted sources). For contradiction groups we keep the
    #     highest-confidence row and retract the losers; for low-confidence we
    #     retract the flagged row.
    # -----------------------------------------------------------------------
    all_flagged = [("contradiction", row) for row in contradiction_rows] + [
        ("low_confidence", row) for row in low_conf_rows
    ]

    # Per contradiction group, pick the row to KEEP (highest confidence, then
    # highest fact_id for determinism). Only used for owner-entity auto-resolution.
    contradiction_winners: dict[tuple[Any, str], uuid.UUID] = {}
    _winner_conf: dict[tuple[Any, str], float] = {}
    for row in contradiction_rows:
        key = (row["entity_id"], row["predicate"])
        conf = row["confidence"] if row["confidence"] is not None else -1.0
        cur = _winner_conf.get(key)
        if (
            cur is None
            or conf > cur
            or (conf == cur and str(row["fact_id"]) > str(contradiction_winners[key]))
        ):
            _winner_conf[key] = conf
            contradiction_winners[key] = row["fact_id"]

    async def _ensure_pending_action(
        fact_id: uuid.UUID,
        predicate: str,
        content: str,
        confidence: float | None,
        flag_reason: str,
    ) -> str:
        """Create or return existing pending_actions row for this fact.

        Returns 'new', 'existing', or 'error'.
        """
        try:
            async with db_pool.acquire() as conn:
                # Dedup check: pending row already exists for this fact_id?
                # Pass the dict directly so asyncpg uses the jsonb codec (same pattern
                # as _create_pending_action in relationship_assert_fact.py).
                existing = await conn.fetchval(
                    """
                    SELECT id FROM pending_actions
                     WHERE tool_name = 'memory_forget'
                       AND status    = 'pending'
                       AND (tool_args ->> 'memory_id') = $1
                     LIMIT 1
                    """,
                    str(fact_id),
                )
                if existing is not None:
                    return "existing"

                action_id = uuid.uuid4()
                pending_now = datetime.now(UTC)
                action_expires_at = pending_now + timedelta(hours=72)

                conf_display = f"{confidence:.3f}" if confidence is not None else "null"
                why = (
                    f"Memory curation flagged this fact for owner review "
                    f"(reason: {flag_reason}). "
                    f"Predicate: {predicate!r}. "
                    f"Confidence: {conf_display}. "
                    f"Content preview: {content[:120]}. "
                    "Approving will retract this fact (mark validity='retracted'). "
                    "Rejecting keeps the fact active."
                )
                evidence = [
                    {"type": "text", "ref": item, "note": "Fact retraction evidence."}
                    for item in (
                        "source=fact_retraction_curation",
                        f"flag_reason={flag_reason}",
                        f"fact_id={fact_id}",
                        f"predicate={predicate}",
                        f"confidence={conf_display}",
                        f"content_preview={content[:120]}",
                    )
                ]
                # Atomic action + delivery-intent admission. The dedup read
                # above has no transactional dependency on it.
                await park_pending_action(
                    db_pool,
                    action_id=action_id,
                    tool_name="memory_forget",
                    tool_args={"memory_type": "fact", "memory_id": str(fact_id)},
                    agent_summary=(
                        f"Retract fact {fact_id} ({flag_reason}): {predicate!r} — {content[:60]}"
                    ),
                    requested_at=pending_now,
                    expires_at=action_expires_at,
                    session_id=get_current_runtime_session_id(),
                    why=why,
                    evidence=evidence,
                    origin_butler=_ORIGIN_BUTLER,
                    approval_push_runtime=get_current_approval_push_runtime(),
                )
                return "new"
        except Exception:
            logger.exception(
                "fact_retraction_curation: error creating pending_action for fact %s",
                fact_id,
            )
            return "error"

    async def _auto_retract_owner_fact(fact_id: uuid.UUID) -> bool:
        """Soft-retract an owner-entity fact (mark validity='retracted').

        Idempotent: only flips rows still 'active', leaving an already
        'retracted'/'superseded' row untouched -- unlike memory_forget's
        unconditional UPDATE, which has no such guard. When a row is actually
        flipped, cascades the same memory_catalog disownment + entity_graph_edges
        deletion forget_memory() performs, in the same transaction (bu-9ltqm).
        Returns True on success, False on DB error.
        """
        from butlers.modules.memory.storage import cascade_fact_retraction

        try:
            async with db_pool.acquire() as conn:
                async with conn.transaction():
                    row = await conn.fetchrow(
                        "UPDATE facts SET validity = 'retracted' "
                        "WHERE id = $1 AND validity = 'active' RETURNING id",
                        fact_id,
                    )
                    if row is not None:
                        await cascade_fact_retraction(conn, [row["id"]])
            return True
        except Exception:
            logger.exception(
                "fact_retraction_curation: owner auto-retract failed for fact %s",
                fact_id,
            )
            return False

    for flag_reason, row in all_flagged:
        fact_id: uuid.UUID = row["fact_id"]
        entity_id: uuid.UUID | None = row.get("entity_id")
        predicate: str = row["predicate"]
        content: str = row["content"] or ""
        confidence: float | None = row["confidence"]

        # Owner-entity carve-out: this trusted-internal job auto-resolves the
        # owner's own facts instead of parking them for approval.
        if owner_entity_id is not None and entity_id == owner_entity_id:
            if (
                flag_reason == "contradiction"
                and contradiction_winners.get((entity_id, predicate)) == fact_id
            ):
                # Keep the winning row in the contradiction group.
                continue
            if await _auto_retract_owner_fact(fact_id):
                stats["owner_auto_retracted"] += 1
            else:
                stats["errors"] += 1
            continue

        outcome = await _ensure_pending_action(
            fact_id=fact_id,
            predicate=predicate,
            content=content,
            confidence=confidence,
            flag_reason=flag_reason,
        )

        if outcome == "error":
            stats["errors"] += 1
            continue
        if outcome == "existing":
            stats["skipped_already_pending"] += 1
            logger.debug(
                "fact_retraction_curation: skipping fact %s — pending_action already exists",
                fact_id,
            )
            continue

        # New pending_action created; also surface an insight candidate.
        stats["flagged_new"] += 1

        entity_display = str(entity_id) if entity_id is not None else "(no entity)"
        conf_display = f"{confidence:.3f}" if confidence is not None else "unknown"

        if flag_reason == "contradiction":
            insight_message = (
                f"Contradicted fact flagged for review:\n"
                f"Entity: {entity_display}\n"
                f"Predicate: {predicate!r}\n"
                f"Content: {content[:120]}\n"
                f"Confidence: {conf_display}\n"
                f"Fact ID: {fact_id}\n\n"
                "Multiple active facts on this entity+predicate have conflicting content. "
                "Review and approve retraction of incorrect facts via pending_actions."
            )
            dedup_key = f"relationship:fact-contradiction:{fact_id}"
            priority = _RETRACTION_PRIORITY_CONTRADICTION
        else:
            insight_message = (
                f"Low-confidence fact flagged for review:\n"
                f"Entity: {entity_display}\n"
                f"Predicate: {predicate!r}\n"
                f"Content: {content[:120]}\n"
                f"Confidence: {conf_display} (below threshold {_RETRACTION_LOW_CONF_THRESHOLD})\n"
                f"Fact ID: {fact_id}\n\n"
                "This fact was extracted with low confidence and may be incorrect. "
                "Review and approve retraction if the fact is wrong via pending_actions."
            )
            dedup_key = f"relationship:fact-low-conf:{fact_id}"
            priority = _RETRACTION_PRIORITY_LOW_CONF

        try:
            result = await propose_insight_candidate(
                db_pool,
                origin_butler="relationship",
                priority=priority,
                category=f"fact-retraction-{flag_reason}",
                dedup_key=dedup_key,
                message=insight_message,
                expires_at=expires_at,
                cooldown_days=7,  # Re-surface at most once a week per fact
            )
            status = result.get("status", "error")
            if status not in ("accepted", "filtered"):
                logger.warning(
                    "fact_retraction_curation: propose_insight_candidate error for fact %s: %s",
                    fact_id,
                    result.get("reason", "unknown"),
                )
                stats["errors"] += 1
        except Exception:
            logger.exception(
                "fact_retraction_curation: error surfacing insight for fact %s",
                fact_id,
            )
            stats["errors"] += 1

    # One transparency note when owner facts were auto-resolved (reversible).
    if stats["owner_auto_retracted"] > 0:
        try:
            await propose_insight_candidate(
                db_pool,
                origin_butler="relationship",
                priority=_RETRACTION_PRIORITY_LOW_CONF,
                category="fact-retraction-owner-auto",
                dedup_key=f"relationship:fact-owner-auto:{now_utc.date().isoformat()}",
                message=(
                    f"Memory curation auto-cleaned {stats['owner_auto_retracted']} "
                    "conflicting/low-confidence fact(s) on your own entity "
                    "(trusted internal cleanup; soft-retracted and reversible). "
                    "No action needed."
                ),
                expires_at=expires_at,
                cooldown_days=1,
            )
        except Exception:
            logger.warning(
                "fact_retraction_curation: owner auto-retract summary insight failed",
                exc_info=True,
            )

    # Persist checkpoint timestamp (best-effort).
    try:
        await state_set(db_pool, _RETRACTION_CURATION_STATE_KEY, now_utc.isoformat())
    except Exception:
        logger.warning(
            "fact_retraction_curation: failed to write checkpoint key=%s",
            _RETRACTION_CURATION_STATE_KEY,
            exc_info=True,
        )

    logger.info(
        "fact_retraction_curation complete: "
        "contradiction_rows=%d low_conf_rows=%d flagged_new=%d "
        "skipped_already_pending=%d owner_auto_retracted=%d errors=%d",
        stats["contradictions_found"],
        stats["low_conf_found"],
        stats["flagged_new"],
        stats["skipped_already_pending"],
        stats["owner_auto_retracted"],
        stats["errors"],
    )
    return stats


# ---------------------------------------------------------------------------
# Entity dedup curation constants
# ---------------------------------------------------------------------------

# State key for the checkpoint timestamp (observability; job is idempotent via
# pending_actions dedup — re-running is safe).
_ENTITY_DEDUP_CURATION_STATE_KEY = "memory_curation.last_entity_dedup_at"

# Insight priority for duplicate-entity merge candidates.
_ENTITY_DEDUP_PRIORITY = 80

# Pending-action and insight TTL for dedup candidates.
_ENTITY_DEDUP_EXPIRES_DAYS = 14

# Levenshtein distance threshold for "near-identical" canonical name matching.
# Names within this many single-character edits of each other are flagged.
_ENTITY_DEDUP_LEVENSHTEIN_THRESHOLD = 2

# Minimum canonical_name length (after normalisation) for near-identical matching.
# Pairs where either name is shorter than this threshold are skipped for the
# Levenshtein near-identical check.  Short names (e.g. "Sam", "Pam", "Jon",
# "Jan") have a high false-positive rate because a single-character substitution
# changes 33 % of the name — these should NOT be flagged as near-identical merge
# candidates even if their edit distance is within _ENTITY_DEDUP_LEVENSHTEIN_THRESHOLD.
# Exact (case-insensitive) duplicates are caught in the separate exact-match step
# above and are always surfaced regardless of name length.
# A threshold of 5 allows common real-world 5-character names like "Chloe" to
# still participate in near-identical matching while excluding 3-4 character names.
_ENTITY_DEDUP_MIN_NAME_LEN_FOR_NEAR_MATCH = 5


def _levenshtein(a: str, b: str) -> int:
    """Compute Levenshtein edit distance between two strings (pure Python).

    O(len(a) * len(b)) time and O(len(b)) space.  Adequate for short name
    comparisons; entity names are typically < 100 characters.
    """
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(
                prev[j] + 1,
                curr[j - 1] + 1,
                prev[j - 1] + (0 if ca == cb else 1),
            )
        prev = curr
    return prev[len(b)]


async def run_entity_dedup_curation(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Detect duplicate entities and surface merge candidates for owner review.

    **Behavior #2 — entity dedup/merge.**

    Scans ``public.entities`` for entities whose ``canonical_name`` is either:

    * **Exact duplicate** — two or more entities share the same
      ``LOWER(TRIM(canonical_name))``.
    * **Near-identical** — two entities have ``canonical_name`` values within
      :data:`_ENTITY_DEDUP_LEVENSHTEIN_THRESHOLD` edit-distance of each other
      (case-insensitive).

    Tombstoned entities (``metadata->>'merged_into' IS NOT NULL``) are excluded.

    For every duplicate pair detected, a ``pending_actions`` row is inserted
    with ``tool_name='memory_entity_merge'`` so the owner must explicitly approve the
    merge.  **No autonomous merge is ever performed.**  The ``tool_args``
    format matches the :func:`~butlers.modules.memory.tools.entities.entity_merge`
    call signature::

        {"source_entity_id": "<uuid>", "target_entity_id": "<uuid>"}

    Alongside each new pending_action, an insight candidate is submitted via
    :func:`~butlers.tools.switchboard.insight.broker.propose_insight_candidate`
    so the owner receives a Telegram notification.

    **Dedup guard:** before inserting, the job checks whether a current
    ``pending``, ``approved``, ``rejected``, or ``abandoned`` row already exists for the same
    ordered pair (source, target). Both the canonical callable name and the
    historic ``entity_merge`` name count during the bounded compatibility
    window. An approval that awaits execution remains the one retryable
    record; a rejection or abandonment is a durable owner decision retained
    across approval cleanup. The job does not mutate or retry either historic
    action. Expired actions remain eligible for a fresh review because expiry
    is not an owner decision.

    **Merge direction convention:** within each duplicate group, the entity
    with the highest ``created_at`` (newest) is the source (merged away) and
    the entity with the lowest ``created_at`` (oldest, canonical) is the
    target (survives).  For near-identical pairs, the same rule applies.

    Args:
        db_pool: Database connection pool (relationship butler schema context).

    Returns:
        Dictionary with keys:
          - entities_scanned: number of non-tombstoned entities examined.
          - exact_groups_found: number of exact-duplicate groups detected.
          - near_identical_pairs_found: number of near-identical pairs detected.
          - pairs_surfaced: number of new pending_actions rows created.
          - pairs_skipped_already_pending: number of pairs skipped (action exists).
          - pairs_skipped_prior_decision: number skipped by approved/rejected/abandoned history.
          - errors: number of errors during processing.
    """
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info("Running entity_dedup_curation job (detect duplicate canonical names)")

    stats: dict[str, Any] = {
        "entities_scanned": 0,
        "exact_groups_found": 0,
        "near_identical_pairs_found": 0,
        "pairs_surfaced": 0,
        "pairs_skipped_already_pending": 0,
        "pairs_skipped_prior_decision": 0,
        "errors": 0,
    }

    now_utc = datetime.now(UTC)
    expires_at = now_utc + timedelta(days=_ENTITY_DEDUP_EXPIRES_DAYS)

    # -----------------------------------------------------------------------
    # Step 1: Fetch all non-tombstoned entities.
    # -----------------------------------------------------------------------
    try:
        async with db_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, canonical_name, entity_type, roles
                  FROM public.entities
                 WHERE (metadata->>'merged_into') IS NULL
                   AND (metadata->>'tombstone') IS DISTINCT FROM 'true'
                   AND (metadata->>'deleted_at') IS NULL
                   AND TRIM(canonical_name) != ''
                 ORDER BY created_at ASC, id ASC
                """
            )
    except Exception:
        logger.exception("entity_dedup_curation: failed to query public.entities")
        stats["errors"] += 1
        return stats

    stats["entities_scanned"] = len(rows)
    logger.info("entity_dedup_curation: scanned %d non-tombstoned entities", len(rows))

    if not rows:
        logger.info("entity_dedup_curation: no entities found — nothing to check")
        try:
            await state_set(db_pool, _ENTITY_DEDUP_CURATION_STATE_KEY, now_utc.isoformat())
        except Exception:
            logger.warning(
                "entity_dedup_curation: failed to write checkpoint key=%s",
                _ENTITY_DEDUP_CURATION_STATE_KEY,
                exc_info=True,
            )
        return stats

    # -----------------------------------------------------------------------
    # Step 2: Detect exact duplicates.
    #
    # Group entities by LOWER(TRIM(canonical_name)).  Any group with > 1
    # member contains duplicate entities.  Within a group, the oldest
    # (lowest created_at, i.e. first in our ORDER BY ASC result) is the
    # canonical target; all others are sources.  We emit one pair per
    # (source, target) combination — typically one source per group.
    # -----------------------------------------------------------------------
    # Build ordered name → entity list mapping (ORDER BY created_at, id ASC preserved).
    name_groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = row["canonical_name"].strip().lower()
        name_groups.setdefault(key, []).append(
            {
                "id": str(row["id"]),
                "canonical_name": row["canonical_name"],
                "entity_type": row["entity_type"],
                "roles": list(row["roles"] or []),
            }
        )

    exact_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for _name_key, group in name_groups.items():
        if len(group) < 2:
            continue
        stats["exact_groups_found"] += 1
        target = group[0]  # oldest — survives
        for source in group[1:]:
            exact_pairs.append((source, target))

    # -----------------------------------------------------------------------
    # Step 3: Detect near-identical pairs.
    #
    # For entities NOT already in an exact-duplicate group, compare all
    # unique pairs by Levenshtein distance on their normalised canonical
    # name.  Only pairs within the threshold distance are candidates.
    # We exclude entity IDs that already appear in exact_pairs to avoid
    # double-reporting.
    # -----------------------------------------------------------------------
    exact_pair_ids: set[str] = {e["id"] for pair in exact_pairs for e in pair}

    # Collect unique groups (one representative per normalised name).
    unique_entities: list[dict[str, Any]] = [
        group[0] for key, group in name_groups.items() if group[0]["id"] not in exact_pair_ids
    ]

    near_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen_near: set[frozenset[str]] = set()
    for i, a in enumerate(unique_entities):
        for b in unique_entities[i + 1 :]:
            name_a = a["canonical_name"].strip().lower()
            name_b = b["canonical_name"].strip().lower()
            # Skip near-identical matching when either name is too short.  A
            # threshold-2 edit-distance on a 3-character name means any single-
            # character substitution is within threshold (e.g. "Sam"/"Pam",
            # "Jon"/"Jan", "Ana"/"Ava" all have distance 1 or 2), which produces
            # false positives.  Short-name exact duplicates are already caught by
            # the exact-match step above, so nothing is missed.
            if min(len(name_a), len(name_b)) < _ENTITY_DEDUP_MIN_NAME_LEN_FOR_NEAR_MATCH:
                continue
            if _levenshtein(name_a, name_b) <= _ENTITY_DEDUP_LEVENSHTEIN_THRESHOLD:
                pair_key = frozenset({a["id"], b["id"]})
                if pair_key not in seen_near:
                    seen_near.add(pair_key)
                    stats["near_identical_pairs_found"] += 1
                    # Newer entity (b, since we use created_at ASC order) is source.
                    near_pairs.append((b, a))

    all_pairs = exact_pairs + near_pairs
    if not all_pairs:
        logger.info("entity_dedup_curation: no duplicate pairs detected — nothing to surface")
        try:
            await state_set(db_pool, _ENTITY_DEDUP_CURATION_STATE_KEY, now_utc.isoformat())
        except Exception:
            logger.warning(
                "entity_dedup_curation: failed to write checkpoint key=%s",
                _ENTITY_DEDUP_CURATION_STATE_KEY,
                exc_info=True,
            )
        return stats

    logger.info(
        "entity_dedup_curation: found %d candidate pairs (exact=%d, near_identical=%d)",
        len(all_pairs),
        len(exact_pairs),
        len(near_pairs),
    )

    # -----------------------------------------------------------------------
    # Step 4: For each pair, check for existing pending_actions and insert if
    # not already present, then surface an insight candidate.
    # -----------------------------------------------------------------------
    async def _ensure_dedup_pending_action(
        source: dict[str, Any],
        target: dict[str, Any],
        match_type: str,
    ) -> str:
        """Create or return existing pending_actions row for this dedup pair.

        Returns 'new', 'existing_pending', 'existing_decision', or 'error'.
        """
        source_id = source["id"]
        target_id = target["id"]

        async def _existing_action() -> asyncpg.Record | None:
            """Return an active or owner-decided action for this ordered pair."""
            async with db_pool.acquire() as conn:
                return await conn.fetchrow(
                    """
                    SELECT id, status FROM pending_actions
                     WHERE tool_name IN ('memory_entity_merge', 'entity_merge')
                       AND status IN ('pending', 'approved', 'rejected', 'abandoned')
                       AND (tool_args ->> 'source_entity_id') = $1
                       AND (tool_args ->> 'target_entity_id') = $2
                     ORDER BY requested_at DESC, id DESC
                     LIMIT 1
                    """,
                    source_id,
                    target_id,
                )

        def _existing_outcome(existing: asyncpg.Record) -> str:
            logger.info(
                "entity_dedup_curation: retaining existing action for pair %s → %s",
                source_id,
                target_id,
                extra={
                    "existing_action_id": str(existing["id"]),
                    "existing_action_status": str(existing["status"]),
                },
            )
            return "existing_pending" if existing["status"] == "pending" else "existing_decision"

        try:
            # Preserve owner decisions and an approved-but-unexecuted action
            # for this exact merge direction. Do not turn those audit rows
            # into fresh review cards or an implicit retry.
            existing = await _existing_action()
            if existing is not None:
                return _existing_outcome(existing)

            action_id = uuid.uuid4()
            pending_now = datetime.now(UTC)
            action_expires_at = pending_now + timedelta(days=_ENTITY_DEDUP_EXPIRES_DAYS)
            deduplication_key = f"relationship:entity-dedup:{source_id}:{target_id}"

            why = (
                f"Entity dedup curation detected a potential duplicate entity pair "
                f"({match_type} match).\n"
                f"Source (newer, to be merged away): {source['canonical_name']!r} "
                f"(id={source_id}, type={source['entity_type']})\n"
                f"Target (older, to survive): {target['canonical_name']!r} "
                f"(id={target_id}, type={target['entity_type']})\n\n"
                "Approving will merge the source entity into the target: "
                "all facts, aliases, and metadata are re-pointed to the target; "
                "the source entity is tombstoned. "
                "Rejecting keeps both entities separate."
            )
            evidence = [
                {"type": "text", "ref": item, "note": "Entity dedup evidence."}
                for item in (
                    "source=entity_dedup_curation",
                    f"match_type={match_type}",
                    f"source_entity_id={source_id}",
                    f"source_canonical_name={source['canonical_name']}",
                    f"target_entity_id={target_id}",
                    f"target_canonical_name={target['canonical_name']}",
                )
            ]

            # The atomic admission helper owns the semantic-key race and
            # returns the durable winner's action/intent pair.
            try:
                admission = await park_pending_action(
                    db_pool,
                    action_id=action_id,
                    tool_name="memory_entity_merge",
                    tool_args={
                        "source_entity_id": source_id,
                        "target_entity_id": target_id,
                    },
                    agent_summary=(
                        f"Merge duplicate entity {source['canonical_name']!r} "
                        f"({match_type}) into {target['canonical_name']!r}"
                    ),
                    requested_at=pending_now,
                    expires_at=action_expires_at,
                    session_id=get_current_runtime_session_id(),
                    why=why,
                    evidence=evidence,
                    origin_butler=_ORIGIN_BUTLER,
                    approval_push_runtime=get_current_approval_push_runtime(),
                    deduplication_key=deduplication_key,
                )
                if admission.duplicate:
                    existing = await _existing_action()
                    if existing is not None:
                        return _existing_outcome(existing)
                    raise RuntimeError("duplicate approval admission has no active action")
            except asyncpg.UniqueViolationError:
                # Compatibility fallback for a pre-approvals_015 schema.
                existing = await _existing_action()
                if existing is not None:
                    return _existing_outcome(existing)
                raise
            return "new"
        except Exception:
            logger.exception(
                "entity_dedup_curation: error creating pending_action for pair %s → %s",
                source_id,
                target_id,
            )
            return "error"

    for match_type, (source, target) in [("exact", pair) for pair in exact_pairs] + [
        ("near_identical", pair) for pair in near_pairs
    ]:
        outcome = await _ensure_dedup_pending_action(source, target, match_type)

        if outcome == "error":
            stats["errors"] += 1
            continue

        if outcome == "existing_pending":
            stats["pairs_skipped_already_pending"] += 1
            logger.debug(
                "entity_dedup_curation: skipping pair %s → %s — pending_action already exists",
                source["id"],
                target["id"],
            )
            continue

        if outcome == "existing_decision":
            stats["pairs_skipped_prior_decision"] += 1
            logger.info(
                "entity_dedup_curation: skipping pair %s → %s — existing "
                "approved/rejected/abandoned pending_action preserves "
                "the owner decision or retry target",
                source["id"],
                target["id"],
            )
            continue

        # New pending_action created; surface an insight candidate.
        stats["pairs_surfaced"] += 1
        insight_message = (
            f"Duplicate entity detected ({match_type} name match):\n"
            f"• Source (newer): {source['canonical_name']!r} (id={source['id']})\n"
            f"• Target (older): {target['canonical_name']!r} (id={target['id']})\n\n"
            "A merge candidate has been queued for your review. "
            "Approve via pending_actions to merge the source into the target, "
            "or reject to keep both entities separate."
        )
        dedup_key = f"relationship:entity-dedup:{source['id']}:{target['id']}"

        try:
            result = await propose_insight_candidate(
                db_pool,
                origin_butler="relationship",
                priority=_ENTITY_DEDUP_PRIORITY,
                category="entity-dedup",
                dedup_key=dedup_key,
                message=insight_message,
                expires_at=expires_at,
                cooldown_days=7,
            )
            status = result.get("status", "error")
            if status not in ("accepted", "filtered"):
                logger.warning(
                    "entity_dedup_curation: propose_insight_candidate error for pair %s → %s: %s",
                    source["id"],
                    target["id"],
                    result.get("reason", "unknown"),
                )
                stats["errors"] += 1
        except Exception:
            logger.exception(
                "entity_dedup_curation: error surfacing insight for pair %s → %s",
                source["id"],
                target["id"],
            )
            stats["errors"] += 1

    # Persist checkpoint timestamp (best-effort).
    try:
        await state_set(db_pool, _ENTITY_DEDUP_CURATION_STATE_KEY, now_utc.isoformat())
    except Exception:
        logger.warning(
            "entity_dedup_curation: failed to write checkpoint key=%s",
            _ENTITY_DEDUP_CURATION_STATE_KEY,
            exc_info=True,
        )

    logger.info(
        "entity_dedup_curation complete: "
        "entities_scanned=%d exact_groups=%d near_identical_pairs=%d "
        "pairs_surfaced=%d skipped_already_pending=%d skipped_prior_decision=%d errors=%d",
        stats["entities_scanned"],
        stats["exact_groups_found"],
        stats["near_identical_pairs_found"],
        stats["pairs_surfaced"],
        stats["pairs_skipped_already_pending"],
        stats["pairs_skipped_prior_decision"],
        stats["errors"],
    )
    return stats


# ---------------------------------------------------------------------------
# Email identity enrichment job (bu-qeaou): raise email sender -> entity match
# rate by proposing entity creation/linking for recurring human correspondents.
# ---------------------------------------------------------------------------

_EMAIL_ENRICHMENT_STATE_KEY = "email_identity_enrichment.last_run_at"
_EMAIL_ENRICHMENT_PRIORITY = 40
_EMAIL_ENRICHMENT_EXPIRES_DAYS = 7
_EMAIL_ENRICHMENT_INSIGHT_COOLDOWN_DAYS = 30
# This limits newly-created, human-gated pending actions rather than raw sender
# candidates. Applying it after the existing eligibility/idempotency gates keeps
# the established priority ordering while preventing a first run from flooding
# the approvals queue.
_MAX_EMAIL_IDENTITY_PROPOSALS_PER_RUN = 10

# Heuristics (bu-qeaou spec): "not noreply/bulk" (is_bulk_or_noreply_address),
# ">= N threads", and "appears in both to+from directions". The third signal
# is NOT implemented as literal to+from evidence: this job can only read
# public.ingestion_events (inbound-only; outbound sends are recorded as
# pending_actions scattered across whichever butler's schema originated them,
# not centrally queryable — see the module docstring below for the full
# rationale). It is approximated instead by requiring recurrence *across
# multiple distinct days*, which a single inbound burst (e.g. one newsletter
# issue fanning out several list-footer requests) cannot satisfy. Every
# candidate that clears these heuristics still only ever reaches a human via
# the approvals queue — a heuristic miss costs one skipped candidate, not a
# silently written fact.
_EMAIL_ENRICHMENT_MIN_THREADS = 3
_EMAIL_ENRICHMENT_MIN_DISTINCT_DAYS = 2


_CLEAN_ENRICHMENT_ORPHAN = """
    e.metadata ->> 'proposed_source' = 'email_identity_enrichment'
    AND (e.metadata ->> 'deleted_at') IS NULL
    AND (e.metadata ->> 'merged_into') IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM relationship.entity_facts ef WHERE ef.subject = e.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM relationship.entity_facts ef
        WHERE ef.object = e.id::text AND ef.object_kind = 'entity'
    )
    AND NOT EXISTS (
        SELECT 1 FROM pending_actions pa
        WHERE pa.tool_args ->> 'subject' = e.id::text
          AND pa.status IN ('pending', 'approved', 'executed')
    )
    AND NOT EXISTS (
        SELECT 1 FROM public.memory_catalog mc
        WHERE (mc.entity_id = e.id OR mc.object_entity_id = e.id)
          AND mc.invalid_at IS NULL
    )
    AND NOT EXISTS (SELECT 1 FROM contact_entity_map m WHERE m.entity_id = e.id)
    AND NOT EXISTS (SELECT 1 FROM public.entity_info i WHERE i.entity_id = e.id)
    AND NOT EXISTS (SELECT 1 FROM public.priority_contacts pc WHERE pc.entity_id = e.id)
"""


# Memory facts live in each butler's own schema, which this role cannot read, so the cross-butler
# check is ``public.memory_catalog`` above (every schema's facts; supersede, forget, expire and
# purge all set ``invalid_at``). This adds the relationship schema's own ``facts`` where the
# memory module is enabled, covering a fact its catalog row has not caught up to yet.
_NO_LIVE_MEMORY_FACT = """
    AND NOT EXISTS (
        SELECT 1 FROM facts f
        WHERE (f.entity_id = e.id OR f.object_entity_id = e.id)
          AND f.validity IN ('active', 'fading')
    )
"""

# A knowledge gap is an open question to the owner about an entity, closed by a later fact
# write. Reaping the entity first makes ``store_fact`` refuse it, so the question would hang
# until it expires. Only this schema's gaps are readable; other butlers' gaps are out of reach.
_NO_OPEN_KNOWLEDGE_GAP = """
    AND NOT EXISTS (
        SELECT 1 FROM knowledge_gaps g
        WHERE g.entity_id = e.id AND g.status IN ('open', 'answerable')
    )
"""

# A live commitment candidate's confirm card names its counterparty, and rel_042 has no FK to
# hold the entity. Every terminal candidate nulls the column (ck_cc_tombstone), so this matches
# only pending and carded candidates.
_NO_LIVE_COMMITMENT_CANDIDATE = """
    AND NOT EXISTS (
        SELECT 1 FROM relationship.commitment_candidates cc
        WHERE cc.counterparty_entity_id = e.id
    )
"""


# A care duty names its dependent and default carer, a care occurrence its carer, and rel_045 holds
# no FK to the entity. Duties and occurrences are retained (retiring keeps history), so a row
# naming an entity pins it: reaping a carer or dependent the owner chose would orphan the rota.
_NO_CARE_DUTY = """
    AND NOT EXISTS (
        SELECT 1 FROM relationship.care_duties cd
        WHERE cd.subject_entity_id = e.id OR cd.default_carrier_entity_id = e.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM relationship.care_occurrences co WHERE co.carrier_entity_id = e.id
    )
"""


# A vendor door names its owner and vendor entity, rows are retained forever, and this role cannot
# read the table: the core_336 definer answers only whether a row names the entity (either column).
_NO_VENDOR_DOOR = """
    AND NOT public.vendor_door_entity_pinned(e.id)
"""


# An owner-confirmed household subject names its entity on a calendar source (core_368). Archiving a
# placeholder that a source's role names would silently unassign the household role, and this role
# cannot read other butlers' calendar_sources: the core_368 definer answers across every schema.
_NO_CALENDAR_ROLE_SUBJECT = """
    AND NOT public.calendar_role_subject_entity_pinned(e.id)
"""


async def archive_rejected_identity_enrichment_orphans(db_pool: asyncpg.Pool) -> int:
    """Archive ``public.entities`` orphaned by rejected/expired enrichment proposals.

    ``run_email_identity_enrichment`` eagerly mints a placeholder ``person`` entity
    (tagged ``metadata.proposed_source='email_identity_enrichment'`` +
    ``metadata.proposed_from_address``) for every *create* proposal, because
    ``relationship_assert_fact``'s subject must reference an existing entity. If the
    proposal is then rejected or left to expire, that entity is orphaned. There is no
    single rejection handler to hook: a proposal is terminated by ``reject_action``
    (REST reject + deny), the duplicated MCP ``_reject_action``, or ``_expire_stale_actions``
    (auto-expiry) -- all generic to the approvals module, none entity-aware, and putting
    relationship-entity cleanup in that generic module would be a layering violation. So
    this reap runs from the enrichment job itself (which owns the provenance, runs on the
    relationship pool, and already keys on ``proposed_from_address``). It is idempotent and
    also drains the historical backlog on each run.

    Only a *clean orphan* is touched -- provenance-tagged, not already tombstoned, and with
    no references acquired since creation (the safety gate of the retired one-shot
    ``cleanup_bulk_email_identity_proposals`` script): no ``entity_facts`` as subject or
    object-entity (an approved has-email
    proposal writes such a fact, so approved/graduated entities are excluded and left
    intact), no live (pending/approved/executed) ``pending_actions`` subject, no live
    memory fact as subject or object (read from ``public.memory_catalog`` for every butler's
    schema, whose ``invalid_at`` is set by supersede, forget, expire and purge, and from this
    schema's own ``facts`` where present), no open knowledge gap in this schema (other
    butlers' gaps are out of reach), no live commitment candidate naming it as counterparty,
    no care duty or care occurrence naming it, no vendor door naming it (owner or vendor, any
    status), no ``contact_entity_map`` link, no ``public.entity_info`` row and no
    ``public.priority_contacts`` entry. Any acquired reference means the entity graduated to a real
    entity and is left fully intact.
    ``test_every_table_referencing_entities_is_checked_by_the_reap_or_excused`` fails when a
    column named ``*entity_id`` (or an FK to ``public.entities``) appears in the public or
    relationship schemas without being decided here; it cannot see other butlers' schemas.

    We *soft-delete* (set ``metadata.deleted_at`` -- the ecosystem tombstone convention,
    honored alongside ``merged_into`` by every entity query) rather than hard-DELETE, for
    three reasons: (1) the re-proposal idempotency guard keys on the entity's surviving
    ``proposed_from_address`` tag, so a hard delete would re-expose rejected addresses to
    re-proposal, contradicting the proposal's own "will not be re-proposed" promise;
    (2) it avoids RESTRICT-FK failures (``entity_view_marks``/``merge_reviews``); (3) it is
    reversible. Returns the number of entities archived.
    """
    # NB: public.contacts / public.contact_info were retired (DROPped by core_115 /
    # core_134); the contact bridge is relationship.contact_entity_map, which
    # _CLEAN_ENRICHMENT_ORPHAN checks beside the facts and the other entity references.
    clean_orphan = _CLEAN_ENRICHMENT_ORPHAN
    if await db_pool.fetchval("SELECT to_regclass('facts') IS NOT NULL"):
        clean_orphan += _NO_LIVE_MEMORY_FACT
    if await db_pool.fetchval("SELECT to_regclass('knowledge_gaps') IS NOT NULL"):
        clean_orphan += _NO_OPEN_KNOWLEDGE_GAP
    if await db_pool.fetchval(
        "SELECT to_regclass('relationship.commitment_candidates') IS NOT NULL"
    ):
        clean_orphan += _NO_LIVE_COMMITMENT_CANDIDATE
    if await db_pool.fetchval("SELECT to_regclass('relationship.care_duties') IS NOT NULL"):
        clean_orphan += _NO_CARE_DUTY
    if await db_pool.fetchval(
        "SELECT to_regprocedure('public.vendor_door_entity_pinned(uuid)') IS NOT NULL"
    ):
        clean_orphan += _NO_VENDOR_DOOR
    if await db_pool.fetchval(
        "SELECT to_regprocedure('public.calendar_role_subject_entity_pinned(uuid)') IS NOT NULL"
    ):
        clean_orphan += _NO_CALENDAR_ROLE_SUBJECT
    candidates = await db_pool.fetch(
        f"SELECT e.id FROM public.entities e WHERE {clean_orphan} ORDER BY e.id"
    )
    archived = 0
    for candidate in candidates:
        async with db_pool.acquire() as conn, conn.transaction():
            # The lock forget and merge take. An entity another writer or merge holds is
            # left for the next run. The check must then be repeated in a new statement,
            # because one that waited or locked would still read its earlier snapshot and
            # miss a reference committed since.
            if (
                await conn.fetchval(
                    "SELECT id FROM public.entities WHERE id = $1 FOR UPDATE SKIP LOCKED",
                    candidate["id"],
                )
                is None
            ):
                continue
            reaped = await conn.fetchval(
                f"""
                UPDATE public.entities e
                SET metadata = e.metadata
                        || jsonb_build_object(
                            'deleted_at', to_jsonb(now()),
                            'archived_reason', 'rejected_email_identity_enrichment'
                        ),
                    updated_at = now()
                WHERE e.id = $1 AND {clean_orphan}
                RETURNING e.id
                """,
                candidate["id"],
            )
            if reaped is not None:
                archived += 1
    if archived:
        logger.info(
            "email_identity_enrichment: archived %d orphaned entity(ies) from "
            "rejected/expired proposals",
            archived,
        )
    return archived


async def run_email_identity_enrichment(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Propose entity creation/linking for recurring human email correspondents.

    **bu-qeaou — identity enrichment loop.**

    Scans ``public.ingestion_events`` (email channel) for senders that do not
    yet resolve to an entity via an active ``has-email`` fact, filters out
    automated/bulk senders and one-off contacts, and for every sender that
    clears the recurrence heuristics:

    * looks for exactly one existing, real (non-placeholder) ``person`` entity
      whose name matches the sender's derived display name and proposes
      *linking* to it, or
    * creates a new ``public.entities`` row tagged
      ``metadata.proposed_from_address`` (not a fact — plain entity creation is
      not sensitive; see rationale below) and proposes *linking* to that.

    In both cases the actual ``has-email`` fact write is NEVER performed here —
    a ``pending_actions`` row is inserted with
    ``tool_name='relationship_assert_fact'`` so the owner must explicitly
    approve it via the approvals queue (mirrors ``run_entity_dedup_curation``'s
    ``entity_merge`` proposals immediately above). An insight candidate is also
    submitted so the owner is notified.

    Design notes (see also ``email_identity_matching.py``'s module docstring):

    * Display names prefer the real ``From:`` display name captured at ingest
      into ``public.ingestion_events.source_sender_display_name`` (bu-vs9cr,
      surfaced as ``EmailSenderStats.display_name``). Only rows ingested before
      that column existed fall back to a name *derived* from the address
      local-part (``derive_display_name_from_address``). This job's DB role can
      read ``public.ingestion_events`` (``public`` schema) and
      ``relationship.entity_facts``/``public.entities`` (this butler's own
      schema + ``public``), never ``switchboard.message_inbox`` (a different
      butler's private schema). A human reviewer can still rename the proposed
      entity after approval.
    * Eagerly creating an entity for a "create" proposal (rather than waiting
      for approval) mirrors the existing ``create_temp_contact`` pattern
      (switchboard ingress already eagerly mints "Unknown (...)" placeholder
      entities for unresolved senders) and is required because
      ``relationship_assert_fact``'s ``subject`` must reference an existing
      entity. If the proposal is later rejected or expires, the placeholder
      entity is orphaned; :func:`archive_rejected_identity_enrichment_orphans`
      (run at the top of every invocation of this job) soft-deletes such clean
      orphans via the ``metadata.deleted_at`` tombstone (bu-3w3tb). The
      idempotency guard (below) keys on the surviving ``proposed_from_address``
      tag, so a rejected address is still never re-proposed.
    * Idempotent / safe to run on every cron tick: skips addresses that
      already have an active has-email fact, already have a pending
      ``relationship_assert_fact`` proposal for ``predicate='has-email'``, or
      already have an entity tagged with ``proposed_from_address`` for that
      address (covers the rejected-proposal case above).

    Args:
        db_pool: Database connection pool (relationship butler schema context).

    Returns:
        Dictionary with keys: senders_scanned, already_linked, filtered_bulk,
        insufficient_evidence, already_pending, already_proposed, linked_existing,
        created_new, archived_orphans, errors, truncated (True if either the
        underlying scan or proposal cap left work for a later run), and
        proposal_cap_truncated (True if an otherwise eligible sender was left
        for a later run after the proposal cap).
    """
    from butlers.modules.contacts.email_identity_matching import (
        choose_display_name,
        fetch_active_has_email_addresses,
        fetch_email_sender_stats,
        is_bulk_or_noreply_address,
        match_existing_person_entity,
    )
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info("Running email_identity_enrichment job")

    stats: dict[str, Any] = {
        "senders_scanned": 0,
        "already_linked": 0,
        "filtered_bulk": 0,
        "insufficient_evidence": 0,
        "already_pending": 0,
        "already_proposed": 0,
        "linked_existing": 0,
        "created_new": 0,
        "archived_orphans": 0,
        "errors": 0,
        "truncated": False,
        "proposal_cap_truncated": False,
    }

    now_utc = datetime.now(UTC)

    # Reap entities orphaned by rejected/expired proposals from prior runs before
    # scanning for new candidates (also drains the historical backlog). Best-effort:
    # a failure here must not block new-candidate proposals.
    try:
        stats["archived_orphans"] = await archive_rejected_identity_enrichment_orphans(db_pool)
    except Exception:
        logger.exception("email_identity_enrichment: failed to archive rejected-proposal orphans")
        stats["errors"] += 1

    try:
        scan = await fetch_email_sender_stats(db_pool)
    except Exception:
        logger.exception("email_identity_enrichment: failed to scan ingestion_events")
        stats["errors"] += 1
        return stats

    stats["senders_scanned"] = len(scan.stats)
    stats["truncated"] = scan.truncated
    if scan.truncated:
        logger.warning(
            "email_identity_enrichment: sender scan hit its row cap — some senders "
            "were not considered this run (will be picked up on a future run as the "
            "lookback window/ordering shifts)"
        )

    if not scan.stats:
        logger.info("email_identity_enrichment: no email senders found — nothing to do")
        try:
            await state_set(db_pool, _EMAIL_ENRICHMENT_STATE_KEY, now_utc.isoformat())
        except Exception:
            logger.warning("email_identity_enrichment: failed to write checkpoint", exc_info=True)
        return stats

    try:
        already_linked = await fetch_active_has_email_addresses(
            db_pool, [c.address for c in scan.stats]
        )
    except Exception:
        logger.exception("email_identity_enrichment: failed to fetch active has-email facts")
        stats["errors"] += 1
        return stats

    expires_at = now_utc + timedelta(days=_EMAIL_ENRICHMENT_EXPIRES_DAYS)

    for candidate in scan.stats:
        address = candidate.address

        if address in already_linked:
            stats["already_linked"] += 1
            continue

        if is_bulk_or_noreply_address(address):
            stats["filtered_bulk"] += 1
            continue

        if (
            candidate.distinct_threads < _EMAIL_ENRICHMENT_MIN_THREADS
            or candidate.distinct_days < _EMAIL_ENRICHMENT_MIN_DISTINCT_DAYS
        ):
            stats["insufficient_evidence"] += 1
            continue

        try:
            already_pending_id = await db_pool.fetchval(
                """
                SELECT id FROM pending_actions
                 WHERE tool_name = 'relationship_assert_fact'
                   AND status    = 'pending'
                   AND (tool_args ->> 'predicate') = 'has-email'
                   AND (tool_args ->> 'object')    = $1
                 LIMIT 1
                """,
                address,
            )
            if already_pending_id is not None:
                stats["already_pending"] += 1
                continue

            already_proposed_entity = await db_pool.fetchval(
                """
                SELECT id FROM public.entities
                 WHERE metadata ->> 'proposed_from_address' = $1
                 LIMIT 1
                """,
                address,
            )
            if already_proposed_entity is not None:
                stats["already_proposed"] += 1
                continue

            if (
                stats["linked_existing"] + stats["created_new"]
                >= _MAX_EMAIL_IDENTITY_PROPOSALS_PER_RUN
            ):
                # Do not mint a placeholder entity or enqueue another approval
                # after the cap. The candidate order comes from
                # fetch_email_sender_stats(), so this consistently leaves the
                # lower-priority remainder for a future run.
                stats["proposal_cap_truncated"] = True
                stats["truncated"] = True
                logger.warning(
                    "email_identity_enrichment: proposal cap=%d reached — remaining "
                    "eligible senders were not proposed this run",
                    _MAX_EMAIL_IDENTITY_PROPOSALS_PER_RUN,
                )
                break

            # Prefer the real stored From: display name (bu-vs9cr); fall back to
            # the address local-part heuristic for legacy rows with no stored name.
            display_name = choose_display_name(candidate.display_name, address)
            matched_entity_id = await match_existing_person_entity(db_pool, display_name)

            if matched_entity_id is not None:
                entity_id = matched_entity_id
                action_kind = "link"
                canonical_name_for_why = display_name
            else:
                entity_id = await db_pool.fetchval(
                    """
                    INSERT INTO public.entities
                        (canonical_name, entity_type, aliases, metadata, roles)
                    VALUES ($1, 'person', '{}',
                            jsonb_build_object(
                                'proposed_from_address', $2::text,
                                'proposed_source', 'email_identity_enrichment'
                            ),
                            '{}')
                    RETURNING id
                    """,
                    display_name,
                    address,
                )
                action_kind = "create"
                canonical_name_for_why = display_name

            action_id = uuid.uuid4()
            pending_now = datetime.now(UTC)
            action_expires_at = pending_now + timedelta(days=_EMAIL_ENRICHMENT_EXPIRES_DAYS)

            why = (
                "Email identity enrichment detected a recurring human correspondent "
                f"not yet linked to an entity.\n"
                f"Address: {address}\n"
                f"Evidence: {candidate.distinct_threads} distinct thread(s) across "
                f"{candidate.distinct_days} distinct day(s) "
                f"({candidate.first_seen.date()} .. {candidate.last_seen.date()}), "
                f"{candidate.event_count} message(s) total. Not a noreply/bulk-looking "
                "address.\n"
                f"Proposed action: {action_kind} to entity {canonical_name_for_why!r} "
                f"(id={entity_id}).\n\n"
                "Approving will assert a has-email fact linking this address to the "
                "entity above. Rejecting leaves the address unlinked (it will not be "
                "re-proposed)."
            )
            evidence = [
                {"type": "text", "ref": item, "note": "Email identity enrichment evidence."}
                for item in (
                    "source=email_identity_enrichment",
                    f"address={address}",
                    f"action_kind={action_kind}",
                    f"distinct_threads={candidate.distinct_threads}",
                    f"distinct_days={candidate.distinct_days}",
                    f"event_count={candidate.event_count}",
                    f"entity_id={entity_id}",
                )
            ]

            # Atomic action + delivery-intent admission.
            await park_pending_action(
                db_pool,
                action_id=action_id,
                tool_name="relationship_assert_fact",
                tool_args={
                    "subject": str(entity_id),
                    "predicate": "has-email",
                    "object": address,
                    "object_kind": "literal",
                    "primary": True,
                },
                agent_summary=(
                    f"Link email {address!r} to entity {canonical_name_for_why!r} ({action_kind})"
                ),
                requested_at=pending_now,
                expires_at=action_expires_at,
                session_id=get_current_runtime_session_id(),
                why=why,
                evidence=evidence,
                origin_butler=_ORIGIN_BUTLER,
                approval_push_runtime=get_current_approval_push_runtime(),
            )

            if action_kind == "link":
                stats["linked_existing"] += 1
            else:
                stats["created_new"] += 1

            insight_message = (
                f"New recurring email correspondent detected: {address}\n"
                f"({candidate.distinct_threads} threads across "
                f"{candidate.distinct_days} days)\n\n"
                f"Proposed: {action_kind} to entity {canonical_name_for_why!r}. "
                "Review via pending_actions to approve or reject."
            )
            dedup_key = f"relationship:email-identity-enrichment:{address}"
            try:
                result = await propose_insight_candidate(
                    db_pool,
                    origin_butler="relationship",
                    priority=_EMAIL_ENRICHMENT_PRIORITY,
                    category="email-identity-enrichment",
                    dedup_key=dedup_key,
                    message=insight_message,
                    expires_at=expires_at,
                    cooldown_days=_EMAIL_ENRICHMENT_INSIGHT_COOLDOWN_DAYS,
                )
                if result.get("status") not in ("accepted", "filtered"):
                    logger.warning(
                        "email_identity_enrichment: propose_insight_candidate error "
                        "for address %s: %s",
                        address,
                        result.get("reason", "unknown"),
                    )
            except Exception:
                logger.exception(
                    "email_identity_enrichment: error surfacing insight for address %s",
                    address,
                )
        except Exception:
            logger.exception(
                "email_identity_enrichment: error processing candidate address %s", address
            )
            stats["errors"] += 1

    try:
        await state_set(db_pool, _EMAIL_ENRICHMENT_STATE_KEY, now_utc.isoformat())
    except Exception:
        logger.warning("email_identity_enrichment: failed to write checkpoint", exc_info=True)

    logger.info(
        "email_identity_enrichment complete: scanned=%d already_linked=%d filtered_bulk=%d "
        "insufficient_evidence=%d already_pending=%d already_proposed=%d "
        "linked_existing=%d created_new=%d archived_orphans=%d errors=%d "
        "truncated=%s proposal_cap_truncated=%s",
        stats["senders_scanned"],
        stats["already_linked"],
        stats["filtered_bulk"],
        stats["insufficient_evidence"],
        stats["already_pending"],
        stats["already_proposed"],
        stats["linked_existing"],
        stats["created_new"],
        stats["archived_orphans"],
        stats["errors"],
        stats["truncated"],
        stats["proposal_cap_truncated"],
    )
    return stats


# ---------------------------------------------------------------------------
# Episodic predicate curation job (behavior #5: episodic predicates leaking into
# the durable fact store)
# ---------------------------------------------------------------------------

# ── Predicate taxonomy ──────────────────────────────────────────────────────
#
# EPISODIC predicates are tied to a specific moment in time: they describe a
# transient state, a one-time observation, or a coordination note. They should
# NOT be stored with permanence='stable' or permanence='permanent' because they
# will not remain true across time.
#
#   interaction_note  — free-text summary tied to a single interaction event
#   current_activity  — what someone is doing right now
#   current_mood      — transient emotional state
#   today_note        — a note written for/about a specific day
#   meeting_note      — free-text from a single meeting
#   event_note        — note about a specific event
#   coordination_note — scheduling/coordination text for a specific engagement
#
# Taxonomy boundary rules:
#   • interaction_* predicates written by interaction_log() (interaction_call,
#     interaction_meeting, interaction_email, …) are INTENTIONALLY stored at
#     permanence='stable' — they are temporal interaction records keyed on valid_at
#     and are EXCLUDED from this curation sweep.
#     Exception: interaction_note is INCLUDED. It is an ephemeral free-text annotation
#     that must stay at volatile/ephemeral permanence. It is NOT written by
#     interaction_log() — type='note' is a reserved/rejected type there — so
#     interaction_note at stable means it was mis-stored and must be reclassified.
#   • contact_note is a free-text annotation about a person; it can legitimately
#     live at permanence='stable' as a persistent CRM note. EXCLUDED.
#   • life_event, contact_task, loan, gift are structured CRM records that the
#     owner deliberately persists. EXCLUDED.
#
# DURABLE permanence levels that should NOT be used for episodic predicates:
#   'permanent' — zero decay, truly permanent facts (birth dates, immutable bio)
#   'stable'    — very slow decay (0.002); CRM records, relationship metadata
#
# Appropriate permanence for episodic facts:
#   'volatile' or 'ephemeral' — fast decay; they expire naturally.
#
# ────────────────────────────────────────────────────────────────────────────

_EPISODIC_PREDICATES: frozenset[str] = frozenset(
    {
        "interaction_note",  # Free-text tied to a single interaction event
        "current_activity",  # Transient state: what someone is doing right now
        "current_mood",  # Transient emotional state
        "today_note",  # Note written for/about a specific day
        "meeting_note",  # Free-text from a single meeting
        "event_note",  # Note about a specific event
        "coordination_note",  # Scheduling/coordination text for a specific engagement
    }
)

# Permanence levels that indicate a durable storage intent.  Episodic predicates
# found at these levels have been incorrectly stored and need reclassification.
_EPISODIC_DURABLE_PERMANENCES: frozenset[str] = frozenset({"stable", "permanent"})

# State key for the checkpoint timestamp (observability; job is idempotent via
# pending_actions dedup — re-running is safe).
_EPISODIC_CURATION_STATE_KEY = "memory_curation.last_episodic_predicate_at"

# Insight priority for episodic-predicate-in-durable-store detections.
# Lower than contradictions (75) and retraction low-conf (50); higher than
# milestone insights (30) — these are data hygiene notices, not urgent.
_EPISODIC_CURATION_PRIORITY = 45

# How many days before the pending_action row expires if not acted on.
_EPISODIC_CURATION_EXPIRES_DAYS = 7


async def run_episodic_predicate_curation(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Flag episodic-predicate facts stored at durable permanence for owner review.

    **Behavior #5 — episodic predicates leaking into the durable fact store.**

    Scans ``relationship.facts`` for active rows whose ``predicate`` belongs to
    :data:`_EPISODIC_PREDICATES` (e.g. ``interaction_note``, ``current_activity``)
    AND whose ``permanence`` is one of :data:`_EPISODIC_DURABLE_PERMANENCES`
    (``'stable'`` or ``'permanent'``).

    Such facts were almost certainly written with the wrong permanence: episodic
    content tied to a specific moment should decay quickly, not persist forever.
    The correct resolution is to reclassify them to ``'volatile'`` or ``'ephemeral'``.

    **Taxonomy:**  The :data:`_EPISODIC_PREDICATES` frozenset documents the
    conservative episodic taxonomy.  Most ``interaction_*`` predicates (written by
    ``interaction_log()``, e.g. ``interaction_call``, ``interaction_meeting``) are
    explicitly EXCLUDED — they are temporal facts keyed on ``valid_at`` and are
    intentionally stored at ``permanence='stable'``.  The single exception is
    ``interaction_note``, which IS included: it is an ephemeral free-text annotation
    that must stay at ``volatile``/``ephemeral`` permanence.  ``interaction_log()``
    rejects ``type='note'`` to enforce this, so ``interaction_note`` at durable
    permanence is always a mis-stored fact that warrants reclassification.

    **Mutation policy — conservative and owner-approved:**

    * For EVERY flagged fact this job creates a ``pending_actions`` row with
      ``tool_name='memory_reclassify'`` and ``permanence_target='volatile'`` in
      ``tool_args``.  The owner must explicitly approve the reclassification.
    * Dedup: before inserting a new row the writer checks whether a
      ``status='pending'`` row already exists for the same ``fact_id`` and
      ``tool_name='memory_reclassify'``.  If one exists the flagging is skipped.
    * Alongside each ``pending_actions`` row an insight candidate is submitted via
      :func:`~butlers.tools.switchboard.insight.broker.propose_insight_candidate`
      so the owner receives a notification.
    * A checkpoint timestamp is written to state after each run.

    Args:
        db_pool: Database connection pool (relationship butler schema context).

    Returns:
        Dictionary with keys: facts_scanned, episodic_found, flagged_new,
        skipped_already_pending, errors.
    """
    from butlers.tools.switchboard.insight.broker import propose_insight_candidate

    logger.info(
        "Running episodic_predicate_curation job "
        "(episodic predicates in durable fact store, predicates=%d)",
        len(_EPISODIC_PREDICATES),
    )

    stats: dict[str, Any] = {
        "facts_scanned": 0,
        "episodic_found": 0,
        "flagged_new": 0,
        "skipped_already_pending": 0,
        "errors": 0,
    }

    now_utc = datetime.now(UTC)
    expires_at = now_utc + timedelta(days=_EPISODIC_CURATION_EXPIRES_DAYS)

    # -----------------------------------------------------------------------
    # Step 1: Query for episodic-predicate facts stored at durable permanence.
    #
    # Scope: active, relationship-scoped facts only.
    # Predicate list: _EPISODIC_PREDICATES (includes interaction_note as an episodic
    #   exception; interaction_log rejects type='note' to prevent false positives).
    # Permanence filter: 'stable' or 'permanent'.
    # -----------------------------------------------------------------------
    try:
        rows = await db_pool.fetch(
            """
            SELECT
                f.id         AS fact_id,
                f.entity_id,
                f.predicate,
                f.content,
                f.confidence,
                f.permanence
            FROM facts f
            WHERE f.validity    = 'active'
              AND f.scope       = 'relationship'
              AND f.predicate   = ANY($1::text[])
              AND f.permanence  = ANY($2::text[])
            """,
            list(_EPISODIC_PREDICATES),
            list(_EPISODIC_DURABLE_PERMANENCES),
        )
    except Exception:
        logger.exception("episodic_predicate_curation: failed to query facts")
        stats["errors"] += 1
        return stats

    stats["facts_scanned"] = len(rows)
    stats["episodic_found"] = len(rows)
    logger.info(
        "episodic_predicate_curation: found %d episodic facts at durable permanence",
        len(rows),
    )

    if not rows:
        try:
            await state_set(db_pool, _EPISODIC_CURATION_STATE_KEY, now_utc.isoformat())
        except Exception:
            logger.warning(
                "episodic_predicate_curation: failed to write checkpoint key=%s (no rows path)",
                _EPISODIC_CURATION_STATE_KEY,
                exc_info=True,
            )
        return stats

    # -----------------------------------------------------------------------
    # Step 2: For each flagged fact, create a pending_actions row (deduped)
    # and submit an insight candidate.
    #
    # CRITICAL POLICY: NEVER auto-mutate.  All paths go through pending_actions
    # for owner approval — including owner-entity facts.
    # -----------------------------------------------------------------------

    async def _ensure_pending_action(
        fact_id: uuid.UUID,
        predicate: str,
        content: str,
        permanence: str,
        confidence: float | None,
    ) -> str:
        """Create or return existing pending_actions row for this fact.

        Returns 'new', 'existing', or 'error'.
        """
        try:
            async with db_pool.acquire() as conn:
                # Dedup check: pending row already exists for this fact_id and tool?
                existing = await conn.fetchval(
                    """
                    SELECT id FROM pending_actions
                     WHERE tool_name = 'memory_reclassify'
                       AND status    = 'pending'
                       AND (tool_args ->> 'memory_id') = $1
                     LIMIT 1
                    """,
                    str(fact_id),
                )
                if existing is not None:
                    return "existing"

                action_id = uuid.uuid4()
                pending_now = datetime.now(UTC)
                action_expires_at = pending_now + timedelta(hours=72)

                conf_display = f"{confidence:.3f}" if confidence is not None else "null"
                why = (
                    f"Memory curation detected an episodic predicate {predicate!r} "
                    f"stored at permanence={permanence!r}. "
                    f"Episodic facts tied to specific moments should use permanence='volatile' "
                    f"or 'ephemeral' so they decay naturally — not 'stable' or 'permanent'. "
                    f"Confidence: {conf_display}. "
                    f"Content preview: {content[:120]}. "
                    "Approving will reclassify this fact to permanence='volatile'. "
                    "Rejecting keeps the fact at its current permanence."
                )
                evidence = [
                    {"type": "text", "ref": item, "note": "Episodic predicate evidence."}
                    for item in (
                        "source=episodic_predicate_curation",
                        f"predicate={predicate}",
                        f"permanence_current={permanence}",
                        "permanence_target=volatile",
                        f"fact_id={fact_id}",
                        f"confidence={conf_display}",
                        f"content_preview={content[:120]}",
                    )
                ]
                command_args = MEMORY_RECLASSIFY_COMMAND.materialize(
                    {
                        "memory_type": "fact",
                        "memory_id": str(fact_id),
                        "permanence_target": "volatile",
                    }
                )

                # Atomic action + delivery-intent admission. The dedup read
                # above has no transactional dependency on it.
                await park_pending_action(
                    db_pool,
                    action_id=action_id,
                    tool_name=MEMORY_RECLASSIFY_COMMAND.name,
                    tool_args=command_args,
                    agent_summary=(
                        f"Reclassify fact {fact_id} "
                        f"(episodic-in-durable): {predicate!r} at "
                        f"{permanence!r} — {content[:60]}"
                    ),
                    requested_at=pending_now,
                    expires_at=action_expires_at,
                    session_id=get_current_runtime_session_id(),
                    why=why,
                    evidence=evidence,
                    origin_butler=_ORIGIN_BUTLER,
                    approval_push_runtime=get_current_approval_push_runtime(),
                )
                return "new"
        except Exception:
            logger.exception(
                "episodic_predicate_curation: error creating pending_action for fact %s",
                fact_id,
            )
            return "error"

    for row in rows:
        fact_id: uuid.UUID = row["fact_id"]
        entity_id: uuid.UUID | None = row.get("entity_id")
        predicate: str = row["predicate"]
        content: str = row["content"] or ""
        confidence: float | None = row["confidence"]
        permanence: str = row["permanence"]

        outcome = await _ensure_pending_action(
            fact_id=fact_id,
            predicate=predicate,
            content=content,
            permanence=permanence,
            confidence=confidence,
        )

        if outcome == "error":
            stats["errors"] += 1
            continue
        if outcome == "existing":
            stats["skipped_already_pending"] += 1
            logger.debug(
                "episodic_predicate_curation: skipping fact %s — pending_action already exists",
                fact_id,
            )
            continue

        # New pending_action created; also surface an insight candidate.
        stats["flagged_new"] += 1

        entity_display = str(entity_id) if entity_id is not None else "(no entity)"
        conf_display = f"{confidence:.3f}" if confidence is not None else "unknown"

        insight_message = (
            f"Episodic fact stored at durable permanence flagged for reclassification:\n"
            f"Entity: {entity_display}\n"
            f"Predicate: {predicate!r} (episodic — should not be stored as {permanence!r})\n"
            f"Content: {content[:120]}\n"
            f"Confidence: {conf_display}\n"
            f"Fact ID: {fact_id}\n\n"
            f"This fact uses an episodic predicate but was stored at permanence={permanence!r}. "
            "Episodic facts should decay quickly (volatile/ephemeral). "
            "Review and approve reclassification to permanence='volatile' via pending_actions."
        )
        dedup_key = f"relationship:episodic-in-durable:{fact_id}"

        try:
            result = await propose_insight_candidate(
                db_pool,
                origin_butler="relationship",
                priority=_EPISODIC_CURATION_PRIORITY,
                category="episodic-predicate-in-durable",
                dedup_key=dedup_key,
                message=insight_message,
                expires_at=expires_at,
                cooldown_days=7,  # Re-surface at most once a week per fact
            )
            status = result.get("status", "error")
            if status not in ("accepted", "filtered"):
                logger.warning(
                    "episodic_predicate_curation: propose_insight_candidate error for fact %s: %s",
                    fact_id,
                    result.get("reason", "unknown"),
                )
                stats["errors"] += 1
        except Exception:
            logger.exception(
                "episodic_predicate_curation: error surfacing insight for fact %s",
                fact_id,
            )
            stats["errors"] += 1

    # Persist checkpoint timestamp (best-effort).
    try:
        await state_set(db_pool, _EPISODIC_CURATION_STATE_KEY, now_utc.isoformat())
    except Exception:
        logger.warning(
            "episodic_predicate_curation: failed to write checkpoint key=%s",
            _EPISODIC_CURATION_STATE_KEY,
            exc_info=True,
        )

    logger.info(
        "episodic_predicate_curation complete: "
        "facts_scanned=%d episodic_found=%d flagged_new=%d "
        "skipped_already_pending=%d errors=%d",
        stats["facts_scanned"],
        stats["episodic_found"],
        stats["flagged_new"],
        stats["skipped_already_pending"],
        stats["errors"],
    )
    return stats


def _stamp_checkpoint(db_pool: asyncpg.Pool) -> None:  # pragma: no cover
    """Fire-and-forget checkpoint stamp via asyncio.create_task when pool is live.

    Used on the early-exit (no rows found) path where we do not need to await.
    Not called from test paths; excluded from coverage.
    """
    import asyncio

    async def _write() -> None:
        try:
            await state_set(db_pool, _CURATION_STATE_KEY, datetime.now(UTC).isoformat())
        except Exception:
            logger.debug("memory_curation: checkpoint write failed (no-rows path)", exc_info=True)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_write())
    except RuntimeError:
        pass  # No running loop in sync context (e.g. tests that call synchronously)


async def run_commitment_candidate_scan(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Owner-chat commitment candidates (bu-jv1moa.11, REQ-commitment-lifecycle-011).

    Deterministic and model-free. Lapse and purge always run; spans are read through
    Switchboard's ``owner_chat.spans`` relay only once the signed-confirm composition
    is live (``COMMITMENT_CANDIDATES_LIVE``). The result holds counts only.
    """
    from pathlib import Path

    from butlers.config import load_config
    from butlers.roster_imports import roster_module

    candidates = roster_module("relationship", "tools/commitment_candidates")

    def switchboard_url() -> str | None:
        # The same configured value the daemon's Switchboard client is built from.
        return load_config(Path(__file__).resolve().parents[1]).switchboard_url

    return await candidates.scan(
        db_pool,
        read_spans=candidates.relay_span_reader(switchboard_url),
        live=candidates.COMMITMENT_CANDIDATES_LIVE,
    )
