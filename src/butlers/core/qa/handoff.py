"""Durable QA-to-fleet handoff outbox: deterministic admission, flood control, and queries.

Owns ``public.qa_handoffs`` (migration ``core_396``, bu-ejow5p.10 Component [1]).
Admission is purely deterministic (no LLM, no tracker connectivity, no free-text egress):

1. Structural validation against the packet allowlist (``exception_type`` FQN regex,
   ``call_site`` under ``src/`` or ``roster/``). Invalid findings are refused with a fixed
   reason code and never admitted.
2. Severity threshold (``severity <= severity_threshold``) and operational-exception exclusion
   (provider auth / upstream timeouts stay with the condition ledger).
3. Active-dismissal suppression (``qa_handoffs.state = 'dismissed'`` or active
   ``qa_dismissals`` row).
4. Recurrence gate for new keys (``patrols_seen >= min_patrols_seen`` or
   ``occurrence_total >= min_occurrences``); existing open handoffs always coalesce new
   fingerprints idempotently.
5. Flood-control caps (``max_open=5``, ``max_new_per_day=3``, ``max_per_butler=2``). Overflow
   stays durably persisted in state ``pending`` (never dropped) and is promoted when slots open.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

import asyncpg

from butlers.core.qa.findings import update_finding_handoff
from butlers.core.qa.handoff_packet import (
    ACTIVE_HANDOFF_STATES,
    ALLOWED_PACKET_KEYS,
    ALLOWED_SOURCE_TYPES,
    CALL_SITE_RE,
    DEFAULT_OPERATIONAL_EXCEPTION_CLASSES,
    EXCEPTION_TYPE_RE,
    HANDOFF_PACKET_SCHEMA_VERSION,
    HANDOFF_STATES,
    OPEN_HANDOFF_STATES,
    HandoffPacket,
    HandoffPacketValidationError,
    HandoffSourceType,
    HandoffState,
    build_handoff_packet_from_finding,
    compute_incident_key,
    is_operational_exception,
    project_handoff_packet,
    serialize_handoff_packet,
    validate_call_site,
    validate_exception_type,
    validate_finding_structure,
)
from butlers.core.qa.journal import record_cap_deferred_event, record_handed_off_event
from butlers.core.qa.models import QaFinding

logger = logging.getLogger(__name__)

__all__ = [
    "ACTIVE_HANDOFF_STATES",
    "ALLOWED_PACKET_KEYS",
    "ALLOWED_SOURCE_TYPES",
    "AdmissionOutcome",
    "CALL_SITE_RE",
    "DEFAULT_MAX_NEW_PER_DAY",
    "DEFAULT_MAX_OPEN",
    "DEFAULT_MAX_PER_BUTLER",
    "DEFAULT_MIN_OCCURRENCES",
    "DEFAULT_MIN_PATROLS_SEEN",
    "DEFAULT_OPERATIONAL_EXCEPTION_CLASSES",
    "DEFAULT_SEVERITY_THRESHOLD",
    "EXCEPTION_TYPE_RE",
    "HANDOFF_PACKET_SCHEMA_VERSION",
    "HANDOFF_STATES",
    "HandoffAdmissionConfig",
    "HandoffAdmissionResult",
    "HandoffPacket",
    "HandoffPacketValidationError",
    "HandoffRow",
    "HandoffSourceType",
    "HandoffState",
    "OPEN_HANDOFF_STATES",
    "admit_finding",
    "build_handoff_packet_from_finding",
    "compute_incident_key",
    "count_pending_handoffs",
    "dismiss_handoff",
    "is_operational_exception",
    "list_handoffs",
    "project_handoff_packet",
    "promote_pending_handoffs",
    "serialize_handoff_packet",
    "validate_call_site",
    "validate_exception_type",
    "validate_finding_structure",
]

type AsyncSession = asyncpg.Pool | asyncpg.Connection
HandoffRow = dict[str, Any]
AdmissionOutcome = Literal["offered", "pending", "merged", "skipped", "refused", "disabled"]

DEFAULT_SEVERITY_THRESHOLD: Final[int] = 2
DEFAULT_MIN_PATROLS_SEEN: Final[int] = 2
DEFAULT_MIN_OCCURRENCES: Final[int] = 5
DEFAULT_MAX_OPEN: Final[int] = 5
DEFAULT_MAX_NEW_PER_DAY: Final[int] = 3
DEFAULT_MAX_PER_BUTLER: Final[int] = 2

_ADMIT_LOCK_SQL: Final[str] = (
    "SELECT pg_advisory_xact_lock(hashtextextended('butlers:qa_handoffs:admit', 0))"
)

_HANDOFF_COLUMNS: Final[str] = (
    "id, incident_key, source_butler, exception_type, call_site, "
    "fingerprints, source_types, severity_min, occurrence_total, patrols_seen, "
    "first_seen, last_seen, state, generation, regression_of, "
    "dossier_case_id, healing_attempt_id, dismissed_until, created_at, updated_at"
)


@dataclass(frozen=True)
class HandoffAdmissionConfig:
    """Deterministic admission thresholds and flood-control caps."""

    severity_threshold: int = DEFAULT_SEVERITY_THRESHOLD
    min_patrols_seen: int = DEFAULT_MIN_PATROLS_SEEN
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES
    max_open: int = DEFAULT_MAX_OPEN
    max_new_per_day: int = DEFAULT_MAX_NEW_PER_DAY
    max_per_butler: int = DEFAULT_MAX_PER_BUTLER
    operational_exception_classes: frozenset[str] = DEFAULT_OPERATIONAL_EXCEPTION_CLASSES
    enabled: bool = True


@dataclass(frozen=True)
class HandoffAdmissionResult:
    """Structured outcome of attempting to admit one finding into the handoff outbox."""

    outcome: AdmissionOutcome
    incident_key: str | None = None
    handoff: HandoffRow | None = None
    packet: HandoffPacket | None = None
    reason: str | None = None
    cap_reason: str | None = None
    created: bool = False


@asynccontextmanager
async def _session_tx(session: AsyncSession) -> AsyncIterator[Any]:
    """Run inside a transaction on either an ``asyncpg.Pool`` or an ``asyncpg.Connection``."""
    if isinstance(session, asyncpg.Connection):
        async with session.transaction():
            yield session
        return
    async with session.acquire() as conn:
        async with conn.transaction():
            yield conn


async def _is_incident_dismissed(conn: Any, incident_key: str, fingerprint: str) -> bool:
    dismissed_handoff = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
            FROM public.qa_handoffs
            WHERE incident_key = $1
              AND state = 'dismissed'
              AND (dismissed_until IS NULL OR dismissed_until > now())
        )
        """,
        incident_key,
    )
    if dismissed_handoff:
        return True
    dismissed_fp = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
            FROM public.qa_dismissals
            WHERE fingerprint = $1
              AND dismissed_until > now()
        )
        """,
        fingerprint,
    )
    return bool(dismissed_fp)


async def _lookup_recurrence(
    conn: Any,
    source_butler: str,
    exception_type: str,
    call_site: str,
) -> tuple[int, int]:
    row = await conn.fetchrow(
        """
        SELECT COUNT(DISTINCT f.patrol_id)::int AS patrols_seen,
               COALESCE(SUM(f.occurrence_count), 0)::int AS occurrence_total
        FROM public.qa_findings f
        JOIN public.qa_patrols p ON p.id = f.patrol_id
        WHERE f.source_butler = $1
          AND f.exception_type = $2
          AND f.call_site = $3
          AND p.status IN ('clean', 'findings_dispatched', 'suppressed', 'halted', 'running')
        """,
        source_butler,
        exception_type,
        call_site,
    )
    if row is None:
        return 0, 0
    return int(row["patrols_seen"] or 0), int(row["occurrence_total"] or 0)


async def _evaluate_caps(
    conn: Any,
    source_butler: str,
    config: HandoffAdmissionConfig,
) -> str | None:
    counts = await conn.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (
                WHERE state IN ('offered', 'merged_seen', 'deployed')
            )::int AS open_count,
            COUNT(*) FILTER (
                WHERE state IN ('offered', 'merged_seen', 'deployed', 'verified', 'regressed')
                  AND created_at >= now() - interval '24 hours'
            )::int AS new_today_count,
            COUNT(*) FILTER (
                WHERE source_butler = $1
                  AND state IN ('offered', 'merged_seen', 'deployed')
            )::int AS butler_open_count
        FROM public.qa_handoffs
        """,
        source_butler,
    )
    open_count = int(counts["open_count"] or 0) if counts is not None else 0
    new_today_count = int(counts["new_today_count"] or 0) if counts is not None else 0
    butler_open_count = int(counts["butler_open_count"] or 0) if counts is not None else 0

    if open_count >= config.max_open:
        return "max_open"
    if new_today_count >= config.max_new_per_day:
        return "max_new_per_day"
    if butler_open_count >= config.max_per_butler:
        return "max_per_butler"
    return None


