"""Park a goal effect for its owning domain (RFC 0038 D13, bu-cadcr1).

The capability broker parks every call that needs approval here, with the
exact tool arguments and the call's goal lineage. The pending action's id is
the broker's effect id, so a repeated park resolves to the same action.

Standing rules are matched at park time only when the broker allows it (never
for park-only grants, ``always_per_event`` tools, administer or risky
actuation), through the approval gate's own admission
(``gate.admit_standing_rule``): owner-permission admission for fact rules and
every safety argument pinned. A tool whose rule approval must freeze its
arguments (``gate.RULE_PREPARED_TOOLS``) always parks here: the freeze would
rewrite the arguments the broker's effect digest commits to. When a recorded
``audience`` holds a non-owner party the arguments do not name, or is an
``{"unavailable": ...}`` marker, standing-rule admission is skipped and the
call parks for per-event owner approval (RFC 0038 D4 / REQ-module-calendar-030),
consuming no rule use.

For an exposed lineage only two kinds of rule apply
(REQ-capability-authorization-006), judged on the rule itself, never on the
call: one whose own recipient is the owner (it exactly pins every recipient
argument the call supplies, and the call's recipient is the owner), or one that
is template-pinned. Template pins are recognised conservatively: the call
supplies at least one argument and the rule pins every one exactly. Typed-slot
templates are not yet recognised and so park.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from butlers.modules.approvals.delivery_lifecycle import (
    requeue_push_after_supersede,
    transition_pending_action,
)
from butlers.modules.approvals.events import ApprovalEventType, record_approval_event
from butlers.modules.approvals.gate import RULE_PREPARED_TOOLS, admit_standing_rule
from butlers.modules.approvals.goal_claim import GOAL_CLAIM_PREDICATE
from butlers.modules.approvals.models import ActionStatus
from butlers.modules.approvals.park import park_pending_action
from butlers.modules.approvals.rules import claim_rule_use_sql, parse_constraints
from butlers.modules.party_approval import parties_are_owner

_PARK_LIFETIME = timedelta(hours=48)


@dataclass(frozen=True, slots=True)
class GoalLineage:
    goal_id: uuid.UUID
    invocation_id: uuid.UUID
    depth: int
    exposed: bool
    origin: str
    effect_id: uuid.UUID
    # The invocation's S1 exposure cause, read by the broker under the goal lock.
    exposure_cause: str | None = None


@dataclass(frozen=True, slots=True)
class GoalParkOutcome:
    action_id: uuid.UUID
    rule_id: uuid.UUID | None = None


def _exact(constraint: Any) -> bool:
    if isinstance(constraint, dict):
        return str(constraint.get("type", "")).lower() == "exact"
    return constraint != "*"  # A bare legacy value is an exact pin.


def _exposed_eligible(
    rule: dict[str, Any],
    args: dict[str, Any],
    recipient_args: tuple[str, ...],
    recipient_is_owner: bool,
) -> bool:
    """An owner-recipient or template-pinned rule (REQ-capability-authorization-006)."""
    try:
        constraints = parse_constraints(rule.get("arg_constraints", {}))
    except Exception:  # noqa: BLE001 - a malformed rule never approves
        return False
    if not isinstance(constraints, dict):
        return False

    def pinned(names) -> bool:
        return bool(names) and all(_exact(constraints.get(name, "*")) for name in names)

    named = [name for name in recipient_args if name in args]
    return (recipient_is_owner and pinned(named)) or pinned(list(args))


def _named_attendees(tool_args: dict[str, Any]) -> set[str]:
    """Normalised attendee addresses explicitly named in the call's arguments."""
    named = tool_args.get("attendees") if isinstance(tool_args, dict) else None
    if not isinstance(named, list):
        return set()
    return {item.strip().lower() for item in named if isinstance(item, str) and item.strip()}


async def _audience_allows_standing_rule(
    pool: Any,
    tool_args: dict[str, Any],
    audience: list[str] | dict[str, str] | None,
) -> bool:
    """True when the recorded audience adds no unnamed non-owner party (REQ-module-calendar-030).

    ``None`` means no extra audience was recorded. An ``{"unavailable": ...}`` marker (or any
    non-list value) fails closed so the call parks for per-event owner approval instead of being
    auto-approved and refused at dispatch.
    """
    if audience is None:
        return True
    if not isinstance(audience, list):
        return False
    named = _named_attendees(tool_args)
    unnamed: list[str] = []
    for item in audience:
        if not isinstance(item, str) or not item.strip():
            return False
        address = item.strip().lower()
        if address not in named:
            unnamed.append(address)
    if not unnamed:
        return True
    return await parties_are_owner(pool, [("email", address) for address in dict.fromkeys(unnamed)])


