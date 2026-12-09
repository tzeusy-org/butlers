"""Approvals dashboard API endpoints.

Provides REST API access to the approvals subsystem for dashboard integration:
- Pending action queue with filtering and pagination
- Decision endpoints (approve/reject/defer)
- Standing approval rules CRUD
- Approvals policy (quiet hours)
- Metrics for monitoring approval workflows
- Live approval lifecycle events fanned onto the unified fleet event bus
  (`WS /api/events/stream`; the earlier dedicated `WS /api/approvals/stream`
  route was retired in bu-01r64.2)
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache, partial
from typing import Annotated, Any, Literal
from uuid import UUID

import anyio
import asyncpg
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, ValidationError

from butlers.api.approval_review import resolve_messenger_reviews
from butlers.api.audit_emit import authenticated_principal
from butlers.api.db import DatabaseManager
from butlers.api.degraded import DegradedSources
from butlers.api.deps import Db, MCPClientManager, get_mcp_manager
from butlers.api.external_proposal_review import read_external_proposal_review
from butlers.api.models import (
    ApiMeta,
    ApiResponse,
    PaginatedResponse,
    PaginationMeta,
)
from butlers.api.models.approval import (
    ApprovalAbandonRequest,
    ApprovalAction,
    ApprovalActionApproveRequest,
    ApprovalActionRejectRequest,
    ApprovalApproveRequest,
    ApprovalDeferRequest,
    ApprovalDeliveryCohort,
    ApprovalDeliveryTruth,
    ApprovalDenyRequest,
    ApprovalDetail,
    ApprovalExecutionFailure,
    ApprovalGatedTool,
    ApprovalGoalLineage,
    ApprovalLineageFact,
    ApprovalMetrics,
    ApprovalRule,
    ApprovalRuleCreateRequest,
    ApprovalRuleFromActionRequest,
    ApprovalsPolicy,
    ApprovalsPolicyUpdate,
    ApprovalStepUpOptionsRequest,
    ApprovalSummary,
    AutonomySuggestion,
    AutonomySuggestionDismissRequest,
    DisplayedApprovalCall,
    EntityMergeReview,
    EntityRef,
    ExpireStaleActionsResponse,
    ExternalProposalReview,
    OwnerDeliveryCard,
    RuleConstraintSuggestion,
    StandingReplyTemplateDraft,
    StandingReplyTemplateDraftCreateRequest,
    StandingReplyTemplateDraftEditRequest,
    StandingReplyTemplateDraftRevokeRequest,
    StandingReplyTemplatePreview,
    StandingReplyTemplatePreviewRequest,
    TargetContact,
    UnroutableAttentionItem,
    UnroutableRetryResult,
)
from butlers.api.owner_auth.service import AuthError
from butlers.api.pagination import Page, decode_cursor, encode_cursor
from butlers.api.routers import audit as audit_router
from butlers.capability_broker.owner_decisions import OwnerContext, OwnerDecisionRefused
from butlers.core import owner_delivery
from butlers.core.audit_transaction import audit_transaction
from butlers.core.dashboard_stepup import verified_dashboard_session
from butlers.mcp_liveness import LivenessClient as MCPClient
from butlers.modules.approvals import operations as approvals_ops
from butlers.modules.approvals import reply_templates
from butlers.modules.approvals.decision_memory import (
    DecisionMemoryWriter,
    memory_pool_for_schema,
)
from butlers.modules.approvals.delivery_failure import (
    code_from_failure_text,
    failure_from_execution_result,
    failure_payload,
)
from butlers.modules.approvals.delivery_lifecycle import (
    defer_pending_action,
    emit_lifecycle_success,
    transition_pending_action,
)
from butlers.modules.approvals.delivery_recovery import ApprovalDeliveryRepository
from butlers.modules.approvals.entity_merge_review import (
    ENTITY_MERGE_RULE_REFUSAL,
    entity_merge_binding,
    is_entity_merge_action,
    is_entity_merge_tool,
)
from butlers.modules.approvals.external_proposals import (
    EXTERNAL_PROPOSAL_RULE_REFUSAL,
    ExternalReviewBinding,
    is_external_proposal_action,
    is_external_proposal_key,
    is_external_proposal_row,
)
from butlers.modules.approvals.goal_effect_token import (
    GoalEffectDecision,
    refusal_reason,
    routes_through_owner_decisions,
)
from butlers.modules.approvals.goal_fence import GOAL_EFFECT_REQUIRES_BROKER, is_goal_effect
from butlers.modules.approvals.lineage_facts import lineage_facts
from butlers.modules.approvals.models import (
    ActionStatus,
    PendingAction,
)
from butlers.modules.approvals.models import (
    ApprovalRule as ApprovalRuleModel,
)
from butlers.modules.approvals.per_event import (
    RULE_REFUSED_ALWAYS_PER_EVENT,
    per_event_action_refusal,
    per_event_rule_refusal,
)
from butlers.modules.approvals.previews import args_digest, dashboard_call_preview
from butlers.modules.approvals.redaction import redact_execution_result
from butlers.modules.approvals.rules import is_rule_effective, validate_rule_constraints
from butlers.modules.approvals.sensitivity import redact_constraints, redact_tool_args
from butlers.modules.approvals.stepup import bind_rule_action, is_receipt, run_rule_write
from butlers.modules.base import ToolMeta

logger = logging.getLogger(__name__)


def _optional_body(model: type[BaseModel]) -> Any:
    """An optional JSON body: a fresh ``model()`` per request, documented with its defaults."""
    return Body(
        default_factory=model, json_schema_extra={"default": model().model_dump(mode="json")}
    )


router = APIRouter(prefix="/api/approvals", tags=["approvals"])

# ---------------------------------------------------------------------------
# Approval lifecycle events — fanned onto the unified fleet event bus
# ---------------------------------------------------------------------------


def emit_approvals_event(
    kind: str,
    approval_id: str,
    *,
    butler: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    **extra,
) -> None:
    """Publish an approvals event onto the unified fleet event bus.

    ``kind`` is one of: ``created``, ``approved``, ``rejected``, ``deferred``,
    ``executed``, ``expired``, ``abandoned``.
    """
    event: dict = {
        "kind": kind,
        "ts": time.time(),
        "approval_id": approval_id,
    }
    if butler is not None:
        event["butler"] = butler
    if tool_name is not None:
        event["tool_name"] = tool_name
    if status is not None:
        event["status"] = status
    event.update(extra)

    try:
        from butlers.api.routers.events import emit_event

        emit_event("approval", event)
    except Exception:
        logger.debug("emit_event('approval') failed (non-fatal)", exc_info=True)


# Cache mapping (butler_name, table_name) -> has_table to avoid repeated system catalog queries
_TABLE_CACHE: dict[tuple[str, str], bool] = {}


def _clear_table_cache():
    """Clear the table discovery cache. Used in tests to avoid cross-test pollution."""
    _TABLE_CACHE.clear()


async def _find_approvals_pool(db_mgr: DatabaseManager, table_name: str = "pending_actions"):
    """Find a butler pool that has the specified approvals table.

    Returns the first pool that has the table accessible via its search_path,
    or None if no butler has it.
    Uses a cache to avoid repeated catalog queries on hot paths.
    """
    pools = await _find_all_approvals_pools(db_mgr, table_name)
    return pools[0] if pools else None


async def _find_all_approvals_pools(
    db_mgr: DatabaseManager,
    table_name: str = "pending_actions",
    *,
    tracker: DegradedSources | None = None,
) -> list[asyncpg.Pool]:
    """Find ALL butler pools that have the specified approvals table.

    Uses ``to_regclass`` which respects each connection's ``search_path``,
    so only pools where the table is actually accessible are returned.
    This is critical in the one-db/multi-schema topology where different
    butlers (e.g. switchboard vs home) may each have their own copy of the
    table in their respective schemas.
    """
    return [
        pool
        for _name, pool in await _find_named_approvals_pools(db_mgr, table_name, tracker=tracker)
    ]


async def _find_named_approvals_pools(
    db_mgr: DatabaseManager,
    table_name: str = "pending_actions",
    *,
    tracker: DegradedSources | None = None,
) -> list[tuple[str, asyncpg.Pool]]:
    """Find ALL butler pools that have the specified approvals table, with butler names.

    Returns a list of ``(butler_name, pool)`` pairs so callers can associate
    each result row with the owning butler.  Uses the same ``to_regclass``
    cache as ``_find_all_approvals_pools``.

    Classify before flagging: a ``KeyError`` from ``db_mgr.pool()`` means the
    butler simply has no registered pool — legitimate absence, not a fan-out
    failure, so it is skipped silently exactly as before.  Any other
    exception during the catalog probe (dropped connection, timeout,
    permission error) is a genuine source failure: it must not propagate
    unhandled out of every caller (that would hard-500 the whole
    ``/api/approvals`` surface), so it is swallowed here and, when the caller
    supplies a *tracker*, named in the fleet-wide ``meta.sources_degraded``
    envelope instead of being silently dropped.
    """
    named_pools: list[tuple[str, asyncpg.Pool]] = []
    seen: set[int] = set()  # track pool identity to avoid duplicates
    for butler_name in db_mgr.butler_names:
        cache_key = (butler_name, table_name)

        # Check cache first
        if cache_key in _TABLE_CACHE:
            if _TABLE_CACHE[cache_key]:
                try:
                    p = db_mgr.pool(butler_name)
                    if id(p) not in seen:
                        named_pools.append((butler_name, p))
                        seen.add(id(p))
                except KeyError:
                    del _TABLE_CACHE[cache_key]
            continue

        # Not in cache — use to_regclass which respects the connection's search_path
        try:
            pool = db_mgr.pool(butler_name)
            async with pool.acquire() as conn:
                table_check = await conn.fetchval(
                    "SELECT to_regclass($1) IS NOT NULL",
                    table_name,
                )
                _TABLE_CACHE[cache_key] = table_check
                if table_check and id(pool) not in seen:
                    named_pools.append((butler_name, pool))
                    seen.add(id(pool))
        except KeyError:
            # No pool registered for this butler — legitimate absence.
            continue
        except Exception:
            # Genuine catalog-probe failure — degrade gracefully instead of
            # raising unhandled out of every caller.
            if tracker is not None:
                tracker.mark(
                    butler_name,
                    msg=f"Could not probe for {table_name} table (catalog probe failed)",
                )
            else:
                logger.warning(
                    "Could not probe %s for %s table (catalog probe failed)",
                    butler_name,
                    table_name,
                    exc_info=True,
                )
            continue
    return named_pools


async def _find_action_pool(
    db_mgr: DatabaseManager, action_id: UUID
) -> tuple[str, asyncpg.Pool] | None:
    """Find the pool that contains a specific pending_action by ID.

    Searches all pools that have the pending_actions table and returns a
    ``(butler_name, pool)`` pair for the first pool where the action exists,
    or None if not found.
    """
    named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions")
    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pending_actions WHERE id = $1)",
                    action_id,
                )
                if exists:
                    return (butler_name, pool)
        except Exception:
            continue
    return None


@dataclass(frozen=True)
class _DecisionMemorySettings:
    """Static configuration the dashboard needs for a direct memory write."""

    memory_schema: str | None
    embedding_model: str
    tool_metadata: dict[str, ToolMeta]


@lru_cache(maxsize=64)
def _decision_memory_settings_for(butler_name: str) -> _DecisionMemorySettings | None:
    """Load the owning memory schema and v2 ToolMeta from its roster config."""
    try:
        from butlers.api.deps import _DEFAULT_ROSTER_DIR
        from butlers.config import load_config
        from butlers.modules.memory import MemoryModuleConfig
        from butlers.modules.registry import default_registry

        config = load_config(_DEFAULT_ROSTER_DIR / butler_name)
        memory_config = config.modules.get("memory")
        if not isinstance(memory_config, dict):
            return None
        validated_memory_config = MemoryModuleConfig.model_validate(memory_config)

        tool_metadata: dict[str, ToolMeta] = {}
        for module in default_registry().load_from_config(config.modules):
            try:
                tool_metadata.update(module.tool_metadata())
            except Exception:  # noqa: BLE001 -- daemon uses the same conservative fallback
                logger.warning(
                    "Unable to load ToolMeta from module %s for decision-memory writeback",
                    module.name,
                    exc_info=True,
                )

        raw_schema = validated_memory_config.memory_schema
        memory_schema = raw_schema.strip() if isinstance(raw_schema, str) else None
        return _DecisionMemorySettings(
            memory_schema=memory_schema or None,
            embedding_model=validated_memory_config.embedding_model,
            tool_metadata=tool_metadata,
        )
    except Exception:  # noqa: BLE001 -- direct memory writeback is fail-open
        logger.warning(
            "Unable to load decision-memory settings for butler %s; skipping writeback",
            butler_name,
            exc_info=True,
        )
        return None


_BACKGROUND_WRITEBACKS: set[asyncio.Task[None]] = set()
_WRITEBACK_TAIL: asyncio.Task[None] | None = None


def _detach_writeback(label: str, coro: Any) -> None:
    """Run a fail-open writeback after the HTTP response path, logging failures.

    Writes run one at a time in creation order: each waits for the previous one,
    so a rule's revoke can never land before its create after a cold model load.
    """
    global _WRITEBACK_TAIL
    loop = asyncio.get_running_loop()
    previous = _WRITEBACK_TAIL
    if previous is not None and (previous.done() or previous.get_loop() is not loop):
        previous = None

    async def _run() -> None:
        try:
            if previous is not None:
                await asyncio.wait([previous])
            await coro
        except asyncio.CancelledError:
            coro.close()
            raise
        except Exception:  # noqa: BLE001 -- writeback must never affect a decision
            logger.warning("Decision-memory background writeback failed: %s", label, exc_info=True)

    task = loop.create_task(_run())
    _WRITEBACK_TAIL = task
    _BACKGROUND_WRITEBACKS.add(task)
    task.add_done_callback(_BACKGROUND_WRITEBACKS.discard)


async def drain_decision_writebacks() -> None:
    """Wait for every detached writeback on this loop (shutdown and tests; no polling)."""
    loop = asyncio.get_running_loop()
    while True:
        pending = [t for t in _BACKGROUND_WRITEBACKS if not t.done() and t.get_loop() is loop]
        if not pending:
            return
        await asyncio.wait(pending)


class _DetachedDecisionMemoryWriter(DecisionMemoryWriter):
    """Dashboard writer whose writes run in the background.

    Writeback cold-loads the embedding model, which can take longer than the
    dashboard's request timeout. The decision is already committed when these
    hooks are called and the writer is fail-open, so the response need not wait.
    """

    async def record_terminal_decision(self, action: Any, outcome: str) -> None:
        _detach_writeback(
            f"terminal decision {getattr(action, 'id', 'unknown')}",
            super().record_terminal_decision(action, outcome),
        )

    async def record_standing_rule(self, rule: Any, *, active: bool) -> None:
        _detach_writeback(
            f"standing rule {getattr(rule, 'id', 'unknown')}",
            super().record_standing_rule(rule, active=active),
        )


def _decision_memory_writer_for(
    db_mgr: DatabaseManager,
    butler_name: str,
    pool: asyncpg.Pool,
) -> DecisionMemoryWriter | None:
    """Build direct same-store writeback when the owning butler has memory.

    The dashboard process cannot call a daemon's MCP memory tool: these facts
    use the owning pool directly and the deterministic embedding helper.  When
    module metadata says memory is absent, return None silently; the decision
    route remains fully functional without a memory module.
    """
    module_lookup = getattr(db_mgr, "butlers_with_module", None)
    memory_butlers = module_lookup("memory") if callable(module_lookup) else None
    if memory_butlers is not None and butler_name not in memory_butlers:
        return None

    settings = _decision_memory_settings_for(butler_name)
    if settings is None:
        return None

    memory_pool = memory_pool_for_schema(pool, settings.memory_schema)

    def _embedding_engine_provider() -> Any:
        from butlers.modules.memory.tools import get_embedding_engine

        return get_embedding_engine(settings.embedding_model)

    return _DetachedDecisionMemoryWriter(
        butler_name=butler_name,
        memory_pool_provider=lambda: memory_pool,
        resolution_pool_provider=lambda: pool,
        embedding_engine_provider=_embedding_engine_provider,
        tool_meta_provider=lambda tool_name: settings.tool_metadata.get(tool_name),
    )


_DELIVERY_SELECT_COLUMNS = """
    pa.*, ape.outcome AS push_outcome, ape.action_id AS legacy_push_action_id,
    adi.id AS delivery_intent_id, adi.admission_mode AS delivery_admission_mode,
    direct_p.state AS delivery_state,
    direct_p.presentation_mode AS delivery_mode,
    direct_p.presentation_generation AS delivery_generation,
    direct_p.last_reason_code AS delivery_reason,
    direct_p.attempt_count AS delivery_attempt_count,
    direct_p.next_attempt_at AS delivery_next_at,
    direct_p.stuck AS delivery_stuck,
    member.eligible AS delivery_cohort_eligible,
    cohort_p.state AS delivery_cohort_state,
    cohort_p.presentation_generation AS delivery_cohort_generation,
    cohort_p.attempt_count AS delivery_cohort_attempt_count,
    cohort_p.next_attempt_at AS delivery_cohort_next_at,
    cohort_p.stuck AS delivery_cohort_stuck
"""
_DELIVERY_SELECT_JOINS = """
    LEFT JOIN approval_push_emissions AS ape ON ape.action_id = pa.id
    LEFT JOIN approval_delivery_intents AS adi ON adi.action_id = pa.id
    LEFT JOIN LATERAL (
        SELECT p.state, p.presentation_mode, p.presentation_generation,
               p.last_reason_code, p.attempt_count, p.next_attempt_at,
               (p.state = 'ambiguous'
                OR (p.state IN ('claimed', 'handoff_started')
                    AND p.claim_expires_at <= clock_timestamp())
                OR (p.state IN ('ready', 'retry_wait')
                    AND p.next_attempt_at <= clock_timestamp() - interval '15 minutes')) AS stuck
          FROM approval_delivery_presentations AS p
         WHERE p.intent_id = adi.id
         ORDER BY p.presentation_generation DESC
         LIMIT 1
    ) AS direct_p ON true
    LEFT JOIN approval_delivery_cohort_members AS member ON member.intent_id = adi.id
    LEFT JOIN LATERAL (
        SELECT p.state, p.presentation_generation, p.attempt_count,
               p.next_attempt_at,
               (p.state = 'ambiguous'
                OR (p.state IN ('claimed', 'handoff_started')
                    AND p.claim_expires_at <= clock_timestamp())
                OR (p.state IN ('ready', 'retry_wait')
                    AND p.next_attempt_at <= clock_timestamp() - interval '15 minutes')) AS stuck
          FROM approval_delivery_presentations AS p
         WHERE p.cohort_id = member.cohort_id
         ORDER BY p.presentation_generation DESC
         LIMIT 1
    ) AS cohort_p ON true
