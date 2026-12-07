"""Approvals module — MCP tools for managing the pending action approval queue.

Provides seventeen tools:
- list_pending_actions: list actions with optional status filter
- show_pending_action: show full details for a single action
- approve_action: approve a pending action and dispatch it when an executor is available
- dispatch_approved_action: dispatch an eligible approved action without re-entering its gate
- reject_action: reject with optional reason
- pending_action_count: count of pending actions
- expire_stale_actions: mark expired actions past their expires_at
- create_approval_rule: create a new standing approval rule
- create_rule_from_action: create a rule from a pending action with smart defaults
- list_approval_rules: list standing approval rules
- show_approval_rule: show full rule details with use_count
- revoke_approval_rule: deactivate a standing approval rule
- suggest_rule_constraints: preview suggested constraints for a pending action
- list_executed_actions: query executed actions for audit review
- list_promotion_suggestions: list autonomy promotion/demotion suggestions
- confirm_promotion_suggestion: confirm a suggestion (creates rule or revokes rule)
- dismiss_promotion_suggestion: dismiss a suggestion with optional reason
"""

from __future__ import annotations

import copy
import html
import json
import logging
import uuid
from collections.abc import Callable, Collection, Coroutine, Mapping
from datetime import UTC, datetime
from typing import Any

from fastmcp.server.dependencies import AccessToken, get_access_token
from pydantic import BaseModel, ConfigDict

from butlers.config import ApprovalConfig, ApprovalRiskTier
from butlers.modules.approvals.autonomy_suggestions import (
    confirm_suggestion as _confirm_suggestion,
)
from butlers.modules.approvals.autonomy_suggestions import (
    dismiss_suggestion as _dismiss_suggestion,
)
from butlers.modules.approvals.autonomy_suggestions import (
    list_suggestions as _list_suggestions,
)
from butlers.modules.approvals.autonomy_suggestions import (
    supersede_matching_suggestions as _supersede_matching_suggestions,
)
from butlers.modules.approvals.autonomy_tracker import (
    check_promotion_threshold as _check_promotion_threshold,
)
from butlers.modules.approvals.autonomy_tracker import (
    compute_fingerprint as _compute_fingerprint,
)
from butlers.modules.approvals.autonomy_tracker import (
    counts_toward_promotion as _counts_toward_promotion,
)
from butlers.modules.approvals.autonomy_tracker import (
    record_approval as _record_approval,
)
from butlers.modules.approvals.autonomy_tracker import (
    update_velocity as _update_velocity,
)
from butlers.modules.approvals.decision_memory import DecisionMemoryWriter
from butlers.modules.approvals.delivery_lifecycle import transition_pending_action
from butlers.modules.approvals.events import ApprovalEventType, record_approval_event
from butlers.modules.approvals.executor import _approval_write_transaction, execute_approved_action
from butlers.modules.approvals.executor import (
    list_executed_actions as _list_executed_actions_query,
)
from butlers.modules.approvals.external_proposals import (
    EXTERNAL_PROPOSAL_REVIEW_ONLY,
    EXTERNAL_PROPOSAL_RULE_REFUSAL,
    is_external_proposal_action,
    is_external_proposal_key,
)
from butlers.modules.approvals.goal_fence import (
    GOAL_EFFECT_REQUIRES_BROKER,
    goal_effect_refusal,
    is_goal_effect,
)
from butlers.modules.approvals.models import ActionStatus, ApprovalRule, PendingAction
from butlers.modules.approvals.per_event import per_event_action_refusal, per_event_rule_refusal
from butlers.modules.approvals.rules import has_narrow_constraints, validate_rule_constraints
from butlers.modules.approvals.sensitivity import suggest_constraints
from butlers.modules.approvals.stepup import (
    descriptive_savepoint,
    is_deferred,
    is_receipt,
    remember_rule,
    run_rule_write,
)
from butlers.modules.base import Module, ToolGroupMixin, ToolMeta, tool_registrar

logger = logging.getLogger(__name__)
_HIGH_RISK_TIERS: frozenset[ApprovalRiskTier] = frozenset(
    {ApprovalRiskTier.HIGH, ApprovalRiskTier.CRITICAL}
)

# Valid status transitions: source -> set of valid targets
_VALID_TRANSITIONS: dict[ActionStatus, set[ActionStatus]] = {
    ActionStatus.PENDING: {ActionStatus.APPROVED, ActionStatus.REJECTED, ActionStatus.EXPIRED},
    ActionStatus.APPROVED: {ActionStatus.EXECUTED, ActionStatus.ABANDONED},
    ActionStatus.REJECTED: set(),
    ActionStatus.EXPIRED: set(),
    ActionStatus.EXECUTED: set(),
    ActionStatus.ABANDONED: set(),
}


class InvalidTransitionError(Exception):
    """Raised when an invalid status transition is attempted."""


def validate_transition(current: ActionStatus, target: ActionStatus) -> None:
    """Validate that a status transition is allowed.

    Raises InvalidTransitionError if the transition is not in the valid set.
    """
    valid = _VALID_TRANSITIONS.get(current, set())
    if target not in valid:
        raise InvalidTransitionError(
            f"Cannot transition from '{current.value}' to '{target.value}'"
        )


class ApprovalsConfig(ToolGroupMixin, BaseModel):
    """Configuration for the Approvals module.

    Tool groups
    -----------
    actions    : list_pending_actions, show_pending_action, approve_action,
                 reject_action, pending_action_count, expire_stale_actions,
                 list_executed_actions
    rules      : create_approval_rule, create_rule_from_action,
                 list_approval_rules, show_approval_rule,
                 revoke_approval_rule, suggest_rule_constraints
    promotions : list_promotion_suggestions, confirm_promotion_suggestion,
                 dismiss_promotion_suggestion

    Extra fields (default_expiry_hours, default_risk_tier, gated_tools, domain_producers) are
    consumed by the daemon's approval-gate wiring via parse_approval_config()
    and are intentionally ignored here.
    """

    model_config = ConfigDict(extra="ignore")

    default_limit: int = 50
    # Progressive autonomy ladder config
    promotion_threshold: int = 5
    velocity_window: int = 10
    suggestion_cooldown_days: int = 30


# Type alias for tool executor callbacks
ToolExecutor = Callable[[str, dict[str, Any]], Coroutine[Any, Any, dict[str, Any]]]
ActorContext = Mapping[str, Any]

_HUMAN_ACTOR_ERROR_CODE = "human_actor_required"
_HUMAN_ACTOR_TYPES = frozenset({"human", "user"})


