"""Real-PostgreSQL recovery tests for RFC 0023's notification-only worker."""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import asyncpg
import pytest

from butlers.core.approval_delivery_worker import (
    ApprovalDeliveryWorker,
    DeliveryClaim,
    HandoffResult,
    start_approval_delivery_worker,
)
from butlers.modules.approvals import delivery_lifecycle
from butlers.modules.approvals.delivery_lifecycle import (
    defer_pending_action,
    transition_pending_action,
)
from butlers.modules.approvals.delivery_recovery import (
    ApprovalDeliveryRenderer,
    ApprovalDeliveryRepository,
)
from butlers.modules.approvals.models import ActionStatus
from butlers.modules.approvals.module import ApprovalsModule
from butlers.modules.approvals.park import ParkAdmission, park_pending_action

docker_available = shutil.which("docker") is not None
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not docker_available, reason="Docker not available"),
]


@pytest.fixture
async def delivery_pool(db):
    pool = await db("core", "approvals", max_size=8)
    await pool.execute(
        "UPDATE public.approvals_policy SET quiet_start_hour = NULL, "
        "quiet_end_hour = NULL, timezone = 'UTC' WHERE id = 1"
    )
    await pool.execute(
        "UPDATE approval_delivery_rollout "
        "SET admission_enabled = true, worker_enabled = false WHERE singleton"
    )
    if not await pool.fetchval("SELECT count(*) FROM public.entities WHERE 'owner' = ANY(roles)"):
        await pool.execute(  # owner delivery is the only card writer: it needs the owner entity
            "INSERT INTO public.entities (canonical_name, entity_type, roles) "
            "VALUES ('Synthetic owner', 'person', ARRAY['owner'])"
        )
    return pool


async def _park(pool: asyncpg.Pool, *, ordinal: int = 0) -> ParkAdmission:
    now = datetime.now(UTC) + timedelta(microseconds=ordinal)
    return await park_pending_action(
        pool,
        action_id=uuid.uuid4(),
        tool_name="relationship_assert_fact",
        tool_args={"ordinal": ordinal},
        agent_summary="Synthetic approval recovery fixture",
        requested_at=now,
        expires_at=now + timedelta(hours=72),
        why="Current synthetic reason",
        evidence=[],
        blast_radius="contact",
        reversibility="compensable",
        origin_butler="relationship",
    )


class _Runtime:
    def __init__(
        self,
        *,
        recipient: str | None = "owner-recipient-sentinel",
        secret: str | None = "callback-secret-sentinel",
        handoff_result: HandoffResult | Exception | None = None,
        reconcile_result: HandoffResult | Exception | None = None,
    ) -> None:
        self.recipient = recipient
        self.secret = secret
        self.handoff_result = handoff_result or HandoffResult("confirmed")
        self.reconcile_result = reconcile_result or HandoffResult(
            "ambiguous", "provider_outcome_unknown"
        )
        self.handoffs: list[tuple[DeliveryClaim, dict[str, Any]]] = []
        self.reconciliations: list[DeliveryClaim] = []

    async def resolve_verified_owner_recipient(self) -> str | None:
        return self.recipient

    async def resolve_callback_secret(self) -> str | None:
        return self.secret

    async def handoff(self, claim: DeliveryClaim, envelope: dict[str, Any]) -> HandoffResult:
        self.handoffs.append((claim, envelope))
        if isinstance(self.handoff_result, Exception):
            raise self.handoff_result
        return self.handoff_result

    async def reconcile(self, claim: DeliveryClaim) -> HandoffResult:
        self.reconciliations.append(claim)
        if isinstance(self.reconcile_result, Exception):
            raise self.reconcile_result
        return self.reconcile_result


class _SlowRuntime(_Runtime):
    """Hold one external operation beyond a test lease until explicitly released."""

    def __init__(self, operation: str) -> None:
        super().__init__()
        self.operation = operation
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def handoff(self, claim: DeliveryClaim, envelope: dict[str, Any]) -> HandoffResult:
        if self.operation != "handoff":
            return await super().handoff(claim, envelope)
        self.handoffs.append((claim, envelope))
        self.started.set()
        await self.release.wait()
        return HandoffResult("confirmed")

    async def reconcile(self, claim: DeliveryClaim) -> HandoffResult:
        if self.operation != "reconcile":
            return await super().reconcile(claim)
        self.reconciliations.append(claim)
        self.started.set()
        await self.release.wait()
        return HandoffResult("confirmed")


