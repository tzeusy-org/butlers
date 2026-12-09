"""Atomic domain-action to approval-delivery lifecycle transitions.

This is the sole bridge from canonical approval decisions/expiry/defer into
the notification-only recovery state.  It locks the action first, then its
intent and presentations/cohort membership, and never performs provider work.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from butlers.core.owner_delivery import (
    advance_generation,
    close_for_authority,
    lock_open_subject,
)
from butlers.metrics_registry import get_or_create_counter
from butlers.modules.approvals.events import ApprovalEventType, record_approval_event
from butlers.modules.approvals.executor import _approval_write_transaction
from butlers.modules.approvals.models import ActionStatus, PendingAction

logger = logging.getLogger(__name__)

approval_delivery_lifecycle_total = get_or_create_counter(
    "approval_delivery_lifecycle_total",
    "Approval delivery lifecycle transitions by safe operation and reason.",
    labelnames=["operation", "reason"],
)

DeliveryTerminalReason = Literal[
    "action_approved",
    "action_rejected",
    "action_expired",
    "action_abandoned",
    "action_cancelled",
]

_EVENT_FOR_STATUS = {
    ActionStatus.APPROVED: ApprovalEventType.ACTION_APPROVED,
    ActionStatus.REJECTED: ApprovalEventType.ACTION_REJECTED,
    ActionStatus.EXPIRED: ApprovalEventType.ACTION_EXPIRED,
    ActionStatus.CANCELLED: ApprovalEventType.ACTION_CANCELLED,
}
# A goal Stop withdraws the owner's prompt with its own reason code
# (approvals_022), so ``action_rejected`` keeps meaning an owner rejection.
_REASON_FOR_STATUS: dict[ActionStatus, DeliveryTerminalReason] = {
    ActionStatus.APPROVED: "action_approved",
    ActionStatus.REJECTED: "action_rejected",
    ActionStatus.EXPIRED: "action_expired",
    ActionStatus.CANCELLED: "action_cancelled",
}
_PRESTART_STATES = ("ready", "claimed", "retry_wait")


def _affected_rows(command_tag: object) -> int:
    """Parse asyncpg's command tag; non-asyncpg test doubles mean no rows."""
    if not isinstance(command_tag, str):
        return 0
    try:
        return int(command_tag.rsplit(" ", 1)[-1])
    except ValueError:
        return 0


@dataclass(frozen=True, slots=True)
class PendingTransition:
    """Result of one serialized pending-action transition."""

    action: PendingAction | None
    changed: bool
    expired_instead: bool = False
    success_observation: LifecycleSuccessObservation | None = None


@dataclass(frozen=True, slots=True)
class DeferTransition:
    """Result of one serialized authenticated defer."""

    action: PendingAction | None
    changed: bool
    expired_instead: bool = False
    delivery_missing: bool = False
    success_observation: LifecycleSuccessObservation | None = None


@dataclass(frozen=True, slots=True)
class LifecycleSuccessObservation:
    """Content-blind success data emitted only after transaction commit."""

    operation: Literal["terminal", "defer"]
    reason: str
    terminal_status: str | None = None
    cancelled_count: int = 0
    successor_generation: int | None = None
    superseded_count: int = 0
    cohort_membership_changed: bool = False


def emit_lifecycle_success(observation: LifecycleSuccessObservation | None) -> None:
    """Emit a committed lifecycle transition's bounded metric and log."""
    if observation is None:
        return
    approval_delivery_lifecycle_total.labels(
        operation=observation.operation,
        reason=observation.reason,
    ).inc()
    if observation.cohort_membership_changed:
        approval_delivery_lifecycle_total.labels(
            operation="cohort_replacement",
            reason=observation.reason,
        ).inc()
    if observation.operation == "terminal":
        logger.info(
            "approval delivery terminalized operation=%s reason=%s cancelled=%d",
            observation.terminal_status,
            observation.reason,
            observation.cancelled_count,
        )
        return
    logger.info(
        "approval delivery deferred generation=%d superseded=%d cohort_member=%s",
        observation.successor_generation,
        observation.superseded_count,
        observation.cohort_membership_changed,
    )


