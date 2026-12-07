"""Post-approval tool executor -- executes approved actions and logs results.

Provides a standalone executor that:
1. Calls the original tool function with the deserialized args
2. Captures the result or exception
3. Updates the PendingAction with execution_result and status='executed'
4. Returns an ExecutionResult for the caller

Both manual approval (from module.py) and auto-approval (from gate.py)
should use this executor for consistent audit logging.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from butlers.core.audit_transaction import AuditTransactionError, audit_transaction
from butlers.core.goal_lineage import (
    APPROVED_REPLAY_PRINCIPAL,
    VerifiedLineage,
    current_lineage,
    enforcement_enabled,
    in_verified_task,
    lineage_scope,
)
from butlers.modules.approvals.delivery_failure import (
    DELIVERY_REJECTED_STATUS,
    SendFailure,
    delivery_rejected_result,
    failure_text,
    is_egress_tool,
    send_failure_code,
)
from butlers.modules.approvals.events import ApprovalEventType, record_approval_event
from butlers.modules.approvals.execution_context import (
    ApprovalExecutionContext,
    approval_tool_args_digest,
    reset_approval_execution_context,
    set_approval_execution_context,
)
from butlers.modules.approvals.goal_fence import goal_effect_refusal, is_goal_effect
from butlers.modules.approvals.models import ActionStatus
from butlers.modules.approvals.replay_lineage import (
    APPROVED_REPLAY_REFUSED,
    ApprovedReplayRefused,
    build_approved_replay_lineage,
)
from butlers.modules.calendar_approval import (
    CALENDAR_APPROVAL_TOOLS,
    retire_legacy_calendar_approval_args,
)
from butlers.telegram_api import terminal_telegram_metadata

if TYPE_CHECKING:
    from butlers.modules.approvals.decision_memory import DecisionMemoryWriter

logger = logging.getLogger(__name__)
_EXECUTION_LOCKS: weakref.WeakValueDictionary[uuid.UUID, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_EXECUTION_LOCKS_GUARD = asyncio.Lock()


#: What an approved egress call records when its send may already have reached the recipient.
_OUTCOME_UNKNOWN_RESULT: dict[str, Any] = {"status": "outcome_unknown", "delivery_confirmed": False}


def send_outcome_unknown(result: Any, *, _depth: int = 0) -> bool:
    """Whether a tool's failure result says the send may have gone out.

    REQ-runtime-attention-outbox-002: only a proven not-attempted send may be replayed. A
    ``transport.outcome == "uncertain"`` fragment (Switchboard ``deliver``), a Telegram
    effect-uncertain or partial-delivery marker, anywhere in the result, is not retryable.
    """
    if _depth > 8 or not isinstance(result, dict):
        return False
    transport = result.get("transport")
    if isinstance(transport, dict) and transport.get("outcome") == "uncertain":
        return True
    if terminal_telegram_metadata(result):
        return True
    return any(
        send_outcome_unknown(result.get(key), _depth=_depth + 1)
        for key in ("result", "data", "error", "notify_response")
    )


@dataclass
class ExecutionResult:
    """Outcome of executing an approved action."""

    success: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    executed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # A typed refusal that never reached the tool (e.g. a goal effect).
    code: str | None = None
    # Content-free code of a failed outbound send (delivery_failure.SEND_FAILURE_LABELS).
    failure_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a JSON-safe dictionary."""
        d: dict[str, Any] = {
            "success": self.success,
            "executed_at": self.executed_at.isoformat(),
        }
        if self.result is not None:
            d["result"] = self.result
        if self.error is not None:
            d["error"] = self.error
        if self.code is not None:
            d["code"] = self.code
        if self.failure_code is not None:
            d["failure_code"] = self.failure_code
        return d


async def _get_execution_lock(action_id: uuid.UUID) -> asyncio.Lock:
    """Return a process-local lock for the given action ID."""
    async with _EXECUTION_LOCKS_GUARD:
        lock = _EXECUTION_LOCKS.get(action_id)
        if lock is None:
            lock = asyncio.Lock()
            _EXECUTION_LOCKS[action_id] = lock
        return lock