"""


async def _fetch_actions_with_delivery(
    connection: Any,
    suffix: str,
    *args: Any,
    one: bool = False,
) -> Any:
    """Read additive delivery truth while preserving pre-migration actions."""
    has_delivery = bool(
        await connection.fetchval(
            "SELECT to_regclass('approval_delivery_intents') IS NOT NULL "
            "AND to_regclass('approval_delivery_presentations') IS NOT NULL"
        )
    )
    if has_delivery:
        query = f"SELECT {_DELIVERY_SELECT_COLUMNS} FROM pending_actions AS pa "
        query += _DELIVERY_SELECT_JOINS + suffix
    else:
        query = (
            "SELECT pa.*, ape.outcome AS push_outcome, "
            "ape.action_id AS legacy_push_action_id, "
            "NULL::uuid AS delivery_intent_id, NULL::text AS delivery_admission_mode, "
            "NULL::text AS delivery_state, NULL::text AS delivery_mode, "
            "NULL::integer AS delivery_generation, NULL::text AS delivery_reason, "
            "NULL::integer AS delivery_attempt_count, NULL::timestamptz AS delivery_next_at, "
            "false AS delivery_stuck, NULL::boolean AS delivery_cohort_eligible, "
            "NULL::text AS delivery_cohort_state, "
            "NULL::integer AS delivery_cohort_generation, "
            "NULL::integer AS delivery_cohort_attempt_count, "
            "NULL::timestamptz AS delivery_cohort_next_at, "
            "false AS delivery_cohort_stuck "
            "FROM pending_actions AS pa "
            "LEFT JOIN approval_push_emissions AS ape ON ape.action_id = pa.id " + suffix
        )
    if one:
        return await connection.fetchrow(query, *args)
    return await connection.fetch(query, *args)


def _approval_origin(value: Any) -> Literal["prepared"] | None:
    """Expose only the exact stored classification, never infer it from delivery."""
    return "prepared" if type(value) is str and value == "prepared" else None


def _delivery_truth(row: Any, action: PendingAction) -> ApprovalDeliveryTruth | None:
    if (
        _approval_origin(action.origin) == "prepared"
        and action.push_outcome is None
        and row.get("delivery_intent_id") is None
        and row.get("legacy_push_action_id") is None
    ):
        # An intended non-send has no delivery claim. Origin must not hide
        # independently recorded legacy failure or durable delivery evidence.
        return None
    if row.get("delivery_intent_id") is None:
        source: Literal["legacy", "unknown"] = (
            "legacy" if row.get("legacy_push_action_id") is not None else "unknown"
        )
        return ApprovalDeliveryTruth(
            source=source,
            legacy_outcome=action.push_outcome if source == "legacy" else None,
        )

    cohort: ApprovalDeliveryCohort | None = None
    if row.get("delivery_cohort_eligible") is not None:
        cohort_state = row.get("delivery_cohort_state")
        cohort = ApprovalDeliveryCohort(
            eligible=bool(row["delivery_cohort_eligible"]),
            state=cohort_state,
            generation=row.get("delivery_cohort_generation"),
            attempt_count=int(row.get("delivery_cohort_attempt_count") or 0),
            next_eligible_at=row.get("delivery_cohort_next_at"),
            stuck=bool(row.get("delivery_cohort_stuck")),
            ambiguous=cohort_state == "ambiguous",
        )

    state = row.get("delivery_state")
    mode = row.get("delivery_mode")
    generation = row.get("delivery_generation")
    reason = row.get("delivery_reason")
    attempt_count = int(row.get("delivery_attempt_count") or 0)
    next_at = row.get("delivery_next_at")
    stuck = bool(row.get("delivery_stuck"))
    if state is None and cohort is not None:
        state = cohort.state
        mode = "burst_digest"
        generation = cohort.generation
        attempt_count = cohort.attempt_count
        next_at = cohort.next_eligible_at
        stuck = cohort.stuck
    return ApprovalDeliveryTruth(
        source="durable",
        state=state,
        mode=mode,
        generation=generation,
        last_reason_code=reason,
        attempt_count=attempt_count,
        next_eligible_at=next_at,
        stuck=stuck,
        ambiguous=state == "ambiguous",
        cohort=cohort,
    )


def _push_failed(
    action: PendingAction,
    delivery: ApprovalDeliveryTruth | None = None,
) -> bool:
    """True only for an explicit legacy failure on a still-pending action.

    Absence of durable or legacy evidence is unknown, not proof that a provider
    attempt never happened. Decided actions are not flagged because notification
    outcome no longer changes whether the owner can act.
    """
    if action.status != ActionStatus.PENDING or delivery is None:
        return False
    return delivery.source in {"legacy", "unknown"} and action.push_outcome == "failed"


def _pending_action_to_api(
    action: PendingAction,
    butler_name: str,
    target_contact: TargetContact | None = None,
    delivery: ApprovalDeliveryTruth | None = None,
) -> ApprovalAction:
    """Convert a PendingAction to API representation with redacted sensitive data."""
    return ApprovalAction(
        id=str(action.id),
        butler=butler_name,
        tool_name=action.tool_name,
        tool_args=redact_tool_args(action.tool_name, action.tool_args, reveal_recipients=True),
        status=action.status.value,
        requested_at=action.requested_at,
        agent_summary=action.agent_summary,
        session_id=str(action.session_id) if action.session_id else None,
        expires_at=action.expires_at,
        decided_by=action.decided_by,
        decided_at=action.decided_at,
        execution_result=action.execution_result,
        approval_rule_id=str(action.approval_rule_id) if action.approval_rule_id else None,
        target_contact=target_contact,
        why=action.why,
        evidence=action.evidence,
        blast_radius=action.blast_radius,
        reversibility=action.reversibility,
        origin=_approval_origin(action.origin),
        push_outcome=action.push_outcome,
        push_failed=_push_failed(action, delivery),
        delivery=delivery,
        goal=_goal_lineage(action),
        execution_failure=_execution_failure(action),
    )


def _failure_model(payload: dict[str, str], *, terminal: bool = False) -> ApprovalExecutionFailure:
    return ApprovalExecutionFailure(code=payload["code"], label=payload["label"], terminal=terminal)


def _execution_failure(
    action: PendingAction, failed_code: str | None = None
) -> ApprovalExecutionFailure | None:
    """The content-free reason an approved send failed, for the owner (bu-dhloi1.184).

    A provider-proven rejection is recorded in the executed result (terminal); any other
    failed send leaves the row approved and retryable, its code on the failure event.
    """
    rejected = failure_from_execution_result(action.execution_result)
    if rejected is not None:
        return _failure_model(rejected, terminal=True)
    if action.status == ActionStatus.APPROVED and action.execution_result is None:
        payload = failure_payload(failed_code)
        if payload is not None:
            return _failure_model(payload)
    return None


async def _latest_execution_failure_code(conn: Any, action_id: UUID) -> str | None:
    """The closed code of the latest failed send attempt, when this pool can supply it."""
    try:
        event = await conn.fetchrow(
            "SELECT event_metadata ->> 'failure_code' AS code FROM approval_events "
            "WHERE action_id = $1 AND event_type = 'action_execution_failed' "
            "ORDER BY occurred_at DESC, event_id DESC LIMIT 1",
            action_id,
        )
    except Exception:  # noqa: BLE001 -- optional provenance must not break the dossier
        logger.debug("Unable to read execution failure provenance for %s", action_id)
        return None
    return event["code"] if event is not None else None


def _goal_lineage(action: PendingAction) -> ApprovalGoalLineage | None:
    """A broker-parked action's lineage; ``legacy`` and non-goal rows carry none."""
    shown = lineage_facts(action)
    if shown is None:
        return None
    return ApprovalGoalLineage(
        goal_id=str(action.goal_id),
        invocation_id=str(action.goal_invocation_id),
        depth=action.goal_depth if action.goal_depth is not None else 0,
        exposed=bool(action.goal_exposed),
        origin=action.goal_origin,  # type: ignore[arg-type]  # approvals_020 CHECK
        exposure_cause=shown.exposure_cause,
        rule_possible=shown.rule_possible,
        facts=[ApprovalLineageFact(label=f.label, value=f.value) for f in shown.facts],
    )


async def _latest_rejection_reason(conn: Any, action_id: UUID) -> str | None:
    """Return the latest immutable rejection reason when this pool can supply it.

    ``approval_events`` is optional detail context for the dashboard. Some
    legacy or degraded approvals pools cannot expose it, which must not turn a
    readable pending-action dossier into a 404 or 500.
    """
    try:
        event = await conn.fetchrow(
            "SELECT reason FROM approval_events "
            "WHERE action_id = $1 AND event_type = 'action_rejected' "
            "ORDER BY occurred_at DESC, event_id DESC LIMIT 1",
            action_id,
        )
    except Exception:  # noqa: BLE001 -- optional provenance must not break the dossier
        logger.debug(
            "Unable to read approval rejection provenance for %s; returning no reason",
            action_id,
            exc_info=True,
        )
        return None

    if event is None:
        return None
    try:
        reason = event["reason"]
    except (KeyError, TypeError):
        return None
    return reason if isinstance(reason, str) else None


def _entity_merge_review(action: PendingAction) -> EntityMergeReview | None:
    """The typed merge review of a pending, showable entity merge (REQ-module-approvals-008).

    Only a pending action gets one: a decided or historical merge is never offered as
    newly approvable. ``call_preview`` stays null for every merge, so a client without
    merge review keeps approval disabled.
    """
    if action.status.value != "pending":
        return None
    binding = entity_merge_binding(action.tool_name, action.tool_args)
    if binding is None:
        return None
    return EntityMergeReview(
        source_entity_id=str(binding.source_entity_id),
        target_entity_id=str(binding.target_entity_id),
        displayed_call=DisplayedApprovalCall(
            tool_name=binding.tool_name, args_digest=binding.args_digest
        ),
    )


def _pending_action_to_detail(
    action: PendingAction,
    butler_name: str,
    target_contact: TargetContact | None = None,
    referenced_entities: list[EntityRef] | None = None,
    *,
    denial_reason: str | None = None,
    delivery: ApprovalDeliveryTruth | None = None,
    failed_code: str | None = None,
    external_review: ExternalProposalReview | None = None,
) -> ApprovalDetail:
    """Convert a PendingAction to the full Dispatch dossier ApprovalDetail.

    An external MCP proposal is reviewed through *external_review* only: its dossier
    carries no raw ``tool_args`` and no generic call preview (REQ-dashboard-approvals-904).
    """
    title = f"{action.tool_name.replace('_', ' ').title()} ({butler_name})"
    proposed_action: dict[str, Any] = {
        "tool_name": action.tool_name,
        "agent_summary": action.agent_summary,
    }
    if external_review is None:
        proposed_action["tool_args"] = redact_tool_args(
            action.tool_name, action.tool_args, reveal_recipients=True
        )
    return ApprovalDetail(
        id=str(action.id),
        title=title,
        butler=butler_name,
        created_at=action.requested_at,
        expires_at=action.expires_at,
        why=action.why,
        evidence=action.evidence,
        blast_radius=action.blast_radius,
        reversibility=action.reversibility,
        proposed_action=proposed_action,
        call_preview=(
            None
            if external_review is not None or is_entity_merge_tool(action.tool_name)
            else dashboard_call_preview(action.tool_name, action.tool_args)
        ),
        rule_eligible=per_event_rule_refusal(action.tool_name) is None,
        external_proposal_review=external_review,
        entity_merge_review=_entity_merge_review(action),
        goal=_goal_lineage(action),
        status=action.status.value,
        decided_by=action.decided_by,
        decided_at=action.decided_at,
        denial_reason=denial_reason,
        execution_result=(
            redact_execution_result(action.execution_result)
            if action.execution_result is not None
            else None
        ),
        target_contact=target_contact,
        session_id=str(action.session_id) if action.session_id else None,
        referenced_entities=referenced_entities or [],
        origin=_approval_origin(action.origin),
        push_outcome=action.push_outcome,
        push_failed=_push_failed(action, delivery),
        delivery=delivery,
        execution_failure=_execution_failure(action, failed_code),
    )


def _pending_action_to_summary(
    action: PendingAction,
    butler_name: str,
    delivery: ApprovalDeliveryTruth | None = None,
) -> ApprovalSummary:
    """Convert a PendingAction to a compact ApprovalSummary for the flat-list endpoint."""
    return ApprovalSummary(
        id=str(action.id),
        butler=butler_name,
        tool_name=action.tool_name,
        status=action.status.value,
        created_at=action.requested_at,
        expires_at=action.expires_at,
        why=action.why,
        execution_result=(
            redact_execution_result(action.execution_result)
            if action.execution_result is not None
            else None
        ),
        blast_radius=action.blast_radius,
        reversibility=action.reversibility,
        origin=_approval_origin(action.origin),
        push_outcome=action.push_outcome,
        push_failed=_push_failed(action, delivery),
        delivery=delivery,
    )


async def _resolve_target_contact(
    db_mgr: DatabaseManager,
    action: PendingAction,
) -> TargetContact | None:
    """Resolve target_contact from entity_id in action tool_args.

    Looks up public.entities when tool_args contains a non-empty 'entity_id' key.
    Returns None if not found, pool unavailable, or entity_id is not present.
    """
    entity_id_raw = action.tool_args.get("entity_id")
    if not entity_id_raw:
        return None

    try:
        from uuid import UUID

        entity_uuid = UUID(str(entity_id_raw))
    except (ValueError, AttributeError):
        return None

    # Find a pool that has public.entities (try all butlers).
    for butler_name in db_mgr.butler_names:
        try:
            pool = db_mgr.pool(butler_name)
            row = await pool.fetchrow(
                """
                SELECT e.id,
                       e.canonical_name AS name,
                       COALESCE(e.roles, '{}') AS roles
                FROM public.entities e
                WHERE e.id = $1
                """,
                entity_uuid,
            )
            if row is not None:
                raw_roles = row["roles"]
                roles = list(raw_roles) if raw_roles else []
                return TargetContact(
                    id=str(row["id"]),
                    name=row["name"] or "",
                    roles=roles,
                )
        except Exception:  # noqa: BLE001
            continue

    return None


async def _resolve_referenced_entities(
    db_mgr: DatabaseManager,
    tool_args: dict[str, Any],
) -> list[EntityRef]:
    """Resolve any entity UUIDs in *tool_args* to public.entities canonical names.

    Scans the top-level tool_args values for strings that parse as UUIDs and
    looks them up in ``public.entities`` (a shared-schema table reachable from
    any butler pool). Returns one EntityRef per UUID that resolves, preserving
    the order in which the UUIDs appear in tool_args. UUIDs that do not name an
    entity (e.g. a ``contact_id``, which lives in public.contacts) are silently
    skipped — this is generic across tools, not specific to any one of them.

    Fails open (returns whatever resolved so far) so a DB hiccup never blocks
    rendering an approval dossier.
    """
    # Collect candidate UUIDs in stable first-seen order.
    candidates: list[str] = []
    seen: set[str] = set()
    for value in tool_args.values():
        if not isinstance(value, str):
            continue
        try:
            normalized = str(UUID(value))
        except (ValueError, AttributeError):
            continue
        if normalized not in seen:
            seen.add(normalized)
            candidates.append(normalized)

    if not candidates:
        return []

    for butler_name in db_mgr.butler_names:
        try:
            pool = db_mgr.pool(butler_name)
            rows = await pool.fetch(
                """
                SELECT id, canonical_name, entity_type, COALESCE(roles, '{}') AS roles
                FROM public.entities
                WHERE id = ANY($1)
                """,
                [UUID(c) for c in candidates],
            )
        except Exception:  # noqa: BLE001
            continue

        by_id = {str(row["id"]): row for row in rows}
        resolved: list[EntityRef] = []
        for uuid_str in candidates:
            row = by_id.get(uuid_str)
            if row is None:
                continue
            raw_roles = row["roles"]
            resolved.append(
                EntityRef(
                    id=uuid_str,
                    name=row["canonical_name"] or "",
                    entity_type=row["entity_type"],
                    roles=list(raw_roles) if raw_roles else [],
                )
            )
        return resolved

    return []


def _approval_rule_to_api(rule: ApprovalRuleModel) -> ApprovalRule:
    """Convert an ApprovalRule to API representation with redacted sensitive data."""
    return ApprovalRule(
        id=str(rule.id),
        tool_name=rule.tool_name,
        arg_constraints=redact_constraints(rule.tool_name, rule.arg_constraints),
        description=rule.description,
        created_from=str(rule.created_from) if rule.created_from else None,
        created_at=rule.created_at,
        expires_at=rule.expires_at,
        max_uses=rule.max_uses,
        use_count=rule.use_count,
        active=rule.active,
    )


def _risk_tier_for_butler_tool(butler_name: str, tool_name: str) -> Any:
    """Effective risk tier of *tool_name* under *butler_name*'s approvals config.

    A butler without an enabled approvals config resolves to ``medium``, matching the
    MCP module's behaviour when no policy is bound.
    """
    from butlers.api.deps import _DEFAULT_ROSTER_DIR
    from butlers.config import ApprovalRiskTier, load_config, parse_approval_config

    config = load_config(_DEFAULT_ROSTER_DIR / butler_name)
    approval_config = parse_approval_config(config.modules.get("approvals"))
    if approval_config is None or not approval_config.enabled:
        return ApprovalRiskTier.MEDIUM
    return approval_config.get_effective_risk_tier(tool_name)


def _configured_gated_tools_for(butler_name: str) -> list[tuple[str, str, int]]:
    """Return the configured approval-gate baseline for one butler.

    The roster, rather than the ``approval_rules`` table, owns the complete
    inventory of tools that must ask.  Rules only narrow that baseline, so a
    tool with no matching row remains visible to callers.
    """
    from butlers.api.deps import _DEFAULT_ROSTER_DIR
    from butlers.config import load_config, parse_approval_config

    config = load_config(_DEFAULT_ROSTER_DIR / butler_name)
    approval_config = parse_approval_config(config.modules.get("approvals"))
    if approval_config is None or not approval_config.enabled:
        return []

    return [
        (
            tool_name,
            approval_config.get_effective_risk_tier(tool_name).value,
            approval_config.get_effective_expiry(tool_name),
        )
        for tool_name in sorted(approval_config.gated_tools)
    ]


# ---------------------------------------------------------------------------
# Actions endpoints
# ---------------------------------------------------------------------------