async def _set_lineage(
    connection,
    lineage: GoalLineage,
    rule_possible: bool,
    audience: list[str] | dict[str, str] | None,
) -> None:
    await connection.execute(
        "UPDATE pending_actions SET goal_id = $2, goal_invocation_id = $3, goal_depth = $4, "
        "goal_exposed = $5, goal_origin = $6, goal_exposure_cause = $7, "
        "goal_rule_possible = $8, goal_audience = $9 WHERE id = $1",
        lineage.effect_id,
        lineage.goal_id,
        lineage.invocation_id,
        lineage.depth,
        lineage.exposed,
        lineage.origin,
        lineage.exposure_cause if lineage.exposed else None,
        rule_possible,
        audience,
    )


async def park_goal_effect(
    pool: Any,
    *,
    lineage: GoalLineage,
    tool_name: str,
    tool_args: dict[str, Any],
    allow_standing_rule: bool,
    recipient_is_owner: bool,
    recipient_args: tuple[str, ...] = (),
    safety_args: tuple[str, ...] = (),
    origin_butler: str,
    audience: list[str] | dict[str, str] | None = None,
) -> GoalParkOutcome:
    """Park (or rule-approve) one goal effect with its lineage, atomically."""
    now = datetime.now(UTC)
    # Whether a standing rule may match this call at park time (also shown to the owner as an
    # explanation, never authority: admission below still judges the rule). A prepared tool or a
    # recorded audience reaching unnamed non-owners (or unavailable) always parks per-event.
    rule_possible = (
        allow_standing_rule
        and tool_name not in RULE_PREPARED_TOOLS
        and await _audience_allows_standing_rule(pool, tool_args, audience)
    )
    async with pool.acquire() as connection, connection.transaction():
        existing = await connection.fetchrow(
            "SELECT id, approval_rule_id FROM pending_actions WHERE id = $1", lineage.effect_id
        )
        if existing is not None:
            return GoalParkOutcome(existing["id"], existing["approval_rule_id"])
        if rule_possible:
            admission = await admit_standing_rule(
                connection,
                tool_name,
                tool_args,
                frozenset(safety_args),
                eligible=(
                    (
                        lambda rule: _exposed_eligible(
                            rule, tool_args, recipient_args, recipient_is_owner
                        )
                    )
                    if lineage.exposed
                    else None
                ),
            )
            rule_id = admission.rule["id"] if admission.rule is not None else None
            if rule_id is not None:
                claimed = await connection.fetchrow(
                    "WITH claimed AS (" + claim_rule_use_sql(rule_param=3, now_param=4) + ") "
                    "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at, "
                    "approval_rule_id, decided_by, decided_at, goal_id, goal_invocation_id, "
                    "goal_depth, goal_exposed, goal_origin, goal_exposure_cause, "
                    "goal_rule_possible, goal_audience) "
                    # INSERT ... SELECT does not infer parameter types from the target.
                    "SELECT $1::uuid, $2::text, $5::jsonb, 'approved', $4::timestamptz, "
                    "claimed.id, 'rule:' || claimed.id::text, $4::timestamptz, $6::uuid, "
                    "$7::uuid, $8::smallint, $9::boolean, $10::text, $11::text, $12::boolean, "
                    "$13::jsonb FROM claimed RETURNING id",
                    lineage.effect_id,
                    tool_name,
                    rule_id,
                    now,
                    tool_args,
                    lineage.goal_id,
                    lineage.invocation_id,
                    lineage.depth,
                    lineage.exposed,
                    lineage.origin,
                    lineage.exposure_cause if lineage.exposed else None,
                    rule_possible,
                    audience,
                )
                if claimed is not None:
                    await record_approval_event(
                        connection,
                        ApprovalEventType.ACTION_AUTO_APPROVED,
                        actor="system:capability_broker",
                        action_id=lineage.effect_id,
                        rule_id=rule_id,
                        reason="standing rule matched at goal park",
                        metadata={"tool_name": tool_name, "goal_id": str(lineage.goal_id)},
                        occurred_at=now,
                    )
                    return GoalParkOutcome(lineage.effect_id, rule_id)
        await park_pending_action(
            connection,
            action_id=lineage.effect_id,
            tool_name=tool_name,
            tool_args=tool_args,
            agent_summary=None,
            requested_at=now,
            expires_at=now + _PARK_LIFETIME,
            origin_butler=origin_butler,
            deduplication_key=f"goal-effect:{lineage.effect_id}",
            _record_parking_lineage=False,
        )
        await _set_lineage(connection, lineage, rule_possible, audience)
    return GoalParkOutcome(lineage.effect_id)


