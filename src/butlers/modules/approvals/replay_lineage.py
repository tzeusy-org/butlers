"""In-process ``approved_replay`` lineage builder for non-goal approval replay (RFC 0038 D7).

Owner decision ``bu-m1u7zy.22-replay-lineage`` (2026-12-07): domains keep
verify-only keyrings and never accept ``approved_replay`` over the wire. When
the domain's approvals executor replays an owner-decided, still-pending-execution,
non-goal row under domain verification enforcement, it builds a
``VerifiedLineage`` directly from its own ``FOR UPDATE``-locked
``pending_actions`` row.

Admission rules (every check is fail-closed):
- Non-goal row only: ``goal_id IS NULL``, ``goal_invocation_id IS NULL``, and
  ``goal_origin`` is NULL or ``legacy``. Goal effects remain broker-only.
- Still pending execution: ``status == 'approved'`` and ``execution_result IS NULL``.
- Owner-decided only: ``approval_rule_id IS NULL`` and ``decided_by`` names a
  human actor (``human:<non-empty>``). Standing-rule rows (including on Retry)
  and system/role auto-approved rows are refused.
- Exact call binding: stored ``tool_name`` matches and the RFC 8785 canonical
  digest of stored ``tool_args`` matches the arguments being executed.
- Fixed non-owner origin ``approved_replay``: writes never receive owner
  authority, land as ``third_party``, and refuse owner-class authority reports.
- Exposure and D6 taint anchor come from ``park_exposed`` /
  ``(park_taint_goal_id, park_taint_invocation_id)`` recorded at park time; any
  row with no recorded parking lineage (or a malformed taint pointer) fails
  closed as exposed.
"""

from __future__ import annotations

import hmac
import json
import uuid
from typing import Any

from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import (
    APPROVED_REPLAY_ORIGIN,
    APPROVED_REPLAY_PRINCIPAL,
    VerifiedLineage,
)
from butlers.modules.approvals.goal_fence import GOAL_EFFECT_REQUIRES_BROKER, is_goal_effect
from butlers.modules.approvals.models import ActionStatus

APPROVED_REPLAY_REFUSED = "approved_replay_refused"


class ApprovedReplayRefused(ValueError):
    """Raised when a locked pending action is not eligible for ``approved_replay``."""

    def __init__(self, reason: str, message: str, *, code: str = APPROVED_REPLAY_REFUSED) -> None:
        super().__init__(message)
        self.reason = reason
        self.code = code


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if hasattr(row, "get"):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_optional_uuid(value: Any) -> tuple[uuid.UUID | None, bool]:
    """Return ``(uuid_or_none, ok)``; ``ok`` is False only on an unreadable non-null value."""
    if value is None:
        return None, True
    if isinstance(value, uuid.UUID):
        return value, True
    if isinstance(value, str):
        try:
            return uuid.UUID(value), True
        except ValueError:
            return None, False
    return None, False


def _canonical_digest(raw_args: Any) -> str:
    """Compute the RFC 8785 digest of a JSON-object tool argument mapping."""
    if isinstance(raw_args, str):
        raw_args = json.loads(raw_args)
    if not isinstance(raw_args, dict):
        raise ValueError("tool arguments must be a JSON object")
    safe = json.loads(json.dumps(raw_args, default=str))
    if not isinstance(safe, dict):
        raise ValueError("tool arguments must be a JSON object")
    return arguments_digest(safe)


def is_human_decided(row: Any) -> bool:
    """True only when the row has no approval rule and was decided by a human actor."""
    if _row_get(row, "approval_rule_id") is not None:
        return False
    decided_by = _row_get(row, "decided_by")
    if not isinstance(decided_by, str) or not decided_by.startswith("human:"):
        return False
    return bool(decided_by[len("human:") :].strip())