@router.get("/actions")
async def list_actions(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    status: str | None = Query(default=None),
    tool_name: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    butler: str | None = Query(default=None),
    origin: str | None = Query(default=None),
    goal_id: UUID | None = Query(
        default=None, description="Only actions a capability-broker goal parked (RFC 0038)."
    ),
    *,
    db_mgr: Db,
) -> PaginatedResponse[ApprovalAction]:
    """List pending actions with filtering and pagination.

    When ``butler`` is supplied, only that butler's actions are returned.
    Without it, actions are aggregated across all butlers that have the
    ``pending_actions`` table.

    Every returned ``ApprovalAction`` includes a ``butler`` field indicating
    which butler owns the action.
    """
    # Resolve target (butler_name, pool) pairs — filter to one butler when set.
    # Short-circuit: if butler param is given and not a known butler, return empty immediately
    # without scanning all pools. Avoids catalog load proportional to roster size.
    if butler is not None and butler not in db_mgr.butler_names:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )
    tracker = DegradedSources(logger)
    named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions", tracker=tracker)
    if butler is not None:
        named_target_pools = [(n, p) for n, p in named_pools if n == butler]
    else:
        named_target_pools = named_pools

    if not named_target_pools:
        meta = (
            PaginationMeta(total=0, offset=offset, limit=limit, sources_degraded=tracker.names)
            if tracker.failed
            else PaginationMeta(total=0, offset=offset, limit=limit)
        )
        return PaginatedResponse(data=[], meta=meta)

    # Build query with filters
    conditions = []
    args = []
    idx = 1

    if status not in (None, ""):
        conditions.append(f"status = ${idx}")
        args.append(status)
        idx += 1

    if tool_name is not None:
        conditions.append(f"tool_name = ${idx}")
        args.append(tool_name)
        idx += 1

    if origin is not None:
        conditions.append(f"origin = ${idx}")
        args.append(origin)
        idx += 1

    if goal_id is not None:
        conditions.append(f"goal_id = ${idx}")
        args.append(goal_id)
        idx += 1

    if since is not None:
        try:
            since_dt = datetime.fromisoformat(since)
            conditions.append(f"requested_at >= ${idx}")
            args.append(since_dt)
            idx += 1
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid since timestamp: {since}"
            ) from exc

    if until is not None:
        try:
            until_dt = datetime.fromisoformat(until)
            conditions.append(f"requested_at <= ${idx}")
            args.append(until_dt)
            idx += 1
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid until timestamp: {until}"
            ) from exc

    where_clause = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    # Aggregate across target pools, tracking butler name per row
    all_rows: list[tuple[str, asyncpg.Record]] = []
    total = 0
    for butler_name, pool in named_target_pools:
        try:
            async with pool.acquire() as conn:
                total += await conn.fetchval(
                    f"SELECT COUNT(*) FROM pending_actions{where_clause}",
                    *args,
                )
                rows = await _fetch_actions_with_delivery(
                    conn,
                    f"{where_clause} ORDER BY pa.requested_at DESC",
                    *args,
                )
                all_rows.extend((butler_name, row) for row in rows)
        except Exception:
            tracker.mark(butler_name, msg="Failed to query pending_actions for action list")

    # Sort combined results and apply pagination in Python
    all_rows.sort(key=lambda pair: pair[1]["requested_at"], reverse=True)
    page_rows = all_rows[offset : offset + limit]

    actions = []
    for butler_name, row in page_rows:
        pa = PendingAction.from_row(row)
        tc = await _resolve_target_contact(db_mgr, pa)
        actions.append(_pending_action_to_api(pa, butler_name, tc, _delivery_truth(row, pa)))

    meta = (
        PaginationMeta(
            total=total,
            offset=offset,
            limit=limit,
            sources_degraded=tracker.names,
        )
        if tracker.failed
        else PaginationMeta(total=total, offset=offset, limit=limit)
    )
    return PaginatedResponse(data=actions, meta=meta)


@router.get("/actions/executed")
async def list_executed_actions(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    tool_name: str | None = Query(default=None),
    rule_id: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    butler: str | None = Query(default=None),
    *,
    db_mgr: Db,
) -> PaginatedResponse[ApprovalAction]:
    """List executed actions for audit review.

    When ``butler`` is supplied, only that butler's executed actions are returned.
    Without it, executed actions are aggregated across all butlers.
    """
    if butler is not None and butler not in db_mgr.butler_names:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )
    all_named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions")
    named_target_pools = (
        [(n, p) for n, p in all_named_pools if n == butler]
        if butler is not None
        else all_named_pools
    )

    if not named_target_pools:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )

    conditions = ["status = 'executed'"]
    args = []
    idx = 1

    if tool_name is not None:
        conditions.append(f"tool_name = ${idx}")
        args.append(tool_name)
        idx += 1

    if rule_id is not None:
        try:
            parsed_rule_id = UUID(rule_id)
            conditions.append(f"approval_rule_id = ${idx}")
            args.append(parsed_rule_id)
            idx += 1
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid rule_id: {rule_id}") from exc

    if since is not None:
        try:
            since_dt = datetime.fromisoformat(since)
            conditions.append(f"decided_at >= ${idx}")
            args.append(since_dt)
            idx += 1
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid since timestamp: {since}"
            ) from exc

    if until is not None:
        try:
            until_dt = datetime.fromisoformat(until)
            conditions.append(f"decided_at <= ${idx}")
            args.append(until_dt)
            idx += 1
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid until timestamp: {until}"
            ) from exc

    where_clause = " WHERE " + " AND ".join(conditions)
    all_rows: list[tuple[str, asyncpg.Record]] = []
    total = 0
    for butler_name, pool in named_target_pools:
        try:
            async with pool.acquire() as conn:
                total += await conn.fetchval(
                    f"SELECT COUNT(*) FROM pending_actions{where_clause}",
                    *args,
                )
                rows = await conn.fetch(
                    f"SELECT * FROM pending_actions{where_clause} ORDER BY decided_at DESC",
                    *args,
                )
                all_rows.extend((butler_name, row) for row in rows)
        except Exception:
            logger.warning("Failed to query executed actions from a pool", exc_info=True)

    all_rows.sort(
        key=lambda pair: pair[1]["decided_at"] or datetime.min.replace(tzinfo=UTC), reverse=True
    )
    page_rows = all_rows[offset : offset + limit]

    actions = []
    for butler_name, row in page_rows:
        pa = PendingAction.from_row(row)
        tc = await _resolve_target_contact(db_mgr, pa)
        actions.append(_pending_action_to_api(pa, butler_name, tc))

    return PaginatedResponse(
        data=actions,
        meta=PaginationMeta(total=total, offset=offset, limit=limit),
    )


@router.get("/actions/{action_id}")
async def get_action(
    action_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalAction]:
    """Get details for a single pending action."""

    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions")
    if not named_pools:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    row = None
    found_butler = ""
    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                row = await _fetch_actions_with_delivery(
                    conn,
                    "WHERE pa.id = $1",
                    parsed_id,
                    one=True,
                )
            if row is not None:
                found_butler = butler_name
                break
        except Exception:
            continue

    if row is None:
        raise HTTPException(status_code=404, detail=f"Action not found: {action_id}")

    pa = PendingAction.from_row(row)
    tc = await _resolve_target_contact(db_mgr, pa)
    action = _pending_action_to_api(pa, found_butler, tc, _delivery_truth(row, pa))
    return ApiResponse(data=action)


@router.post("/actions/{action_id}/approve")
async def approve_action(
    action_id: str,
    request: Annotated[ApprovalActionApproveRequest, _optional_body(ApprovalActionApproveRequest)],
    *,
    db_mgr: Db,
    mcp_mgr: MCPClientManager = Depends(get_mcp_manager),
) -> ApiResponse[ApprovalAction]:
    """Approve a pending action and dispatch it for execution."""
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    action_butler, target_pool = found
    return await approve_owning_action(
        parsed_id=parsed_id,
        actor_id=_decision_actor_id(None, callback_authenticated=False),
        edits=None,
        action_butler=action_butler,
        target_pool=target_pool,
        db_mgr=db_mgr,
        mcp_mgr=mcp_mgr,
        displayed_call=request.displayed_call,
        require_displayed_call=True,
        create_rule=request.create_rule,
        decision_memory_writer=_decision_memory_writer_for(db_mgr, action_butler, target_pool),
    )


_MCP_DISPATCH_TIMEOUT_S = 30.0
_MCP_DISPATCH_PING_TIMEOUT_S = 5.0


def _first_json_block(mcp_result: Any) -> Any:
    """Return the first JSON-decoded text block from an MCP tool result, or None.

    Falls back to ``{"value": <text>}`` for a non-JSON text block. Note the
    decoded value may be any JSON type, not necessarily a dict — callers that
    expect an object must ``isinstance``-guard the result.
    """
    content = getattr(mcp_result, "content", None)
    if not content:
        return None
    for block in content:
        if hasattr(block, "text"):
            try:
                return json.loads(block.text)
            except (json.JSONDecodeError, TypeError):
                return {"value": block.text}
    return None


@dataclass(frozen=True, slots=True)
class _DispatchOutcome:
    """Internal result that preserves dispatch reachability and rejection truth."""

    kind: Literal["executed", "unreachable", "rejected"]
    action: dict[str, Any] | None = None
    detail: str | None = None
    #: Closed, content-free code when an approved send failed (never provider text).
    failure_code: str | None = None


def _safe_dispatch_detail(value: Any) -> str:
    """Return allowlisted operator detail without echoing arbitrary handler text."""
    if isinstance(value, dict):
        value = value.get("error") or value.get("message") or value.get("status")
    raw_detail = "" if value is None else " ".join(str(value).split())
    failed_code = code_from_failure_text(raw_detail)
    if failed_code is not None:
        payload = failure_payload(failed_code)
        if payload is not None:
            return f"the approved send failed: {payload['label']}"
    unexpected_arg = re.search(
        r"unexpected keyword argument ['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]",
        raw_detail,
    )
    if unexpected_arg is not None:
        return (
            "stored action arguments do not match the registered handler: "
            f"unexpected keyword argument '{unexpected_arg.group(1)}'"
        )
    if "required positional argument" in raw_detail:
        return "stored action is missing a required registered-handler argument"
    if "send_enabled" in raw_detail:
        return "delivery is disabled by the owning butler's runtime policy"
    if "No tool executor wired" in raw_detail or "No registered handler" in raw_detail:
        return "owning butler has no registered executor for this action"
    return "executor returned an invalid or unsuccessful response"


async def _invalidate_closed_dispatch_client(
    manager: MCPClientManager, butler_name: str, client: MCPClient | None, error: Exception
) -> None:
    """Discard a proven closed session without replaying an irreversible call."""
    if client is None or not isinstance(
        error, (anyio.ClosedResourceError, anyio.BrokenResourceError)
    ):
        return
    try:
        await manager.invalidate_client(butler_name, expected_client=client)
    except Exception:
        # Cache cleanup must not replace the original truthful dispatch failure.
        logger.warning("Failed to invalidate closed approval MCP client for %s", butler_name)


async def _get_approved_dispatch_client(manager: MCPClientManager, butler_name: str) -> MCPClient:
    """Recover a closed session with read-only pings before any action invocation.

    The caller bounds this entire acquisition to the existing dispatch timeout.
    Only ping may be repeated; the irreversible tool call stays outside here.
    """
    for attempt in range(2):
        client = None
        try:
            client = await manager.get_client(butler_name)
            await asyncio.wait_for(client.ping(), timeout=_MCP_DISPATCH_PING_TIMEOUT_S)
            return client
        except (anyio.ClosedResourceError, anyio.BrokenResourceError) as exc:
            if client is None:
                raise
            await _invalidate_closed_dispatch_client(manager, butler_name, client, exc)
            if attempt == 1:
                raise
    raise RuntimeError("Approval MCP preflight did not establish a client")


async def _dispatch_approved_action_outcome(
    mcp_mgr: MCPClientManager,
    db_mgr: DatabaseManager,
    pool: asyncpg.Pool,
    action_id: str,
    tool_name: str,
    tool_args: dict,
    action_butler: str | None = None,
) -> _DispatchOutcome:
    """Execute an approved action without re-entering the approval gate.

    The human approval (or a standing rule) already transitioned the action to
    'approved'. Re-dispatching the gate-wrapped tool *by name* over MCP — the
    old behaviour — silently re-parked the action: the gate intercepted the call
    again, created a phantom pending action, and the underlying tool (e.g.
    ``telegram_send_message``) never ran. Every approved action, ``notify``
    included, therefore runs through the owning butler's un-gated
    ``dispatch_approved_action`` tool, which executes it in-process under the
    shared executor's row lock and marks the action 'executed' itself.

    ``notify`` runs there, not in this API process, because only the owning
    daemon can mint the single-use proof that lets Messenger honour the owner's
    approval instead of parking the same send twice (RFC 0038 D13).

    ``action_butler`` is the only eligible daemon: the approval row belongs to
    that butler's schema and its executor resolves tools from its registered
    MCP surface. If it cannot execute the action, the row stays 'approved' for
    retry; this function never falls back to a different butler.

    Returns a classified outcome so Retry can distinguish transport failure
    from a reachable executor rejection.
    """
    # Run the approved action on its owning butler via dispatch_approved_action.
    # The butler's shared executor holds the approved/null row lock from before
    # the side effect through the terminal write, marks the action executed and
    # returns its final state, which we relay.
    if action_butler is None:
        logger.warning(
            "Cannot dispatch approved action %s without its owning butler; action remains approved",
            action_id,
        )
        return _DispatchOutcome(kind="unreachable")

    target_butlers = [action_butler]

    for butler_name in target_butlers:
        client = None
        try:
            client = await asyncio.wait_for(
                _get_approved_dispatch_client(mcp_mgr, butler_name),
                timeout=_MCP_DISPATCH_TIMEOUT_S,
            )
            mcp_result = await asyncio.wait_for(
                client.call_tool("dispatch_approved_action", {"action_id": action_id}),
                timeout=_MCP_DISPATCH_TIMEOUT_S,
            )
        except Exception as exc:
            logger.warning(
                "Failed to dispatch approved action %s via butler %s",
                action_id,
                butler_name,
                exc_info=True,
            )
            await _invalidate_closed_dispatch_client(mcp_mgr, butler_name, client, exc)
            return _DispatchOutcome(kind="unreachable")

        result = _first_json_block(mcp_result)
        if mcp_result.is_error or not isinstance(result, dict):
            logger.warning(
                "Butler %s could not dispatch approved action %s: %s",
                butler_name,
                action_id,
                result,
            )
            return _DispatchOutcome(
                kind="rejected",
                detail=_safe_dispatch_detail(result),
            )
        if result.get("error"):
            logger.info(
                "Owning butler %s declined approved action %s: %s",
                butler_name,
                action_id,
                result.get("error"),
            )
            code = result.get("failure_code")
            return _DispatchOutcome(
                kind="rejected",
                detail=_safe_dispatch_detail(result),
                failure_code=code if failure_payload(code) is not None else None,
            )
        return _DispatchOutcome(kind="executed", action=result)

    logger.warning(
        "Could not dispatch approved action %s — no butler executed it; "
        "action remains in 'approved' state for retry",
        action_id,
    )
    return _DispatchOutcome(kind="unreachable")


def _raise_retry_dispatch_failure(outcome: _DispatchOutcome) -> None:
    """Map a classified dispatch failure to a truthful operator-facing error."""
    if outcome.kind == "unreachable":
        raise HTTPException(status_code=502, detail="No reachable butler to dispatch action")
    detail = outcome.detail or "executor returned an unsuccessful response"
    raise HTTPException(
        status_code=422,
        detail=f"Owning butler executor rejected action dispatch: {detail}",
    )


@router.post("/actions/{action_id}/retry")
async def retry_action(
    action_id: str,
    *,
    db_mgr: Db,
    mcp_mgr: MCPClientManager = Depends(get_mcp_manager),
) -> ApiResponse[ApprovalAction]:
    """Retry dispatch for an approved action that was not yet executed."""
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    action_butler, target_pool = found

    async with target_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)

    if row is None:
        raise HTTPException(status_code=404, detail=f"Action {action_id} not found")
    if is_goal_effect(row):
        raise HTTPException(status_code=409, detail=GOAL_EFFECT_REQUIRES_BROKER)

    status = row["status"]
    if status != "approved":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot retry action with status '{status}'; "
                "only 'approved' actions can be retried"
            ),
        )

    if row.get("execution_result") is not None:
        raise HTTPException(status_code=409, detail="Action already has an execution result")

    tool_name = row["tool_name"]
    raw_args = row["tool_args"]
    tool_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)

    dispatch_outcome = await _dispatch_approved_action_outcome(
        mcp_mgr, db_mgr, target_pool, action_id, tool_name, tool_args, action_butler
    )

    if dispatch_outcome.kind != "executed":
        _raise_retry_dispatch_failure(dispatch_outcome)

    # Re-read the row to get the final state after execution
    async with target_pool.acquire() as conn:
        updated_row = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
    pa = PendingAction.from_row(updated_row or row)
    tc = await _resolve_target_contact(db_mgr, pa)
    action_resp = _pending_action_to_api(pa, action_butler, tc)
    action_resp.dispatched = action_resp.status == "executed"
    return ApiResponse(data=action_resp)


@router.post("/actions/{action_id}/reject")
async def reject_action(
    action_id: str,
    request: Annotated[ApprovalActionRejectRequest, _optional_body(ApprovalActionRejectRequest)],
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalAction]:
    """Reject a pending action with optional reason."""
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    action_butler, target_pool = found
    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)

    async with target_pool.acquire() as conn:
        result = await approvals_ops.reject_action(
            conn,
            action_id=action_id,
            reason=request.reason,
            decision_memory_writer=decision_memory_writer,
        )

    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        error_msg = result["error"]
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail=error_msg)
        if "cannot transition" in error_msg.lower():
            raise HTTPException(status_code=409, detail=error_msg)
        raise HTTPException(status_code=400, detail=error_msg)

    result.setdefault("butler", action_butler)
    action = ApprovalAction(**{k: result[k] for k in ApprovalAction.model_fields if k in result})
    emit_approvals_event(
        "rejected",
        action_id,
        butler=action_butler,
        tool_name=action.tool_name,
        status="rejected",
    )
    return ApiResponse(data=action)


@router.post("/actions/expire-stale")
async def expire_stale_actions(
    *,
    db_mgr: Db,
) -> ApiResponse[ExpireStaleActionsResponse]:
    """Mark expired actions that are past their expires_at timestamp."""
    target_pools = await _find_all_approvals_pools(db_mgr, "pending_actions")

    if not target_pools:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    now = datetime.now(UTC)
    expired_ids: list[str] = []

    for pool in target_pools:
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id, tool_name FROM pending_actions "
                    "WHERE status = 'pending' AND expires_at IS NOT NULL "
                    "AND expires_at < $1",
                    now,
                )
                for row in rows:
                    transition = await transition_pending_action(
                        conn,
                        action_id=row["id"],
                        target_status=ActionStatus.EXPIRED,
                        decided_by="system:expiry",
                        event_actor="system:expiry",
                        event_reason="approval window elapsed",
                        event_metadata={"tool_name": row["tool_name"]},
                        now=now,
                    )
                    if transition.changed:
                        expired_ids.append(str(row["id"]))
        except Exception:
            logger.warning("Failed to expire stale actions from a pool", exc_info=True)

    # Emit stream events for each expired action
    for eid in expired_ids:
        emit_approvals_event("expired", eid, status="expired")

    response = ExpireStaleActionsResponse(
        expired_count=len(expired_ids),
        expired_ids=expired_ids,
    )
    return ApiResponse(data=response)