# Spec: REQ-approval-delivery-intent-recovery-006; admission and handoff leave exhausted insight settings/candidates unchanged.
async def test_approval_recovery_ignores_exhausted_insight_daily_budget(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Approval control-plane admission and handoff never consume the insight budget."""
    module = ApprovalsModule()
    module._hook_pool = delivery_pool
    daemon = SimpleNamespace(
        config=SimpleNamespace(name="relationship"),
        _modules=[module],
        _module_runtime_states={"approvals": SimpleNamespace(health="active", enabled=True)},
        _approval_delivery_runtime=_Runtime(),
        _approval_delivery_task=None,
        _approval_delivery_stop=None,
    )
    assert await start_approval_delivery_worker(daemon) is False
    assert daemon._approval_delivery_task is None

    await delivery_pool.execute(
        "UPDATE public.insight_settings SET verbosity = 'off', custom_budget = NULL WHERE id = 1"
    )
    budget_before = dict(
        await delivery_pool.fetchrow(
            "SELECT verbosity, custom_budget, updated_at FROM public.insight_settings WHERE id = 1"
        )
    )
    insight_rows_before = await delivery_pool.fetchval(
        "SELECT count(*) FROM public.insight_candidates"
    )

    admission = await _park(delivery_pool)
    runtime = _Runtime()
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool),
        ApprovalDeliveryRenderer(dashboard_base_url="https://dashboard.example.test"),
        runtime,
    )

    assert await worker.process_one() is True
    assert len(runtime.handoffs) == 1
    assert (
        await delivery_pool.fetchval(
            "SELECT count(*) FROM approval_delivery_attempts WHERE outcome = 'confirmed'"
        )
        == 1
    )
    assert await delivery_pool.fetchval("SELECT count(*) FROM deferred_notifications") == 0
    assert (
        dict(
            await delivery_pool.fetchrow(
                "SELECT verbosity, custom_budget, updated_at FROM public.insight_settings WHERE id = 1"
            )
        )
        == budget_before
    )
    assert (
        await delivery_pool.fetchval("SELECT count(*) FROM public.insight_candidates")
        == insight_rows_before
    )
    assert admission.intent_id is not None


# Spec: REQ-approval-delivery-intent-recovery-003; concurrent claims, succession, heartbeat and terminal CAS are fenced.
async def test_skip_locked_claims_are_distinct_and_stale_fences_cannot_write(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Concurrent workers never share authority and an expired owner stays fenced."""
    await _park(delivery_pool, ordinal=1)
    await _park(delivery_pool, ordinal=2)
    first_repo = ApprovalDeliveryRepository(delivery_pool)
    second_repo = ApprovalDeliveryRepository(delivery_pool)

    first, second = await asyncio.gather(first_repo.claim_next(), second_repo.claim_next())

    assert first is not None and second is not None
    assert first.presentation_id != second.presentation_id
    assert first.claim_fence == second.claim_fence == 1
    # The default claim lease is 30 seconds of database time.
    lease = await delivery_pool.fetchval(
        "SELECT EXTRACT(EPOCH FROM claim_expires_at - updated_at)::double precision "
        "FROM approval_delivery_presentations WHERE id = $1",
        first.presentation_id,
    )
    assert 29.9 <= lease <= 30.0 + 1e-3
    await delivery_pool.execute(
        "UPDATE approval_delivery_presentations "
        "SET claim_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
        first.presentation_id,
    )
    successor = await second_repo.claim_next()
    assert successor is not None
    assert successor.presentation_id == first.presentation_id
    assert successor.claim_fence == first.claim_fence + 1
    assert successor.claim_token != first.claim_token
    assert await first_repo.heartbeat(first) is False
    assert await first_repo.record_prestart_retry(first, "transport_unavailable") is False
    assert await second_repo.heartbeat(successor) is True
    assert await second_repo.mark_handoff_started(successor) is True
    assert await first_repo.complete_handoff(first, HandoffResult("confirmed")) is False
    assert await second_repo.complete_handoff(successor, HandoffResult("confirmed")) is True


# Spec: REQ-approval-delivery-intent-recovery-003; missing owner schedules safe retry from database time.
async def test_missing_current_owner_is_prestart_retry_scheduled_from_database_time(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Recipient resolution failure records safe evidence without a handoff."""
    admission = await _park(delivery_pool)
    runtime = _Runtime(recipient=None)
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool),
        ApprovalDeliveryRenderer(dashboard_base_url="https://dashboard.example.test"),
        runtime,
    )

    assert await worker.process_one() is True

    row = await delivery_pool.fetchrow(
        """
        SELECT state, last_reason_code, attempt_count,
               next_attempt_at > clock_timestamp() AS retry_is_future
          FROM approval_delivery_presentations WHERE presentation_key = $1
        """,
        admission.presentation_key,
    )
    assert dict(row) == {
        "state": "retry_wait",
        "last_reason_code": "owner_recipient_unavailable",
        "attempt_count": 1,
        "retry_is_future": True,
    }
    assert runtime.handoffs == []
    assert await delivery_pool.fetchval(
        "SELECT outcome = 'safe_retry' FROM approval_delivery_attempts"
    )

    # Drive the same presentation through the ladder: 15s doubling over six
    # exponent steps plus 0-20% jitter, capped at 15 minutes, measured from
    # each attempt's database completion time.
    delay_sql = """
        SELECT a.attempt_number,
               EXTRACT(EPOCH FROM p.next_attempt_at - a.completed_at)::double precision
          FROM approval_delivery_attempts AS a
          JOIN approval_delivery_presentations AS p ON p.id = a.presentation_id
         WHERE p.presentation_key = $1
         ORDER BY a.attempt_number DESC
         LIMIT 1
    """
    delays = [tuple(await delivery_pool.fetchrow(delay_sql, admission.presentation_key))]
    for _ in range(7):
        await delivery_pool.execute(
            # schedule_check requires next_attempt_at >= not_before; one
            # statement-stable now() value rewinds both together.
            "UPDATE approval_delivery_presentations "
            "SET not_before = now() - interval '1 second', "
            "next_attempt_at = now() - interval '1 second' "
            "WHERE presentation_key = $1",
            admission.presentation_key,
        )
        assert await worker.process_one() is True
        delays.append(tuple(await delivery_pool.fetchrow(delay_sql, admission.presentation_key)))
    assert [attempt for attempt, _ in delays] == list(range(1, 9))
    for (attempt, delay), base in zip(delays, (15, 30, 60, 120, 240, 480, 900, 900), strict=True):
        assert base - 1e-3 <= delay <= min(900, base * 1.2) + 1e-3, (attempt, delay)
    assert delays[-1][1] == pytest.approx(900.0, abs=1e-3)
    assert runtime.handoffs == []


# Spec: REQ-approval-delivery-intent-recovery-002; current render, recipient and callback stay out of durable local state.
async def test_confirmed_delivery_renders_current_material_only_in_memory(
    delivery_pool: asyncpg.Pool,
) -> None:
    """The worker rereads the action and persists no recipient, token, or message."""
    admission = await _park(delivery_pool)
    await delivery_pool.execute(
        "UPDATE pending_actions SET why = 'updated-render-sentinel' WHERE id = $1",
        admission.action_id,
    )
    # The card offers one-tap Approve/Reject (and so mints a callback token) only for a
    # tool with an exact-call preview; make the parked call one so the oracle below
    # still proves the token is never persisted.
    await delivery_pool.execute(
        "UPDATE pending_actions SET tool_name = 'email_send_message', tool_args = $2 WHERE id = $1",
        admission.action_id,
        {"to": "dana@x.com", "subject": "Re: Thursday", "body": "Thursday at 3pm works."},
    )
    runtime = _Runtime(handoff_result=HandoffResult("confirmed", provider_reference="ref-1"))
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool),
        ApprovalDeliveryRenderer(dashboard_base_url="https://dashboard.example.test"),
        runtime,
    )

    assert await worker.process_one() is True

    assert len(runtime.handoffs) == 1
    _, envelope = runtime.handoffs[0]
    assert "updated-render-sentinel" in envelope["delivery"]["message"]
    assert envelope["delivery"]["recipient"] == "owner-recipient-sentinel"
    callback_token = envelope["actions"][0]["callback_token"]
    persisted = await delivery_pool.fetchval(
        """
        SELECT concat_ws(' ', i::text, p::text, string_agg(a::text, ' '))
          FROM approval_delivery_intents AS i
          JOIN approval_delivery_presentations AS p ON p.intent_id = i.id
          JOIN approval_delivery_attempts AS a ON a.presentation_id = p.id
         WHERE i.action_id = $1 GROUP BY i, p
        """,
        admission.action_id,
    )
    assert "owner-recipient-sentinel" not in persisted
    assert callback_token not in persisted
    assert "updated-render-sentinel" not in persisted
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE presentation_key = $1",
            admission.presentation_key,
        )
        == "delivered"
    )


# Spec: REQ-approval-delivery-intent-recovery-004; expired handoff reconciles rather than sending again.
async def test_expired_handoff_reconciles_once_then_ambiguous_never_resends(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A crash after send start can reconcile but cannot issue another handoff."""
    await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool)
    original = await repository.claim_next()
    assert original is not None
    assert await repository.mark_handoff_started(original) is True
    await delivery_pool.execute(
        "UPDATE approval_delivery_presentations "
        "SET claim_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
        original.presentation_id,
    )
    runtime = _Runtime()
    worker = ApprovalDeliveryWorker(repository, ApprovalDeliveryRenderer(), runtime)

    assert await worker.process_one() is True
    assert await worker.process_one() is False

    assert runtime.handoffs == []
    assert len(runtime.reconciliations) == 1
    assert runtime.reconciliations[0].presentation_key == original.presentation_key
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE id = $1",
            original.presentation_id,
        )
        == "ambiguous"
    )
    snapshot = await repository.backlog_snapshot()
    assert snapshot.ambiguous_count == snapshot.stuck_count == 1