async def admit_finding(
    session: AsyncSession,
    finding: QaFinding,
    *,
    finding_id: uuid.UUID | None = None,
    patrols_seen: int | None = None,
    occurrence_total: int | None = None,
    healing_attempt_id: uuid.UUID | None = None,
    dossier_case_id: uuid.UUID | None = None,
    config: HandoffAdmissionConfig | None = None,
) -> HandoffAdmissionResult:
    """Evaluate a finding against admission gates and durably upsert into ``public.qa_handoffs``."""
    cfg = config or HandoffAdmissionConfig()
    if not cfg.enabled:
        return HandoffAdmissionResult(outcome="disabled", reason="admission_disabled")

    try:
        source_butler, exception_type, call_site, fingerprint, source_type, severity = (
            validate_finding_structure(finding)
        )
    except HandoffPacketValidationError as exc:
        logger.warning("QA handoff refused: reason=%s", exc.reason)
        return HandoffAdmissionResult(outcome="refused", reason=exc.reason)

    if severity > cfg.severity_threshold:
        return HandoffAdmissionResult(outcome="skipped", reason="below_severity_threshold")

    if is_operational_exception(exception_type, cfg.operational_exception_classes):
        return HandoffAdmissionResult(outcome="skipped", reason="operational_exception")

    incident_key = compute_incident_key(source_butler, exception_type, call_site)

    async with _session_tx(session) as conn:
        await conn.execute(_ADMIT_LOCK_SQL)

        if await _is_incident_dismissed(conn, incident_key, fingerprint):
            return HandoffAdmissionResult(
                outcome="skipped",
                incident_key=incident_key,
                reason="dismissed",
            )

        existing_open = await conn.fetchrow(
            """
            SELECT id, state
            FROM public.qa_handoffs
            WHERE incident_key = $1
              AND state IN ('pending', 'offered', 'merged_seen', 'deployed')
            LIMIT 1
            """,
            incident_key,
        )

        target_state: HandoffState = "offered"
        cap_reason: str | None = None
        generation = 1
        regression_of: uuid.UUID | None = None

        if existing_open is None:
            eff_patrols = patrols_seen
            eff_occurrences = occurrence_total
            if eff_patrols is None or eff_occurrences is None:
                db_patrols, db_occ = await _lookup_recurrence(
                    conn, source_butler, exception_type, call_site
                )
                if eff_patrols is None:
                    eff_patrols = max(db_patrols, 1)
                if eff_occurrences is None:
                    eff_occurrences = max(db_occ, finding.occurrence_count)

            if eff_patrols < cfg.min_patrols_seen and eff_occurrences < cfg.min_occurrences:
                return HandoffAdmissionResult(
                    outcome="skipped",
                    incident_key=incident_key,
                    reason="below_recurrence_threshold",
                )

            prev_verified = await conn.fetchrow(
                """
                SELECT id, generation
                FROM public.qa_handoffs
                WHERE incident_key = $1
                  AND state = 'verified'
                ORDER BY generation DESC
                LIMIT 1
                """,
                incident_key,
            )
            if prev_verified is not None:
                generation = int(prev_verified["generation"]) + 1
                regression_of = prev_verified["id"]

            cap_reason = await _evaluate_caps(conn, source_butler, cfg)
            target_state = "pending" if cap_reason is not None else "offered"
            insert_patrols = max(eff_patrols, 1)
            insert_occurrences = max(eff_occurrences, finding.occurrence_count)
        else:
            insert_patrols = max(patrols_seen or 1, 1)
            insert_occurrences = max(finding.occurrence_count, 0)

        row_record = await conn.fetchrow(
            f"""
            INSERT INTO public.qa_handoffs (
                incident_key, source_butler, exception_type, call_site,
                fingerprints, source_types, severity_min, occurrence_total,
                patrols_seen, first_seen, last_seen, state, generation,
                regression_of, dossier_case_id, healing_attempt_id
            )
            VALUES (
                $1, $2, $3, $4,
                ARRAY[$5::text], ARRAY[$6::text], $7, $8,
                $9, $10, $11, $12, $13,
                $14, $15, $16
            )
            ON CONFLICT (incident_key)
                WHERE state IN ('pending', 'offered', 'merged_seen', 'deployed')
            DO UPDATE SET
                fingerprints = CASE
                    WHEN $5::text = ANY(public.qa_handoffs.fingerprints)
                        THEN public.qa_handoffs.fingerprints
                    ELSE array_append(public.qa_handoffs.fingerprints, $5::text)
                END,
                source_types = CASE
                    WHEN $6::text = ANY(public.qa_handoffs.source_types)
                        THEN public.qa_handoffs.source_types
                    ELSE array_append(public.qa_handoffs.source_types, $6::text)
                END,
                severity_min = LEAST(public.qa_handoffs.severity_min, EXCLUDED.severity_min),
                occurrence_total = public.qa_handoffs.occurrence_total + EXCLUDED.occurrence_total,
                patrols_seen = GREATEST(public.qa_handoffs.patrols_seen, EXCLUDED.patrols_seen),
                first_seen = LEAST(public.qa_handoffs.first_seen, EXCLUDED.first_seen),
                last_seen = GREATEST(public.qa_handoffs.last_seen, EXCLUDED.last_seen),
                dossier_case_id = COALESCE(
                    public.qa_handoffs.dossier_case_id, EXCLUDED.dossier_case_id
                ),
                healing_attempt_id = COALESCE(
                    public.qa_handoffs.healing_attempt_id, EXCLUDED.healing_attempt_id
                ),
                updated_at = now()
            RETURNING {_HANDOFF_COLUMNS}, (xmax = 0) AS created
            """,
            incident_key,
            source_butler,
            exception_type,
            call_site,
            fingerprint,
            source_type,
            severity,
            insert_occurrences,
            insert_patrols,
            finding.first_seen,
            finding.last_seen,
            target_state,
            generation,
            regression_of,
            dossier_case_id,
            healing_attempt_id,
        )
        row = dict(row_record)
        created = bool(row.pop("created"))

        if finding_id is not None:
            await update_finding_handoff(conn, finding_id, row["id"])

        if healing_attempt_id is not None and created:
            if row["state"] == "offered":
                await record_handed_off_event(
                    conn,
                    attempt_id=healing_attempt_id,
                    handoff_id=row["id"],
                    incident_key=incident_key,
                    finding_id=finding_id,
                )
            elif row["state"] == "pending":
                await record_cap_deferred_event(
                    conn,
                    attempt_id=healing_attempt_id,
                    handoff_id=row["id"],
                    incident_key=incident_key,
                    cap_reason=cap_reason or "max_open",
                    finding_id=finding_id,
                )

        packet = project_handoff_packet(row)
        outcome: AdmissionOutcome
        if not created:
            outcome = "merged"
        elif row["state"] == "pending":
            outcome = "pending"
        else:
            outcome = "offered"

        return HandoffAdmissionResult(
            outcome=outcome,
            incident_key=incident_key,
            handoff=row,
            packet=packet,
            cap_reason=cap_reason if created and row["state"] == "pending" else None,
            created=created,
        )