# ---------------------------------------------------------------------------
# Rules endpoints
# ---------------------------------------------------------------------------


@router.post("/step-up/options")
async def standing_rule_stepup_options(
    body: ApprovalStepUpOptionsRequest,
    request: Request,
    *,
    db_mgr: Db,
) -> ApiResponse[dict]:
    """Derive one exact intent; no rule, decision or factor is created here."""
    session = verified_dashboard_session.get()
    if session is None:
        raise HTTPException(
            status_code=403,
            detail={"error": "dashboard_step_up_required", "open_dashboard": "/approvals"},
        )
    parameters = body.parameters
    target_pool = None
    try:
        if body.kind == "create":
            if set(parameters) - set(ApprovalRuleCreateRequest.model_fields):
                raise ValueError
            candidate = ApprovalRuleCreateRequest.model_validate(parameters)
            if candidate.butler not in db_mgr.butler_names:
                raise ValueError
            named = await _find_named_approvals_pools(db_mgr, "approval_rules")
            target_pool = next((pool for name, pool in named if name == candidate.butler), None)
            parameters = candidate.model_dump(exclude={"butler"})
        elif body.kind == "promotion":
            if set(parameters) != {"suggestion_id"}:
                raise ValueError
            parsed_id = UUID(str(parameters["suggestion_id"]))
            parameters = dict(suggestion_id=str(parsed_id))
            for _, pool in await _find_named_approvals_pools(db_mgr, _SUGGESTIONS_TABLE):
                async with pool.acquire() as connection:
                    row = await connection.fetchrow(
                        "SELECT suggestion_type FROM autonomy_suggestions WHERE id=$1", parsed_id
                    )
                if row is not None:
                    if row["suggestion_type"] != "promotion":
                        # Tightening/demotion has no new step-up requirement.
                        return ApiResponse(data={"required": False})
                    target_pool = pool
                    break
        else:
            parsed_id = UUID(str(parameters["action_id"]))
            found = await _find_action_pool(db_mgr, parsed_id)
            if found is not None:
                _, target_pool = found
            if body.kind == "from_action":
                if set(parameters) - set(ApprovalRuleFromActionRequest.model_fields):
                    raise ValueError
                candidate = ApprovalRuleFromActionRequest.model_validate(parameters)
                parameters = candidate.model_dump()
            else:
                if set(parameters) - {"action_id", "edits", "displayed_call"}:
                    raise ValueError
                candidate = ApprovalApproveRequest.model_validate(parameters)
                parameters = dict(action_id=str(parsed_id), **candidate.model_dump(mode="json"))
        if target_pool is None:
            raise HTTPException(status_code=503, detail="Step-up owning database unavailable")
        async with target_pool.acquire() as connection:
            # This read scope ends BEFORE the separate authentication call.
            binding = await bind_rule_action(connection, body.kind, parameters)
        service = request.app.state.owner_auth_service
        return ApiResponse(data=await service.stepup_options(session, binding))
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from None
    except (ValueError, TypeError, KeyError, ValidationError):
        raise HTTPException(status_code=400, detail="Step-up intent unavailable") from None


@router.post("/rules")
async def create_rule(
    request: ApprovalRuleCreateRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalRule]:
    """Create a new standing approval rule in the named butler's schema.

    The rule is validated like the MCP tool (risk-tier bounds) before it is written.
    """
    if request.butler not in db_mgr.butler_names:
        raise HTTPException(status_code=404, detail=f"Unknown butler: {request.butler}")
    named_pools = await _find_named_approvals_pools(db_mgr, "approval_rules")
    target = next(((n, p) for n, p in named_pools if n == request.butler), None)
    if target is None:
        raise HTTPException(
            status_code=503, detail=f"Approvals unavailable for butler: {request.butler}"
        )
    action_butler, target_pool = target

    # A per-event tool never gets a standing rule: refused before step-up and policy lookup.
    per_event = per_event_rule_refusal(request.tool_name)
    if per_event is not None:
        raise HTTPException(status_code=409, detail=per_event["error"])

    try:
        risk_tier = _risk_tier_for_butler_tool(request.butler, request.tool_name)
    except Exception as exc:
        logger.warning("Could not resolve approval policy for %s", request.butler, exc_info=True)
        raise HTTPException(status_code=503, detail="Approval policy unavailable") from exc
    constraint_error = validate_rule_constraints(
        tool_name=request.tool_name,
        risk_tier=risk_tier,
        arg_constraints=request.arg_constraints,
        expires_at=request.expires_at,
        max_uses=request.max_uses,
    )
    if constraint_error is not None:
        raise HTTPException(status_code=400, detail=constraint_error)

    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)

    async with target_pool.acquire() as conn:
        result = await approvals_ops.create_approval_rule(
            conn,
            tool_name=request.tool_name,
            arg_constraints=request.arg_constraints,
            description=request.description,
            expires_at=request.expires_at,
            max_uses=request.max_uses,
            decision_memory_writer=decision_memory_writer,
        )

    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        raise HTTPException(status_code=400, detail=result["error"])

    rule = ApprovalRule(**{k: result[k] for k in ApprovalRule.model_fields if k in result})
    return ApiResponse(data=rule)


@router.post("/rules/from-action")
async def create_rule_from_action(
    request: ApprovalRuleFromActionRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalRule]:
    """Create a standing rule from a pending action."""
    try:
        parsed_id = UUID(request.action_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid action_id: {request.action_id}"
        ) from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    action_butler, target_pool = found
    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)

    async with target_pool.acquire() as conn:
        result = await approvals_ops.create_rule_from_action(
            conn,
            action_id=request.action_id,
            constraint_overrides=request.constraint_overrides,
            decision_memory_writer=decision_memory_writer,
        )

    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        error_msg = result["error"]
        if error_msg == RULE_REFUSED_ALWAYS_PER_EVENT:
            raise HTTPException(status_code=409, detail=error_msg)
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail=error_msg)
        raise HTTPException(status_code=400, detail=error_msg)

    rule = ApprovalRule(**{k: result[k] for k in ApprovalRule.model_fields if k in result})
    return ApiResponse(data=rule)


@router.get("/rules")
async def list_rules(
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    tool_name: str | None = Query(default=None),
    active: bool | None = Query(default=None),
    butler: str | None = Query(default=None),
    *,
    db_mgr: Db,
) -> PaginatedResponse[ApprovalRule]:
    """List standing approval rules with filtering and pagination.

    The ``active`` parameter is tri-state, matching the dashboard's
    status filter:

    * ``active=true``  → only active rules (the dashboard default).
    * ``active=false`` → only inactive/revoked rules (``active = false``).
    * omitted          → all rules regardless of status.

    Revoking a rule sets ``active = false``, so ``active=false`` is how the
    dashboard surfaces revoked rules.

    When ``butler`` is supplied, only that butler's rules are returned;
    without it, rules are aggregated across every butler that owns the
    ``approval_rules`` table.
    """
    # Short-circuit: unknown butler can't own any rules — avoid scanning pools.
    if butler is not None and butler not in db_mgr.butler_names:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )

    named_pools = await _find_named_approvals_pools(db_mgr, "approval_rules")
    if butler is not None:
        target_pools = [p for n, p in named_pools if n == butler]
    else:
        target_pools = [p for _n, p in named_pools]

    if not target_pools:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )

    conditions = []
    args = []
    idx = 1

    if active is not None:
        conditions.append(f"active = ${idx}")
        args.append(active)
        idx += 1

    if tool_name is not None:
        conditions.append(f"tool_name = ${idx}")
        args.append(tool_name)
        idx += 1

    where_clause = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    all_rows: list[asyncpg.Record] = []
    total = 0
    for pool in target_pools:
        try:
            async with pool.acquire() as conn:
                total += await conn.fetchval(
                    f"SELECT COUNT(*) FROM approval_rules{where_clause}",
                    *args,
                )
                rows = await conn.fetch(
                    f"SELECT * FROM approval_rules{where_clause} ORDER BY created_at DESC",
                    *args,
                )
                all_rows.extend(rows)
        except Exception:
            logger.warning("Failed to query approval_rules from a pool", exc_info=True)

    all_rows.sort(key=lambda r: r["created_at"], reverse=True)
    page_rows = all_rows[offset : offset + limit]

    rules = [_approval_rule_to_api(ApprovalRuleModel.from_row(row)) for row in page_rows]

    return PaginatedResponse(
        data=rules,
        meta=PaginationMeta(total=total, offset=offset, limit=limit),
    )


@router.get("/gated-tools")
async def list_gated_tools(
    *,
    db_mgr: Db,
) -> ApiResponse[list[ApprovalGatedTool]]:
    """List every configured approval gate with its active narrowing rules.

    The response intentionally includes configured tools with no active rule:
    those are the owner's concrete "always ask" baseline.  A source that
    cannot be read is named in ``meta.sources_degraded`` instead of being
    presented as a trustworthy empty rule set.
    """
    tracker = DegradedSources(logger)
    configured: dict[str, list[tuple[str, str, int]]] = {}

    for butler_name in sorted(db_mgr.butler_names):
        try:
            gates = _configured_gated_tools_for(butler_name)
        except Exception:  # noqa: BLE001 -- surface config failure in the envelope
            tracker.mark(butler_name, msg="Could not load approval gate configuration")
            continue
        if gates:
            configured[butler_name] = gates

    rules_by_gate: dict[tuple[str, str], list[ApprovalRule]] = {
        (butler_name, tool_name): []
        for butler_name, gates in configured.items()
        for tool_name, _risk_tier, _expiry_hours in gates
    }

    try:
        named_pools = await _find_named_approvals_pools(db_mgr, "approval_rules", tracker=tracker)
    except Exception:  # noqa: BLE001 -- belt-and-suspenders; preserve baseline and name it
        tracker.mark("approval_rules", msg="Could not discover approval rule sources")
        named_pools = []

    now = datetime.now(UTC)
    for butler_name, pool in named_pools:
        if butler_name not in configured:
            continue
        try:
            async with pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM approval_rules WHERE active = true ORDER BY created_at DESC"
                )
            for row in rows:
                rule_model = ApprovalRuleModel.from_row(row)
                if not is_rule_effective(rule_model, now=now):
                    continue
                rule = _approval_rule_to_api(rule_model)
                key = (butler_name, rule.tool_name)
                if key in rules_by_gate:
                    rules_by_gate[key].append(rule)
        except Exception:  # noqa: BLE001 -- partial fan-out is explicit to the caller
            tracker.mark(butler_name, msg="Could not load approval rules")

    gated_tools = [
        ApprovalGatedTool(
            butler=butler_name,
            tool_name=tool_name,
            risk_tier=risk_tier,
            expiry_hours=expiry_hours,
            active_rules=rules_by_gate[(butler_name, tool_name)],
        )
        for butler_name, gates in configured.items()
        for tool_name, risk_tier, expiry_hours in gates
    ]

    meta = ApiMeta(sources_degraded=tracker.names) if tracker.failed else ApiMeta()
    return ApiResponse(data=gated_tools, meta=meta)


@router.get("/rules/{rule_id}")
async def get_rule(
    rule_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalRule]:
    """Get details for a single standing approval rule."""

    try:
        parsed_id = UUID(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid rule_id: {rule_id}") from exc

    target_pools = await _find_all_approvals_pools(db_mgr, "approval_rules")
    if not target_pools:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    row = None
    for pool in target_pools:
        try:
            async with pool.acquire() as conn:
                row = await conn.fetchrow("SELECT * FROM approval_rules WHERE id = $1", parsed_id)
            if row is not None:
                break
        except Exception:
            continue

    if row is None:
        raise HTTPException(status_code=404, detail=f"Rule not found: {rule_id}")

    rule = _approval_rule_to_api(ApprovalRuleModel.from_row(row))
    return ApiResponse(data=rule)


@router.post("/rules/{rule_id}/revoke")
async def revoke_rule(
    rule_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalRule]:
    """Revoke (deactivate) a standing approval rule."""
    try:
        parsed_id = UUID(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid rule_id: {rule_id}") from exc

    named_pools = await _find_named_approvals_pools(db_mgr, "approval_rules")
    if not named_pools:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    # Find the pool containing this rule
    target_pool = None
    action_butler = None
    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM approval_rules WHERE id = $1)",
                    parsed_id,
                )
                if exists:
                    target_pool = pool
                    action_butler = butler_name
                    break
        except Exception:
            continue

    if target_pool is None:
        raise HTTPException(status_code=404, detail=f"Rule not found: {rule_id}")
    assert action_butler is not None
    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)

    async with target_pool.acquire() as conn:
        result = await approvals_ops.revoke_approval_rule(
            conn,
            rule_id=rule_id,
            decision_memory_writer=decision_memory_writer,
        )

    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        error_msg = result["error"]
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail=error_msg)
        if "already revoked" in error_msg.lower():
            raise HTTPException(status_code=409, detail=error_msg)
        raise HTTPException(status_code=400, detail=error_msg)

    rule = ApprovalRule(**{k: result[k] for k in ApprovalRule.model_fields if k in result})
    return ApiResponse(data=rule)


@router.get("/rules/suggestions/{action_id}")
async def get_rule_suggestions(
    action_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[RuleConstraintSuggestion]:
    """Preview suggested constraints for creating a rule from a pending action."""

    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    _action_butler, target_pool = found

    async with target_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)

    if row is None:
        raise HTTPException(status_code=404, detail=f"Action not found: {action_id}")

    action = PendingAction.from_row(row)
    if per_event_rule_refusal(action.tool_name) is not None:
        raise HTTPException(status_code=409, detail=RULE_REFUSED_ALWAYS_PER_EVENT)

    from butlers.modules.approvals.sensitivity import suggest_constraints

    suggested = suggest_constraints(action.tool_name, action.tool_args)

    suggestion = RuleConstraintSuggestion(
        action_id=str(action.id),
        tool_name=action.tool_name,
        tool_args=redact_tool_args(action.tool_name, action.tool_args),
        suggested_constraints=redact_constraints(action.tool_name, suggested),
    )

    return ApiResponse(data=suggestion)


# ---------------------------------------------------------------------------
# Standing-reply template drafts (inactive; bu-jv1moa.10)
#
# Owner-only authoring of typed template drafts.  Drafts live outside
# approval_rules and carry no authority: there is no activation endpoint and
# preview results always report ``authority: "none"``.  Activation belongs to
# bu-jv1moa.28.  No MCP tool exposes these routes.
# ---------------------------------------------------------------------------

_DRAFTS_TABLE = "standing_reply_template_drafts"
_DRAFTS_CURSOR_SCOPE = "approvals-reply-template-drafts"


def _require_owner_dashboard_session() -> None:
    """Refuse every caller except the owner's verified dashboard session.

    An API key, connector callback or runtime session never carries a dashboard
    session digest, so none of them can author or inspect drafts.
    """
    if verified_dashboard_session.get() is None:
        raise HTTPException(
            status_code=403,
            detail={"error": "owner_dashboard_session_required", "open_dashboard": "/approvals"},
        )


def _template_draft_to_api(butler: str, draft: dict[str, Any]) -> StandingReplyTemplateDraft:
    return StandingReplyTemplateDraft(
        id=str(draft["id"]),
        butler=butler,
        tool_name=draft["tool_name"],
        templates={
            arg: reply_templates.render_template(segments)
            for arg, segments in draft["content_templates"].items()
        },
        recipient_entity_ids=[str(e) for e in draft["recipient_entity_ids"]],
        description=draft["description"],
        state=draft["status"],
        revision=draft["revision"],
        created_at=draft["created_at"],
        updated_at=draft["updated_at"],
        revoked_at=draft["revoked_at"],
    )


def _raise_template_draft_error(exc: reply_templates.TemplateDraftError) -> None:
    raise HTTPException(status_code=exc.status_code, detail={"error": exc.code}) from None


async def _find_template_draft_pool(db_mgr: DatabaseManager, draft_id: UUID) -> tuple[str, Any]:
    named = await _find_named_approvals_pools(db_mgr, _DRAFTS_TABLE)
    if not named:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")
    for butler_name, pool in named:
        async with pool.acquire() as conn:
            found = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM standing_reply_template_drafts WHERE id = $1)",
                draft_id,
            )
        if found:
            return butler_name, pool
    raise HTTPException(status_code=404, detail={"error": "draft_not_found"})