async def record_goal_outcome(
    pool: Any,
    goal_id: uuid.UUID,
    action_id: uuid.UUID,
    *,
    status: str,
    receipt_ref: str | None,
) -> bool:
    """Write the broker's settled outcome back onto the approved domain action.

    ``committed`` makes the action ``executed``; any other outcome leaves it
    ``approved`` with a non-null ``execution_result``, which already excludes
    it from legacy dispatch recovery and shows it stalled. Only an approved,
    not-yet-recorded goal action is written; anything else is left alone.
    """
    result = {
        "success": status == "committed",
        "status": status,
        "receipt_ref": receipt_ref,
        "source": "capability_broker",
    }
    succeeded = status == "committed"
    async with pool.acquire() as connection, connection.transaction():
        if succeeded:
            row = await connection.fetchrow(
                "UPDATE pending_actions SET status = $1, execution_result = $2, "
                "decided_at = coalesce(decided_at, clock_timestamp()) "
                "WHERE id = $3 AND goal_id = $4 AND status = $5 "
                f"AND {GOAL_CLAIM_PREDICATE} RETURNING id",
                ActionStatus.EXECUTED.value,
                result,
                action_id,
                goal_id,
                ActionStatus.APPROVED.value,
            )
        else:
            row = await connection.fetchrow(
                "UPDATE pending_actions SET execution_result = $1 "
                "WHERE id = $2 AND goal_id = $3 AND status = 'approved' "
                f"AND {GOAL_CLAIM_PREDICATE} RETURNING id",
                result,
                action_id,
                goal_id,
            )
        if row is None:
            return False
        await record_approval_event(
            connection,
            ApprovalEventType.ACTION_EXECUTION_SUCCEEDED
            if succeeded
            else ApprovalEventType.ACTION_EXECUTION_FAILED,
            actor="system:capability_broker",
            action_id=action_id,
            reason=f"goal effect {status}",
            metadata={"goal_id": str(goal_id), "status": status},
        )
    return True


@dataclass(frozen=True, slots=True)
class GoalDecision:
    """A goal action's status after an owner decision was mirrored onto it."""

    status: str
    tool_args: dict[str, Any] | None = None


async def decide_goal_effect(
    pool: Any,
    goal_id: uuid.UUID,
    action_id: uuid.UUID,
    *,
    approve: bool,
    decided_by: str,
) -> GoalDecision | None:
    """Mirror the owner's decision of a goal action, recorded first by the broker (D13).

    The broker committed the owner's decision receipt before calling this; the domain row
    follows it through the canonical transition, which also fences the action's owner prompts.
    An action whose window elapsed becomes ``expired`` instead, and a decision already mirrored
    (a re-drive) changes nothing. Returns the action's status afterwards, with its stored
    arguments when it is ``approved`` (the broker dispatches exactly those), or None when the
    goal holds no such action. This is the only path that approves a goal action: the legacy
    approve routes refuse one (``goal_fence``).
    """
    async with pool.acquire() as connection, connection.transaction():
        row = await connection.fetchrow(
            "SELECT status FROM pending_actions WHERE id = $1 AND goal_id = $2 FOR UPDATE",
            action_id,
            goal_id,
        )
        if row is None:
            return None
        if row["status"] == ActionStatus.PENDING.value:
            await transition_pending_action(
                connection,
                action_id=action_id,
                target_status=ActionStatus.APPROVED if approve else ActionStatus.REJECTED,
                decided_by=decided_by,
                event_actor=decided_by,
                event_reason="owner decision of a goal effect",
                event_metadata={"goal_id": str(goal_id)},
                _already_in_transaction=True,
            )
        after = await connection.fetchrow(
            "SELECT status, tool_args, execution_result FROM pending_actions WHERE id = $1",
            action_id,
        )
    status = after["status"]
    if status == ActionStatus.APPROVED.value and after["execution_result"] is None:
        stored = after["tool_args"]
        return GoalDecision(status, json.loads(stored) if isinstance(stored, str) else stored)
    return GoalDecision(status)