def _parse_execution_result(raw_payload: Any) -> ExecutionResult | None:
    """Deserialize a stored execution_result payload into ExecutionResult."""
    if raw_payload is None:
        return None

    payload: Any = raw_payload
    if isinstance(raw_payload, str):
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            return None

    if not isinstance(payload, dict) or "success" not in payload:
        return None

    executed_at = datetime.now(UTC)
    raw_executed_at = payload.get("executed_at")
    if isinstance(raw_executed_at, str):
        try:
            executed_at = datetime.fromisoformat(raw_executed_at)
            if executed_at.tzinfo is None:
                executed_at = executed_at.replace(tzinfo=UTC)
        except ValueError:
            executed_at = datetime.now(UTC)

    raw_result = payload.get("result")
    result: dict[str, Any] | None
    if isinstance(raw_result, dict):
        result = raw_result
    elif raw_result is None:
        result = None
    else:
        result = {"value": raw_result}

    raw_error = payload.get("error")
    error = raw_error if isinstance(raw_error, str) else None

    return ExecutionResult(
        success=bool(payload["success"]),
        result=result,
        error=error,
        executed_at=executed_at,
    )


@asynccontextmanager
async def _approval_write_transaction(
    pool: Any, *, audit_owned: bool = False
) -> AsyncIterator[Any]:
    """Yield a write target with a transaction when the runtime exposes one.

    Modules receive either an asyncpg pool/connection or the project's
    lightweight ``Database`` proxy. Test doubles intentionally need no
    transaction API, so they keep the same ordered writes while production
    pools atomically commit the terminal result and immutable audit event.
    """
    backing_pool = getattr(pool, "pool", None)
    target = backing_pool if backing_pool is not None else pool
    acquire = getattr(target, "acquire", None)
    if callable(acquire):
        async with acquire() as connection:
            transaction = getattr(connection, "transaction", None)
            if callable(transaction):
                scope = audit_transaction(connection) if audit_owned else connection.transaction()
                async with scope:
                    yield connection
            else:
                if audit_owned:
                    raise AuditTransactionError("Audit transaction state is unavailable")
                yield connection
        return

    transaction = getattr(target, "transaction", None)
    if callable(transaction):
        scope = audit_transaction(target) if audit_owned else transaction()
        async with scope:
            yield target
        return

    if audit_owned:
        raise AuditTransactionError("Audit transaction state is unavailable")
    yield target