@router.post("/reply-templates")
async def create_reply_template_draft(
    request: StandingReplyTemplateDraftCreateRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[StandingReplyTemplateDraft]:
    """Save an inactive draft in the named butler's schema; replays return the original."""
    _require_owner_dashboard_session()
    if request.butler not in db_mgr.butler_names:
        raise HTTPException(status_code=404, detail=f"Unknown butler: {request.butler}")
    named = await _find_named_approvals_pools(db_mgr, _DRAFTS_TABLE)
    pool = next((p for n, p in named if n == request.butler), None)
    if pool is None:
        raise HTTPException(
            status_code=503, detail=f"Approvals unavailable for butler: {request.butler}"
        )
    try:
        async with pool.acquire() as conn:
            draft = await reply_templates.create_template_draft(
                conn,
                tool_name=request.tool_name,
                templates=request.templates,
                recipient_entity_ids=request.recipient_entity_ids,
                description=request.description,
                idempotency_key=request.idempotency_key,
            )
    except reply_templates.TemplateDraftError as exc:
        _raise_template_draft_error(exc)
    return ApiResponse(data=_template_draft_to_api(request.butler, draft))


@router.get("/reply-templates")
async def list_reply_template_drafts(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    *,
    db_mgr: Db,
) -> Page[StandingReplyTemplateDraft]:
    """List drafts across butlers, newest first."""
    _require_owner_dashboard_session()
    after = (
        tuple(decode_cursor(cursor, (datetime, UUID), scope=_DRAFTS_CURSOR_SCOPE))
        if cursor
        else None
    )
    tracker = DegradedSources(logger)
    merged: list[tuple[str, dict[str, Any]]] = []
    for butler_name, pool in await _find_named_approvals_pools(
        db_mgr, _DRAFTS_TABLE, tracker=tracker
    ):
        try:
            async with pool.acquire() as conn:
                rows = await reply_templates.list_template_drafts(
                    conn, limit=limit + 1, after=after
                )
        except Exception:
            tracker.mark(butler_name, msg="Could not read standing-reply template drafts")
            continue
        merged.extend((butler_name, row) for row in rows)
    merged.sort(key=lambda item: (item[1]["created_at"], item[1]["id"]), reverse=True)
    page = merged[:limit]
    next_cursor = None
    if len(merged) > limit:
        last = page[-1][1]
        next_cursor = encode_cursor((last["created_at"], last["id"]), scope=_DRAFTS_CURSOR_SCOPE)
    return Page[StandingReplyTemplateDraft](
        items=[_template_draft_to_api(name, row) for name, row in page],
        next_cursor=next_cursor,
        limit=limit,
        sources_degraded=tracker.names or None,
    )


@router.get("/reply-templates/{draft_id}")
async def get_reply_template_draft(
    draft_id: UUID, *, db_mgr: Db
) -> ApiResponse[StandingReplyTemplateDraft]:
    _require_owner_dashboard_session()
    butler_name, pool = await _find_template_draft_pool(db_mgr, draft_id)
    try:
        async with pool.acquire() as conn:
            draft = await reply_templates.get_template_draft(conn, draft_id)
    except reply_templates.TemplateDraftError as exc:
        _raise_template_draft_error(exc)
    return ApiResponse(data=_template_draft_to_api(butler_name, draft))


@router.put("/reply-templates/{draft_id}")
async def edit_reply_template_draft(
    draft_id: UUID,
    request: StandingReplyTemplateDraftEditRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[StandingReplyTemplateDraft]:
    """Replace a draft's content; a stale ``expected_revision`` returns 409."""
    _require_owner_dashboard_session()
    butler_name, pool = await _find_template_draft_pool(db_mgr, draft_id)
    try:
        async with pool.acquire() as conn:
            draft = await reply_templates.edit_template_draft(
                conn,
                draft_id=draft_id,
                expected_revision=request.expected_revision,
                templates=request.templates,
                recipient_entity_ids=request.recipient_entity_ids,
                description=request.description,
            )
    except reply_templates.TemplateDraftError as exc:
        _raise_template_draft_error(exc)
    return ApiResponse(data=_template_draft_to_api(butler_name, draft))


@router.post("/reply-templates/{draft_id}/revoke")
async def revoke_reply_template_draft(
    draft_id: UUID,
    request: StandingReplyTemplateDraftRevokeRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[StandingReplyTemplateDraft]:
    """Mark a draft unavailable; the row is retained as history."""
    _require_owner_dashboard_session()
    butler_name, pool = await _find_template_draft_pool(db_mgr, draft_id)
    try:
        async with pool.acquire() as conn:
            draft = await reply_templates.revoke_template_draft(
                conn, draft_id=draft_id, expected_revision=request.expected_revision
            )
    except reply_templates.TemplateDraftError as exc:
        _raise_template_draft_error(exc)
    return ApiResponse(data=_template_draft_to_api(butler_name, draft))


@router.post("/reply-templates/{draft_id}/preview")
async def preview_reply_template_draft(
    draft_id: UUID,
    request: StandingReplyTemplatePreviewRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[StandingReplyTemplatePreview]:
    """Report whether a hypothetical call matches; nothing is sent, parked or approved."""
    _require_owner_dashboard_session()
    _butler_name, pool = await _find_template_draft_pool(db_mgr, draft_id)
    try:
        async with pool.acquire() as conn:
            draft = await reply_templates.get_template_draft(conn, draft_id)
    except reply_templates.TemplateDraftError as exc:
        _raise_template_draft_error(exc)
    contact = await _resolve_template_recipient(pool, request.tool_args)
    preview = reply_templates.preview_template_draft(
        draft,
        tool_name=request.tool_name,
        tool_args=request.tool_args,
        resolved_recipient_entity_id=contact.entity_id if contact is not None else None,
    )
    return ApiResponse(data=StandingReplyTemplatePreview(**preview))


async def _resolve_template_recipient(pool: Any, tool_args: dict[str, Any]) -> Any:
    """Resolve the call's recipient with the gate's own target resolution."""
    from butlers.modules.approvals.gate import resolve_action_target_contact

    return await resolve_action_target_contact(pool, tool_args)


# ---------------------------------------------------------------------------
# Metrics endpoint
# ---------------------------------------------------------------------------


@router.get("/metrics")
async def get_metrics(
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalMetrics]:
    """Get aggregate metrics for the approvals dashboard.

    Pending-action and active-rule figures come from independent table
    families. Preserve every healthy contribution, but name a configured
    source that fails either family so clients never read a partial zero as a
    truthful all-clear.
    """
    action_sources = DegradedSources(logger)
    rule_sources = DegradedSources(logger)
    action_pools = await _find_named_approvals_pools(
        db_mgr,
        "pending_actions",
        tracker=action_sources,
    )
    rule_pools = await _find_named_approvals_pools(
        db_mgr,
        "approval_rules",
        tracker=rule_sources,
    )

    today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

    total_pending = 0
    total_approved_today = 0
    total_rejected_today = 0
    total_auto_approved_today = 0
    total_expired_today = 0
    total_decisions_today = 0
    failure_count_today = 0
    latency_sum = 0.0
    latency_count = 0
    delivery_due_count = 0
    delivery_retry_wait_count = 0
    delivery_expired_lease_count = 0
    delivery_ambiguous_count = 0
    delivery_stuck_count = 0
    delivery_oldest_due_age_seconds: float | None = None
    delivery_by_state: dict[str, int] = {}
    delivery_by_reason: dict[str, int] = {}
    delivery_sources_complete = bool(action_pools)
    owner_delivery_retractions_given_up = 0

    for butler_name, pool in action_pools:
        try:
            async with pool.acquire() as conn:
                total_pending += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions WHERE status = 'pending'"
                    )
                    or 0
                )

                total_approved_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status IN ('approved', 'executed') AND decided_at >= $1",
                        today_start,
                    )
                    or 0
                )

                total_rejected_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status = 'rejected' AND decided_at >= $1",
                        today_start,
                    )
                    or 0
                )

                total_auto_approved_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status IN ('approved', 'executed') AND approval_rule_id IS NOT NULL "
                        "AND decided_at >= $1",
                        today_start,
                    )
                    or 0
                )

                total_expired_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status = 'expired' AND decided_at >= $1",
                        today_start,
                    )
                    or 0
                )

                row = await conn.fetchrow(
                    "SELECT AVG(EXTRACT(EPOCH FROM (decided_at - requested_at))) as avg_latency, "
                    "COUNT(*) as cnt "
                    "FROM pending_actions "
                    "WHERE decided_at >= $1 AND decided_at IS NOT NULL",
                    today_start,
                )
                pool_cnt = row["cnt"] or 0
                if pool_cnt > 0 and row["avg_latency"] is not None:
                    latency_sum += float(row["avg_latency"]) * pool_cnt
                    latency_count += pool_cnt

                total_decisions_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions WHERE decided_at >= $1",
                        today_start,
                    )
                    or 0
                )

                failure_count_today += (
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status = 'executed' AND decided_at >= $1 "
                        "AND execution_result->>'error' IS NOT NULL",
                        today_start,
                    )
                    or 0
                )
                has_delivery = bool(
                    await conn.fetchval(
                        "SELECT to_regclass('approval_delivery_presentations') IS NOT NULL"
                    )
                )
                if has_delivery:
                    try:
                        snapshot = await ApprovalDeliveryRepository(conn).backlog_snapshot()
                        owner_delivery_retractions_given_up += (
                            await owner_delivery.retractions_given_up(conn, surface="telegram")
                        )
                    except Exception:
                        # Delivery observability is additive. A partial/mixed
                        # rollout must not erase otherwise healthy approval
                        # counts or mislabel the whole source as unavailable.
                        delivery_sources_complete = False
                    else:
                        delivery_due_count += snapshot.due_count
                        delivery_retry_wait_count += snapshot.retry_wait_count
                        delivery_expired_lease_count += snapshot.expired_lease_count
                        delivery_ambiguous_count += snapshot.ambiguous_count
                        delivery_stuck_count += snapshot.stuck_count
                        if snapshot.oldest_due_age_seconds is not None:
                            delivery_oldest_due_age_seconds = max(
                                delivery_oldest_due_age_seconds or 0.0,
                                snapshot.oldest_due_age_seconds,
                            )
                        for state_name, count in snapshot.by_state.items():
                            delivery_by_state[state_name] = (
                                delivery_by_state.get(state_name, 0) + count
                            )
                        for reason_name, count in snapshot.by_reason.items():
                            delivery_by_reason[reason_name] = (
                                delivery_by_reason.get(reason_name, 0) + count
                            )
                else:
                    delivery_sources_complete = False
        except Exception:
            delivery_sources_complete = False
            action_sources.mark(
                butler_name,
                msg="Failed to collect pending-actions metrics",
            )

    avg_decision_latency_seconds = (latency_sum / latency_count) if latency_count > 0 else None

    auto_approval_rate = (
        (total_auto_approved_today / total_decisions_today) if total_decisions_today > 0 else 0.0
    )

    rejection_rate = (
        (total_rejected_today / total_decisions_today) if total_decisions_today > 0 else 0.0
    )

    active_rules_count = 0
    for butler_name, pool in rule_pools:
        try:
            async with pool.acquire() as conn:
                active_rules_count += (
                    await conn.fetchval("SELECT COUNT(*) FROM approval_rules WHERE active = true")
                    or 0
                )
        except Exception:
            rule_sources.mark(
                butler_name,
                msg="Failed to count active approval rules",
            )

    metrics = ApprovalMetrics(
        total_pending=total_pending,
        total_approved_today=total_approved_today,
        total_rejected_today=total_rejected_today,
        total_auto_approved_today=total_auto_approved_today,
        total_expired_today=total_expired_today,
        avg_decision_latency_seconds=avg_decision_latency_seconds,
        auto_approval_rate=auto_approval_rate,
        rejection_rate=rejection_rate,
        failure_count_today=failure_count_today,
        active_rules_count=active_rules_count,
        # Preserve the prior no-pending-actions-table posture: no action pool
        # means this capability is not applicable, not a claim about whether
        # the shared secret exists.
        callback_secret_configured=(
            await _callback_secret_configured(db_mgr) if action_pools else None
        ),
        delivery_due_count=delivery_due_count,
        delivery_retry_wait_count=delivery_retry_wait_count,
        delivery_expired_lease_count=delivery_expired_lease_count,
        delivery_ambiguous_count=delivery_ambiguous_count,
        delivery_stuck_count=delivery_stuck_count,
        delivery_oldest_due_age_seconds=delivery_oldest_due_age_seconds,
        delivery_by_state=delivery_by_state,
        delivery_by_reason=delivery_by_reason,
        delivery_sources_complete=delivery_sources_complete,
        owner_delivery_retractions_given_up=owner_delivery_retractions_given_up,
    )

    sources_degraded = sorted(set(action_sources.names) | set(rule_sources.names))
    meta_values: dict[str, list[str]] = {}
    if action_sources.failed:
        meta_values["pending_actions_sources_degraded"] = action_sources.names
    if rule_sources.failed:
        meta_values["approval_rules_sources_degraded"] = rule_sources.names
    if sources_degraded:
        meta_values["sources_degraded"] = sources_degraded

    return ApiResponse(data=metrics, meta=ApiMeta(**meta_values))


async def _callback_secret_configured(db_mgr: DatabaseManager) -> bool | None:
    """Return whether APPROVAL_CALLBACK_SECRET resolves via the shared credential store.

    Durable delivery needs this Tier 1 secret to sign single-action callbacks.
    Surfacing its availability on the metrics endpoint that the dashboard
    already polls keeps missing configuration visible without enabling delivery.
    Returns ``None`` (undetermined, not "missing") when the shared credential
    pool itself is unavailable.
    """
    from butlers.core.approval_callbacks import APPROVAL_CALLBACK_SECRET_KEY
    from butlers.credential_store import CredentialStore

    try:
        shared_pool = db_mgr.credential_shared_pool()
    except KeyError:
        return None

    try:
        secret = await CredentialStore(pool=shared_pool).resolve(
            APPROVAL_CALLBACK_SECRET_KEY, env_fallback=False
        )
    except Exception:  # noqa: BLE001 - a probe failure must not break /metrics
        logger.warning(
            "Failed to probe %s for the approvals metrics degraded signal",
            APPROVAL_CALLBACK_SECRET_KEY,
            exc_info=True,
        )
        return None

    return bool(secret)


# ---------------------------------------------------------------------------
# New Dispatch-language endpoints (§8.1-§8.7)
# ---------------------------------------------------------------------------

_DECIDED_STATUSES = {"approved", "rejected", "expired", "executed", "abandoned", "cancelled"}
_WAITING_STATUSES = {"pending"}
_STALLED_STATUS = "approved"

_ACTOR_DASHBOARD = "dashboard:rest-api"
_TELEGRAM_CALLBACK_ACTOR = "owner@telegram"


def _switchboard_pool(db_mgr: DatabaseManager) -> asyncpg.Pool:
    """Return the Switchboard pool that owns the dead-letter queue."""
    try:
        return db_mgr.pool("switchboard")
    except KeyError as exc:
        raise HTTPException(status_code=503, detail="Switchboard database is unavailable") from exc


def _unroutable_question(raw_payload: object) -> str:
    """Extract only the owner-authored question from a dead-letter payload."""
    payload = raw_payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            return "Message content unavailable"
    if not isinstance(payload, dict):
        return "Message content unavailable"
    question = payload.get("message_text") or payload.get("content")
    return str(question).strip() if question else "Message content unavailable"


def _decision_actor_id(callback_actor: str | None, *, callback_authenticated: bool) -> str:
    """Accept Telegram provenance only from the authenticated callback route."""
    if callback_authenticated:
        if callback_actor != _TELEGRAM_CALLBACK_ACTOR:
            raise HTTPException(
                status_code=403,
                detail="Connector decisions require Telegram provenance.",
            )
        return _TELEGRAM_CALLBACK_ACTOR
    if callback_actor == _TELEGRAM_CALLBACK_ACTOR:
        raise HTTPException(
            status_code=401,
            detail="Telegram decision provenance requires callback authentication.",
        )
    return _ACTOR_DASHBOARD


def _decision_audit_actor(actor_id: str) -> str:
    if actor_id == _TELEGRAM_CALLBACK_ACTOR:
        return f"human:{actor_id}"
    return _ACTOR_DASHBOARD


@router.get("")
async def list_approvals_flat(
    state: Literal["waiting", "decided", "stalled", "all"] = Query(
        default="all", description="waiting|decided|stalled|all"
    ),
    limit: int = Query(default=100, ge=1, le=500),
    *,
    db_mgr: Db,
) -> ApiResponse[list[ApprovalSummary]]:
    """Flat list of approvals — GET /api/approvals?state=waiting|decided|stalled|all.

    Complements the existing ``GET /api/approvals/actions`` paginated endpoint.
    Returns up to ``limit`` summaries ordered ``created_at DESC``. Every
    response also carries a whole-population ``meta.stalled_count``: approved
    actions whose execution has never produced a result, independent of the
    requested list state or page limit.
    """
    tracker = DegradedSources(logger)
    named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions", tracker=tracker)
    if not named_pools:
        meta_kwargs: dict[str, Any] = {"stalled_count": 0}
        if tracker.failed:
            meta_kwargs["sources_degraded"] = tracker.names
        return ApiResponse(data=[], meta=ApiMeta(**meta_kwargs))

    status_filter: list[str]
    if state == "waiting":
        status_filter = list(_WAITING_STATUSES)
    elif state == "decided":
        status_filter = list(_DECIDED_STATUSES)
    else:
        status_filter = []

    all_rows: list[tuple[str, asyncpg.Record]] = []
    stalled_count = 0
    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                # This is deliberately a separate, unbounded aggregate: a
                # fixed-size flat page (or a different ``state`` filter) is
                # not evidence that no approved action remains unexecuted.
                stalled_count += int(
                    await conn.fetchval(
                        "SELECT COUNT(*) FROM pending_actions "
                        "WHERE status = $1 AND execution_result IS NULL",
                        _STALLED_STATUS,
                    )
                    or 0
                )

                if state == "stalled":
                    rows = await _fetch_actions_with_delivery(
                        conn,
                        "WHERE pa.status = $1 AND pa.execution_result IS NULL "
                        "ORDER BY pa.requested_at DESC LIMIT $2",
                        _STALLED_STATUS,
                        limit,
                    )
                elif status_filter:
                    rows = await _fetch_actions_with_delivery(
                        conn,
                        "WHERE pa.status = ANY($1::text[]) ORDER BY pa.requested_at DESC LIMIT $2",
                        status_filter,
                        limit,
                    )
                else:
                    rows = await _fetch_actions_with_delivery(
                        conn,
                        "ORDER BY pa.requested_at DESC LIMIT $1",
                        limit,
                    )
                all_rows.extend((butler_name, row) for row in rows)
        except Exception:
            tracker.mark(butler_name, msg="Failed to query pending_actions for flat list")

    all_rows.sort(key=lambda pair: pair[1]["requested_at"], reverse=True)
    page_rows = all_rows[:limit]

    summaries = []
    for butler_name, row in page_rows:
        pa = PendingAction.from_row(row)
        summaries.append(_pending_action_to_summary(pa, butler_name, _delivery_truth(row, pa)))

    meta_kwargs: dict[str, Any] = {"stalled_count": stalled_count}
    if tracker.failed:
        meta_kwargs["sources_degraded"] = tracker.names
    meta = ApiMeta(**meta_kwargs)
    return ApiResponse(data=summaries, meta=meta)