def build_approved_replay_lineage(
    row: Any,
    *,
    action_id: uuid.UUID,
    tool_name: str,
    tool_args: dict[str, Any],
    capability_name: str | None = None,
) -> VerifiedLineage:
    """Build an in-process ``approved_replay`` lineage from a locked ``pending_actions`` row.

    Raises ``ApprovedReplayRefused`` if any admission check fails.
    """
    if row is None:
        raise ApprovedReplayRefused("action_not_found", f"Action not found: {action_id}")

    row_id = _row_get(row, "id")
    if row_id is not None:
        parsed_row_id, row_id_ok = _parse_optional_uuid(row_id)
        if not row_id_ok or parsed_row_id != action_id:
            raise ApprovedReplayRefused(
                "action_id_mismatch",
                f"Locked row id does not match action {action_id}",
            )

    # 1. Non-goal row only; goal effects stay broker-only.
    goal_origin = _row_get(row, "goal_origin")
    if (
        is_goal_effect(row)
        or _row_get(row, "goal_invocation_id") is not None
        or goal_origin not in (None, "legacy")
    ):
        raise ApprovedReplayRefused(
            "goal_effect",
            f"Action {action_id} is a goal effect; only the capability broker may run it",
            code=GOAL_EFFECT_REQUIRES_BROKER,
        )

    # 2. Still pending execution: status == 'approved' and execution_result IS NULL.
    status = _row_get(row, "status")
    if status != ActionStatus.APPROVED.value:
        raise ApprovedReplayRefused(
            "not_approved",
            f"Action {action_id} is not eligible for approved replay from status '{status}'",
        )
    if _row_get(row, "execution_result") is not None:
        raise ApprovedReplayRefused(
            "already_attempted",
            f"Action {action_id} already has an execution result and is not pending execution",
        )

    # 3. Owner-decided only; standing-rule rows (including via Retry) are refused.
    if _row_get(row, "approval_rule_id") is not None:
        raise ApprovedReplayRefused(
            "rule_approved",
            f"Action {action_id} was rule-approved and cannot replay under approved_replay",
        )
    if not is_human_decided(row):
        raise ApprovedReplayRefused(
            "not_owner_decided",
            f"Action {action_id} is not owner-decided and cannot replay under approved_replay",
        )

    # 4. Tool name and RFC 8785 stored-args digest must match exactly.
    stored_tool_name = _row_get(row, "tool_name")
    if stored_tool_name != tool_name:
        raise ApprovedReplayRefused(
            "tool_mismatch",
            f"Action {action_id} tool '{stored_tool_name}' does not match '{tool_name}'",
        )
    try:
        stored_digest = _canonical_digest(_row_get(row, "tool_args"))
        call_digest = _canonical_digest(tool_args)
    except (TypeError, ValueError) as exc:
        raise ApprovedReplayRefused(
            "args_digest_mismatch",
            f"Action {action_id} stored arguments could not be digested: {exc}",
        ) from exc
    if not hmac.compare_digest(stored_digest, call_digest):
        raise ApprovedReplayRefused(
            "args_digest_mismatch",
            f"Action {action_id} argument digest does not match stored approval arguments",
        )

    # 5. Exposure and D6 taint anchor from the parking lineage (fail closed as exposed).
    raw_exposed = _row_get(row, "park_exposed")
    raw_taint_goal = _row_get(row, "park_taint_goal_id")
    raw_taint_inv = _row_get(row, "park_taint_invocation_id")
    taint_goal, goal_ok = _parse_optional_uuid(raw_taint_goal)
    taint_inv, inv_ok = _parse_optional_uuid(raw_taint_inv)
    has_any_taint = raw_taint_goal is not None or raw_taint_inv is not None
    if goal_ok and inv_ok and taint_goal is not None and taint_inv is not None:
        taint_pair: tuple[uuid.UUID | None, uuid.UUID | None] = (taint_goal, taint_inv)
    else:
        taint_pair = (None, None)
    exposed = True if (raw_exposed is not False or has_any_taint) else False

    return VerifiedLineage(
        goal_id=None,
        invocation_id=None,
        depth=0,
        origin=APPROVED_REPLAY_ORIGIN,
        exposed=exposed,
        capability=capability_name or tool_name,
        args_digest=stored_digest,
        call_id=uuid.uuid4(),
        effect_id=None,
        approval_ref=str(action_id),
        principal=APPROVED_REPLAY_PRINCIPAL,
        conditional=None,
        wire_verified=False,
        taint_goal_id=taint_pair[0],
        taint_invocation_id=taint_pair[1],
    )


__all__ = [
    "APPROVED_REPLAY_REFUSED",
    "ApprovedReplayRefused",
    "build_approved_replay_lineage",
    "is_human_decided",
]