async def promote_pending_handoffs(
    session: AsyncSession,
    *,
    config: HandoffAdmissionConfig | None = None,
) -> list[HandoffRow]:
    """Promote highest-priority ``pending`` handoffs to ``offered`` while caps permit."""
    cfg = config or HandoffAdmissionConfig()
    if not cfg.enabled:
        return []

    promoted: list[HandoffRow] = []
    async with _session_tx(session) as conn:
        await conn.execute(_ADMIT_LOCK_SQL)
        candidates = await conn.fetch(
            f"""
            SELECT {_HANDOFF_COLUMNS}
            FROM public.qa_handoffs
            WHERE state = 'pending'
            ORDER BY severity_min ASC, occurrence_total DESC, first_seen ASC, id ASC
            """
        )
        for row in candidates:
            if len(promoted) >= cfg.max_new_per_day:
                break
            cap_reason = await _evaluate_caps(conn, row["source_butler"], cfg)
            if cap_reason in {"max_open", "max_new_per_day"}:
                break
            if cap_reason == "max_per_butler":
                continue
            updated = await conn.fetchrow(
                f"""
                UPDATE public.qa_handoffs
                SET state = 'offered', updated_at = now()
                WHERE id = $1 AND state = 'pending'
                RETURNING {_HANDOFF_COLUMNS}
                """,
                row["id"],
            )
            if updated is not None:
                updated_dict = dict(updated)
                promoted.append(updated_dict)
                if updated_dict.get("healing_attempt_id") is not None:
                    await record_handed_off_event(
                        conn,
                        attempt_id=updated_dict["healing_attempt_id"],
                        handoff_id=updated_dict["id"],
                        incident_key=updated_dict["incident_key"],
                    )
    return promoted