@asynccontextmanager
async def _write_scope(
    source: Any,
    *,
    already_in_transaction: bool,
    success_observations: list[LifecycleSuccessObservation],
):
    if already_in_transaction:
        yield source
        return
    async with _approval_write_transaction(source) as connection:
        yield connection
    for observation in success_observations:
        emit_lifecycle_success(observation)


async def _lock_delivery_root(connection: Any, action_id: uuid.UUID) -> Any | None:
    available = await connection.fetchval(
        "SELECT to_regclass('approval_delivery_intents') IS NOT NULL"
    )
    if not available:
        return None
    return await connection.fetchrow(
        """
        SELECT id, action_key, admission_mode
          FROM approval_delivery_intents
         WHERE action_id = $1
         FOR UPDATE
        """,
        action_id,
    )


async def _mark_cohort_membership_ineligible(
    connection: Any,
    *,
    intent_id: uuid.UUID,
) -> tuple[uuid.UUID | None, bool]:
    member = await connection.fetchrow(
        """
        SELECT cohort_id, eligible
          FROM approval_delivery_cohort_members
         WHERE intent_id = $1
         FOR UPDATE
        """,
        intent_id,
    )
    if member is None:
        return None, False
    cohort_id = member["cohort_id"]
    await connection.fetchval(
        "SELECT id FROM approval_delivery_cohorts WHERE id = $1 FOR UPDATE",
        cohort_id,
    )
    changed = bool(member["eligible"])
    if changed:
        await connection.execute(
            "UPDATE approval_delivery_cohort_members SET eligible = false "
            "WHERE cohort_id = $1 AND intent_id = $2",
            cohort_id,
            intent_id,
        )
    return cohort_id, changed