@pytest.mark.parametrize("operation", ["handoff", "reconcile"])
async def test_slow_external_await_renews_lease_and_prevents_claim_succession(
    delivery_pool: asyncpg.Pool,
    operation: str,
) -> None:
    """A live owner retains its fence beyond one lease and commits confirmed truth."""
    admission = await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool, lease_seconds=1)
    if operation == "reconcile":
        original = await repository.claim_next()
        assert original is not None
        assert await repository.mark_handoff_started(original) is True
        await delivery_pool.execute(
            "UPDATE approval_delivery_presentations "
            "SET claim_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
            original.presentation_id,
        )
    runtime = _SlowRuntime(operation)
    worker = ApprovalDeliveryWorker(
        repository,
        ApprovalDeliveryRenderer(),
        runtime,
        heartbeat_interval_s=0.2,
    )

    processing = asyncio.create_task(worker.process_one())
    await asyncio.wait_for(runtime.started.wait(), timeout=2)
    await asyncio.sleep(1.2)
    assert await ApprovalDeliveryRepository(delivery_pool, lease_seconds=1).claim_next() is None
    runtime.release.set()

    assert await asyncio.wait_for(processing, timeout=2) is True
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE presentation_key = $1",
            admission.presentation_key,
        )
        == "delivered"
    )