async def execute_approved_action(
    pool: Any,
    action_id: uuid.UUID,
    tool_name: str,
    tool_args: dict[str, Any],
    tool_fn: Any,
    approval_rule_id: uuid.UUID | None = None,
    decision_memory_writer: DecisionMemoryWriter | None = None,
    origin_butler: str | None = None,
    capability_name: str | None = None,
) -> ExecutionResult:
    """Execute an approved action and persist the result.

    Calls ``tool_fn(**tool_args)``, captures the result or exception,
    and updates the ``pending_actions`` table.  Rule ``use_count`` is claimed
    by the gate (``rules.claim_rule_use``) before the action is approved, never here.

    Parameters
    ----------
    pool:
        asyncpg connection pool for the butler's database.
    action_id:
        UUID of the PendingAction to execute.
    tool_name:
        Name of the tool being executed (for logging).
    tool_args:
        Keyword arguments to pass to the tool function.
    tool_fn:
        The original tool function to invoke.
    approval_rule_id:
        If set, the action was auto-approved by this rule (its use was already
        claimed by the gate; the executor does not count it again).
    decision_memory_writer:
        Optional owning-memory writer invoked after the execution outcome is
        committed and audited. Its failures are intentionally non-blocking.
    origin_butler:
        The butler owning this action's schema. Required to attribute an
        ``attention_ledger`` row when a ``origin='prepared'`` action fails
        execution (bu-2jtfw.11) -- ``None`` skips that best-effort write
        rather than recording a row with no attributable butler.

    Returns
    -------
    ExecutionResult
        Outcome containing success flag and result or error.
    """
    lock = await _get_execution_lock(action_id)

    async with lock:
        # Hold a database row lock from the eligibility check through the tool
        # invocation and terminal write.  The process-local lock protects one
        # daemon; this lock also makes Retry and dashboard-only Abandon mutually
        # exclusive across daemon processes.  In particular, Abandon's CAS
        # update waits here instead of marking the row terminal while a handler
        # is already allowed to perform its side effect.
        failed_execution: ExecutionResult | None = None
        execution_result: ExecutionResult | None = None
        outcome_unknown = False
        rejected_code: str | None = None
        action_origin: str | None = None
        now = datetime.now(UTC)
        try:
            async with _approval_write_transaction(pool) as write_target:
                existing_row = await write_target.fetchrow(
                    "SELECT status, execution_result, session_id, decided_by, origin, "
                    "tool_name, tool_args, goal_id, approval_rule_id, "
                    "(to_jsonb(pending_actions) ->> 'goal_invocation_id')::uuid "
                    "AS goal_invocation_id, "
                    "(to_jsonb(pending_actions) ->> 'goal_origin') AS goal_origin, "
                    "(to_jsonb(pending_actions) ->> 'park_exposed')::boolean AS park_exposed, "
                    "(to_jsonb(pending_actions) ->> 'park_origin') AS park_origin, "
                    "(to_jsonb(pending_actions) ->> 'park_taint_goal_id')::uuid "
                    "AS park_taint_goal_id, "
                    "(to_jsonb(pending_actions) ->> 'park_taint_invocation_id')::uuid "
                    "AS park_taint_invocation_id "
                    "FROM pending_actions WHERE id = $1 FOR UPDATE",
                    action_id,
                )
                if existing_row is None:
                    return ExecutionResult(success=False, error=f"Action not found: {action_id}")
                if is_goal_effect(existing_row):
                    refusal = goal_effect_refusal(action_id)
                    return ExecutionResult(
                        success=False, error=refusal["error"], code=refusal["error_code"]
                    )

                existing_status = existing_row["status"]
                if existing_status == ActionStatus.EXECUTED.value:
                    replay = _parse_execution_result(existing_row.get("execution_result"))
                    if replay is not None:
                        logger.debug(
                            "Replay executed result for action %s (%s)", action_id, tool_name
                        )
                        return replay
                    return ExecutionResult(
                        success=False,
                        error=f"Action {action_id} already executed without a replayable result",
                    )

                action_origin = existing_row.get("origin")

                if existing_status != ActionStatus.APPROVED.value:
                    return ExecutionResult(
                        success=False,
                        error=(
                            f"Action {action_id} is not executable from status '{existing_status}'"
                        ),
                    )

                if existing_row.get("execution_result") is not None:
                    return ExecutionResult(
                        success=False,
                        error=(
                            f"Action {action_id} already has an execution result and "
                            "is not pending execution"
                        ),
                        code=APPROVED_REPLAY_REFUSED,
                    )

                effective_capability = capability_name or tool_name
                replay_lineage: VerifiedLineage | None = None
                if enforcement_enabled():
                    outer_lineage = current_lineage()
                    if outer_lineage is not None:
                        if (
                            outer_lineage.principal == APPROVED_REPLAY_PRINCIPAL
                            or outer_lineage.capability != effective_capability
                            or not in_verified_task()
                        ):
                            return ExecutionResult(
                                success=False,
                                error=(
                                    f"Action {action_id} cannot replay under an existing "
                                    f"{outer_lineage.principal} lineage"
                                ),
                                code=APPROVED_REPLAY_REFUSED,
                            )
                    else:
                        try:
                            replay_lineage = build_approved_replay_lineage(
                                existing_row,
                                action_id=action_id,
                                tool_name=tool_name,
                                tool_args=tool_args,
                                capability_name=effective_capability,
                            )
                        except ApprovedReplayRefused as exc:
                            return ExecutionResult(
                                success=False,
                                error=str(exc),
                                code=exc.code,
                            )

                dispatch_args = tool_args
                context_args = tool_args
                if tool_name == "relationship_assert_fact":
                    stored_args = existing_row.get("tool_args")
                    if isinstance(stored_args, str):
                        stored_args = json.loads(stored_args)
                    if (
                        existing_row.get("tool_name") != tool_name
                        or not isinstance(stored_args, dict)
                        or approval_tool_args_digest(stored_args)
                        != approval_tool_args_digest(tool_args)
                    ):
                        return ExecutionResult(
                            success=False, error="approved original argument binding mismatch"
                        )
                    # Legacy keyword retirement is private and happens only AFTER
                    # binding the exact locked stored approval arguments. The
                    # execution context continues to hash the ORIGINAL record.
                    dispatch_args = {
                        key: value for key, value in stored_args.items() if key != "verified"
                    }
                elif tool_name in CALENDAR_APPROVAL_TOOLS:
                    stored_args = existing_row.get("tool_args")
                    if isinstance(stored_args, str):
                        stored_args = json.loads(stored_args)
                    if (
                        existing_row.get("tool_name") != tool_name
                        or not isinstance(stored_args, dict)
                        or approval_tool_args_digest(stored_args)
                        != approval_tool_args_digest(tool_args)
                    ):
                        return ExecutionResult(
                            success=False, error="approved original argument binding mismatch"
                        )
                    # Calendar tools open their gates only for this context, so
                    # bind it to the canonical public call derived from the
                    # exact locked stored row (legacy markers retired there,
                    # never forwarded). No caller-supplied value carries authority.
                    try:
                        dispatch_args = retire_legacy_calendar_approval_args(tool_name, stored_args)
                    except (TypeError, ValueError) as exc:
                        return ExecutionResult(
                            success=False, error=f"invalid approved calendar arguments: {exc}"
                        )
                    context_args = dispatch_args

                try:
                    authorized_task = asyncio.current_task()
                    if authorized_task is None:
                        raise RuntimeError("Approved execution requires an active asyncio task")
                    execution_context = ApprovalExecutionContext(
                        action_id=action_id,
                        session_id=existing_row.get("session_id"),
                        actor=existing_row.get("decided_by") or "system:approval_executor",
                        tool_name=tool_name,
                        tool_args_digest=approval_tool_args_digest(context_args),
                        authorized_task=authorized_task,
                    )
                    context_token = set_approval_execution_context(execution_context)
                    lineage_ctx = (
                        lineage_scope(replay_lineage)
                        if replay_lineage is not None
                        else nullcontext()
                    )
                    try:
                        with lineage_ctx:
                            raw_result = tool_fn(**dispatch_args)
                            if inspect.isawaitable(raw_result):
                                raw_result = await raw_result
                    finally:
                        reset_approval_execution_context(context_token)
                    outcome_unknown = send_outcome_unknown(raw_result)
                    if outcome_unknown:
                        # The send may have reached the recipient, so Retry could send it
                        # twice, possibly to a non-owner. Record the action as executed with
                        # an unknown outcome, never the provider's text; the owner checks the
                        # channel and sends again deliberately.
                        logger.warning(
                            "Approved action %s (%s) outcome unknown after a send that may "
                            "have gone out; recorded executed, not retryable",
                            action_id,
                            tool_name,
                        )
                        raw_result = dict(_OUTCOME_UNKNOWN_RESULT)
                    send_rejected = (
                        isinstance(raw_result, dict)
                        and raw_result.get("status") == DELIVERY_REJECTED_STATUS
                    )
                    if send_rejected:
                        # The provider proved it rejected the send, so nothing was delivered
                        # and a retry would meet the same rejection. Record it executed with
                        # a distinct, content-free outcome the owner can see.
                        logger.warning(
                            "Approved action %s (%s) was rejected by the provider",
                            action_id,
                            tool_name,
                        )
                        raw_result = delivery_rejected_result(raw_result.get("failure_code"))
                        rejected_code = raw_result["failure_code"]
                    # MCP tool contracts use an error dict for an unsuccessful
                    # operation. Treat it exactly like an exception so a handler that
                    # reports its own failure cannot be recorded as `executed`.
                    if isinstance(raw_result, dict):
                        if raw_result.get("error") or raw_result.get("success") is False:
                            if is_egress_tool(tool_name):
                                raise SendFailure(send_failure_code(raw_result))
                            if raw_result.get("error"):
                                raise RuntimeError(str(raw_result["error"]))
                            raise RuntimeError("tool reported unsuccessful execution")
                except Exception as exc:
                    send_code = send_failure_code(exc) if is_egress_tool(tool_name) else None
                    failed_execution = ExecutionResult(
                        success=False,
                        # An egress failure's text can carry a recipient or provider words;
                        # only the closed code is recorded and shown.
                        error=failure_text(send_code) if send_code else str(exc),
                        executed_at=now,
                        failure_code=send_code,
                    )
                    logger.error(
                        "Tool execution failed for action %s (%s): %s",
                        action_id,
                        tool_name,
                        exc,
                    )
                else:
                    # Normalise the successful result and persist the result,
                    # terminal status, immutable audit event, and auto-rule use
                    # count atomically before releasing the row lock.
                    result_dict = (
                        raw_result if isinstance(raw_result, dict) else {"value": raw_result}
                    )
                    execution_result = ExecutionResult(
                        success=True, result=result_dict, executed_at=now
                    )
                    safe_execution_result = json.loads(
                        json.dumps(execution_result.to_dict(), default=str)
                    )
                    transition_result = await write_target.execute(
                        "UPDATE pending_actions "
                        "SET status = $1, execution_result = $2, decided_at = $3 "
                        "WHERE id = $4 AND status = $5",
                        ActionStatus.EXECUTED.value,
                        safe_execution_result,
                        now,
                        action_id,
                        ActionStatus.APPROVED.value,
                    )
                    transitioned_to_executed = transition_result is None or str(
                        transition_result
                    ).endswith(" 1")
                    if not transitioned_to_executed:
                        return ExecutionResult(
                            success=False,
                            error=(
                                f"Action {action_id} was no longer approved while "
                                "persisting execution"
                            ),
                            executed_at=now,
                        )

                    await record_approval_event(
                        write_target,
                        ApprovalEventType.ACTION_EXECUTION_SUCCEEDED,
                        actor="system:executor",
                        action_id=action_id,
                        rule_id=approval_rule_id,
                        metadata={
                            "tool_name": tool_name,
                            **({"outcome": "unknown"} if outcome_unknown else {}),
                            **(
                                {"outcome": "rejected", "failure_code": rejected_code}
                                if rejected_code
                                else {}
                            ),
                        },
                        occurred_at=now,
                    )
        except Exception as exc:
            logger.error(
                "Could not persist successful execution for action %s (%s): %s",
                action_id,
                tool_name,
                exc,
            )
            if tool_name == "relationship_assert_fact" and execution_result is not None:
                # The owning fact writer commits on its own connection. A
                # terminal approval acknowledgement failure cannot roll that
                # fact back or truthfully report that the write failed. Preserve
                # a readback locator and leave the pending action nonterminal.
                return ExecutionResult(
                    success=False,
                    result={
                        "outcome": "unknown",
                        "fact_id": (execution_result.result or {}).get("fact_id"),
                    },
                    error=(
                        "Fact write returned, but approval acknowledgement is unknown. "
                        "Check the stored fact and action before retrying."
                    ),
                    executed_at=now,
                )
            return ExecutionResult(
                success=False,
                error=f"Could not persist execution outcome: {exc}",
                executed_at=now,
            )

        if failed_execution is not None:
            # A failed handler remains retryable. Record its audit event after
            # releasing the database row lock; a failed audit must not turn a
            # known handler failure into a different terminal outcome.
            try:
                async with _approval_write_transaction(pool) as write_target:
                    await record_approval_event(
                        write_target,
                        ApprovalEventType.ACTION_EXECUTION_FAILED,
                        actor="system:executor",
                        action_id=action_id,
                        rule_id=approval_rule_id,
                        reason=failed_execution.error,
                        metadata={
                            "tool_name": tool_name,
                            **(
                                {"failure_code": failed_execution.failure_code}
                                if failed_execution.failure_code
                                else {}
                            ),
                        },
                        occurred_at=failed_execution.executed_at,
                    )
            except Exception:  # noqa: BLE001 -- failure audit cannot change queue state
                logger.warning(
                    "Could not audit failed execution for action %s; action remains approved",
                    action_id,
                    exc_info=True,
                )

            if action_origin == "prepared" and origin_butler is not None:
                # A prepared action is never pushed to the owner, so it has no
                # notify()/insight egress attempt of its own to record its
                # failure against. This is the analogous attention-ledger hook
                # for that origin (bu-2jtfw.11) -- best-effort, never blocking.
                try:
                    from butlers.core.attention_ledger import record_attention_event

                    await record_attention_event(
                        pool,
                        origin_butler=origin_butler,
                        source="approvals",
                        outcome="failed",
                        intent="prepared_action_execution",
                        reason=failed_execution.error,
                        notification_ref=str(action_id),
                    )
                except Exception:  # noqa: BLE001 -- ledger write is best-effort
                    logger.warning(
                        "Could not record attention-ledger row for failed prepared action %s",
                        action_id,
                        exc_info=True,
                    )

            if approval_rule_id is not None:
                try:
                    from butlers.modules.approvals.autonomy_suggestions import (
                        create_demotion_suggestion,
                    )
                    from butlers.modules.approvals.models import PendingAction

                    action_row = await pool.fetchrow(
                        "SELECT * FROM pending_actions WHERE id = $1", action_id
                    )
                    if action_row is not None:
                        await create_demotion_suggestion(
                            pool=pool,
                            action=PendingAction.from_row(action_row),
                            rule_id=approval_rule_id,
                            error_details=failed_execution.error or "unknown error",
                        )
                except Exception:  # noqa: BLE001 -- demotion is best-effort
                    logger.exception(
                        "Demotion suggestion hook failed for action %s; action remains approved",
                        action_id,
                    )
            return failed_execution

    logger.info(
        "Executed action %s (%s) success=True rule=%s",
        action_id,
        tool_name,
        approval_rule_id,
    )

    # Decision memory is a best-effort knowledge dividend, not part of the
    # execution transaction. It runs only after the terminal state and audit
    # outcome are durable, and the writer itself fails open.
    if decision_memory_writer is not None:
        try:
            from butlers.modules.approvals.models import PendingAction

            action_row = await pool.fetchrow(
                "SELECT * FROM pending_actions WHERE id = $1", action_id
            )
            if action_row is not None:
                await decision_memory_writer.record_terminal_decision(
                    PendingAction.from_row(action_row), "approved"
                )
        except Exception:  # noqa: BLE001 -- writeback must never affect execution
            logger.warning(
                "Decision-memory executor hook failed for action %s; execution remains committed",
                action_id,
                exc_info=True,
            )

    return execution_result