async def _cancel_empty_cohort_before_handoff(connection: Any, cohort_id: uuid.UUID) -> int:
    eligible = await connection.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
              FROM approval_delivery_cohort_members AS m
              JOIN approval_delivery_intents AS i ON i.id = m.intent_id
              JOIN pending_actions AS pa ON pa.id = i.action_id
             WHERE m.cohort_id = $1 AND m.eligible AND pa.status = 'pending'
               AND (pa.expires_at IS NULL OR pa.expires_at > clock_timestamp())
        )
        """,
        cohort_id,
    )
    if eligible:
        return 0
    tag = await connection.execute(
        """
        UPDATE approval_delivery_presentations
           SET state = 'cancelled', last_reason_code = 'cohort_empty',
               next_attempt_at = NULL, claim_token = NULL,
               claim_expires_at = NULL, updated_at = clock_timestamp()
         WHERE cohort_id = $1 AND state = ANY($2::text[])
        """,
        cohort_id,
        list(_PRESTART_STATES),
    )
    return _affected_rows(tag)


async def _record_delivery_summary(
    connection: Any,
    *,
    action_id: uuid.UUID,
    actor: str,
    reason_code: str,
    cancelled_count: int = 0,
    superseded_count: int = 0,
    successor_generation: int | None = None,
    cohort_membership_changed: bool = False,
    ambiguous_count: int = 0,
    delivered_count: int = 0,
    attempt_count: int = 0,
    decision_window_seconds: float | None = None,
    occurred_at: Any,
) -> None:
    metadata = {
        "reason_code": reason_code,
        "cancelled_count": cancelled_count,
        "superseded_count": superseded_count,
        "successor_generation": successor_generation,
        "cohort_membership_changed": cohort_membership_changed,
        "ambiguous_count": ambiguous_count,
        "delivered_count": delivered_count,
        "attempt_count": attempt_count,
    }
    if decision_window_seconds is not None:
        metadata["decision_window_seconds"] = decision_window_seconds
    await record_approval_event(
        connection,
        ApprovalEventType.APPROVAL_DELIVERY_TERMINAL,
        actor=actor,
        action_id=action_id,
        reason=reason_code,
        metadata=metadata,
        occurred_at=occurred_at,
    )


async def _delivery_evidence_counts(connection: Any, intent_id: uuid.UUID) -> tuple[int, int, int]:
    row = await connection.fetchrow(
        """
        SELECT count(*) FILTER (WHERE state = 'ambiguous')::integer AS ambiguous_count,
               count(*) FILTER (WHERE state = 'delivered')::integer AS delivered_count,
               COALESCE(sum(attempt_count), 0)::integer AS attempt_count
          FROM approval_delivery_presentations
         WHERE intent_id = $1
        """,
        intent_id,
    )
    return (
        int(row["ambiguous_count"]),
        int(row["delivered_count"]),
        int(row["attempt_count"]),
    )


async def transition_pending_action(
    source: Any,
    *,
    action_id: uuid.UUID,
    target_status: Literal[
        ActionStatus.APPROVED,
        ActionStatus.REJECTED,
        ActionStatus.EXPIRED,
        ActionStatus.CANCELLED,
    ],
    decided_by: str,
    event_actor: str,
    event_reason: str,
    event_metadata: dict[str, Any] | None = None,
    now: Any | None = None,
    _already_in_transaction: bool = False,
) -> PendingTransition:
    """Atomically leave pending state and fence that action's delivery work."""
    success_observations: list[LifecycleSuccessObservation] = []
    async with _write_scope(
        source,
        already_in_transaction=_already_in_transaction,
        success_observations=success_observations,
    ) as connection:
        row = await connection.fetchrow(
            "SELECT * FROM pending_actions WHERE id = $1 FOR UPDATE",
            action_id,
        )
        if row is None:
            return PendingTransition(None, False)
        action = PendingAction.from_row(row)
        if action.status != ActionStatus.PENDING:
            return PendingTransition(action, False)

        database_now = now or await connection.fetchval("SELECT clock_timestamp()")
        # Lightweight unit-test databases can omit the scalar result. Real
        # PostgreSQL always supplies it; keep those doubles deterministic
        # without weakening the database-time production boundary.
        if not isinstance(database_now, datetime):
            database_now = datetime.now(UTC)
        effective_status = target_status
        expired_instead = False
        if (
            target_status != ActionStatus.EXPIRED
            and action.expires_at is not None
            and action.expires_at < database_now
        ):
            effective_status = ActionStatus.EXPIRED
            decided_by = "system:expiry"
            event_actor = "system:expiry"
            event_reason = "approval window elapsed"
            event_metadata = {"tool_name": action.tool_name}
            expired_instead = True

        updated = await connection.fetchrow(
            "UPDATE pending_actions SET status = $1, decided_by = $2, decided_at = $3 "
            "WHERE id = $4 AND status = 'pending' RETURNING *",
            effective_status.value,
            decided_by,
            database_now,
            action_id,
        )
        if updated is None:
            latest = await connection.fetchrow(
                "SELECT * FROM pending_actions WHERE id = $1",
                action_id,
            )
            return PendingTransition(PendingAction.from_row(latest) if latest else None, False)

        # Every path that leaves pending (token, legacy callback, dashboard, expiry,
        # cancellation) resolves the owner-delivery subject in this transaction, so
        # no presented token can authorize anything afterwards. No subject: no-op.
        # It runs before the RFC 0023 rows are locked: the owner-delivery LOCK_ORDER puts
        # the action and subject before every other row, as the handoff does too.
        await close_for_authority(
            connection,
            kind="approval",
            source_ref=str(action_id),
            status=effective_status.value,
        )
        intent = await _lock_delivery_root(connection, action_id)
        cancelled_count = 0
        membership_changed = False
        if intent is not None:
            tag = await connection.execute(
                """
                UPDATE approval_delivery_presentations
                   SET state = 'cancelled', last_reason_code = $2,
                       next_attempt_at = NULL, claim_token = NULL,
                       claim_expires_at = NULL, updated_at = $3
                 WHERE intent_id = $1
                   AND state IN ('ready', 'claimed', 'handoff_started', 'retry_wait')
                """,
                intent["id"],
                _REASON_FOR_STATUS[effective_status],
                database_now,
            )
            cancelled_count += _affected_rows(tag)
            cohort_id, membership_changed = await _mark_cohort_membership_ineligible(
                connection,
                intent_id=intent["id"],
            )
            if cohort_id is not None:
                cancelled_count += await _cancel_empty_cohort_before_handoff(connection, cohort_id)
            ambiguous_count, delivered_count, attempt_count = await _delivery_evidence_counts(
                connection, intent["id"]
            )

        await record_approval_event(
            connection,
            _EVENT_FOR_STATUS[effective_status],
            actor=event_actor,
            action_id=action_id,
            reason=event_reason,
            metadata=event_metadata or {"tool_name": action.tool_name},
            occurred_at=database_now,
        )
        if (
            effective_status is ActionStatus.APPROVED
            and action.tool_name == "relationship_assert_fact"
        ):
            # The helper derives authority from actual request admission, never
            # decided_by/event_actor. It runs on this transition transaction.
            from butlers.tools.relationship.fact_authority import record_admitted_approval

            await record_admitted_approval(connection, action_id)

        if intent is not None:
            await _record_delivery_summary(
                connection,
                action_id=action_id,
                actor=event_actor,
                reason_code=_REASON_FOR_STATUS[effective_status],
                cancelled_count=cancelled_count,
                cohort_membership_changed=membership_changed,
                ambiguous_count=ambiguous_count,
                delivered_count=delivered_count,
                attempt_count=attempt_count,
                occurred_at=database_now,
            )
        observation = LifecycleSuccessObservation(
            operation="terminal",
            reason=_REASON_FOR_STATUS[effective_status],
            terminal_status=effective_status.value,
            cancelled_count=cancelled_count,
        )
        success_observations.append(observation)
        return PendingTransition(
            PendingAction.from_row(updated),
            True,
            expired_instead=expired_instead,
            success_observation=observation,
        )