async def test_unknown_post_start_handoff_is_ambiguous_without_resend(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A lost provider result is quarantined on the first attempt."""
    admission = await _park(delivery_pool)
    runtime = _Runtime(handoff_result=TimeoutError("synthetic lost result"))
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool), ApprovalDeliveryRenderer(), runtime
    )

    assert await worker.process_one() is True
    assert await worker.process_one() is False

    assert len(runtime.handoffs) == 1
    assert runtime.reconciliations == []
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE presentation_key = $1",
            admission.presentation_key,
        )
        == "ambiguous"
    )


@pytest.mark.parametrize(
    "crash_boundary",
    ["claimed", "handoff_started", "terminal_result_persisted"],
)
async def test_daemon_restart_crash_boundary_matrix_preserves_single_handoff_authority(
    delivery_pool: asyncpg.Pool,
    crash_boundary: str,
) -> None:
    """A restarted daemon resumes from each source-side durable boundary exactly once."""
    admission = await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool)
    claim = await repository.claim_next()
    assert claim is not None
    if crash_boundary != "claimed":
        assert await repository.mark_handoff_started(claim) is True
    if crash_boundary == "terminal_result_persisted":
        assert await repository.complete_handoff(claim, HandoffResult("confirmed")) is True
    else:
        await delivery_pool.execute(
            "UPDATE approval_delivery_presentations "
            "SET claim_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1",
            claim.presentation_id,
        )

    runtime = _Runtime(reconcile_result=HandoffResult("confirmed"))
    restarted = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool), ApprovalDeliveryRenderer(), runtime
    )
    processed = await restarted.process_one()

    if crash_boundary == "claimed":
        assert processed is True
        assert len(runtime.handoffs) == 1
        assert runtime.reconciliations == []
    elif crash_boundary == "handoff_started":
        assert processed is True
        assert runtime.handoffs == []
        assert len(runtime.reconciliations) == 1
    else:
        assert processed is False
        assert runtime.handoffs == runtime.reconciliations == []
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE presentation_key = $1",
            admission.presentation_key,
        )
        == "delivered"
    )
    assert await restarted.process_one() is False


async def test_worker_cancels_only_delivery_when_action_expired(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Observed expiry stops notification recovery without expiring the action."""
    admission = await _park(delivery_pool)
    await delivery_pool.execute(
        "UPDATE pending_actions SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = $1",
        admission.action_id,
    )
    runtime = _Runtime()
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool), ApprovalDeliveryRenderer(), runtime
    )

    assert await worker.process_one() is False

    row = await delivery_pool.fetchrow(
        """
        SELECT pa.status, p.state, p.last_reason_code
          FROM pending_actions AS pa
          JOIN approval_delivery_intents AS i ON i.action_id = pa.id
          JOIN approval_delivery_presentations AS p ON p.intent_id = i.id
         WHERE pa.id = $1
        """,
        admission.action_id,
    )
    assert dict(row) == {
        "status": "pending",
        "state": "cancelled",
        "last_reason_code": "action_expired",
    }
    assert runtime.handoffs == []