@router.get("/history")
async def list_approvals_history(
    since: str | None = Query(default=None, description="ISO 8601 timestamp"),
    limit: int = Query(default=30, ge=1, le=500),
    *,
    db_mgr: Db,
) -> ApiResponse[list[ApprovalSummary]]:
    """Decided approvals history — GET /api/approvals/history?since=.

    Returns up to ``limit`` decided (approved|rejected|expired|executed|abandoned) approvals
    ordered ``decided_at DESC``.
    """
    tracker = DegradedSources(logger)
    named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions", tracker=tracker)
    if not named_pools:
        meta = ApiMeta(sources_degraded=tracker.names) if tracker.failed else ApiMeta()
        return ApiResponse(data=[], meta=meta)

    since_dt: datetime | None = None
    if since is not None:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid since timestamp: {since}"
            ) from exc

    decided_statuses = list(_DECIDED_STATUSES)
    all_rows: list[tuple[str, asyncpg.Record]] = []

    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                if since_dt is not None:
                    rows = await _fetch_actions_with_delivery(
                        conn,
                        "WHERE pa.status = ANY($1::text[]) AND pa.decided_at >= $2 "
                        "ORDER BY pa.decided_at DESC LIMIT $3",
                        decided_statuses,
                        since_dt,
                        limit,
                    )
                else:
                    rows = await _fetch_actions_with_delivery(
                        conn,
                        "WHERE pa.status = ANY($1::text[]) ORDER BY pa.decided_at DESC LIMIT $2",
                        decided_statuses,
                        limit,
                    )
                all_rows.extend((butler_name, row) for row in rows)
        except Exception:
            tracker.mark(butler_name, msg="Failed to query approvals history from a pool")

    all_rows.sort(
        key=lambda pair: pair[1]["decided_at"] or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    page_rows = all_rows[:limit]

    summaries = []
    for name, row in page_rows:
        action = PendingAction.from_row(row)
        summaries.append(_pending_action_to_summary(action, name, _delivery_truth(row, action)))
    meta = ApiMeta(sources_degraded=tracker.names) if tracker.failed else ApiMeta()
    return ApiResponse(data=summaries, meta=meta)


@router.get("/policy")
async def get_approvals_policy(
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalsPolicy]:
    """Read the quiet-hours policy singleton — GET /api/approvals/policy."""
    pool = await _find_approvals_pool(db_mgr, "pending_actions")
    if pool is None:
        return ApiResponse(data=ApprovalsPolicy())

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM public.approvals_policy WHERE id = 1")
    except Exception:
        logger.warning("Failed to read approvals_policy", exc_info=True)
        return ApiResponse(data=ApprovalsPolicy())

    if row is None:
        return ApiResponse(data=ApprovalsPolicy())

    return ApiResponse(
        data=ApprovalsPolicy(
            quiet_start_hour=row["quiet_start_hour"],
            quiet_end_hour=row["quiet_end_hour"],
            timezone=row["timezone"] or "UTC",
        )
    )


@router.put("/policy")
async def update_approvals_policy(
    request: ApprovalsPolicyUpdate = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalsPolicy]:
    """Update the Owner Attention Policy singleton — PUT /api/approvals/policy."""
    pool = await _find_approvals_pool(db_mgr, "pending_actions")
    if pool is None:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    try:
        async with pool.acquire() as conn, audit_transaction(conn):
            await conn.execute(
                """
                INSERT INTO public.approvals_policy
                    (id, quiet_start_hour, quiet_end_hour, timezone, updated_at)
                VALUES (1, $1, $2, $3, now())
                ON CONFLICT (id) DO UPDATE
                    SET quiet_start_hour = EXCLUDED.quiet_start_hour,
                        quiet_end_hour   = EXCLUDED.quiet_end_hour,
                        timezone         = EXCLUDED.timezone,
                        updated_at       = now()
                """,
                request.quiet_start_hour,
                request.quiet_end_hour,
                request.timezone,
            )
            await audit_router.append(
                conn,
                _ACTOR_DASHBOARD,
                "approvals.policy",
                result="success",
            )
    except HTTPException:
        raise
    except audit_router.AuditTableNotAvailableError:
        # Propagate to the app-level handler, which returns 503
        # {"error": "audit_unavailable"} (dashboard-audit-log spec) — do NOT
        # let the generic `except Exception` below fold it into a 500.
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to update policy: {exc}") from exc

    return ApiResponse(data=request)


@router.get("/unroutable", response_model=ApiResponse[list[UnroutableAttentionItem]])
async def list_unroutable_attention(
    limit: int = Query(default=50, ge=1, le=200),
    *,
    db_mgr: Db,
) -> ApiResponse[list[UnroutableAttentionItem]]:
    """List replayable dashboard routing failures on the Command surface."""
    pool = _switchboard_pool(db_mgr)
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, failure_reason, original_payload, created_at
            FROM switchboard.dead_letter_queue
            WHERE source_table = 'message_inbox'
              AND replay_eligible
              AND replayed_at IS NULL
              AND request_context->>'source_channel' = 'dashboard'
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return ApiResponse(
        data=[
            UnroutableAttentionItem(
                id=str(row["id"]),
                question=_unroutable_question(row["original_payload"]),
                failure_reason=str(row["failure_reason"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
    )


@router.post(
    "/unroutable/{dead_letter_id}/retry",
    response_model=ApiResponse[UnroutableRetryResult],
)
async def retry_unroutable_attention(
    dead_letter_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[UnroutableRetryResult]:
    """Re-enqueue one dashboard dead-letter with its existing lineage."""
    try:
        parsed_id = UUID(dead_letter_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid dead_letter_id: {dead_letter_id}"
        ) from exc

    from butlers.tools.switchboard.dead_letter import replay_dead_letter_request

    pool = _switchboard_pool(db_mgr)
    async with pool.acquire() as conn, conn.transaction():
        eligible = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM switchboard.dead_letter_queue
                WHERE id = $1
                  AND source_table = 'message_inbox'
                  AND request_context->>'source_channel' = 'dashboard'
            )
            """,
            parsed_id,
        )
        if not eligible:
            raise HTTPException(status_code=404, detail="Unroutable message not found")
        result = await replay_dead_letter_request(
            conn,
            dead_letter_id=parsed_id,
            operator_identity=authenticated_principal(),
            reason="Owner requested retry from the Command surface",
        )

    if not result.get("success"):
        error = result.get("error")
        if error in {"already_replayed", "not_replay_eligible"}:
            raise HTTPException(status_code=409, detail=str(error))
        if error == "dead_letter_not_found":
            raise HTTPException(status_code=404, detail=str(error))
        raise HTTPException(status_code=500, detail="Unroutable replay failed")

    return ApiResponse(
        data=UnroutableRetryResult(
            dead_letter_id=str(parsed_id),
            replayed_request_id=str(result["replayed_request_id"]),
        )
    )


# ---------------------------------------------------------------------------
# Autonomy suggestions endpoints
# ---------------------------------------------------------------------------

_SUGGESTIONS_TABLE = "autonomy_suggestions"


def _row_to_autonomy_suggestion(row: dict) -> AutonomySuggestion:
    """Convert a database row to an AutonomySuggestion API model."""
    # representative_args arrives as a dict via asyncpg's jsonb codec — every
    # writer now binds a native dict (bu-c8b8e/bu-cymc4), and a live-data
    # audit (2026-07-05) found zero autonomy_suggestions rows in any schema,
    # so no isinstance(str) double-encoding workaround is needed here.
    representative_args = row.get("representative_args") or {}

    # Redact sensitive fields before exposing them in the API response.
    redacted_args = redact_tool_args(row["tool_name"], representative_args)

    # Generate scope_description from the redacted view to avoid leaking secrets.
    fingerprint_version = int(row.get("fingerprint_version") or 1)
    from butlers.modules.approvals.autonomy_suggestions import generate_scope_description

    scope_description = generate_scope_description(
        row["tool_name"],
        redacted_args,
        fingerprint_version=fingerprint_version,
    )

    return AutonomySuggestion(
        id=str(row["id"]),
        action_id=str(row["action_id"]) if row.get("action_id") else None,
        suggestion_type=row.get("suggestion_type") or "promotion",
        pattern_fingerprint=row["pattern_fingerprint"],
        fingerprint_version=fingerprint_version,
        tool_name=row["tool_name"],
        representative_args=redacted_args,
        status=row["status"],
        approval_count_at_creation=row.get("approval_count_at_creation") or 0,
        scope_description=scope_description,
        created_at=row["created_at"],
        decided_at=row.get("decided_at"),
        decided_by=row.get("decided_by"),
        resulting_rule_id=str(row["resulting_rule_id"]) if row.get("resulting_rule_id") else None,
        cooldown_until=row.get("cooldown_until"),
        dismissal_reason=row.get("dismissal_reason"),
        velocity=None,  # Velocity data fetched separately from state store when available
    )


@router.get("/suggestions")
async def list_suggestions(
    status: str | None = Query(default="pending"),
    suggestion_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    *,
    db_mgr: Db,
) -> PaginatedResponse[AutonomySuggestion]:
    """List autonomy suggestions with filtering and pagination.

    Returns promotion and demotion suggestions. Filters on status (default:
    ``pending``) and suggestion_type (``promotion`` or ``demotion``).
    When the autonomy_suggestions table does not yet exist, returns an empty
    list so the dashboard degrades gracefully.
    """
    suggestion_pools = await _find_all_approvals_pools(db_mgr, _SUGGESTIONS_TABLE)

    if not suggestion_pools:
        return PaginatedResponse(
            data=[],
            meta=PaginationMeta(total=0, offset=offset, limit=limit),
        )

    conditions: list[str] = []
    args: list = []
    idx = 1

    if status not in (None, "", "all"):
        conditions.append(f"status = ${idx}")
        args.append(status)
        idx += 1

    if suggestion_type not in (None, ""):
        conditions.append(f"suggestion_type = ${idx}")
        args.append(suggestion_type)
        idx += 1

    where_clause = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    all_rows: list[dict] = []
    total = 0
    for pool in suggestion_pools:
        try:
            async with pool.acquire() as conn:
                total += (
                    await conn.fetchval(
                        f"SELECT COUNT(*) FROM {_SUGGESTIONS_TABLE}{where_clause}",
                        *args,
                    )
                    or 0
                )
                rows = await conn.fetch(
                    f"SELECT * FROM {_SUGGESTIONS_TABLE}{where_clause} ORDER BY created_at DESC",
                    *args,
                )
                all_rows.extend(dict(r) for r in rows)
        except Exception:
            logger.warning("Failed to query autonomy_suggestions from a pool", exc_info=True)

    all_rows.sort(key=lambda r: r["created_at"], reverse=True)
    page_rows = all_rows[offset : offset + limit]

    suggestions = [_row_to_autonomy_suggestion(row) for row in page_rows]

    return PaginatedResponse(
        data=suggestions,
        meta=PaginationMeta(total=total, offset=offset, limit=limit),
    )


@router.post("/suggestions/{suggestion_id}/confirm")
async def confirm_suggestion(
    suggestion_id: str,
    *,
    db_mgr: Db,
) -> ApiResponse[AutonomySuggestion]:
    """Confirm an autonomy suggestion, creating a standing approval rule.

    For promotion suggestions, creates a new standing rule with exact constraints
    from the suggestion's representative_args. For demotion suggestions, revokes
    the referenced standing rule.

    Requires a valid UUID suggestion_id. Returns 404 if not found and 409 if
    the suggestion has already been decided.
    """
    try:
        parsed_id = UUID(suggestion_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid suggestion_id: {suggestion_id}"
        ) from exc

    named_pools = await _find_named_approvals_pools(db_mgr, _SUGGESTIONS_TABLE)
    if not named_pools:
        raise HTTPException(status_code=503, detail="Autonomy suggestions subsystem unavailable")

    # Find the pool containing this suggestion
    target_pool = None
    action_butler = None
    row = None
    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                found = await conn.fetchrow(
                    f"SELECT * FROM {_SUGGESTIONS_TABLE} WHERE id = $1",
                    parsed_id,
                )
                if found is not None:
                    target_pool = pool
                    action_butler = butler_name
                    row = dict(found)
                    break
        except Exception:
            continue

    if row is None:
        raise HTTPException(status_code=404, detail=f"Suggestion not found: {suggestion_id}")

    assert target_pool is not None
    assert action_butler is not None
    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)

    # representative_args arrives as a dict via asyncpg's jsonb codec — every
    # writer now binds a native dict (bu-c8b8e/bu-cymc4), and a live-data
    # audit (2026-07-05) found zero autonomy_suggestions rows in any schema,
    # so no isinstance(str) double-encoding workaround is needed here.
    now = datetime.now(UTC)
    actor = "dashboard:rest-api"

    # A suggestion recorded before the per-event refusal existed still cannot become a rule,
    # and the owner is told so before any step-up is asked for.
    if row.get("suggestion_type") != "demotion" and per_event_rule_refusal(row["tool_name"]):
        raise HTTPException(status_code=409, detail=RULE_REFUSED_ALWAYS_PER_EVENT)

    async def write(conn):
        row = await conn.fetchrow(
            "SELECT * FROM autonomy_suggestions WHERE id=$1 FOR UPDATE", parsed_id
        )
        if row is None:
            raise HTTPException(status_code=404, detail=f"Suggestion not found: {suggestion_id}")
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail="Suggestion has already been decided")
        representative_args = row.get("representative_args") or {}
        if row.get("suggestion_type") == "demotion":
            # Revoke the referenced standing rule via the operations layer so that
            # the RULE_REVOKED audit event is recorded consistently.
            # Use the already-parsed representative_args dict (not raw row value) to
            # avoid AttributeError when the DB stores args as JSON text.
            rule_id = row.get("resulting_rule_id") or representative_args.get("rule_id")
            if rule_id:
                revoke_result = await approvals_ops.revoke_approval_rule(
                    conn,
                    rule_id=str(rule_id),
                    actor_id=actor,
                    decision_memory_writer=None,
                )
                if "error" in revoke_result:
                    raise HTTPException(
                        status_code=500,
                        detail=f"Failed to revoke approval rule for demotion suggestion: "
                        f"{revoke_result['error']}",
                    )

            updated = await conn.fetchrow(
                f"UPDATE {_SUGGESTIONS_TABLE} "
                "SET status = 'confirmed', decided_at = $1, decided_by = $2 "
                "WHERE id = $3 RETURNING *",
                now,
                actor,
                parsed_id,
            )
        else:
            # Promotion: create exact standing rule from representative_args via the
            # operations layer so that the RULE_CREATED audit event is recorded.
            arg_constraints = {
                k: {"type": "exact", "value": v} for k, v in representative_args.items()
            }
            tool_name = row["tool_name"]
            from butlers.modules.approvals.autonomy_suggestions import generate_scope_description

            scope_desc = generate_scope_description(
                tool_name,
                representative_args,
                fingerprint_version=int(row.get("fingerprint_version") or 1),
            )

            create_result = await approvals_ops.create_approval_rule(
                conn,
                tool_name=tool_name,
                arg_constraints=arg_constraints,
                description=scope_desc,
                actor_id=actor,
                decision_memory_writer=None,
            )
            if create_result.get("error") == RULE_REFUSED_ALWAYS_PER_EVENT:
                raise HTTPException(status_code=409, detail=RULE_REFUSED_ALWAYS_PER_EVENT)
            if "error" in create_result:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to create approval rule from suggestion: "
                    f"{create_result['error']}",
                )
            new_rule_id = create_result.get("id")

            updated = await conn.fetchrow(
                f"UPDATE {_SUGGESTIONS_TABLE} "
                "SET status = 'confirmed', decided_at = $1, decided_by = $2, "
                "resulting_rule_id = $3 "
                "WHERE id = $4 RETURNING *",
                now,
                actor,
                new_rule_id,
                parsed_id,
            )

        if updated is None:
            raise HTTPException(status_code=500, detail="Failed to confirm suggestion")
        if row["suggestion_type"] == "promotion":
            from butlers.modules.approvals.events import ApprovalEventType, record_approval_event

            await record_approval_event(
                conn,
                ApprovalEventType.PROMOTION_CONFIRMED,
                actor=f"user:{actor}",
                rule_id=UUID(str(new_rule_id)),
                reason=f"Suggestion {parsed_id} confirmed",
                metadata={
                    "suggestion_id": str(parsed_id),
                    "suggestion_type": "promotion",
                    "tool_name": row["tool_name"],
                },
                occurred_at=now,
            )
        return dict(updated)

    async with target_pool.acquire() as conn:
        if row.get("suggestion_type") == "promotion":
            updated = await run_rule_write(
                conn, "promotion", dict(suggestion_id=str(parsed_id)), write
            )
            if "error" in updated:
                raise HTTPException(status_code=403, detail=updated)
        else:
            async with conn.transaction():
                updated = await write(conn)
    memory_rule_id = updated.get("resulting_rule_id") or (row.get("representative_args") or {}).get(
        "rule_id"
    )
    if decision_memory_writer is not None and memory_rule_id and not is_receipt(updated):
        try:
            rule_row = await target_pool.fetchrow(
                "SELECT * FROM approval_rules WHERE id=$1", UUID(str(memory_rule_id))
            )
            if rule_row is not None:
                await decision_memory_writer.record_standing_rule(
                    ApprovalRuleModel.from_row(rule_row),
                    active=row.get("suggestion_type") == "promotion",
                )
        except Exception:
            logger.warning("Suggestion decision memory writeback failed", exc_info=True)

    if updated is None:
        raise HTTPException(status_code=500, detail="Failed to confirm suggestion")

    suggestion = _row_to_autonomy_suggestion(dict(updated))
    return ApiResponse(data=suggestion)


@router.post("/suggestions/{suggestion_id}/dismiss")
async def dismiss_suggestion(
    suggestion_id: str,
    request: Annotated[
        AutonomySuggestionDismissRequest, _optional_body(AutonomySuggestionDismissRequest)
    ],
    *,
    db_mgr: Db,
) -> ApiResponse[AutonomySuggestion]:
    """Dismiss an autonomy suggestion with an optional reason and cooldown.

    Transitions the suggestion to ``dismissed`` status and sets ``cooldown_until``
    so the pattern won't resurface until the cooldown expires.

    Returns 404 if not found and 409 if already decided.
    """
    try:
        parsed_id = UUID(suggestion_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid suggestion_id: {suggestion_id}"
        ) from exc

    suggestion_pools = await _find_all_approvals_pools(db_mgr, _SUGGESTIONS_TABLE)
    if not suggestion_pools:
        raise HTTPException(status_code=503, detail="Autonomy suggestions subsystem unavailable")

    target_pool = None
    row = None
    for pool in suggestion_pools:
        try:
            async with pool.acquire() as conn:
                found = await conn.fetchrow(
                    f"SELECT * FROM {_SUGGESTIONS_TABLE} WHERE id = $1",
                    parsed_id,
                )
                if found is not None:
                    target_pool = pool
                    row = dict(found)
                    break
        except Exception:
            continue

    if row is None:
        raise HTTPException(status_code=404, detail=f"Suggestion not found: {suggestion_id}")

    if row["status"] != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Suggestion has already been decided (status: {row['status']})",
        )

    assert target_pool is not None

    from datetime import timedelta

    now = datetime.now(UTC)
    cooldown_until = now + timedelta(days=request.cooldown_days)
    actor = "dashboard"

    async with target_pool.acquire() as conn:
        updated = await conn.fetchrow(
            f"UPDATE {_SUGGESTIONS_TABLE} "
            "SET status = 'dismissed', decided_at = $1, decided_by = $2, "
            "cooldown_until = $3, dismissal_reason = $4 "
            "WHERE id = $5 RETURNING *",
            now,
            actor,
            cooldown_until,
            request.reason,
            parsed_id,
        )

    if updated is None:
        raise HTTPException(status_code=500, detail="Failed to dismiss suggestion")

    suggestion = _row_to_autonomy_suggestion(dict(updated))
    return ApiResponse(data=suggestion)


# ---------------------------------------------------------------------------
# Dispatch dossier — dynamic routes (must follow all literal paths)
# These must be declared LAST so they do not shadow literal routes such as
# /suggestions, /history, /policy, /metrics, etc.
# ---------------------------------------------------------------------------


async def _dashboard_owner_delivery_card(pool: Any, action_id: UUID) -> OwnerDeliveryCard | None:
    """Present a pending action on the dashboard with fresh single-use tokens.

    Dark until ``public.owner_delivery_rollout`` is on. Fails closed to ``None``: the
    dossier then keeps its displayed-call decision path, which still closes the subject.
    """
    from butlers.core.wait_approval import render_envelope_fact
    from butlers.modules.approvals.owner_delivery_bridge import (
        dashboard_envelope_fact,
        present_on_dashboard,
    )

    try:
        async with pool.acquire() as conn, conn.transaction():
            if not await owner_delivery.rollout_enabled(conn):
                return None
            locked = await conn.fetchrow(
                "SELECT * FROM pending_actions WHERE id = $1 FOR UPDATE", action_id
            )
            if locked is None:
                return None
            presentation = await present_on_dashboard(conn, locked)
            fact = dashboard_envelope_fact(locked)
    except Exception as exc:  # token material never reaches logs
        logger.warning("owner-delivery dashboard presentation unavailable (%s)", type(exc).__name__)
        return None
    if presentation is None or not {"approve", "reject"} <= presentation.tokens.keys():
        return None
    return OwnerDeliveryCard(
        subject_id=str(presentation.subject_id),
        generation=presentation.generation,
        approve_token=presentation.tokens["approve"],
        reject_token=presentation.tokens["reject"],
        envelope=None if fact is None else render_envelope_fact(fact),
        envelope_digest=None if fact is None else fact["approval_digest"],
    )


@router.get("/{action_id}")
async def get_approval_detail(
    action_id: str,
    review_source: str | None = None,
    present: bool = True,
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalDetail]:
    """Full dossier for one approval — GET /api/approvals/{id}.

    ``present=false`` is a status-only read: it never presents a pending action on the
    dashboard, so it mints no tokens, creates no presentation and records no delivery.
    ``owner_delivery`` is then null. Only a caller that never renders the card sends it.
    """
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    calendar_expected_args: dict[str, Any] | None = None
    if review_source is not None and review_source.startswith("calendar:"):
        from butlers.api.routers.calendar_workspace import _calendar_response_review_pool

        owner = review_source.removeprefix("calendar:")
        if owner not in {"messenger", "relationship"}:
            raise HTTPException(
                status_code=400, detail="Unsupported Calendar approval review source"
            )
        pool, calendar_expected_args = await _calendar_response_review_pool(
            db_mgr, parsed_id, owner
        )
        named_pools = [(owner, pool)]
    elif review_source is not None:
        if review_source != "messenger":
            raise HTTPException(status_code=400, detail="Unsupported approval review source")
        admitted = await resolve_messenger_reviews(db_mgr, {parsed_id})
        if parsed_id not in admitted:
            raise HTTPException(status_code=503, detail="Messenger approval review unavailable")
        named_pools = [admitted[parsed_id]]
    else:
        named_pools = await _find_named_approvals_pools(db_mgr, "pending_actions")
    if not named_pools:
        raise HTTPException(status_code=503, detail="Approvals subsystem unavailable")

    for butler_name, pool in named_pools:
        try:
            async with pool.acquire() as conn:
                row = await _fetch_actions_with_delivery(
                    conn,
                    "WHERE pa.id = $1",
                    parsed_id,
                    one=True,
                )
                if row is not None:
                    pa = PendingAction.from_row(row)
                    if calendar_expected_args is not None and (
                        pa.id != parsed_id
                        or pa.tool_name != "calendar_respond"
                        or pa.tool_args != calendar_expected_args
                    ):
                        raise HTTPException(
                            status_code=409, detail="response_review_binding_unverified"
                        )
                    denial_reason = (
                        await _latest_rejection_reason(conn, pa.id)
                        if pa.status.value == "rejected"
                        else None
                    )
                    failed_code = (
                        await _latest_execution_failure_code(conn, pa.id)
                        if pa.status.value == "approved" and pa.execution_result is None
                        else None
                    )
                    external_review = (
                        await read_external_proposal_review(conn, action_id=pa.id, row=row)
                        if is_external_proposal_key(pa.deduplication_key)
                        else None
                    )
            if row is not None:
                target_contact = await _resolve_target_contact(db_mgr, pa)
                # The typed review already names an external proposal's entities.
                referenced_entities = (
                    []
                    if external_review is not None
                    else await _resolve_referenced_entities(db_mgr, pa.tool_args)
                )
                detail = _pending_action_to_detail(
                    pa,
                    butler_name,
                    target_contact,
                    referenced_entities,
                    denial_reason=denial_reason,
                    delivery=_delivery_truth(row, pa),
                    failed_code=failed_code,
                    external_review=external_review,
                )
                # Only the owner's own dashboard session reaches here; a review source
                # is never a dashboard presentation.
                if review_source is None and present and pa.status.value == "pending":
                    detail.owner_delivery = await _dashboard_owner_delivery_card(pool, pa.id)
                return ApiResponse(data=detail)
        except Exception as exc:
            if calendar_expected_args is not None:
                if isinstance(exc, HTTPException):
                    raise
                raise HTTPException(status_code=503, detail="response_review_unavailable") from None
            continue

    if calendar_expected_args is not None:
        raise HTTPException(status_code=503, detail="response_review_unavailable")
    raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")


@router.post("/{action_id}/approve")
async def approve_approval(
    action_id: str,
    request: Annotated[ApprovalApproveRequest, _optional_body(ApprovalApproveRequest)],
    *,
    db_mgr: Db,
    mcp_mgr: MCPClientManager = Depends(get_mcp_manager),
    callback_actor: str | None = Header(default=None, alias="X-Butlers-Decision-Actor"),
) -> ApiResponse[ApprovalAction]:
    """Approve a pending action — POST /api/approvals/{id}/approve {edits?: object}.

    Applies any ``edits`` to the tool args before executing, then audits the action.
    """
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    actor_id = _decision_actor_id(callback_actor, callback_authenticated=False)

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    action_butler, target_pool = found

    return await approve_owning_action(
        parsed_id=parsed_id,
        actor_id=actor_id,
        edits=request.edits,
        action_butler=action_butler,
        target_pool=target_pool,
        db_mgr=db_mgr,
        mcp_mgr=mcp_mgr,
        displayed_call=request.displayed_call,
        require_displayed_call=True,
    )


# Shared with the Telegram connector, which matches it to answer the tap honestly.
APPROVAL_CALL_CHANGED_DETAIL = "The stored call changed since shown; nothing was executed."
EXTERNAL_PROPOSAL_REVIEW_REQUIRED = (
    "An external proposal is approved only from its dashboard review; nothing was executed."
)
EXTERNAL_PROPOSAL_EDIT_REFUSAL = (
    "An external proposal is decided as reviewed and cannot be edited; nothing was executed."
)
ENTITY_MERGE_REVIEW_REQUIRED = (
    "An entity merge is approved only after its dashboard review; nothing was executed."
)
ENTITY_MERGE_EDIT_REFUSAL = (
    "An entity merge is decided as reviewed and cannot be edited; nothing was executed."
)
ENTITY_MERGE_UNSHOWABLE = (
    "This stored merge cannot be reviewed completely, so it cannot be approved; "
    "nothing was executed."
)


def _check_entity_merge_decision(
    action_row: Mapping[str, Any] | None,
    *,
    edits: dict[str, Any] | None,
    displayed_call: DisplayedApprovalCall | None,
    require_displayed_call: bool,
) -> bool:
    """Refuse an entity-merge decision that is not its reviewed dashboard call.

    Returns whether *action_row* is a merge (so the generic preview check is skipped).
    A merge is approvable only from its dashboard structural review, bound to the stored
    tool name and argument digest read under the caller's row lock. A connector callback
    never decides one (no card can show the comparison), and an edit would change the
    reviewed direction (REQ-module-approvals-008/009).
    """
    if action_row is None or not is_entity_merge_tool(action_row["tool_name"]):
        return False
    if edits:
        raise HTTPException(status_code=409, detail=ENTITY_MERGE_EDIT_REFUSAL)
    if not require_displayed_call:
        raise HTTPException(status_code=409, detail=ENTITY_MERGE_REVIEW_REQUIRED)
    binding = entity_merge_binding(action_row["tool_name"], action_row["tool_args"])
    if binding is None:
        raise HTTPException(status_code=409, detail=ENTITY_MERGE_UNSHOWABLE)
    if displayed_call is None:
        raise HTTPException(status_code=409, detail=ENTITY_MERGE_REVIEW_REQUIRED)
    if displayed_call != DisplayedApprovalCall(
        tool_name=binding.tool_name, args_digest=binding.args_digest
    ):
        raise HTTPException(status_code=409, detail=APPROVAL_CALL_CHANGED_DETAIL)
    return True


#: Binds no owner, so every token refuses ``wrong_owner`` when the owner is unresolved.
_NO_OWNER = UUID(int=0)


class _OwnerDeliveryDecisionRefused(Exception):
    """The owning decision refused after the subject CAS; the transaction rolls back."""

    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("owner-delivery decision refused")
        self.result = dict(result) if "error" in result else {"error": "Decision refused"}


def _raise_owner_delivery_refusal(result: dict[str, Any]) -> None:
    if result.get("error") == "owner_delivery_refused":
        raise HTTPException(
            status_code=409,
            detail={"error": "owner_delivery_refused", "reason": result.get("reason")},
        )


async def _redeem_owner_delivery(
    conn: Any,
    parsed_id: UUID,
    stored_tool_args: Any,
    *,
    token: str,
    expected_action: owner_delivery.Action,
    surface: owner_delivery.Surface,
    decide: owner_delivery.Decide,
    audit_actor: str,
    audit_action: str,
    audit_note: str | None = None,
    finalize: Callable[[], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Redeem one card token on the locked action; mark the result for the caller.

    ``finalize`` runs last, after the token consume, the subject receipt and the audit append, and
    its result replaces the redeem's. A goal effect's owner decision is recorded there: it commits
    on the broker's own connection, so nothing that can still fail and roll this transaction back
    may run after it. The one gap left is the outer commit itself failing, which is fail-safe: the
    receipt and the effect's ledger transition are durable, the token stays redeemable (a retry
    refuses ``decision_stale``), and ``OwnerDecisions.redrive`` mirrors the decision to the domain
    row and dispatches it. The owner-decision receipt names who decided and through which surface,
    so the missing ``approval.approve`` audit row loses no fact the ledger does not hold.
    """
    raw = json.loads(stored_tool_args) if isinstance(stored_tool_args, str) else stored_tool_args
    redemption = await owner_delivery.redeem(
        conn,
        token,
        kind="approval",
        source_ref=str(parsed_id),
        expected_action=expected_action,
        owner_entity=await owner_delivery.owner_entity_id(conn) or _NO_OWNER,
        surface=surface,
        current_action_digest=args_digest(raw if isinstance(raw, dict) else None),
        decide=decide,
    )
    if redemption.outcome == "refused":
        return {"error": "owner_delivery_refused", "reason": redemption.reason}
    if redemption.outcome == "duplicate":
        latest = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if latest is None:
            return {"error": f"Approval not found: {parsed_id}"}
        return {**PendingAction.from_row(latest).to_dict(), "_owner_delivery": "duplicate"}
    await audit_router.append(
        conn,
        _decision_audit_actor(audit_actor),
        audit_action,
        target=str(parsed_id),
        note=audit_note,
        result="success",
    )
    result = {**redemption.result, "_owner_delivery": "won"}
    if finalize is not None:
        result = {**await finalize(), "_owner_delivery": "won"}
    return result


def _shown_envelope(shown: tuple[str, str] | None, echoed: str | None) -> str | None:
    """The digest to pass as shown for a token, or None (the wait stays held).

    ``shown`` is the token's own presentation ``(surface, digest)``. A push surface (the
    Telegram card) is the server-rendered text, so its recorded digest stands without a client
    echo. Every other surface, the dashboard included, counts only when the client echoed exactly
    the digest it rendered. The branch is keyed on the presentation's surface, so a request
    with no echo can never fall into the push case.
    """
    if shown is None:
        return None
    surface, recorded = shown
    if surface in owner_delivery.PUSH_SURFACES:
        return recorded
    return recorded if echoed == recorded else None


def _goal_decision_placeholder(verb: str, expected: str, action_id: UUID) -> dict[str, Any]:
    """The redeem's ``decide`` for a goal effect: check the verb; the decision is recorded last."""
    if verb != expected:
        raise _OwnerDeliveryDecisionRefused({"error": "Decision refused"})
    return {"id": str(action_id)}


async def _record_goal_decision(goal_decision: GoalEffectDecision, verb: str) -> dict[str, Any]:
    """Record a goal effect's decision on the owner-decision path; a refusal rolls back."""
    try:
        return await goal_decision.record(verb)
    except OwnerDecisionRefused as refused:
        raise _OwnerDeliveryDecisionRefused(
            {"error": "owner_delivery_refused", "reason": refusal_reason(refused)}
        ) from None


async def _after_goal_decision(
    goal_decision: GoalEffectDecision | None,
    outcome: str | None,
    target_pool: Any,
    parsed_id: UUID,
    result: dict[str, Any],
) -> dict[str, Any]:
    """Steps 2 and 3 once the redeem committed, then the action as it now stands."""
    if goal_decision is None or outcome != "won":
        return result
    await goal_decision.drive()
    async with target_pool.acquire() as conn:
        latest = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
    return result if latest is None else PendingAction.from_row(latest).to_dict()


async def approve_owning_action(
    *,
    parsed_id: UUID,
    actor_id: str,
    edits: dict[str, Any] | None,
    action_butler: str,
    target_pool: Any,
    db_mgr: DatabaseManager,
    mcp_mgr: MCPClientManager,
    expected_tool_args: dict[str, Any] | None = None,
    expected_tool_name: str = "calendar_respond",
    promotion_eligible: bool = True,
    displayed_call: DisplayedApprovalCall | None = None,
    require_displayed_call: bool = False,
    create_rule: bool = False,
    decision_memory_writer: DecisionMemoryWriter | None = None,
    owner_delivery_token: str | None = None,
    owner_delivery_surface: owner_delivery.Surface | None = None,
    owner_decisions: Any = None,
    echoed_envelope: str | None = None,
) -> ApiResponse[ApprovalAction]:
    """Shared verified decision/audit/dispatch on an already selected owner.

    Calendar supplies the actual canonical pending args read from this pool;
    callers cannot select an approval id or standing rule through that API.
    ``owner_delivery_token`` (bu-dhloi1.13) redeems one single-use card token in the
    same transaction as the decision: a refused, stale or replayed token decides and
    dispatches nothing. A goal effect's token decides through ``owner_decisions``
    (bu-dhloi1.305.3) when that path is live, and as before otherwise. The timer-wait envelope it
    passes as shown is the digest its presentation recorded, and only when the client echoed that
    same digest: an absent or different echo passes none, so the wait stays held (bu-dhloi1.305.2).
    """
    action_id = str(parsed_id)
    goal_decision: GoalEffectDecision | None = None
    if owner_delivery_token is not None and (edits or create_rule):
        raise HTTPException(status_code=403, detail="Card tokens decide the call as shown.")
    # Use a single connection + transaction for the read, optional edits update,
    # approve, and audit so that an edits UPDATE / approve transition cannot
    # persist while the audit append fails. AuditTableNotAvailableError is
    # intentionally NOT caught here — it propagates to the app-level handler,
    # which returns 503 {"error": "audit_unavailable"} (dashboard-audit-log
    # spec), rolling this transaction back.
    action_row = None

    async def decide(conn: Any) -> dict[str, Any]:
        nonlocal action_row
        external_binding: ExternalReviewBinding | None = None
        # The row lock makes the presented-digest check below atomic with the
        # status transition: the stored call cannot change in between.
        action_row = await conn.fetchrow(
            "SELECT tool_name, tool_args, goal_id, deduplication_key, evidence "
            "FROM pending_actions WHERE id = $1 FOR UPDATE",
            parsed_id,
        )
        if is_goal_effect(action_row) and edits:
            # bu-m1u7zy.6: the owner decides a goal effect as parked; an edit would
            # change the arguments the broker's effect digest commits to.
            raise HTTPException(status_code=409, detail=GOAL_EFFECT_REQUIRES_BROKER)

        # Before any redemption: a dashboard token binds the stored call, and this binds
        # that call to what the owner actually saw. An open-only call has no display.
        # An external MCP proposal is approvable only from its typed dashboard review,
        # re-read here under the row lock; a connector callback never decides one, since
        # no card ever showed it (REQ-dashboard-approvals-904).
        # Its call is decided as reviewed: an edit would execute arguments no review
        # showed, including provenance the importer refuses at park time.
        # An entity merge is decided only as its reviewed dashboard call (see helper).
        merge_row = _check_entity_merge_decision(
            action_row,
            edits=edits,
            displayed_call=displayed_call,
            require_displayed_call=require_displayed_call,
        )
        if is_external_proposal_row(action_row):
            if edits:
                raise HTTPException(status_code=409, detail=EXTERNAL_PROPOSAL_EDIT_REFUSAL)
            review = await read_external_proposal_review(conn, action_id=parsed_id, row=action_row)
            if review.displayed_call is None:
                raise HTTPException(
                    status_code=409,
                    detail=review.approve_unavailable_reason or APPROVAL_CALL_CHANGED_DETAIL,
                )
            if displayed_call is None:
                raise HTTPException(status_code=409, detail=EXTERNAL_PROPOSAL_REVIEW_REQUIRED)
            if displayed_call != review.displayed_call:
                raise HTTPException(status_code=409, detail=APPROVAL_CALL_CHANGED_DETAIL)
            # The owning write refuses an external proposal without this binding.
            external_binding = ExternalReviewBinding(
                action_id=parsed_id, args_digest=review.displayed_call.args_digest
            )
        elif require_displayed_call and not merge_row:
            preview = (
                dashboard_call_preview(action_row["tool_name"], action_row["tool_args"])
                if action_row is not None
                else None
            )
            if (
                displayed_call is None
                or preview is None
                or displayed_call.model_dump() != preview["displayed_call"]
            ):
                raise HTTPException(status_code=409, detail=APPROVAL_CALL_CHANGED_DETAIL)

        if owner_delivery_token is not None:
            if action_row is None:
                return {"error": f"Approval not found: {action_id}"}

            nonlocal goal_decision
            if routes_through_owner_decisions(owner_decisions, action_row):
                goal_decision = GoalEffectDecision(
                    owner_decisions,
                    action_row["goal_id"],
                    parsed_id,
                    OwnerContext(actor_id, owner_delivery_surface or "dashboard"),
                    # What the token's own card showed, counted only if the client rendered it too.
                    shown_envelope=_shown_envelope(
                        await owner_delivery.shown_envelope_of(conn, owner_delivery_token),
                        echoed_envelope,
                    ),
                )

            async def _approve(locked: Any, verb: str) -> dict[str, Any]:
                if goal_decision is not None:
                    return _goal_decision_placeholder(verb, "approve", parsed_id)
                outcome = await approvals_ops.approve_action(
                    locked,
                    action_id=action_id,
                    actor_id=actor_id,
                    promotion_eligible=promotion_eligible,
                    decision_memory_writer=None,
                    external_review=external_binding,
                )
                if verb != "approve" or "error" in outcome:
                    raise _OwnerDeliveryDecisionRefused(outcome)
                return outcome

            return await _redeem_owner_delivery(
                conn,
                parsed_id,
                action_row["tool_args"],
                token=owner_delivery_token,
                expected_action="approve",
                surface=owner_delivery_surface or "dashboard",
                decide=_approve,
                audit_actor=actor_id,
                audit_action="approval.approve",
                finalize=(
                    None
                    if goal_decision is None
                    else partial(_record_goal_decision, goal_decision, "approve")
                ),
            )

        if expected_tool_args is not None:
            if (
                edits
                or action_row is None
                or expected_tool_name not in {"calendar_respond", "calendar_create_event"}
                or action_row["tool_name"] != expected_tool_name
                or action_row["tool_args"] != expected_tool_args
            ):
                raise HTTPException(status_code=409, detail="response_approval_binding_changed")

        if edits and action_row is not None and action_row["tool_name"] == "calendar_respond":
            raise HTTPException(status_code=409, detail="response_command_is_immutable")

        # Keep the locked original call until the owning decision accepts the edit.
        original_tool_args: dict[str, Any] | None = None
        if edits and action_row is not None:
            raw_args = action_row["tool_args"]
            original_tool_args = (
                json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            )
            tool_args = {**original_tool_args, **edits}
            # Bind the sanitized dict directly (no json.dumps, no ::jsonb
            # cast) — asyncpg's registered jsonb codec already serializes
            # once; pre-serializing double-encodes (bu-cymc4/bu-bstqu).
            safe_tool_args = json.loads(json.dumps(tool_args, default=str))
            await conn.execute(
                "UPDATE pending_actions SET tool_args = $1 WHERE id = $2",
                safe_tool_args,
                parsed_id,
            )

        result = await approvals_ops.approve_action(
            conn,
            action_id=action_id,
            actor_id=actor_id,
            create_rule=create_rule,
            promotion_eligible=promotion_eligible,
            # A pool-backed writer uses a separate transaction. Defer it until
            # this approval, optional standing rule and audit have committed.
            decision_memory_writer=None,
            external_review=external_binding,
        )
        if "error" in result and original_tool_args is not None:
            # A refused decision may still commit its legitimate expiry transition.
            # Restore the exact prior call before releasing the same row lock;
            # neither a refusal nor its retry may alter an already-approved call.
            # Any restoration failure aborts this entire owning transaction.
            await conn.execute(
                "UPDATE pending_actions SET tool_args = $1 WHERE id = $2",
                original_tool_args,
                parsed_id,
            )
        if "error" not in result:
            edits_note = json.dumps(edits) if edits else None
            await audit_router.append(
                conn,
                _decision_audit_actor(actor_id),
                "approval.approve",
                target=action_id,
                note=edits_note,
                result="success",
            )

        return result

    result: dict[str, Any]
    async with target_pool.acquire() as conn:
        if create_rule and await is_external_proposal_action(conn, parsed_id):
            # Refused before any step-up is consumed or status changes: an outside
            # proposal never becomes a standing rule (REQ-module-approvals-010).
            raise HTTPException(status_code=409, detail=EXTERNAL_PROPOSAL_RULE_REFUSAL)
        if create_rule and await is_entity_merge_action(conn, parsed_id):
            # A standing rule would merge future pairs without their structural review.
            raise HTTPException(status_code=409, detail=ENTITY_MERGE_RULE_REFUSAL)
        if create_rule and await per_event_action_refusal(conn, action_id) is not None:
            # Same boundary for a per-event tool: nothing is consumed, nothing is approved.
            raise HTTPException(status_code=409, detail=RULE_REFUSED_ALWAYS_PER_EVENT)
        if create_rule:
            parameters = dict(
                action_id=action_id,
                edits=edits,
                displayed_call=displayed_call.model_dump(mode="json") if displayed_call else None,
            )
            result = await run_rule_write(
                conn, "approve_with_rule", parameters, decide, audit_owned=True
            )
        else:
            try:
                async with audit_transaction(conn):
                    result = await decide(conn)
            except _OwnerDeliveryDecisionRefused as refused:
                # The authority refused after the subject CAS: all of it rolled back.
                result = refused.result

    owner_delivery_outcome = result.pop("_owner_delivery", None)
    _raise_owner_delivery_refusal(result)
    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        error_msg = result["error"]
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail=error_msg)
        if "cannot transition" in error_msg.lower():
            raise HTTPException(status_code=409, detail=error_msg)
        raise HTTPException(status_code=400, detail=error_msg)
    result = await _after_goal_decision(
        goal_decision, owner_delivery_outcome, target_pool, parsed_id, result
    )

    created_rule = result.get("created_rule")
    if not is_receipt(result) and decision_memory_writer is not None and created_rule is not None:
        try:
            await decision_memory_writer.record_standing_rule(
                ApprovalRuleModel.from_dict(created_rule), active=True
            )
        except Exception:
            # Memory is descriptive and fail-open; a committed approval/rule
            # must not become a failed decision because its memory sink failed.
            logger.exception("Post-commit standing-rule memory writeback failed")

    dispatch_failure_code: str | None = None
    # A goal effect is decided here but run only by the capability broker. A replayed
    # card token answers with the current state and dispatches nothing.
    if (
        action_row is not None
        and not is_receipt(result)
        and not is_goal_effect(action_row)
        and owner_delivery_outcome != "duplicate"
    ):
        tool_name = action_row["tool_name"]
        raw_args = action_row["tool_args"]
        tool_args_for_dispatch = (
            json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
        )
        if edits:
            tool_args_for_dispatch.update(edits)

        dispatch_outcome = await _dispatch_approved_action_outcome(
            mcp_mgr,
            db_mgr,
            target_pool,
            action_id,
            tool_name,
            tool_args_for_dispatch,
            action_butler,
        )
        if dispatch_outcome.kind == "executed" and dispatch_outcome.action is not None:
            result = dispatch_outcome.action
        dispatch_failure_code = dispatch_outcome.failure_code

    result.setdefault("butler", action_butler)
    action_resp = ApprovalAction(
        **{k: result[k] for k in ApprovalAction.model_fields if k in result}
    )
    rejected = failure_from_execution_result(action_resp.execution_result)
    retryable_failure = failure_payload(dispatch_failure_code)
    if rejected is not None:
        action_resp.execution_failure = _failure_model(rejected, terminal=True)
    elif action_resp.status == "approved" and retryable_failure is not None:
        action_resp.execution_failure = _failure_model(retryable_failure)
    # Honest dispatch status: the action only ran if it reached 'executed'.
    # 'approved' means approved-but-not-yet-dispatched (e.g. no reachable daemon);
    # it stays retry-able. Surface this so the FE never claims success falsely.
    action_resp.dispatched = action_resp.status == "executed"
    if owner_delivery_outcome == "duplicate":
        return ApiResponse(data=action_resp)
    # Emit stream event: approved → executed if dispatch succeeded, else just approved
    _emit_kind = "executed" if action_resp.status == "executed" else "approved"
    emit_approvals_event(
        _emit_kind,
        action_id,
        butler=action_butler,
        tool_name=action_resp.tool_name,
        status=action_resp.status,
    )
    return ApiResponse(data=action_resp)


@router.post("/{action_id}/deny")
async def deny_approval(
    action_id: str,
    request: Annotated[ApprovalDenyRequest, _optional_body(ApprovalDenyRequest)],
    *,
    db_mgr: Db,
    callback_actor: str | None = Header(default=None, alias="X-Butlers-Decision-Actor"),
) -> ApiResponse[ApprovalAction]:
    """Deny (reject) a pending action — POST /api/approvals/{id}/deny {reason?: str}."""
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    actor_id = _decision_actor_id(callback_actor, callback_authenticated=False)

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    action_butler, target_pool = found
    return await deny_owning_action(
        parsed_id=parsed_id,
        actor_id=actor_id,
        reason=request.reason,
        action_butler=action_butler,
        target_pool=target_pool,
        db_mgr=db_mgr,
    )


async def deny_owning_action(
    *,
    parsed_id: UUID,
    actor_id: str,
    reason: str | None,
    action_butler: str,
    target_pool: Any,
    db_mgr: DatabaseManager,
    owner_delivery_token: str | None = None,
    owner_delivery_surface: owner_delivery.Surface | None = None,
    owner_decisions: Any = None,
) -> ApiResponse[ApprovalAction]:
    """Shared reject/audit/memory path; a card token redeems in the same transaction.

    A goal effect's token decides through ``owner_decisions`` when that path is live.
    """
    action_id = str(parsed_id)
    goal_decision: GoalEffectDecision | None = None
    decision_memory_writer = _decision_memory_writer_for(db_mgr, action_butler, target_pool)
    result: dict[str, Any]

    async def _reject(locked: Any, verb: str) -> dict[str, Any]:
        outcome = await approvals_ops.reject_action(
            locked, action_id=action_id, reason=reason, actor_id=actor_id
        )
        if verb != "reject" or "error" in outcome:
            raise _OwnerDeliveryDecisionRefused(outcome)
        return outcome

    # AuditTableNotAvailableError is intentionally NOT caught here — it
    # propagates to the app-level handler, which returns 503
    # {"error": "audit_unavailable"} (dashboard-audit-log spec), rolling the
    # deny transition back with it.
    try:
        async with target_pool.acquire() as conn, audit_transaction(conn):
            if owner_delivery_token is not None:
                locked_row = await conn.fetchrow(
                    "SELECT tool_args FROM pending_actions WHERE id = $1 FOR UPDATE", parsed_id
                )
                if locked_row is None:
                    result = {"error": f"Approval not found: {action_id}"}
                else:
                    decide_reject = _reject
                    if owner_decisions is not None and owner_decisions.live:
                        goal_id = await conn.fetchval(
                            "SELECT goal_id FROM pending_actions WHERE id = $1", parsed_id
                        )
                        if goal_id is not None:
                            goal_decision = GoalEffectDecision(
                                owner_decisions,
                                goal_id,
                                parsed_id,
                                OwnerContext(actor_id, owner_delivery_surface or "dashboard"),
                            )

                            async def decide_reject(locked: Any, verb: str) -> dict[str, Any]:
                                return _goal_decision_placeholder(verb, "reject", parsed_id)

                    result = await _redeem_owner_delivery(
                        conn,
                        parsed_id,
                        locked_row["tool_args"],
                        token=owner_delivery_token,
                        expected_action="reject",
                        surface=owner_delivery_surface or "dashboard",
                        decide=decide_reject,
                        audit_actor=actor_id,
                        audit_action="approval.deny",
                        audit_note=reason,
                        finalize=(
                            None
                            if goal_decision is None
                            else partial(_record_goal_decision, goal_decision, "reject")
                        ),
                    )
            else:
                result = await approvals_ops.reject_action(
                    conn,
                    action_id=action_id,
                    reason=reason,
                    actor_id=actor_id,
                )
                if "error" not in result:
                    await audit_router.append(
                        conn,
                        _decision_audit_actor(actor_id),
                        "approval.deny",
                        target=action_id,
                        note=reason,
                        result="success",
                    )
    except _OwnerDeliveryDecisionRefused as refused:
        result = refused.result

    owner_delivery_outcome = result.pop("_owner_delivery", None)
    _raise_owner_delivery_refusal(result)
    if "error" in result:
        if result["error"] == "dashboard_step_up_required":
            raise HTTPException(status_code=403, detail=result)
        error_msg = result["error"]
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=404, detail=error_msg)
        if "cannot transition" in error_msg.lower():
            raise HTTPException(status_code=409, detail=error_msg)
        raise HTTPException(status_code=400, detail=error_msg)

    result = await _after_goal_decision(
        goal_decision, owner_delivery_outcome, target_pool, parsed_id, result
    )
    duplicate = owner_delivery_outcome == "duplicate"
    # The audit transaction above is the state boundary. Write memory only
    # after it commits, otherwise an audit failure could leave a false tally.
    if decision_memory_writer is not None and not duplicate:
        await decision_memory_writer.record_terminal_decision(
            PendingAction.from_dict(result), "rejected"
        )

    result.setdefault("butler", action_butler)
    action = ApprovalAction(**{k: result[k] for k in ApprovalAction.model_fields if k in result})
    if duplicate:
        return ApiResponse(data=action)
    emit_approvals_event(
        "rejected",
        action_id,
        butler=action_butler,
        tool_name=action.tool_name,
        status="rejected",
        reason=reason,
    )
    return ApiResponse(data=action)


@router.post("/{action_id}/defer")
async def defer_approval(
    action_id: str,
    request: ApprovalDeferRequest = Body(...),
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalAction]:
    """Defer an approval and re-present it later — POST /api/approvals/{id}/defer {hours: int}.

    ``hours`` must be in [1, 168]. The card is sent again in that many hours, and
    ``expires_at`` moves to that time plus the action's original decision window, so the
    action stays ``pending`` and the new card can decide it. An action with no expiry keeps
    none.
    """
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    action_butler, target_pool = found

    # AuditTableNotAvailableError is intentionally NOT caught here — it
    # propagates to the app-level handler, which returns 503
    # {"error": "audit_unavailable"} (dashboard-audit-log spec), rolling the
    # expiry-extension UPDATE back with it.
    transition_error: str | None = None
    updated: PendingAction | None = None
    updated_delivery: ApprovalDeliveryTruth | None = None
    async with target_pool.acquire() as conn, audit_transaction(conn):
        transition = await defer_pending_action(
            conn,
            action_id=parsed_id,
            hours=request.hours,
            actor=_ACTOR_DASHBOARD,
            _already_in_transaction=True,
        )
        if transition.action is None:
            transition_error = f"Approval not found: {action_id}"
        elif transition.expired_instead:
            transition_error = f"Action {action_id} expired and cannot be deferred"
        elif transition.delivery_missing:
            transition_error = "Approval delivery intent is unavailable for defer"
        elif not transition.changed:
            transition_error = (
                f"Cannot defer action with status '{transition.action.status.value}'; "
                "only 'pending' actions can be deferred"
            )
        else:
            updated = transition.action
            await audit_router.append(
                conn,
                _ACTOR_DASHBOARD,
                "approval.defer",
                target=action_id,
                note=str(request.hours),
                result="success",
            )
            projected = await _fetch_actions_with_delivery(
                conn,
                "WHERE pa.id = $1",
                parsed_id,
                one=True,
            )
            if projected is not None:
                updated_delivery = _delivery_truth(projected, updated)

    emit_lifecycle_success(transition.success_observation)

    if transition_error is not None:
        if "not found" in transition_error.lower():
            raise HTTPException(status_code=404, detail=transition_error)
        raise HTTPException(status_code=409, detail=transition_error)

    if updated is None:
        raise HTTPException(status_code=500, detail="Failed to defer approval")

    pa = updated
    tc = await _resolve_target_contact(db_mgr, pa)
    emit_approvals_event(
        "deferred",
        action_id,
        butler=action_butler,
        tool_name=pa.tool_name,
        status="pending",
        hours=request.hours,
        new_expires_at=pa.expires_at.isoformat() if pa.expires_at else None,
    )
    return ApiResponse(data=_pending_action_to_api(pa, action_butler, tc, updated_delivery))


@router.post("/{action_id}/retry")
async def retry_approval(
    action_id: str,
    *,
    db_mgr: Db,
    mcp_mgr: MCPClientManager = Depends(get_mcp_manager),
) -> ApiResponse[ApprovalAction]:
    """Retry dispatch for an approved-but-un-run action — POST /api/approvals/{id}/retry.

    Dispatch-language mirror of ``/actions/{id}/retry`` for the Approvals/Dispatch
    page. Only actions stuck in ``approved`` (approved by a human but never
    dispatched, e.g. no reachable butler daemon at approve time) can be retried.
    The response carries the honest ``dispatched`` flag so the FE can tell
    whether the retry actually ran the action.
    """
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    action_butler, target_pool = found

    async with target_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)

    if row is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    if is_goal_effect(row):
        raise HTTPException(status_code=409, detail=GOAL_EFFECT_REQUIRES_BROKER)

    status = row["status"]
    if status != "approved":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot retry action with status '{status}'; "
                "only 'approved' actions can be retried"
            ),
        )

    if row.get("execution_result") is not None:
        raise HTTPException(status_code=409, detail="Action already has an execution result")

    tool_name = row["tool_name"]
    raw_args = row["tool_args"]
    tool_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)

    dispatch_outcome = await _dispatch_approved_action_outcome(
        mcp_mgr, db_mgr, target_pool, action_id, tool_name, tool_args, action_butler
    )

    if dispatch_outcome.kind != "executed":
        _raise_retry_dispatch_failure(dispatch_outcome)

    # Re-read the row to get the final state after execution.
    async with target_pool.acquire() as conn:
        updated_row = await conn.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
    pa = PendingAction.from_row(updated_row or row)
    tc = await _resolve_target_contact(db_mgr, pa)
    action_resp = _pending_action_to_api(pa, action_butler, tc)
    action_resp.dispatched = action_resp.status == "executed"
    emit_approvals_event(
        "executed" if action_resp.status == "executed" else "approved",
        action_id,
        butler=action_butler,
        tool_name=action_resp.tool_name,
        status=action_resp.status,
    )
    return ApiResponse(data=action_resp)