async def _decision_window(connection: Any, action: PendingAction) -> timedelta | None:
    """How long the owner originally had to decide; ``None`` for an action with no expiry.

    A defer overwrites ``expires_at``, so only the first one can read the window from the
    action row. It records the window on its event, and a later defer reads it back.
    """
    if action.expires_at is None:
        return None
    recorded = await connection.fetchval(
        """
        SELECT (event_metadata ->> 'decision_window_seconds')::double precision
          FROM approval_events
         WHERE action_id = $1 AND event_metadata ? 'decision_window_seconds'
         ORDER BY occurred_at DESC, event_id DESC
         LIMIT 1
        """,
        action.id,
    )
    if isinstance(recorded, float):
        return timedelta(seconds=recorded)
    return action.expires_at - action.requested_at


@dataclass(frozen=True, slots=True)
class SupersededPresentations:
    """What :func:`supersede_prestart_presentations` changed, and the generation to queue next."""

    successor_generation: int
    superseded_count: int
    membership_changed: bool


async def supersede_prestart_presentations(
    connection: Any, intent: Any, database_now: datetime
) -> SupersededPresentations:
    """End every not-yet-started presentation of the intent and name the next generation.

    Call under the action row lock, the open subject's lock and the delivery root's, in that
    order. Shared by defer and by a goal card's supersede (bu-dhloi1.305.4): both replace what
    the owner would have been sent with a successor presentation at the next generation.
    """
    presentations = await connection.fetch(
        """
        SELECT p.id, p.intent_id, p.presentation_generation, p.state
          FROM approval_delivery_presentations AS p
         WHERE p.intent_id = $1
            OR p.cohort_id IN (
                SELECT m.cohort_id FROM approval_delivery_cohort_members AS m
                 WHERE m.intent_id = $1
            )
         ORDER BY p.presentation_generation, p.id
         FOR UPDATE
        """,
        intent["id"],
    )
    highest_generation = max(
        (
            int(item["presentation_generation"])
            for item in presentations
            if item["intent_id"] == intent["id"]
        ),
        default=0,
    )
    successor_generation = highest_generation + 1
    if successor_generation > 1000:
        raise ValueError("approval delivery presentation generation limit reached")

    tag = await connection.execute(
        """
        UPDATE approval_delivery_presentations
           SET state = 'superseded', last_reason_code = 'defer_rescheduled',
               next_attempt_at = NULL, claim_token = NULL,
               claim_expires_at = NULL, updated_at = $2
         WHERE intent_id = $1 AND state = ANY($3::text[])
        """,
        intent["id"],
        database_now,
        list(_PRESTART_STATES),
    )
    superseded_count = _affected_rows(tag)

    cohort_id, membership_changed = await _mark_cohort_membership_ineligible(
        connection,
        intent_id=intent["id"],
    )
    if cohort_id is not None:
        await _cancel_empty_cohort_before_handoff(connection, cohort_id)
    return SupersededPresentations(successor_generation, superseded_count, membership_changed)