async def list_executed_actions(
    pool: Any,
    tool_name: str | None = None,
    rule_id: uuid.UUID | None = None,
    since: datetime | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Query executed actions for audit review.

    Supports filtering by ``tool_name``, ``approval_rule_id``, and date range.
    Returns a list of PendingAction dicts with execution details.

    Parameters
    ----------
    pool:
        asyncpg connection pool.
    tool_name:
        Filter to actions for this tool only.
    rule_id:
        Filter to actions auto-approved by this rule.
    since:
        Only return actions executed after this timestamp.
    limit:
        Maximum number of rows to return (default 50).

    Returns
    -------
    list[dict]
        List of PendingAction dicts ordered by decided_at descending.
    """
    conditions: list[str] = ["status = $1"]
    params: list[Any] = [ActionStatus.EXECUTED.value]
    idx = 2  # next positional parameter

    if tool_name is not None:
        conditions.append(f"tool_name = ${idx}")
        params.append(tool_name)
        idx += 1

    if rule_id is not None:
        conditions.append(f"approval_rule_id = ${idx}")
        params.append(rule_id)
        idx += 1

    if since is not None:
        conditions.append(f"decided_at >= ${idx}")
        params.append(since)
        idx += 1

    where_clause = " AND ".join(conditions)
    query = (
        f"SELECT * FROM pending_actions WHERE {where_clause} ORDER BY decided_at DESC LIMIT ${idx}"
    )
    params.append(limit)

    rows = await pool.fetch(query, *params)

    from butlers.modules.approvals.models import PendingAction

    return [PendingAction.from_row(row).to_dict() for row in rows]