def _normalize_actor_field(value: Any) -> str | None:
    """Normalize actor field values into stripped strings when present."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _human_actor_error(
    operation: str,
    actor: ActorContext | None,
    reason: str,
) -> dict[str, Any]:
    """Return a stable structured error for denied decision operations."""
    actor_type_raw = actor.get("type") if actor is not None else None
    actor_id_raw = actor.get("id") if actor is not None else None
    authenticated = bool(actor.get("authenticated")) if actor is not None else False

    return {
        "error": reason,
        "error_code": _HUMAN_ACTOR_ERROR_CODE,
        "operation": operation,
        "actor_type": _normalize_actor_field(actor_type_raw),
        "actor_id": _normalize_actor_field(actor_id_raw),
        "authenticated": authenticated,
    }


def _require_authenticated_human_actor(
    operation: str,
    actor: ActorContext | None,
) -> str | dict[str, Any]:
    """Validate a decision actor context and return actor_id when allowed."""
    if actor is None:
        return _human_actor_error(
            operation=operation,
            actor=actor,
            reason="Authenticated human actor context is required.",
        )

    actor_type = _normalize_actor_field(actor.get("type"))
    actor_id = _normalize_actor_field(actor.get("id"))
    authenticated = actor.get("authenticated") is True

    if actor_type not in _HUMAN_ACTOR_TYPES:
        return _human_actor_error(
            operation=operation,
            actor=actor,
            reason="Decision action denied: actor must be human.",
        )

    if not authenticated:
        return _human_actor_error(
            operation=operation,
            actor=actor,
            reason="Decision action denied: actor must be authenticated.",
        )

    if actor_id is None:
        return _human_actor_error(
            operation=operation,
            actor=actor,
            reason="Decision action denied: actor id is required.",
        )

    return actor_id


def _format_manual_decider(actor_id: str, reason: str | None = None) -> str:
    """Build decided_by audit text for manual human decisions."""
    decided_by = f"human:{actor_id}"
    if reason:
        decided_by = f"{decided_by} (reason: {reason})"
    return decided_by


def _actor_from_access_token(access_token: AccessToken | None) -> ActorContext | None:
    """Build actor context from FastMCP access token, if present."""
    if access_token is None:
        return None

    claims = access_token.claims if isinstance(access_token.claims, Mapping) else {}
    resource_owner = _normalize_actor_field(access_token.resource_owner)
    actor_id = (
        resource_owner
        or _normalize_actor_field(claims.get("sub"))
        or _normalize_actor_field(access_token.client_id)
    )
    actor_type = _normalize_actor_field(
        claims.get("actor_type") or claims.get("subject_type") or claims.get("type")
    )

    if actor_type is None and resource_owner is not None:
        actor_type = "human"

    return {
        "type": actor_type,
        "id": actor_id,
        "authenticated": True,
    }


class ApprovalsModule(Module):
    """Approvals module providing human-in-the-loop tool approval MCP tools.

    All tools operate on the butler's own DB via the ``db`` connection pool
    passed during ``register_tools()``.
    """

    def __init__(self) -> None:
        self._config: ApprovalsConfig = ApprovalsConfig()
        self._db: Any = None
        self._butler_name: str | None = None
        self._tool_executor: ToolExecutor | None = None
        self._approval_policy: ApprovalConfig | None = None
        self._tool_metadata: dict[str, ToolMeta] = {}
        self._decision_memory_writer: DecisionMemoryWriter | None = None
        self._hook_pool: Any = None
        self._hook_runtime: Any = None

    def approval_delivery_worker_components(self) -> tuple[Any, Any]:
        """Return the schema-local repository and transient renderer.

        Core owns the task lifecycle.  The module exposes only delivery-state
        capabilities and never hands the worker its decision or executor APIs.
        """
        if self._hook_pool is None:
            raise RuntimeError("Approvals module is not started")
        from butlers.modules.approvals.delivery_recovery import (
            ApprovalDeliveryRenderer,
            ApprovalDeliveryRepository,
        )

        return ApprovalDeliveryRepository(self._hook_pool), ApprovalDeliveryRenderer()

    async def approval_delivery_worker_enabled(self) -> bool:
        """Return the server-held worker flag, defaulting closed on invalid state."""
        if self._hook_pool is None:
            return False
        from butlers.modules.approvals.rollout import read_approval_delivery_rollout

        async with self._hook_pool.acquire() as connection:
            rollout = await read_approval_delivery_rollout(connection)
        return rollout.worker_enabled

    name = "approvals"

    @property
    def config_schema(self) -> type[BaseModel]:
        return ApprovalsConfig

    def migration_revisions(self) -> str | None:
        return "approvals"

    def set_tool_executor(self, executor: ToolExecutor) -> None:
        """Set the owning-daemon callback used to execute the original tool.

        The executor receives (tool_name, tool_args) and returns a result dict.
        The daemon wires it for all active approval queues, including queues
        with no automatic gate wrappers. Without it, approval is still durable
        but remains `approved` until an owning dispatch path is available.
        """
        self._tool_executor = executor

    def _resolve_executable_tool_name(self, tool_name: str) -> str:
        """Resolve any daemon-declared legacy approval alias for ``tool_name``."""
        resolver = getattr(self._tool_executor, "resolve_tool_name", None)
        if callable(resolver):
            resolved = resolver(tool_name)
            if isinstance(resolved, str) and resolved:
                return resolved
        return tool_name

    async def execute_approved_card(
        self, action_id: uuid.UUID, *, tool_names: Collection[str]
    ) -> bool:
        """Re-run one card the owner already approved and that has not yet executed.

        The same executor path as Retry: it takes the per-action lock and the row lock, refuses
        anything not still ``approved``, and runs the card's stored call unchanged. Returns whether
        a run was attempted. The caller names the tools it owns and a card for any other tool is
        refused, so a module can only re-run its own approved cards.
        Used by a module to re-run a step it deferred, never to approve.
        """
        if self._tool_executor is None:
            return False
        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", action_id)
        if row is None:
            return False
        action = PendingAction.from_row(row)
        if action.tool_name not in tool_names:
            return False
        if action.status != ActionStatus.APPROVED or action.execution_result is not None:
            return False
        if is_goal_effect(row):
            return False
        _exec = self._tool_executor
        _tname = action.tool_name

        async def _tool_fn(**kwargs: Any) -> dict[str, Any]:
            return await _exec(_tname, kwargs)

        execution = await execute_approved_action(
            pool=self._db,
            action_id=action_id,
            tool_name=action.tool_name,
            tool_args=action.tool_args,
            tool_fn=_tool_fn,
            decision_memory_writer=self._decision_memory_writer,
            origin_butler=self._butler_name,
            capability_name=self._resolve_executable_tool_name(action.tool_name),
        )
        if isinstance(getattr(execution, "code", None), str):
            return False
        return True

    def set_approval_policy(self, policy: ApprovalConfig | None) -> None:
        """Set parsed approval policy metadata used for rule safety enforcement."""
        self._approval_policy = policy

    def set_tool_metadata(self, tool_metadata: dict[str, ToolMeta]) -> None:
        """Set daemon-collected ToolMeta used for v2 approval fingerprints."""
        self._tool_metadata = dict(tool_metadata)

    def get_decision_memory_writer(self) -> DecisionMemoryWriter | None:
        """Return the owning-memory writeback hook, if this butler has memory."""
        return self._decision_memory_writer

    def on_all_modules_ready(self, module_map: dict[str, Module]) -> None:
        """Bind deterministic writeback only when the owning memory module exists."""
        memory_module = module_map.get("memory")
        if memory_module is None or self._db is None or self._butler_name is None:
            return

        memory_pool_provider = getattr(memory_module, "_get_pool", None)
        embedding_engine_provider = getattr(memory_module, "_get_embedding_engine", None)
        if not callable(memory_pool_provider) or not callable(embedding_engine_provider):
            return

        self._decision_memory_writer = DecisionMemoryWriter(
            butler_name=self._butler_name,
            memory_pool_provider=memory_pool_provider,
            resolution_pool_provider=lambda: self._db.pool,
            embedding_engine_provider=embedding_engine_provider,
            tool_meta_provider=lambda tool_name: self._tool_metadata.get(tool_name),
        )

    def _risk_tier_for_tool(self, tool_name: str) -> ApprovalRiskTier:
        """Resolve effective risk tier for a tool."""
        if self._approval_policy is None:
            return ApprovalRiskTier.MEDIUM
        return self._approval_policy.get_effective_risk_tier(tool_name)

    @staticmethod
    def _has_narrow_constraints(arg_constraints: dict[str, Any]) -> bool:
        """Return whether any constraint is exact/pattern (or legacy exact)."""
        return has_narrow_constraints(arg_constraints)

    def _validate_rule_constraints(
        self,
        *,
        tool_name: str,
        arg_constraints: dict[str, Any],
        expires_at: datetime | None,
        max_uses: int | None,
    ) -> str | None:
        """Validate rule safety constraints against configured risk tier."""
        return validate_rule_constraints(
            tool_name=tool_name,
            risk_tier=self._risk_tier_for_tool(tool_name),
            arg_constraints=arg_constraints,
            expires_at=expires_at,
            max_uses=max_uses,
        )

    async def register_tools(self, mcp: Any, config: Any, db: Any, butler_name: str) -> None:
        """Register all 17 approval MCP tools (8 queue + 6 rules + 3 suggestion tools)."""
        self._config = (
            config if isinstance(config, ApprovalsConfig) else ApprovalsConfig(**(config or {}))
        )
        self._db = db
        self._butler_name = butler_name
        module = self  # capture for closures

        _tool = tool_registrar(mcp, self._config)

        # --- Approval queue tools (8) ---

        @_tool("actions")
        async def list_pending_actions(
            status: str | None = None, limit: int | None = None
        ) -> list[dict]:
            """List pending actions with optional status filter and limit."""
            return await module._list_pending_actions(status=status, limit=limit)

        @_tool("actions")
        async def show_pending_action(action_id: str) -> dict:
            """Show full details for a single pending action."""
            return await module._show_pending_action(action_id)

        @_tool("actions")
        async def approve_action(
            action_id: str,
            create_rule: bool = False,
        ) -> dict:
            """Approve a pending action and execute it when an executor is available."""
            return await module._approve_action(
                action_id,
                create_rule=create_rule,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("actions")
        async def dispatch_approved_action(action_id: str) -> dict:
            """Execute an already-approved action via its original (un-gated) tool.

            For the dashboard dispatch path. The action must already be in
            'approved' state (a human or standing rule approved it). This runs
            the original tool function in-process so the call does NOT re-enter
            the approval gate — re-dispatching the gate-wrapped tool would
            silently re-park the action instead of executing it. Idempotent:
            replays the stored result if the action is already 'executed'.
            """
            return await module._dispatch_approved_action_by_id(action_id)

        @_tool("actions")
        async def reject_action(
            action_id: str,
            reason: str | None = None,
        ) -> dict:
            """Reject a pending action with optional reason."""
            return await module._reject_action(
                action_id,
                reason=reason,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("actions")
        async def pending_action_count() -> dict:
            """Return count of pending actions."""
            return await module._pending_action_count()

        @_tool("actions")
        async def expire_stale_actions() -> dict:
            """Mark expired actions that are past their expires_at."""
            return await module._expire_stale_actions()

        @_tool("actions")
        async def list_executed_actions(
            tool_name: str | None = None,
            rule_id: str | None = None,
            since: str | None = None,
            limit: int | None = None,
        ) -> list[dict]:
            """List executed actions for audit review with optional filters."""
            return await module._list_executed_actions_tool(
                tool_name=tool_name, rule_id=rule_id, since=since, limit=limit
            )

        # --- Standing approval rules CRUD tools (6) ---

        @_tool("rules")
        async def create_approval_rule(
            tool_name: str,
            arg_constraints: dict,
            description: str,
            expires_at: str | None = None,
            max_uses: int | None = None,
        ) -> dict:
            """Create a new standing approval rule for auto-approving tool invocations."""
            return await module._create_approval_rule(
                tool_name=tool_name,
                arg_constraints=arg_constraints,
                description=description,
                expires_at=expires_at,
                max_uses=max_uses,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("rules")
        async def create_rule_from_action(
            action_id: str,
            constraint_overrides: dict | None = None,
        ) -> dict:
            """Create a standing rule from a pending action with smart constraint defaults."""
            return await module._create_rule_from_action(
                action_id=action_id,
                constraint_overrides=constraint_overrides,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("rules")
        async def list_approval_rules(
            tool_name: str | None = None,
            active_only: bool = True,
        ) -> list[dict]:
            """List standing approval rules with optional filters."""
            return await module._list_approval_rules(
                tool_name=tool_name,
                active_only=active_only,
            )

        @_tool("rules")
        async def show_approval_rule(rule_id: str) -> dict:
            """Show full details for a single standing approval rule."""
            return await module._show_approval_rule(rule_id)

        @_tool("rules")
        async def revoke_approval_rule(rule_id: str) -> dict:
            """Revoke (deactivate) a standing approval rule."""
            return await module._revoke_approval_rule(
                rule_id,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("rules")
        async def suggest_rule_constraints(action_id: str) -> dict:
            """Preview suggested constraints for creating a rule from a pending action."""
            return await module._suggest_rule_constraints(action_id)

        # --- Autonomy suggestion tools (3) ---

        @_tool("promotions")
        async def list_promotion_suggestions(
            status: str | None = "pending",
            suggestion_type: str | None = None,
            limit: int | None = None,
        ) -> list[dict]:
            """List autonomy promotion/demotion suggestions with optional filters."""
            return await module._list_promotion_suggestions(
                status=status,
                suggestion_type=suggestion_type,
                limit=limit,
            )

        @_tool("promotions")
        async def confirm_promotion_suggestion(suggestion_id: str) -> dict:
            """Confirm a pending promotion suggestion (creates rule) or demotion (revokes rule)."""
            return await module._confirm_promotion_suggestion(
                suggestion_id=suggestion_id,
                actor=_actor_from_access_token(get_access_token()),
            )

        @_tool("promotions")
        async def dismiss_promotion_suggestion(
            suggestion_id: str,
            reason: str | None = None,
        ) -> dict:
            """Dismiss a pending promotion or demotion suggestion with optional reason."""
            return await module._dismiss_promotion_suggestion(
                suggestion_id=suggestion_id,
                reason=reason,
                actor=_actor_from_access_token(get_access_token()),
            )

    async def on_startup(
        self, config: Any, db: Any, credential_store: Any = None, blob_store: Any = None
    ) -> None:
        """Initialize config and store db reference."""
        self._config = (
            config if isinstance(config, ApprovalsConfig) else ApprovalsConfig(**(config or {}))
        )
        self._db = db

        # Register the recipient-guard and park hooks so core_tools can call
        # them without importing the approvals module directly (dependency
        # inversion; core_tools.* must never import modules.*, enforced by
        # tests/contracts/test_dependency_direction.py). The email guard keeps
        # non-owner context-conflict handling; every channel uses the same
        # unique-owner authorization rule. The channel-general guard gates
        # telegram (and any other channel); the
        # park hook is the single choke point every PENDING park path routes
        # through (bu-mda0r).
        from butlers.core.approvals_hooks import (
            register_approval_hooks,
            unregister_approval_hooks,
        )
        from butlers.modules.approvals.email_guard import (
            check_email_recipient,
            check_recipient,
        )
        from butlers.modules.approvals.execution_context import get_approval_execution_context
        from butlers.modules.approvals.park import park_pending_action

        def approved_execution_matches(*, tool_name: str, tool_args: dict[str, Any]) -> bool:
            return (
                get_approval_execution_context(tool_name=tool_name, tool_args=tool_args) is not None
            )

        hook_pool = getattr(db, "pool", None)
        if hook_pool is None:
            hook_pool = db
        if self._hook_pool is not None and self._hook_runtime is not None:
            unregister_approval_hooks(self._hook_pool, self._hook_runtime)
        self._hook_pool = hook_pool
        self._hook_runtime = register_approval_hooks(
            hook_pool,
            email_guard=check_email_recipient,
            recipient_guard=check_recipient,
            park_pending_action=park_pending_action,
            approved_execution_matches=approved_execution_matches,
        )

    async def on_shutdown(self) -> None:
        """Release this butler pool's dependency-inversion hooks."""
        if self._hook_pool is None or self._hook_runtime is None:
            return

        from butlers.core.approvals_hooks import unregister_approval_hooks

        unregister_approval_hooks(self._hook_pool, self._hook_runtime)
        self._hook_pool = None
        self._hook_runtime = None

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    async def _list_pending_actions(
        self, status: str | None = None, limit: int | None = None
    ) -> list[dict]:
        """List pending actions with optional filters."""
        effective_limit = limit if limit is not None else self._config.default_limit

        if status is not None:
            # Validate the status value
            try:
                ActionStatus(status)
            except ValueError:
                return [{"error": f"Invalid status: {status}"}]

            query = (
                "SELECT pa.*, ape.outcome AS push_outcome FROM pending_actions pa "
                "LEFT JOIN approval_push_emissions ape ON ape.action_id = pa.id "
                "WHERE pa.status = $1 "
                "ORDER BY pa.requested_at DESC LIMIT $2"
            )
            rows = await self._db.fetch(query, status, effective_limit)
        else:
            query = (
                "SELECT pa.*, ape.outcome AS push_outcome FROM pending_actions pa "
                "LEFT JOIN approval_push_emissions ape ON ape.action_id = pa.id "
                "ORDER BY pa.requested_at DESC LIMIT $1"
            )
            rows = await self._db.fetch(query, effective_limit)

        return [PendingAction.from_row(row).to_dict() for row in rows]

    async def _show_pending_action(self, action_id: str) -> dict:
        """Show full details for a single pending action."""
        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow(
            "SELECT pa.*, ape.outcome AS push_outcome FROM pending_actions pa "
            "LEFT JOIN approval_push_emissions ape ON ape.action_id = pa.id "
            "WHERE pa.id = $1",
            parsed_id,
        )
        if row is None:
            return {"error": f"Action not found: {action_id}"}

        return PendingAction.from_row(row).to_dict()

    async def _dispatch_approved_action_by_id(self, action_id: str) -> dict:
        """Execute an already-approved action via the original (un-gated) tool.

        The human approval (or standing rule) already transitioned the action to
        'approved'. This runs the original tool function in-process via the wired
        tool executor — NOT the gate-wrapped MCP surface, which would re-park the
        action — and marks it 'executed'. Idempotent: replays the stored result
        when the action is already 'executed'.

        Returns the final pending-action dict, or ``{"error": ...}``.
        """
        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Action not found: {action_id}"}
        if is_goal_effect(row):
            return goal_effect_refusal(action_id)

        action = PendingAction.from_row(row)
        # Executed actions are pure replays. Do this before checking for an
        # executor so a restarted daemon can still return the persisted result
        # without ever re-running an irreversible tool such as entity merge.
        if action.status == ActionStatus.EXECUTED:
            return action.to_dict()

        if action.status != ActionStatus.APPROVED:
            return {
                "error": (
                    f"Action {action_id} is not executable from status "
                    f"'{action.status.value}' (expected 'approved')"
                )
            }

        # The recovery seam is deliberately narrow: only approved actions with
        # no persisted result may be dispatched. A non-null result is evidence
        # of a prior terminal attempt and must be resolved explicitly rather
        # than replaying an irreversible side effect.
        if action.execution_result is not None:
            return {
                "error": (
                    f"Action {action_id} already has an execution result and "
                    "is not eligible for dispatch recovery"
                )
            }

        if self._tool_executor is None:
            return {
                "error": (
                    "No tool executor wired on this butler; cannot dispatch "
                    f"approved action {action_id}"
                )
            }

        _exec = self._tool_executor
        _tname = action.tool_name

        async def _tool_fn(**kwargs: Any) -> dict[str, Any]:
            return await _exec(_tname, kwargs)

        execution = await execute_approved_action(
            pool=self._db,
            action_id=parsed_id,
            tool_name=action.tool_name,
            tool_args=action.tool_args,
            tool_fn=_tool_fn,
            decision_memory_writer=self._decision_memory_writer,
            origin_butler=self._butler_name,
            capability_name=self._resolve_executable_tool_name(action.tool_name),
        )
        if not execution.success:
            failed: dict[str, Any] = {
                "error": (
                    execution.error or f"Approved action {action_id} did not complete execution"
                )
            }
            if execution.code:
                failed["error_code"] = execution.code
            if execution.failure_code:
                failed["failure_code"] = execution.failure_code
            return failed

        final_row = await self._db.fetchrow(
            "SELECT * FROM pending_actions WHERE id = $1", parsed_id
        )
        if final_row is None:
            return {"error": f"Action not found: {action_id}"}
        return PendingAction.from_row(final_row).to_dict()

    async def _rule_write(self, kind: str, parameters: dict, write_name: str, actor=None) -> dict:
        """Borrow one connection without mutating the shared module instance."""
        actor_result = _require_authenticated_human_actor(
            write_name.removeprefix("_").removesuffix("_write"), actor
        )
        if isinstance(actor_result, dict):
            return actor_result

        async def write(connection):
            borrowed = copy.copy(self)
            borrowed._db = connection
            borrowed._decision_memory_writer = None
            borrowed._tool_executor = None
            result = await getattr(borrowed, write_name)(**parameters, actor=actor)
            # A combined action/rule refusal cannot leave a partial approval.
            if result.get("created_rule_error"):
                return {"error": result["created_rule_error"]}
            return result

        result = await run_rule_write(self._db, kind, parameters, write)
        await remember_rule(self._decision_memory_writer, result)
        return result

    async def _create_approval_rule(
        self,
        tool_name: str,
        arg_constraints: dict,
        description: str,
        expires_at: str | None = None,
        max_uses: int | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        refusal = per_event_rule_refusal(tool_name, self._tool_metadata)
        if refusal is not None:
            return refusal  # a per-event tool never gets a rule; before any step-up
        return await self._rule_write(
            "create",
            dict(
                tool_name=tool_name,
                arg_constraints=arg_constraints,
                description=description,
                expires_at=expires_at,
                max_uses=max_uses,
            ),
            "_create_approval_rule_write",
            actor,
        )

    async def _create_rule_from_action(
        self,
        action_id: str,
        constraint_overrides: dict | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        refusal = await self._external_rule_refusal(action_id)
        if refusal is None:
            refusal = await per_event_action_refusal(self._db, action_id, self._tool_metadata)
        if refusal is not None:
            return refusal
        return await self._rule_write(
            "from_action",
            dict(action_id=action_id, constraint_overrides=constraint_overrides),
            "_create_rule_from_action_write",
            actor,
        )

    async def _external_rule_refusal(self, action_id: str) -> dict | None:
        """An external MCP proposal never becomes a standing rule."""
        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return None  # the owning write reports the malformed id
        if await is_external_proposal_action(self._db, parsed_id):
            return {"error": EXTERNAL_PROPOSAL_RULE_REFUSAL}
        return None

    async def _approve_action(
        self,
        action_id: str,
        create_rule: bool = False,
        actor: ActorContext | None = None,
    ) -> dict:
        if not create_rule:
            return await self._approve_action_write(action_id, False, actor)
        # Refused before any step-up or status change (REQ-module-approvals-010).
        refusal = await self._external_rule_refusal(action_id)
        if refusal is None:
            refusal = await per_event_action_refusal(self._db, action_id, self._tool_metadata)
        if refusal is not None:
            return refusal
        result = await self._rule_write(
            "approve_with_rule",
            dict(action_id=action_id, create_rule=True),
            "_approve_action_write",
            actor,
        )
        if (
            "error" not in result
            and not is_receipt(result)
            and not is_deferred(result)
            and self._tool_executor is not None
        ):
            # The authoritative transaction has committed. Existing executor
            # receipt/CAS semantics still own effect dispatch and retries.
            async def tool_fn(**kwargs):
                return await self._tool_executor(result["tool_name"], kwargs)

            await execute_approved_action(
                pool=self._db,
                action_id=uuid.UUID(action_id),
                tool_name=result["tool_name"],
                tool_args=result["tool_args"],
                tool_fn=tool_fn,
                decision_memory_writer=self._decision_memory_writer,
                origin_butler=self._butler_name,
                capability_name=self._resolve_executable_tool_name(result["tool_name"]),
            )
            row = await self._db.fetchrow(
                "SELECT * FROM pending_actions WHERE id=$1", uuid.UUID(action_id)
            )
            if row is not None:
                final = PendingAction.from_row(row).to_dict()
                final["created_rule"] = result["created_rule"]
                return final
        return result

    async def _approve_action_write(
        self,
        action_id: str,
        create_rule: bool = False,
        actor: ActorContext | None = None,
    ) -> dict:
        """Approve a pending action, dispatch if possible, and optionally create a rule."""
        actor_result = _require_authenticated_human_actor("approve_action", actor)
        if isinstance(actor_result, dict):
            return actor_result
        actor_id = actor_result

        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Action not found: {action_id}"}
        # The owner decides a goal effect here; only the broker runs it.
        goal_effect = is_goal_effect(row)

        action = PendingAction.from_row(row)

        # Validate transition: pending -> approved
        try:
            validate_transition(action.status, ActionStatus.APPROVED)
        except InvalidTransitionError as exc:
            return {"error": str(exc)}
        if is_external_proposal_key(action.deduplication_key):
            # A model-driven tool call never approves an outside proposal: only the
            # owner's passkey dashboard review does (REQ-dashboard-approvals-904).
            refusal = (
                EXTERNAL_PROPOSAL_RULE_REFUSAL if create_rule else EXTERNAL_PROPOSAL_REVIEW_ONLY
            )
            return {"error": refusal}
        if create_rule:
            per_event = per_event_rule_refusal(action.tool_name, self._tool_metadata)
            if per_event is not None:
                return per_event

        transition = await transition_pending_action(
            self._db,
            action_id=parsed_id,
            target_status=ActionStatus.APPROVED,
            decided_by=_format_manual_decider(actor_id),
            event_actor="user:manual",
            event_reason="approved by operator",
            event_metadata={"tool_name": action.tool_name},
        )
        if not transition.changed:
            if transition.action is None:
                return {"error": f"Action not found: {action_id}"}
            return {
                "error": (
                    f"Cannot transition from '{transition.action.status.value}' "
                    f"to '{ActionStatus.APPROVED.value}'"
                )
            }
        if transition.expired_instead:
            return {"error": f"Action {action_id} expired and cannot be approved"}
        action = transition.action
        assert action is not None
        now = action.decided_at or datetime.now(UTC)

        # Execute the original tool via the executor when this daemon has one.
        # A queue can intentionally exist without automatic gates; in that
        # case approval remains an auditable, retryable `approved` transition
        # until the normal dispatch seam can reach an owning executor.
        if self._tool_executor is not None and not goal_effect:
            # Wrap the ToolExecutor callback as a tool_fn for the executor
            _exec = self._tool_executor
            _tname = action.tool_name

            async def _tool_fn(**kwargs: Any) -> dict[str, Any]:
                return await _exec(_tname, kwargs)

            await execute_approved_action(
                pool=self._db,
                action_id=parsed_id,
                tool_name=action.tool_name,
                tool_args=action.tool_args,
                tool_fn=_tool_fn,
                decision_memory_writer=self._decision_memory_writer,
                origin_butler=self._butler_name,
                capability_name=self._resolve_executable_tool_name(action.tool_name),
            )
        # Post-approval autonomy tracker hook (task 7.1)
        # Wrap in try/except so tracker failure doesn't block approval
        try:
            async with descriptive_savepoint(self._db) as tracker_connection:
                # Re-read the action to get decided_at for velocity computation
                updated_action_row = await tracker_connection.fetchrow(
                    "SELECT * FROM pending_actions WHERE id = $1", parsed_id
                )
                updated_action = (
                    PendingAction.from_row(updated_action_row) if updated_action_row else None
                )
                if updated_action is not None and _counts_toward_promotion(
                    updated_action, self._tool_metadata
                ):
                    tool_meta = self._tool_metadata.get(action.tool_name)
                    fingerprint = _compute_fingerprint(
                        action.tool_name, action.tool_args, tool_meta=tool_meta
                    )
                    await _record_approval(tracker_connection, updated_action, tool_meta=tool_meta)
                    await _check_promotion_threshold(
                        pool=tracker_connection,
                        pattern_fingerprint=fingerprint,
                        tool_name=action.tool_name,
                        tool_args=action.tool_args,
                        config=self._config,
                        action_id=updated_action.id,
                        tool_meta=tool_meta,
                    )
                    # Compute and persist approval velocity so the dashboard
                    # fast_approval indicator surfaces (autonomy-tracker spec:
                    # "Approval Velocity Tracking"). The state store lives in the
                    # same butler schema, so self._db serves as the state_pool.
                    await _update_velocity(
                        pool=tracker_connection,
                        state_pool=tracker_connection,
                        pattern_fingerprint=fingerprint,
                        config=self._config,
                    )
        except Exception:
            logger.exception(
                "Autonomy tracker hook failed for action %s — approval not blocked",
                action_id,
            )

        # Optionally create an approval rule from this action
        rule_dict: dict[str, Any] | None = None
        if create_rule:
            max_uses = 1 if self._risk_tier_for_tool(action.tool_name) in _HIGH_RISK_TIERS else None
            constraint_error = self._validate_rule_constraints(
                tool_name=action.tool_name,
                arg_constraints=action.tool_args,
                expires_at=None,
                max_uses=max_uses,
            )
            if constraint_error is not None:
                final_row = await self._db.fetchrow(
                    "SELECT * FROM pending_actions WHERE id = $1", parsed_id
                )
                result = PendingAction.from_row(final_row).to_dict()
                result["created_rule_error"] = constraint_error
                return result

            rule_id = uuid.uuid4()
            rule = ApprovalRule(
                id=rule_id,
                tool_name=action.tool_name,
                arg_constraints=action.tool_args,
                description=f"Auto-created from approved action {action_id}",
                created_from=parsed_id,
                created_at=now,
                max_uses=max_uses,
            )
            # Bind the sanitized dict directly (no json.dumps, no ::jsonb cast)
            # — asyncpg's registered jsonb codec already serializes once;
            # pre-serializing double-encodes into a jsonb-typed STRING
            # (bu-cymc4/bu-c8b8e; mirrors gate.py's fix, PR #2924).
            safe_arg_constraints = json.loads(json.dumps(rule.arg_constraints, default=str))
            await self._db.execute(
                "INSERT INTO approval_rules "
                "(id, tool_name, arg_constraints, description, created_from, created_at, "
                "max_uses, active) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                rule.id,
                rule.tool_name,
                safe_arg_constraints,
                rule.description,
                rule.created_from,
                rule.created_at,
                rule.max_uses,
                rule.active,
            )
            await record_approval_event(
                self._db,
                ApprovalEventType.RULE_CREATED,
                actor="user:manual",
                action_id=parsed_id,
                rule_id=rule.id,
                reason="create_rule=true during approve_action",
                metadata={"tool_name": rule.tool_name},
                occurred_at=now,
            )
            if rule.tool_name == "relationship_assert_fact":
                from butlers.tools.relationship.fact_authority import record_admitted_rule

                await record_admitted_rule(self._db, rule.id)
            if self._decision_memory_writer is not None:
                await self._decision_memory_writer.record_standing_rule(rule, active=True)
            rule_dict = rule.to_dict()

        # Re-read the final state
        final_row = await self._db.fetchrow(
            "SELECT * FROM pending_actions WHERE id = $1", parsed_id
        )
        result = PendingAction.from_row(final_row).to_dict()
        if rule_dict is not None:
            result["created_rule"] = rule_dict
        if goal_effect:
            result["execution_code"] = GOAL_EFFECT_REQUIRES_BROKER

        return result

    async def _reject_action(
        self,
        action_id: str,
        reason: str | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        """Reject a pending action with optional reason."""
        actor_result = _require_authenticated_human_actor("reject_action", actor)
        if isinstance(actor_result, dict):
            return actor_result
        actor_id = actor_result

        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Action not found: {action_id}"}

        action = PendingAction.from_row(row)

        # Validate transition: pending -> rejected
        try:
            validate_transition(action.status, ActionStatus.REJECTED)
        except InvalidTransitionError as exc:
            return {"error": str(exc)}

        # Build decided_by with optional reason
        escaped_reason = html.escape(reason, quote=True) if reason else None
        decided_by = _format_manual_decider(actor_id, reason=escaped_reason)
        transition = await transition_pending_action(
            self._db,
            action_id=parsed_id,
            target_status=ActionStatus.REJECTED,
            decided_by=decided_by,
            event_actor="user:manual",
            event_reason=reason or "rejected by operator",
            event_metadata={"tool_name": action.tool_name},
        )
        if not transition.changed:
            if transition.action is None:
                return {"error": f"Action not found: {action_id}"}
            return {
                "error": (
                    f"Cannot transition from '{transition.action.status.value}' "
                    f"to '{ActionStatus.REJECTED.value}'"
                )
            }
        if transition.expired_instead:
            return {"error": f"Action {action_id} expired and cannot be rejected"}
        rejected_action = transition.action
        assert rejected_action is not None
        if self._decision_memory_writer is not None:
            await self._decision_memory_writer.record_terminal_decision(rejected_action, "rejected")
        return rejected_action.to_dict()

    async def _pending_action_count(self) -> dict:
        """Return counts of pending actions by status."""
        rows = await self._db.fetch(
            "SELECT status, COUNT(*) as count FROM pending_actions GROUP BY status"
        )
        counts = {row["status"]: row["count"] for row in rows}
        total = sum(counts.values())
        return {
            "total": total,
            "by_status": counts,
        }

    async def _expire_stale_actions(self) -> dict:
        """Mark actions past their expires_at as expired."""
        # Find all pending actions that have expired
        now = datetime.now(UTC)
        rows = await self._db.fetch(
            "SELECT * FROM pending_actions WHERE status = $1 AND expires_at IS NOT NULL "
            "AND expires_at < $2",
            ActionStatus.PENDING.value,
            now,
        )

        expired_ids: list[str] = []
        for row in rows:
            action = PendingAction.from_row(row)

            transition = await transition_pending_action(
                self._db,
                action_id=action.id,
                target_status=ActionStatus.EXPIRED,
                decided_by="system:expiry",
                event_actor="system:expiry",
                event_reason="approval window elapsed",
                event_metadata={"tool_name": action.tool_name},
                now=now,
            )
            if transition.changed:
                expired_ids.append(str(action.id))

        return {
            "expired_count": len(expired_ids),
            "expired_ids": expired_ids,
        }

    # ------------------------------------------------------------------
    # Standing approval rules CRUD implementations
    # ------------------------------------------------------------------

    async def _create_approval_rule_write(
        self,
        tool_name: str,
        arg_constraints: dict,
        description: str,
        expires_at: str | None = None,
        max_uses: int | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        """Create a new standing approval rule."""
        actor_result = _require_authenticated_human_actor("create_approval_rule", actor)
        if isinstance(actor_result, dict):
            return actor_result
        refusal = per_event_rule_refusal(tool_name, self._tool_metadata)
        if refusal is not None:
            return refusal

        rule_id = uuid.uuid4()
        now = datetime.now(UTC)

        # Parse expires_at if provided
        parsed_expires: datetime | None = None
        if expires_at is not None:
            try:
                parsed_expires = datetime.fromisoformat(expires_at)
            except ValueError:
                return {"error": f"Invalid expires_at format: {expires_at}"}

        constraint_error = self._validate_rule_constraints(
            tool_name=tool_name,
            arg_constraints=arg_constraints,
            expires_at=parsed_expires,
            max_uses=max_uses,
        )
        if constraint_error is not None:
            return {"error": constraint_error}

        rule = ApprovalRule(
            id=rule_id,
            tool_name=tool_name,
            arg_constraints=arg_constraints,
            description=description,
            created_at=now,
            expires_at=parsed_expires,
            max_uses=max_uses,
        )

        # Bind the sanitized dict directly (no json.dumps, no ::jsonb cast) —
        # asyncpg's registered jsonb codec already serializes once;
        # pre-serializing double-encodes into a jsonb-typed STRING
        # (bu-cymc4/bu-c8b8e; mirrors gate.py's fix, PR #2924).
        safe_arg_constraints = json.loads(json.dumps(rule.arg_constraints, default=str))
        await self._db.execute(
            "INSERT INTO approval_rules "
            "(id, tool_name, arg_constraints, description, created_at, "
            "expires_at, max_uses, active) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            rule.id,
            rule.tool_name,
            safe_arg_constraints,
            rule.description,
            rule.created_at,
            rule.expires_at,
            rule.max_uses,
            rule.active,
        )
        await record_approval_event(
            self._db,
            ApprovalEventType.RULE_CREATED,
            actor="user:manual",
            rule_id=rule.id,
            reason="create_approval_rule",
            metadata={"tool_name": rule.tool_name},
            occurred_at=now,
        )
        if rule.tool_name == "relationship_assert_fact":
            from butlers.tools.relationship.fact_authority import record_admitted_rule

            await record_admitted_rule(self._db, rule.id)
        if self._decision_memory_writer is not None:
            await self._decision_memory_writer.record_standing_rule(rule, active=True)

        # Rule-creation supersede hook (task 7.3)
        try:
            async with _approval_write_transaction(self._db) as hook_connection:
                await _supersede_matching_suggestions(
                    pool=hook_connection,
                    tool_name=tool_name,
                    arg_constraints=arg_constraints,
                )
        except Exception:
            logger.exception(
                "Supersede hook failed for rule %s — rule creation not blocked",
                rule.id,
            )

        return rule.to_dict()

    async def _create_rule_from_action_write(
        self,
        action_id: str,
        constraint_overrides: dict | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        """Create a standing rule from a pending action with smart constraint defaults.

        Uses suggest_constraints to generate default arg constraints based on
        sensitivity classification, then applies any user-provided overrides.
        """
        actor_result = _require_authenticated_human_actor("create_rule_from_action", actor)
        if isinstance(actor_result, dict):
            return actor_result

        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Action not found: {action_id}"}

        action = PendingAction.from_row(row)
        if is_external_proposal_key(action.deduplication_key):
            return {"error": EXTERNAL_PROPOSAL_RULE_REFUSAL}
        per_event = per_event_rule_refusal(action.tool_name, self._tool_metadata)
        if per_event is not None:
            return per_event

        # Generate suggested constraints
        suggested = suggest_constraints(action.tool_name, action.tool_args)

        # Apply overrides if provided
        if constraint_overrides:
            for key, override in constraint_overrides.items():
                suggested[key] = override

        risk_tier = self._risk_tier_for_tool(action.tool_name)
        max_uses = 1 if risk_tier in _HIGH_RISK_TIERS else None
        constraint_error = self._validate_rule_constraints(
            tool_name=action.tool_name,
            arg_constraints=suggested,
            expires_at=None,
            max_uses=max_uses,
        )
        if constraint_error is not None:
            return {"error": constraint_error}

        rule_id = uuid.uuid4()
        now = datetime.now(UTC)

        rule = ApprovalRule(
            id=rule_id,
            tool_name=action.tool_name,
            arg_constraints=suggested,
            description=f"Rule created from action {action_id}",
            created_from=parsed_id,
            created_at=now,
            max_uses=max_uses,
        )

        # Bind the sanitized dict directly (no json.dumps, no ::jsonb cast) —
        # asyncpg's registered jsonb codec already serializes once;
        # pre-serializing double-encodes into a jsonb-typed STRING
        # (bu-cymc4/bu-c8b8e; mirrors gate.py's fix, PR #2924).
        safe_arg_constraints = json.loads(json.dumps(rule.arg_constraints, default=str))
        await self._db.execute(
            "INSERT INTO approval_rules "
            "(id, tool_name, arg_constraints, description, created_from, created_at, "
            "max_uses, active) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            rule.id,
            rule.tool_name,
            safe_arg_constraints,
            rule.description,
            rule.created_from,
            rule.created_at,
            rule.max_uses,
            rule.active,
        )
        await record_approval_event(
            self._db,
            ApprovalEventType.RULE_CREATED,
            actor="user:manual",
            action_id=parsed_id,
            rule_id=rule.id,
            reason="create_rule_from_action",
            metadata={"tool_name": rule.tool_name},
            occurred_at=now,
        )
        if rule.tool_name == "relationship_assert_fact":
            from butlers.tools.relationship.fact_authority import record_admitted_rule

            await record_admitted_rule(self._db, rule.id)
        if self._decision_memory_writer is not None:
            await self._decision_memory_writer.record_standing_rule(rule, active=True)

        # Rule-creation supersede hook (task 7.3)
        try:
            async with _approval_write_transaction(self._db) as hook_connection:
                await _supersede_matching_suggestions(
                    pool=hook_connection,
                    tool_name=action.tool_name,
                    arg_constraints=suggested,
                )
        except Exception:
            logger.exception(
                "Supersede hook failed for rule %s — rule creation not blocked",
                rule.id,
            )

        return rule.to_dict()

    async def _list_approval_rules(
        self,
        tool_name: str | None = None,
        active_only: bool = True,
    ) -> list[dict]:
        """List standing approval rules with optional filters."""
        if tool_name is not None and active_only:
            query = (
                "SELECT * FROM approval_rules WHERE tool_name = $1 AND active = true "
                "ORDER BY created_at DESC"
            )
            rows = await self._db.fetch(query, tool_name)
        elif tool_name is not None:
            query = "SELECT * FROM approval_rules WHERE tool_name = $1 ORDER BY created_at DESC"
            rows = await self._db.fetch(query, tool_name)
        elif active_only:
            query = "SELECT * FROM approval_rules WHERE active = true ORDER BY created_at DESC"
            rows = await self._db.fetch(query)
        else:
            query = "SELECT * FROM approval_rules ORDER BY created_at DESC"
            rows = await self._db.fetch(query)

        return [ApprovalRule.from_row(row).to_dict() for row in rows]

    async def _show_approval_rule(self, rule_id: str) -> dict:
        """Show full details for a single standing approval rule."""
        try:
            parsed_id = uuid.UUID(rule_id)
        except ValueError:
            return {"error": f"Invalid rule_id: {rule_id}"}

        row = await self._db.fetchrow("SELECT * FROM approval_rules WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Rule not found: {rule_id}"}

        return ApprovalRule.from_row(row).to_dict()

    async def _revoke_approval_rule(
        self,
        rule_id: str,
        actor: ActorContext | None = None,
    ) -> dict:
        """Revoke (deactivate) a standing approval rule."""
        actor_result = _require_authenticated_human_actor("revoke_approval_rule", actor)
        if isinstance(actor_result, dict):
            return actor_result

        try:
            parsed_id = uuid.UUID(rule_id)
        except ValueError:
            return {"error": f"Invalid rule_id: {rule_id}"}

        row = await self._db.fetchrow("SELECT * FROM approval_rules WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Rule not found: {rule_id}"}

        rule = ApprovalRule.from_row(row)
        if not rule.active:
            return {"error": f"Rule {rule_id} is already revoked"}

        await self._db.execute(
            "UPDATE approval_rules SET active = $1 WHERE id = $2",
            False,
            parsed_id,
        )
        await record_approval_event(
            self._db,
            ApprovalEventType.RULE_REVOKED,
            actor="user:manual",
            rule_id=parsed_id,
            reason="rule revoked by operator",
            metadata={"tool_name": rule.tool_name},
        )

        if self._decision_memory_writer is not None:
            await self._decision_memory_writer.record_standing_rule(rule, active=False)

        # Re-read to return updated state
        updated_row = await self._db.fetchrow(
            "SELECT * FROM approval_rules WHERE id = $1", parsed_id
        )
        return ApprovalRule.from_row(updated_row).to_dict()

    async def _list_executed_actions_tool(
        self,
        tool_name: str | None = None,
        rule_id: str | None = None,
        since: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """List executed actions for audit review with optional filters."""
        parsed_rule_id: uuid.UUID | None = None
        if rule_id is not None:
            try:
                parsed_rule_id = uuid.UUID(rule_id)
            except ValueError:
                return [{"error": f"Invalid rule_id: {rule_id}"}]

        parsed_since: datetime | None = None
        if since is not None:
            try:
                parsed_since = datetime.fromisoformat(since)
            except ValueError:
                return [{"error": f"Invalid since format: {since}"}]

        effective_limit = limit if limit is not None else self._config.default_limit

        return await _list_executed_actions_query(
            pool=self._db,
            tool_name=tool_name,
            rule_id=parsed_rule_id,
            since=parsed_since,
            limit=effective_limit,
        )

    async def _suggest_rule_constraints(self, action_id: str) -> dict:
        """Preview suggested constraints for creating a rule from a pending action.

        Returns the suggested constraints without actually creating the rule.
        """
        try:
            parsed_id = uuid.UUID(action_id)
        except ValueError:
            return {"error": f"Invalid action_id: {action_id}"}

        row = await self._db.fetchrow("SELECT * FROM pending_actions WHERE id = $1", parsed_id)
        if row is None:
            return {"error": f"Action not found: {action_id}"}

        action = PendingAction.from_row(row)
        per_event = per_event_rule_refusal(action.tool_name, self._tool_metadata)
        if per_event is not None:
            return per_event

        suggested = suggest_constraints(action.tool_name, action.tool_args)

        return {
            "action_id": str(action.id),
            "tool_name": action.tool_name,
            "tool_args": action.tool_args,
            "suggested_constraints": suggested,
        }

    # ------------------------------------------------------------------
    # Autonomy suggestion tool implementations
    # ------------------------------------------------------------------

    async def _list_promotion_suggestions(
        self,
        status: str | None = "pending",
        suggestion_type: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """List promotion/demotion suggestions with optional filters."""
        effective_limit = limit if limit is not None else 20
        return await _list_suggestions(
            pool=self._db,
            status=status,
            suggestion_type=suggestion_type,
            limit=effective_limit,
        )

    async def _confirm_promotion_suggestion(
        self,
        suggestion_id: str,
        actor: ActorContext | None = None,
    ) -> dict:
        """Confirm a pending promotion or demotion suggestion."""
        actor_result = _require_authenticated_human_actor("confirm_promotion_suggestion", actor)
        if isinstance(actor_result, dict):
            return actor_result
        actor_id = actor_result

        return await _confirm_suggestion(
            pool=self._db,
            suggestion_id=suggestion_id,
            actor=actor_id,
            decision_memory_writer=self._decision_memory_writer,
        )

    async def _dismiss_promotion_suggestion(
        self,
        suggestion_id: str,
        reason: str | None = None,
        actor: ActorContext | None = None,
    ) -> dict:
        """Dismiss a pending promotion or demotion suggestion."""
        actor_result = _require_authenticated_human_actor("dismiss_promotion_suggestion", actor)
        if isinstance(actor_result, dict):
            return actor_result
        actor_id = actor_result

        return await _dismiss_suggestion(
            pool=self._db,
            suggestion_id=suggestion_id,
            actor=actor_id,
            reason=reason,
            cooldown_days=self._config.suggestion_cooldown_days,
        )