async def insert_successor_presentation(
    connection: Any,
    intent: Any,
    *,
    successor_generation: int,
    not_before: datetime,
    reason_code: str,
) -> None:
    """Queue the next ``single`` presentation of the intent, ready at ``not_before``."""
    await connection.execute(
        """
        INSERT INTO approval_delivery_presentations (
            intent_id, cohort_id, subject_key, subject_kind, presentation_mode,
            presentation_generation, presentation_key, state, last_reason_code,
            not_before, next_attempt_at
        ) VALUES ($1, NULL, $2::text, 'action', 'single', $3::integer,
                  $2::text || ':p:' || ($3::integer)::text,
                  'ready', $5, $4, $4)
        """,
        intent["id"],
        intent["action_key"],
        successor_generation,
        not_before,
        reason_code,
    )


async def requeue_push_after_supersede(
    connection: Any, action_id: uuid.UUID, now: datetime
) -> bool:
    """Queue a fresh push presentation for an action whose owner card was superseded.

    A goal card whose timer-wait terms changed (bu-dhloi1.305.4): the cards already sent are
    stale (the subject's generation advanced), so the not-yet-started presentations end and one
    ready successor is queued at the next generation, due now. Call with the action row and the
    open subject locked. False when the action has no delivery intent (nothing is ever pushed).
    """
    intent = await _lock_delivery_root(connection, action_id)
    if intent is None:
        return False
    superseded = await supersede_prestart_presentations(connection, intent, now)
    await insert_successor_presentation(
        connection,
        intent,
        successor_generation=superseded.successor_generation,
        not_before=now,
        reason_code="defer_rescheduled",
    )
    return True