async def dismiss_handoff(
    session: AsyncSession,
    handoff_id: uuid.UUID,
    *,
    dismissed_until: datetime | None = None,
) -> HandoffRow | None:
    """Move a handoff to ``dismissed`` until *dismissed_until* (or indefinitely when ``None``)."""
    row = await session.fetchrow(
        f"""
        UPDATE public.qa_handoffs
        SET state = 'dismissed',
            dismissed_until = $2,
            updated_at = now()
        WHERE id = $1
          AND state <> 'dismissed'
        RETURNING {_HANDOFF_COLUMNS}
        """,
        handoff_id,
        dismissed_until,
    )
    return dict(row) if row is not None else None


async def count_pending_handoffs(session: AsyncSession) -> int:
    """Return the count of durable handoffs waiting in state ``pending`` beyond caps."""
    count = await session.fetchval(
        "SELECT COUNT(*)::int FROM public.qa_handoffs WHERE state = 'pending'"
    )
    return int(count or 0)


async def list_handoffs(
    session: AsyncSession,
    *,
    limit: int = 50,
    after: tuple[datetime, uuid.UUID] | None = None,
    state: HandoffState | None = None,
    source_butler: str | None = None,
) -> tuple[list[HandoffRow], int]:
    """Return ``(rows_up_to_limit_plus_1, pending_beyond_cap)`` newest-updated first."""
    conditions: list[str] = []
    params: list[Any] = []

    if state is not None:
        params.append(state)
        conditions.append(f"state = ${len(params)}")
    if source_butler is not None:
        params.append(source_butler)
        conditions.append(f"source_butler = ${len(params)}")
    if after is not None:
        cursor_ts, cursor_id = after
        params.append(cursor_ts)
        ts_idx = len(params)
        params.append(cursor_id)
        id_idx = len(params)
        conditions.append(f"(updated_at, id) < (${ts_idx}, ${id_idx})")

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(limit + 1)
    limit_idx = len(params)

    rows = await session.fetch(
        f"""
        SELECT {_HANDOFF_COLUMNS}
        FROM public.qa_handoffs
        {where_clause}
        ORDER BY updated_at DESC, id DESC
        LIMIT ${limit_idx}
        """,
        *params,
    )
    pending_count = await count_pending_handoffs(session)
    return [dict(r) for r in rows], pending_count