async def test_late_handoff_result_is_evidence_only_after_expiry_cancellation(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A result after cancellation is retained without reviving recovery or action state."""
    admission = await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool)
    claim = await repository.claim_next()
    assert claim is not None
    assert await repository.mark_handoff_started(claim) is True
    await delivery_pool.execute(
        "UPDATE pending_actions SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = $1",
        admission.action_id,
    )
    assert await repository.cancel_ineligible_presentations() == 1

    assert await repository.complete_handoff(claim, HandoffResult("confirmed")) is True

    row = await delivery_pool.fetchrow(
        """
        SELECT pa.status, p.state,
               count(a.id) FILTER (WHERE a.outcome = 'confirmed')::integer AS confirmations
          FROM pending_actions AS pa
          JOIN approval_delivery_intents AS i ON i.action_id = pa.id
          JOIN approval_delivery_presentations AS p ON p.intent_id = i.id
          JOIN approval_delivery_attempts AS a ON a.presentation_id = p.id
         WHERE pa.id = $1 GROUP BY pa.status, p.state
        """,
        admission.action_id,
    )
    assert dict(row) == {
        "status": "pending",
        "state": "cancelled",
        "confirmations": 1,
    }


async def test_collapsed_action_never_handoffs_and_digest_uses_current_membership(
    delivery_pool: asyncpg.Pool,
) -> None:
    """The fourth/fifth roots share one cohort call; collapsed roots remain local."""
    admissions = [await _park(delivery_pool, ordinal=index) for index in range(5)]
    assert [item.admission_mode for item in admissions] == [
        "single",
        "single",
        "single",
        "cohort_anchor",
        "collapsed",
    ]
    await delivery_pool.execute(
        """
        UPDATE approval_delivery_presentations
           SET state = 'delivered', next_attempt_at = NULL, updated_at = clock_timestamp()
         WHERE presentation_mode = 'single'
        """
    )
    runtime = _Runtime()
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool), ApprovalDeliveryRenderer(), runtime
    )

    assert await worker.process_one() is True
    assert len(runtime.handoffs) == 1
    claim, envelope = runtime.handoffs[0]
    assert claim.presentation_mode == "burst_digest"
    assert envelope["delivery"]["message"].startswith("2 actions awaiting review.")
    collapsed_key = admissions[-1].presentation_key
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations WHERE presentation_key = $1",
            collapsed_key,
        )
        == "collapsed"
    )
    assert (
        await delivery_pool.fetchval(
            """
        SELECT count(*) FROM approval_delivery_attempts AS a
        JOIN approval_delivery_presentations AS p ON p.id = a.presentation_id
        WHERE p.presentation_key = $1
        """,
            collapsed_key,
        )
        == 0
    )


async def test_terminal_fourth_then_fifth_member_keeps_cohort_delivery_continuous(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Terminalizing the anchor cannot strand the next member in its durable cohort."""
    admissions = [await _park(delivery_pool, ordinal=index) for index in range(4)]
    fourth = admissions[3]
    transition = await transition_pending_action(
        delivery_pool,
        action_id=fourth.action_id,
        target_status=ActionStatus.REJECTED,
        decided_by="owner",
        event_actor="owner",
        event_reason="synthetic terminal anchor",
    )
    assert transition.changed is True

    fifth = await _park(delivery_pool, ordinal=4)
    assert fifth.admission_mode == "collapsed"
    assert fifth.cohort_key == fourth.cohort_key
    cohort_presentations = await delivery_pool.fetch(
        "SELECT presentation_generation, state FROM approval_delivery_presentations "
        "WHERE cohort_id = (SELECT id FROM approval_delivery_cohorts WHERE cohort_key = $1) "
        "ORDER BY presentation_generation",
        fourth.cohort_key,
    )
    assert [tuple(row.values()) for row in cohort_presentations] == [
        (1, "cancelled"),
        (2, "ready"),
    ]
    assert (
        await delivery_pool.fetchval(
            """
        SELECT m.eligible
          FROM approval_delivery_cohort_members m
          JOIN approval_delivery_intents i ON i.id = m.intent_id
         WHERE i.action_id = $1
        """,
            fifth.action_id,
        )
        is True
    )


async def test_worker_processes_existing_successor_without_advancing_generation(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A dashboard-authored later generation is due work, not worker scheduling authority."""
    admission = await _park(delivery_pool)
    await delivery_pool.execute(
        """
        UPDATE approval_delivery_presentations
           SET state = 'superseded', last_reason_code = 'defer_rescheduled',
               next_attempt_at = NULL, updated_at = clock_timestamp()
         WHERE presentation_key = $1
        """,
        admission.presentation_key,
    )
    await delivery_pool.execute(
        """
        INSERT INTO approval_delivery_presentations (
            intent_id, subject_key, subject_kind, presentation_mode,
            presentation_generation, presentation_key, state, not_before,
            next_attempt_at
        )
        SELECT id, action_key, 'action', 'single', 2,
               action_key || ':p:2', 'ready', clock_timestamp(), clock_timestamp()
          FROM approval_delivery_intents WHERE action_id = $1
        """,
        admission.action_id,
    )
    runtime = _Runtime()
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(delivery_pool), ApprovalDeliveryRenderer(), runtime
    )

    assert await worker.process_one() is True

    assert runtime.handoffs[0][0].presentation_generation == 2
    assert runtime.handoffs[0][0].presentation_key.endswith(":p:2")
    assert await delivery_pool.fetchval("SELECT count(*) FROM approval_delivery_presentations") == 2


# Spec: REQ-approval-delivery-intent-recovery-007; derived stuck truth measures overdue time rather than row age.
async def test_stuck_age_starts_at_due_time_not_presentation_creation(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Long-held quiet work is fresh when released and stuck only after 15 due minutes."""
    admission = await _park(delivery_pool)
    await delivery_pool.execute(
        """
        UPDATE approval_delivery_presentations
           SET created_at = clock_timestamp() - interval '2 hours',
               not_before = clock_timestamp() - interval '1 second',
               next_attempt_at = clock_timestamp() - interval '1 second'
         WHERE presentation_key = $1
        """,
        admission.presentation_key,
    )
    repository = ApprovalDeliveryRepository(delivery_pool)

    fresh = await repository.backlog_snapshot()
    assert fresh.due_count == 1
    assert fresh.stuck_count == 0
    assert fresh.oldest_due_age_seconds is not None
    assert fresh.oldest_due_age_seconds < 15 * 60

    await delivery_pool.execute(
        """
        UPDATE approval_delivery_presentations
           SET not_before = clock_timestamp() - interval '16 minutes',
               next_attempt_at = clock_timestamp() - interval '16 minutes'
         WHERE presentation_key = $1
        """,
        admission.presentation_key,
    )
    overdue = await repository.backlog_snapshot()
    assert overdue.due_count == 1
    assert overdue.stuck_count == 1
    assert overdue.oldest_due_age_seconds is not None
    assert overdue.oldest_due_age_seconds >= 16 * 60


# Spec: REQ-approval-delivery-intent-recovery-005, REQ-module-approvals-002; decision-first and handoff-first share the final cancellation boundary.
async def test_decision_and_handoff_start_linearize_without_revival(
    delivery_pool: asyncpg.Pool,
) -> None:
    """The shared action lock gives either valid race ordering, never a sendable revival."""
    admission = await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool)
    claim = await repository.claim_next()
    assert claim is not None

    started, transition = await asyncio.gather(
        repository.mark_handoff_started(claim),
        transition_pending_action(
            delivery_pool,
            action_id=admission.action_id,
            target_status=ActionStatus.APPROVED,
            decided_by="owner",
            event_actor="owner",
            event_reason="synthetic decision race",
        ),
    )

    assert transition.changed is True
    row = await delivery_pool.fetchrow(
        """
        SELECT pa.status, p.state, p.next_attempt_at
          FROM pending_actions AS pa
          JOIN approval_delivery_intents AS i ON i.action_id = pa.id
          JOIN approval_delivery_presentations AS p ON p.intent_id = i.id
         WHERE pa.id = $1
        """,
        admission.action_id,
    )
    assert row["status"] == "approved"
    assert row["state"] == "cancelled"
    assert row["next_attempt_at"] is None
    if started:
        assert await repository.complete_handoff(claim, HandoffResult("confirmed")) is True
        assert (
            await delivery_pool.fetchval(
                "SELECT count(*) FROM approval_delivery_attempts "
                "WHERE presentation_id = $1 AND outcome = 'confirmed'",
                claim.presentation_id,
            )
            == 1
        )
    else:
        assert await repository.mark_handoff_started(claim) is False
    assert await repository.claim_next() is None


# Spec: REQ-approval-delivery-intent-recovery-005, REQ-dashboard-approvals-003; defer adds one database-time successor without a new action key.
async def test_defer_replaces_prestart_generation_at_database_time(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A successful defer keeps one root and appends exactly one fenced successor."""
    admission = await _park(delivery_pool)

    transition = await defer_pending_action(
        delivery_pool,
        action_id=admission.action_id,
        hours=3,
        actor="owner",
    )

    assert transition.changed is True
    rows = await delivery_pool.fetch(
        """
        SELECT p.presentation_generation, p.state,
               p.presentation_key, p.not_before < pa.expires_at AS decidable_when_due
          FROM approval_delivery_intents AS i
          JOIN pending_actions AS pa ON pa.id = i.action_id
          JOIN approval_delivery_presentations AS p ON p.intent_id = i.id
         WHERE i.action_id = $1 ORDER BY p.presentation_generation
        """,
        admission.action_id,
    )
    assert [row["presentation_generation"] for row in rows] == [1, 2]
    assert [row["state"] for row in rows] == ["superseded", "ready"]
    assert rows[1]["presentation_key"] == f"{admission.action_key}:p:2"
    assert rows[1]["decidable_when_due"] is True
    assert await delivery_pool.fetchval("SELECT count(*) FROM deferred_notifications") == 0


@pytest.mark.parametrize("operation", ["terminal", "defer"])
async def test_transaction_exit_failure_emits_no_lifecycle_success(
    delivery_pool: asyncpg.Pool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
) -> None:
    """Rolled-back lifecycle work cannot publish a success metric or log."""
    admission = await _park(delivery_pool)
    real_write_transaction = delivery_lifecycle._approval_write_transaction

    @asynccontextmanager
    async def fail_at_transaction_exit(source: Any):
        async with real_write_transaction(source) as connection:
            yield connection
            raise RuntimeError("synthetic commit boundary failure")

    counter = MagicMock()
    monkeypatch.setattr(delivery_lifecycle, "_approval_write_transaction", fail_at_transaction_exit)
    monkeypatch.setattr(delivery_lifecycle, "approval_delivery_lifecycle_total", counter)

    with (
        caplog.at_level(logging.INFO, logger=delivery_lifecycle.__name__),
        pytest.raises(RuntimeError, match="synthetic commit boundary failure"),
    ):
        if operation == "terminal":
            await transition_pending_action(
                delivery_pool,
                action_id=admission.action_id,
                target_status=ActionStatus.REJECTED,
                decided_by="owner",
                event_actor="owner",
                event_reason="synthetic rollback",
            )
        else:
            await defer_pending_action(
                delivery_pool,
                action_id=admission.action_id,
                hours=2,
                actor="owner",
            )

    counter.labels.assert_not_called()
    assert "approval delivery terminalized" not in caplog.text
    assert "approval delivery deferred" not in caplog.text
    assert (
        await delivery_pool.fetchval(
            "SELECT status FROM pending_actions WHERE id = $1",
            admission.action_id,
        )
        == "pending"
    )


async def test_handoff_first_defer_keeps_attempt_and_adds_successor(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Started work remains historical while defer schedules only generation g+1."""
    admission = await _park(delivery_pool)
    repository = ApprovalDeliveryRepository(delivery_pool)
    claim = await repository.claim_next()
    assert claim is not None
    assert await repository.mark_handoff_started(claim) is True

    transition = await defer_pending_action(
        delivery_pool,
        action_id=admission.action_id,
        hours=1,
        actor="owner",
    )
    assert transition.changed is True
    assert await repository.complete_handoff(claim, HandoffResult("confirmed")) is True

    rows = await delivery_pool.fetch(
        "SELECT presentation_generation, state FROM approval_delivery_presentations "
        "ORDER BY presentation_generation"
    )
    assert [dict(row) for row in rows] == [
        {"presentation_generation": 1, "state": "delivered"},
        {"presentation_generation": 2, "state": "ready"},
    ]


async def test_cohort_member_defer_preserves_other_digest_members(
    delivery_pool: asyncpg.Pool,
) -> None:
    """Deferring one cohort member never cancels another eligible member's digest."""
    admissions = [await _park(delivery_pool, ordinal=index) for index in range(5)]
    fourth = admissions[3]

    transition = await defer_pending_action(
        delivery_pool,
        action_id=fourth.action_id,
        hours=2,
        actor="owner",
    )
    assert transition.changed is True

    memberships = await delivery_pool.fetch(
        """
        SELECT i.action_id, m.eligible
          FROM approval_delivery_cohort_members AS m
          JOIN approval_delivery_intents AS i ON i.id = m.intent_id
         ORDER BY i.action_id
        """
    )
    eligibility = {row["action_id"]: row["eligible"] for row in memberships}
    assert eligibility[fourth.action_id] is False
    assert eligibility[admissions[4].action_id] is True
    assert (
        await delivery_pool.fetchval(
            "SELECT state FROM approval_delivery_presentations "
            "WHERE presentation_mode = 'burst_digest'"
        )
        == "ready"
    )
    successor = await delivery_pool.fetchrow(
        "SELECT presentation_generation, state FROM approval_delivery_presentations "
        "WHERE intent_id = (SELECT id FROM approval_delivery_intents WHERE action_id = $1)",
        fourth.action_id,
    )
    assert dict(successor) == {"presentation_generation": 1, "state": "ready"}


async def test_defer_generation_is_independent_of_cohort_replacement_history(
    delivery_pool: asyncpg.Pool,
) -> None:
    """A cohort's generation cannot skip or exhaust a direct action successor."""
    admissions = [await _park(delivery_pool, ordinal=index) for index in range(5)]
    fourth = admissions[3]
    cohort = await delivery_pool.fetchrow(
        """
        SELECT c.id, c.cohort_key
          FROM approval_delivery_cohort_members AS m
          JOIN approval_delivery_cohorts AS c ON c.id = m.cohort_id
          JOIN approval_delivery_intents AS i ON i.id = m.intent_id
         WHERE i.action_id = $1
        """,
        fourth.action_id,
    )
    assert cohort is not None
    await delivery_pool.execute(
        """
        UPDATE approval_delivery_presentations
           SET state = 'cancelled', last_reason_code = 'cohort_empty',
               next_attempt_at = NULL, updated_at = clock_timestamp()
         WHERE cohort_id = $1 AND state = 'ready'
        """,
        cohort["id"],
    )
    await delivery_pool.execute(
        """
        INSERT INTO approval_delivery_presentations (
            cohort_id, subject_key, subject_kind, presentation_mode,
            presentation_generation, presentation_key, state,
            last_reason_code, not_before
        ) VALUES ($1, $2, 'cohort', 'burst_digest', 1000, $2 || ':p:1000',
                  'delivered', NULL, clock_timestamp())
        """,
        cohort["id"],
        cohort["cohort_key"],
    )

    first = await defer_pending_action(
        delivery_pool,
        action_id=fourth.action_id,
        hours=2,
        actor="owner",
    )
    assert first.changed is True
    first_successor = await delivery_pool.fetchrow(
        """
        SELECT presentation_generation, presentation_key
          FROM approval_delivery_presentations
         WHERE intent_id = (
             SELECT id FROM approval_delivery_intents WHERE action_id = $1
         )
           AND state = 'ready'
        """,
        fourth.action_id,
    )
    assert dict(first_successor) == {
        "presentation_generation": 1,
        "presentation_key": f"{fourth.action_key}:p:1",
    }

    second = await defer_pending_action(
        delivery_pool,
        action_id=fourth.action_id,
        hours=3,
        actor="owner",
    )
    assert second.changed is True
    successor = await delivery_pool.fetchrow(
        """
        SELECT presentation_generation, presentation_key
          FROM approval_delivery_presentations
         WHERE intent_id = (
             SELECT id FROM approval_delivery_intents WHERE action_id = $1
         )
           AND state = 'ready'
        """,
        fourth.action_id,
    )
    assert dict(successor) == {
        "presentation_generation": 2,
        "presentation_key": f"{fourth.action_key}:p:2",
    }