async def defer_pending_action(
    source: Any,
    *,
    action_id: uuid.UUID,
    hours: int,
    actor: str,
    now: Any | None = None,
    _already_in_transaction: bool = False,
) -> DeferTransition:
    """Append exactly one direct successor for an authenticated defer.

    The successor is due ``hours`` from now, and the action's new expiry gives the owner
    their original decision window from then, so the re-sent card can still be decided. The
    owner-delivery subject moves to a new generation in the same transaction: the old card
    goes stale and is retracted, and the successor gets fresh tokens.
    """
    if not 1 <= hours <= 168:
        raise ValueError("hours must be between 1 and 168")
    success_observations: list[LifecycleSuccessObservation] = []
    async with _write_scope(
        source,
        already_in_transaction=_already_in_transaction,
        success_observations=success_observations,
    ) as connection:
        row = await connection.fetchrow(
            "SELECT * FROM pending_actions WHERE id = $1 FOR UPDATE",
            action_id,
        )
        if row is None:
            return DeferTransition(None, False)
        action = PendingAction.from_row(row)
        if action.status != ActionStatus.PENDING:
            return DeferTransition(action, False)
        if row.get("origin") == "prepared":
            # Prepared doors are surfaced only inside their insight digest.
            # Their durable collapsed presentation is evidence, not a latent
            # owner-notification generation that defer may activate.
            return DeferTransition(action, False, delivery_missing=True)

        database_now = now or await connection.fetchval("SELECT clock_timestamp()")
        if not isinstance(database_now, datetime):
            database_now = datetime.now(UTC)
        if action.expires_at is not None and action.expires_at < database_now:
            expired = await transition_pending_action(
                connection,
                action_id=action_id,
                target_status=ActionStatus.EXPIRED,
                decided_by="system:expiry",
                event_actor="system:expiry",
                event_reason="approval window elapsed",
                event_metadata={"tool_name": action.tool_name},
                now=database_now,
                _already_in_transaction=True,
            )
            if expired.success_observation is not None:
                success_observations.append(expired.success_observation)
            return DeferTransition(
                expired.action,
                expired.changed,
                expired_instead=True,
                success_observation=expired.success_observation,
            )

        # LOCK_ORDER: the subject comes before any RFC 0023 delivery row.
        subject_id = await lock_open_subject(connection, kind="approval", source_ref=str(action_id))
        intent = await _lock_delivery_root(connection, action_id)
        if intent is None:
            return DeferTransition(action, False, delivery_missing=True)

        superseded = await supersede_prestart_presentations(connection, intent, database_now)
        successor_generation = superseded.successor_generation
        superseded_count = superseded.superseded_count
        membership_changed = superseded.membership_changed

        ambiguous_count, delivered_count, attempt_count = await _delivery_evidence_counts(
            connection, intent["id"]
        )

        due_at = database_now + timedelta(hours=hours)
        window = await _decision_window(connection, action)
        new_expires_at = None if window is None else due_at + window
        updated = await connection.fetchrow(
            "UPDATE pending_actions SET expires_at = $1 WHERE id = $2 AND status = 'pending' "
            "RETURNING *",
            new_expires_at,
            action_id,
        )
        if updated is None:
            latest = await connection.fetchrow(
                "SELECT * FROM pending_actions WHERE id = $1",
                action_id,
            )
            return DeferTransition(PendingAction.from_row(latest) if latest else None, False)

        await insert_successor_presentation(
            connection,
            intent,
            successor_generation=successor_generation,
            not_before=due_at,
            reason_code="defer_rescheduled",
        )
        if subject_id is not None:
            await advance_generation(connection, subject_id)
        await _record_delivery_summary(
            connection,
            action_id=action_id,
            actor=actor,
            reason_code="defer_rescheduled",
            superseded_count=superseded_count,
            successor_generation=successor_generation,
            cohort_membership_changed=membership_changed,
            ambiguous_count=ambiguous_count,
            delivered_count=delivered_count,
            attempt_count=attempt_count,
            decision_window_seconds=None if window is None else window.total_seconds(),
            occurred_at=database_now,
        )
        observation = LifecycleSuccessObservation(
            operation="defer",
            reason="defer_rescheduled",
            successor_generation=successor_generation,
            superseded_count=superseded_count,
            cohort_membership_changed=membership_changed,
        )
        success_observations.append(observation)
        return DeferTransition(
            PendingAction.from_row(updated),
            True,
            success_observation=observation,
        )


__all__ = [
    "DeferTransition",
    "LifecycleSuccessObservation",
    "PendingTransition",
    "defer_pending_action",
    "emit_lifecycle_success",
    "transition_pending_action",
]
