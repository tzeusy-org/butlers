"""Per-failure-class trust ladder admission, per-class execution breakers, and demotion.

Enforces the core trust-ladder invariants (bu-ejow5p.15 Component [1], RFC 0040):
- Effective rung admission is ``min(class_rung, capability_rung, max_rung, fleet_cap_rung)``.
- Capability gaps (e.g. publisher absent) cap ``capability_rung`` at ``L2`` without opening
  execution breakers or demoting classes.
- Three consecutive execution failures in one class open ONLY that class's execution breaker.
- Owner rejection, commit revert, regression, or ``await-ready`` rollback recommendation
  demotes ONLY its owning class immediately, unconditionally incrementing ``version`` so
  demotion beats any racing promotion via compare-and-set.
- Two or more distinct classes demoting within the observation window cap the fleet at ``L2``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Final

from butlers.core.qa.autonomy.models import AutonomyRung, FailureClassKey
from butlers.core.qa.autonomy.step_up import (
    PromotionOutcome,
    StepUpNonceReceipt,
    StepUpNonceVerifier,
    StepUpVerificationError,
    hash_step_up_nonce,
    make_hmac_step_up_verifier,
    mint_hmac_step_up_nonce,
    promote_class,
    reset_classes_after_backup_restore,
)
from butlers.core.qa.autonomy.store import (
    AutonomyClassRecord,
    acquire_tx,
    append_autonomy_event,
    count_recent_demoted_classes,
    ensure_autonomy_class,
    find_class_by_squash_sha,
)

#: Consecutive execution failures in one class before its per-class breaker opens.
CLASS_BREAKER_THRESHOLD: Final[int] = 3
#: Window and threshold for imposing a fleet-wide rung cap when multiple classes demote.
FLEET_DEMOTION_WINDOW_DAYS: Final[int] = 7
FLEET_DEMOTION_CLASS_THRESHOLD: Final[int] = 2
#: Default target rung for active QA remediation (L3 = trusted publisher PR).
DEFAULT_TARGET_RUNG: Final[AutonomyRung] = AutonomyRung.L3

__all__ = [
    "CLASS_BREAKER_THRESHOLD",
    "DEFAULT_TARGET_RUNG",
    "FLEET_DEMOTION_CLASS_THRESHOLD",
    "FLEET_DEMOTION_WINDOW_DAYS",
    "EffectiveRungDecision",
    "PromotionOutcome",
    "StepUpNonceReceipt",
    "StepUpNonceVerifier",
    "StepUpVerificationError",
    "compute_effective_rung",
    "demote_class",
    "evaluate_class_admission",
    "hash_step_up_nonce",
    "make_hmac_step_up_verifier",
    "mint_hmac_step_up_nonce",
    "promote_class",
    "record_capability_gap",
    "record_execution_failure",
    "record_execution_success",
    "record_revert_for_squash_sha",
    "reset_classes_after_backup_restore",
]


@dataclass(frozen=True, slots=True)
class EffectiveRungDecision:
    """Admission-time effective rung and limiting cause for one failure class."""

    class_key: str
    class_rung: AutonomyRung
    capability_rung: AutonomyRung
    max_rung: AutonomyRung
    fleet_cap_rung: AutonomyRung
    effective_rung: AutonomyRung
    target_rung: AutonomyRung
    breaker_open: bool
    cause: str | None


def compute_effective_rung(
    record: AutonomyClassRecord,
    *,
    capability_rung: AutonomyRung,
    fleet_demoted_classes: int = 0,
    target_rung: AutonomyRung = DEFAULT_TARGET_RUNG,
) -> EffectiveRungDecision:
    """Compute effective rung ``min(class, capability, max, fleet_cap)`` and honest cause."""
    fleet_capped = fleet_demoted_classes >= FLEET_DEMOTION_CLASS_THRESHOLD
    fleet_cap_rung = AutonomyRung.L2 if fleet_capped else AutonomyRung.L6
    effective = min(record.current_rung, capability_rung, record.max_rung, fleet_cap_rung)

    cause: str | None = None
    if record.breaker_open:
        cause = f"class_breaker_open:{record.breaker_cause or 'execution_failure'}"
    elif effective < target_rung:
        if fleet_capped and fleet_cap_rung < target_rung:
            cause = "fleet_demotion_cap"
        elif capability_rung < target_rung and capability_rung <= effective:
            cause = "publisher_unavailable"
        elif record.exception_type == "unknown" and record.max_rung <= AutonomyRung.L2:
            cause = "unknown_exception_cap"
        elif record.last_demotion_cause:
            cause = f"demoted:{record.last_demotion_cause}"
        else:
            cause = "class_rung_below_target"

    return EffectiveRungDecision(
        class_key=record.class_key,
        class_rung=record.current_rung,
        capability_rung=capability_rung,
        max_rung=record.max_rung,
        fleet_cap_rung=fleet_cap_rung,
        effective_rung=effective,
        target_rung=target_rung,
        breaker_open=record.breaker_open,
        cause=cause,
    )


async def evaluate_class_admission(
    conn_or_pool: Any,
    key: FailureClassKey,
    *,
    publisher_available: bool,
    target_rung: AutonomyRung = DEFAULT_TARGET_RUNG,
) -> EffectiveRungDecision:
    """Ensure the class exists and compute its current admission decision."""
    record = await ensure_autonomy_class(conn_or_pool, key)
    recent_demotions = await count_recent_demoted_classes(
        conn_or_pool, window_days=FLEET_DEMOTION_WINDOW_DAYS
    )
    capability_rung = AutonomyRung.L3 if publisher_available else AutonomyRung.L2
    return compute_effective_rung(
        record,
        capability_rung=capability_rung,
        fleet_demoted_classes=recent_demotions,
        target_rung=target_rung,
    )


async def record_capability_gap(
    conn_or_pool: Any,
    key: FailureClassKey,
    *,
    cause: str = "publisher_unavailable",
    idempotency_key: str | None = None,
    attempt_id: uuid.UUID | None = None,
) -> EffectiveRungDecision:
    """Record a capability gap without incrementing execution failures or demoting any class."""
    async with acquire_tx(conn_or_pool) as conn:
        record = await ensure_autonomy_class(conn, key)
        await append_autonomy_event(
            conn,
            class_key=record.class_key,
            event_type="capability_gap",
            idempotency_key=idempotency_key or f"capgap:{uuid.uuid4()}",
            attempt_id=attempt_id,
            metadata={"cause": cause},
        )
        recent_demotions = await count_recent_demoted_classes(
            conn, window_days=FLEET_DEMOTION_WINDOW_DAYS
        )
    return compute_effective_rung(
        record,
        capability_rung=AutonomyRung.L2,
        fleet_demoted_classes=recent_demotions,
    )


async def record_execution_failure(
    conn_or_pool: Any,
    key: FailureClassKey,
    *,
    cause: str = "execution_failure",
    idempotency_key: str | None = None,
    attempt_id: uuid.UUID | None = None,
    breaker_threshold: int = CLASS_BREAKER_THRESHOLD,
) -> AutonomyClassRecord:
    """Increment one class's execution failure streak; open ONLY its breaker at threshold."""
    async with acquire_tx(conn_or_pool) as conn:
        await ensure_autonomy_class(conn, key)
        locked = await conn.fetchrow(
            """
            SELECT class_key, execution_failure_streak, breaker_open
            FROM public.qa_autonomy_classes
            WHERE class_key = $1
            FOR UPDATE
            """,
            key.canonical_key,
        )
        if locked is None:
            raise RuntimeError(f"missing autonomy class {key.canonical_key!r}")
        _, inserted = await append_autonomy_event(
            conn,
            class_key=key.canonical_key,
            event_type="execution_failure",
            idempotency_key=idempotency_key or f"execfail:{uuid.uuid4()}",
            attempt_id=attempt_id,
            metadata={"cause": cause},
        )
        if not inserted:
            row = await conn.fetchrow(
                "SELECT * FROM public.qa_autonomy_classes WHERE class_key = $1",
                key.canonical_key,
            )
            return AutonomyClassRecord.from_row(row)

        new_streak = int(locked["execution_failure_streak"]) + 1
        should_open = bool(locked["breaker_open"]) or (new_streak >= breaker_threshold)
        updated = await conn.fetchrow(
            """
            UPDATE public.qa_autonomy_classes
            SET execution_failure_streak = $2,
                breaker_open = $3,
                breaker_opened_at = CASE
                    WHEN $3 AND breaker_opened_at IS NULL THEN now()
                    ELSE breaker_opened_at
                END,
                breaker_cause = CASE WHEN $3 THEN $4 ELSE breaker_cause END,
                updated_at = now()
            WHERE class_key = $1
            RETURNING *
            """,
            key.canonical_key,
            new_streak,
            should_open,
            cause,
        )
        return AutonomyClassRecord.from_row(updated)