@router.post("/{action_id}/abandon")
async def abandon_approval(
    action_id: str,
    request: ApprovalAbandonRequest,
    *,
    db_mgr: Db,
) -> ApiResponse[ApprovalAction]:
    """Durably abandon one approved, unexecuted action from the dashboard only."""
    try:
        parsed_id = UUID(action_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid action_id: {action_id}") from exc

    found = await _find_action_pool(db_mgr, parsed_id)
    if found is None:
        raise HTTPException(status_code=404, detail=f"Approval not found: {action_id}")
    action_butler, target_pool = found

    async with target_pool.acquire() as conn, audit_transaction(conn):
        result = await approvals_ops.abandon_approved_action(
            conn, action_id=action_id, reason=request.reason, actor_id="dashboard:rest-api"
        )
        if "error" not in result:
            await audit_router.append(
                conn,
                _ACTOR_DASHBOARD,
                "approval.abandon",
                target=action_id,
                note=request.reason.strip(),
                result="success",
            )

    if "error" in result:
        detail = str(result["error"])
        if "not found" in detail.lower():
            raise HTTPException(status_code=404, detail=detail)
        if "blank" in detail.lower():
            raise HTTPException(status_code=422, detail=detail)
        raise HTTPException(status_code=409, detail=detail)

    result.setdefault("butler", action_butler)
    action = ApprovalAction(**{k: result[k] for k in ApprovalAction.model_fields if k in result})
    emit_approvals_event(
        "abandoned",
        action_id,
        butler=action_butler,
        tool_name=action.tool_name,
        status=action.status,
        reason=request.reason.strip(),
    )
    return ApiResponse(data=action)
