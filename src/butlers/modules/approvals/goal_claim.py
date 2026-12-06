"""Claim an approved goal action once, for a domain that runs the approved call (RFC 0038 D13).

A broker-forwarded approved effect carries a verified ``approval_ref`` naming the domain's own
``pending_actions`` row. The domain claims that row with one conditional UPDATE before it acts,
so of two assertions for the same ref (a duplicate dispatch) exactly one runs. The approval gate
claims for every gate-wrapped tool; a tool that is not gate-wrapped (calendar) claims here itself.
"""

from __future__ import annotations

import hmac
import json
import uuid
from typing import Any

from butlers.core.capability_json import arguments_digest

#: The marker a domain leaves in ``execution_result`` while it runs an approved goal effect.
#: A non-null result already keeps the action out of legacy dispatch recovery and Stop's
#: abandonment, and makes a second assertion for the same ref find nothing to claim; the
#: broker's write-back replaces it with the settled outcome (``goal_park.record_goal_outcome``).
GOAL_CLAIM_RESULT = {"status": "claimed", "source": "domain_gate"}
GOAL_CLAIM_PREDICATE = (
    "(execution_result IS NULL OR execution_result @> "
    '\'{"status": "claimed", "source": "domain_gate"}\'::jsonb)'
)


async def claim_goal_approval(
    pool: Any, *, approval_ref: Any, goal_id: uuid.UUID | None, tool_name: str, args_digest: str
) -> bool:
    """Claim the approved action named by a verified ``approval_ref``, once.

    ``args_digest`` is the verified wire digest of the call: the broker approved exactly
    those raw arguments. The action row proves the approval was this domain's, for this
    goal and tool, with the same arguments, and is not settled or claimed. The stored
    arguments must digest to the call's digest before anything is claimed, so a mismatch
    claims nothing; the claim itself is one conditional UPDATE, so of two racing
    assertions exactly one gets the row.
    """
    try:
        action_id = uuid.UUID(str(approval_ref))
    except ValueError:
        return False
    row = await pool.fetchrow(
        "SELECT tool_args FROM pending_actions WHERE id = $1 AND goal_id = $2 AND tool_name = $3 "
        "AND status = 'approved' AND execution_result IS NULL",
        action_id,
        goal_id,
        tool_name,
    )
    if row is None:
        return False
    stored = row["tool_args"]
    try:
        if isinstance(stored, str):
            stored = json.loads(stored)
        if not hmac.compare_digest(arguments_digest(stored), args_digest):
            return False
    except (TypeError, ValueError):
        return False
    claimed = await pool.fetchrow(
        "UPDATE pending_actions SET execution_result = $1 "
        "WHERE id = $2 AND goal_id = $3 AND tool_name = $4 "
        "AND status = 'approved' AND execution_result IS NULL RETURNING id",
        GOAL_CLAIM_RESULT,
        action_id,
        goal_id,
        tool_name,
    )
    return claimed is not None
