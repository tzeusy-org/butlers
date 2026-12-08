"""Durable QA-to-fleet handoff outbox: deterministic admission and flood control.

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
   ``occurrence_total >= min_occurrences``); existing open handoffs coalesce new fingerprints
   idempotently under ``FOR UPDATE`` + transaction advisory lock.
5. Flood-control caps (``max_open=5``, ``max_new_per_day=3``, ``max_per_butler=2``). Overflow
   stays durably persisted in state ``pending`` (never dropped) and is promoted when slots open,
   with ``offered_at`` recording when each row enters ``offered`` for ``max_new_per_day``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Final, Literal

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
from butlers.core.qa.handoff_store import (
    ADMIT_LOCK_SQL,
    HANDOFF_COLUMNS,
    AsyncSession,
    HandoffRow,
    count_pending_handoffs,
    dismiss_handoff,
    evaluate_caps,
    is_incident_dismissed,
    list_handoffs,
    lookup_recurrence,
    merge_into_locked_handoff,
    session_tx,
)
from butlers.core.qa.journal import record_cap_deferred_event, record_handed_off_event
from butlers.core.qa.models import QaFinding

logger = logging.getLogger(__name__)

__all__ = [
    "ACTIVE_HANDOFF_STATES",
    "ALLOWED_PACKET_KEYS",
    "ALLOWED_SOURCE_TYPES",
    "AdmissionOutcome",
    "AsyncSession",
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

AdmissionOutcome = Literal["offered", "pending", "merged", "skipped", "refused", "disabled"]

DEFAULT_SEVERITY_THRESHOLD: Final[int] = 2
DEFAULT_MIN_PATROLS_SEEN: Final[int] = 2
DEFAULT_MIN_OCCURRENCES: Final[int] = 5
DEFAULT_MAX_OPEN: Final[int] = 5
DEFAULT_MAX_NEW_PER_DAY: Final[int] = 3
DEFAULT_MAX_PER_BUTLER: Final[int] = 2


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

    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)

        if await is_incident_dismissed(conn, incident_key, fingerprint):
            return HandoffAdmissionResult(
                outcome="skipped", incident_key=incident_key, reason="dismissed"
            )

        existing_open = await conn.fetchrow(
            """
            SELECT id, state FROM public.qa_handoffs
            WHERE incident_key = $1
              AND state IN ('pending', 'offered', 'merged_seen', 'deployed')
            LIMIT 1
            FOR UPDATE
            """,
            incident_key,
        )

        cap_reason: str | None = None
        if existing_open is not None:
            eff_patrols = patrols_seen
            if eff_patrols is None:
                db_patrols, _ = await lookup_recurrence(
                    conn, source_butler, exception_type, call_site
                )
                eff_patrols = max(db_patrols, 1)
            row = await merge_into_locked_handoff(
                conn,
                existing_open["id"],
                fingerprint=fingerprint,
                source_type=source_type,
                severity=severity,
                occurrence_delta=max(finding.occurrence_count, 0),
                patrols_seen=max(eff_patrols, 1),
                first_seen=finding.first_seen,
                last_seen=finding.last_seen,
                dossier_case_id=dossier_case_id,
                healing_attempt_id=healing_attempt_id,
            )
            created = False
        else:
            eff_patrols = patrols_seen
            eff_occurrences = occurrence_total
            if eff_patrols is None or eff_occurrences is None:
                db_patrols, db_occ = await lookup_recurrence(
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

            prev_closed = await conn.fetchrow(
                """
                SELECT id, generation FROM public.qa_handoffs
                WHERE incident_key = $1 AND state IN ('verified', 'regressed')
                ORDER BY generation DESC LIMIT 1
                """,
                incident_key,
            )
            generation = int(prev_closed["generation"]) + 1 if prev_closed is not None else 1
            regression_of = prev_closed["id"] if prev_closed is not None else None

            cap_reason = await evaluate_caps(
                conn,
                source_butler,
                max_open=cfg.max_open,
                max_new_per_day=cfg.max_new_per_day,
                max_per_butler=cfg.max_per_butler,
            )
            target_state: HandoffState = "pending" if cap_reason is not None else "offered"

            row_record = await conn.fetchrow(
                f"""
                INSERT INTO public.qa_handoffs (
                    incident_key, source_butler, exception_type, call_site,
                    fingerprints, source_types, severity_min, occurrence_total,
                    patrols_seen, first_seen, last_seen, state, generation,
                    regression_of, dossier_case_id, healing_attempt_id, offered_at
                )
                VALUES (
                    $1, $2, $3, $4,
                    ARRAY[$5::text], ARRAY[$6::text], $7, $8,
                    $9, $10, $11, $12, $13,
                    $14, $15, $16,
                    CASE WHEN $12 = 'offered' THEN now() ELSE NULL END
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
                    occurrence_total = public.qa_handoffs.occurrence_total
                        + EXCLUDED.occurrence_total,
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
                RETURNING {HANDOFF_COLUMNS}, (xmax = 0) AS created
                """,
                incident_key,
                source_butler,
                exception_type,
                call_site,
                fingerprint,
                source_type,
                severity,
                max(eff_occurrences, finding.occurrence_count),
                max(eff_patrols, 1),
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
        outcome: AdmissionOutcome = (
            "merged" if not created else ("pending" if row["state"] == "pending" else "offered")
        )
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
    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)
        candidates = await conn.fetch(
            f"""
            SELECT {HANDOFF_COLUMNS}
            FROM public.qa_handoffs
            WHERE state = 'pending'
            ORDER BY severity_min ASC, occurrence_total DESC, first_seen ASC, id ASC
            """
        )
        for row in candidates:
            cap_reason = await evaluate_caps(
                conn,
                row["source_butler"],
                max_open=cfg.max_open,
                max_new_per_day=cfg.max_new_per_day,
                max_per_butler=cfg.max_per_butler,
            )
            if cap_reason in {"max_open", "max_new_per_day"}:
                break
            if cap_reason == "max_per_butler":
                continue
            updated = await conn.fetchrow(
                f"""
                UPDATE public.qa_handoffs
                SET state = 'offered',
                    offered_at = COALESCE(offered_at, now()),
                    updated_at = now()
                WHERE id = $1 AND state = 'pending'
                RETURNING {HANDOFF_COLUMNS}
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