async def goal_action_states(
    pool: Any, goal_id: uuid.UUID, action_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Current status of each named action of the goal (absent ids are omitted)."""
    if not action_ids:
        return {}
    rows = await pool.fetch(
        "SELECT id, status FROM pending_actions WHERE goal_id = $1 AND id = ANY($2::uuid[])",
        goal_id,
        action_ids,
    )
    return {row["id"]: row["status"] for row in rows}


async def _abandon_unexecuted(connection, action_id: uuid.UUID, goal_id: uuid.UUID) -> bool:
    """An approved goal action that never executed is abandoned by the Stop."""
    row = await connection.fetchrow(
        "UPDATE pending_actions SET status = $1, decided_by = 'system:goal_stop', "
        "decided_at = clock_timestamp() "
        "WHERE id = $2 AND status = $3 AND execution_result IS NULL RETURNING id",
        ActionStatus.ABANDONED.value,
        action_id,
        ActionStatus.APPROVED.value,
    )
    if row is None:
        return False
    await record_approval_event(
        connection,
        ApprovalEventType.ACTION_ABANDONED,
        actor="system:goal_stop",
        action_id=action_id,
        reason="goal stopped",
        metadata={"goal_id": str(goal_id)},
    )
    return True


async def cancel_goal_effects(
    pool: Any, goal_id: uuid.UUID, action_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    """End the named open actions of a stopped goal in one transaction.

    ``action_ids`` are exactly the effects the broker cancelled (never one it
    dispatched or settled, D14), so an approved action whose effect already
    ran is never touched. Pending actions are ``cancelled`` through the
    canonical transition, which also fences their owner prompts; approved
    actions that never executed are ``abandoned``.
    """
    ended: list[uuid.UUID] = []
    if not action_ids:
        return ended
    async with pool.acquire() as connection, connection.transaction():
        rows = await connection.fetch(
            "SELECT id, status FROM pending_actions WHERE goal_id = $1 "
            "AND id = ANY($2::uuid[]) AND status IN ('pending', 'approved') ORDER BY id",
            goal_id,
            action_ids,
        )
        for row in rows:
            if row["status"] == ActionStatus.PENDING.value:
                transition = await transition_pending_action(
                    connection,
                    action_id=row["id"],
                    target_status=ActionStatus.CANCELLED,
                    decided_by="system:goal_stop",
                    event_actor="system:goal_stop",
                    event_reason="goal stopped",
                    event_metadata={"goal_id": str(goal_id)},
                    _already_in_transaction=True,
                )
                changed = transition.changed
            else:
                changed = await _abandon_unexecuted(connection, row["id"], goal_id)
            if changed:
                ended.append(row["id"])
    return ended


async def supersede_goal_card(
    pool: Any, goal_id: uuid.UUID, action_id: uuid.UUID, fact: dict[str, Any]
) -> bool:
    """Replace a parked goal effect's owner card with one that shows a timer wait's envelope.

    The Switchboard registered a timer wait that rides on this effect (bu-dhloi1.305.2). The
    envelope fact is stored on the action row, and the open owner-delivery subject, if any, moves
    to a new generation: every token minted for the card shown before the wait existed refuses as
    ``stale_generation``, and the next presentation is a fresh card carrying the fact and its
    digest. The subject lock follows the action row's, as everywhere else. Idempotent: the same
    digest already stored changes nothing, and a different envelope supersedes the card again. False
    when the goal holds no such pending action or the fact is malformed.
    """
    from butlers.core import owner_delivery as od
    from butlers.core.wait_approval import parse_envelope_fact

    valid = parse_envelope_fact(fact)
    if valid is None:
        return False
    async with pool.acquire() as connection, connection.transaction():
        row = await connection.fetchrow(
            "SELECT goal_envelope FROM pending_actions "
            "WHERE id = $1 AND goal_id = $2 AND status = $3 FOR UPDATE",
            action_id,
            goal_id,
            ActionStatus.PENDING.value,
        )
        if row is None:
            return False
        stored = row["goal_envelope"]
        stored = json.loads(stored) if isinstance(stored, str) else stored
        if stored is not None and stored.get("approval_digest") == valid["approval_digest"]:
            return True
        subject_id = await od.lock_open_subject(
            connection, kind="approval", source_ref=str(action_id)
        )
        if subject_id is not None:
            await od.advance_generation(connection, subject_id)
            # Sent push cards are stale now; the owner is asked again with a fresh one.
            await requeue_push_after_supersede(
                connection, action_id, await connection.fetchval("SELECT clock_timestamp()")
            )
        await connection.execute(
            "UPDATE pending_actions SET goal_envelope = ($2::text)::jsonb WHERE id = $1",
            action_id,
            json.dumps(valid),
        )
    return True