async def record_execution_success(
    conn_or_pool: Any,
    key: FailureClassKey,
) -> AutonomyClassRecord:
    """Reset the execution failure streak and close the per-class breaker for *key*."""
    async with acquire_tx(conn_or_pool) as conn:
        await ensure_autonomy_class(conn, key)
        updated = await conn.fetchrow(
            """
            UPDATE public.qa_autonomy_classes
            SET execution_failure_streak = 0,
                breaker_open = FALSE,
                breaker_opened_at = NULL,
                breaker_cause = NULL,
                updated_at = now()
            WHERE class_key = $1
            RETURNING *
            """,
            key.canonical_key,
        )
        return AutonomyClassRecord.from_row(updated)


async def demote_class(
    conn_or_pool: Any,
    class_key: str,
    *,
    cause: str,
    event_type: str = "owner_rejected",
    idempotency_key: str | None = None,
    revert_sha: str | None = None,
    squash_sha: str | None = None,
    pr_number: int | None = None,
    attempt_id: uuid.UUID | None = None,
    target_rung: AutonomyRung | None = None,
) -> AutonomyClassRecord:
    """Deterministically demote ONLY *class_key*, incrementing version so demotion wins races."""
    async with acquire_tx(conn_or_pool) as conn:
        locked = await conn.fetchrow(
            """
            SELECT *
            FROM public.qa_autonomy_classes
            WHERE class_key = $1
            FOR UPDATE
            """,
            class_key,
        )
        if locked is None:
            raise StepUpVerificationError("unknown_class", f"Unknown autonomy class: {class_key}")

        current_rung = AutonomyRung(int(locked["current_rung"]))
        if target_rung is not None:
            new_rung = min(target_rung, current_rung)
        elif current_rung > AutonomyRung.L2:
            new_rung = AutonomyRung.L2
        else:
            new_rung = min(current_rung, AutonomyRung.L1)

        idem = idempotency_key or f"demote:{event_type}:{uuid.uuid4()}"
        _, inserted = await append_autonomy_event(
            conn,
            class_key=class_key,
            event_type=event_type,
            idempotency_key=idem,
            attempt_id=attempt_id,
            pr_number=pr_number,
            squash_sha=squash_sha,
            revert_sha=revert_sha,
            metadata={
                "cause": cause,
                "previous_rung": int(current_rung),
                "new_rung": int(new_rung),
            },
        )
        if not inserted:
            return AutonomyClassRecord.from_row(locked)

        updated = await conn.fetchrow(
            """
            UPDATE public.qa_autonomy_classes
            SET current_rung = $2,
                version = version + 1,
                execution_failure_streak = 0,
                last_demoted_at = now(),
                last_demotion_cause = $3,
                last_revert_sha = COALESCE($4, last_revert_sha),
                updated_at = now()
            WHERE class_key = $1
            RETURNING *
            """,
            class_key,
            int(new_rung),
            cause,
            revert_sha,
        )
        await conn.execute(
            """
            UPDATE public.qa_autonomy_suggestions
            SET status = 'superseded',
                resolved_at = now()
            WHERE class_key = $1
              AND status = 'pending'
            """,
            class_key,
        )
        await append_autonomy_event(
            conn,
            class_key=class_key,
            event_type="demoted",
            idempotency_key=f"demoted:{idem}",
            attempt_id=attempt_id,
            pr_number=pr_number,
            squash_sha=squash_sha,
            revert_sha=revert_sha,
            metadata={
                "cause": cause,
                "trigger_event": event_type,
                "from_rung": int(current_rung),
                "to_rung": int(new_rung),
                "new_version": int(updated["version"]),
            },
        )
        return AutonomyClassRecord.from_row(updated)


async def record_revert_for_squash_sha(
    conn_or_pool: Any,
    *,
    squash_sha: str,
    revert_sha: str,
    class_key: str | None = None,
) -> AutonomyClassRecord | None:
    """Demote the failure class that authored *squash_sha* when reverted by *revert_sha*."""
    resolved_key = class_key or await find_class_by_squash_sha(conn_or_pool, squash_sha)
    if resolved_key is None:
        return None
    return await demote_class(
        conn_or_pool,
        resolved_key,
        cause=f"commit_reverted:{revert_sha[:12]}",
        event_type="commit_reverted",
        idempotency_key=f"revert:{squash_sha}:{revert_sha}",
        squash_sha=squash_sha,
        revert_sha=revert_sha,
    )
