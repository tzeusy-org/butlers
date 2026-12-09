"""Real-PostgreSQL proof of a goal effect's card token on the owner-decision path (bu-dhloi1.305.3).

The subject, presentation, token and approval row are the real ledger; the owner-decision path is a
recording double (``tests/capability_broker`` proves what the real one does). What is proven here:
a refusal rolls the subject CAS back and leaves the token redeemable, and a decision is driven
only after the redeem's transaction committed.
"""

from __future__ import annotations

import shutil
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from butlers.api.routers import approvals as routes
from butlers.capability_broker.owner_decisions import OwnerDecisionRefused
from butlers.core import owner_delivery as od
from tests.integration.test_owner_delivery_ledger import (  # noqa: F401
    _park,
    _present,
    ledger_pool,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

GOAL = uuid.uuid4()
EFFECT = uuid.uuid4()


class _Decisions:
    live = True

    def __init__(self, pool: Any, action_id: uuid.UUID, refuse: str | None = None) -> None:
        self.pool, self.action_id, self.refuse = pool, action_id, refuse
        self.seen_when_driven: tuple[str, str] | None = None
        self.recorded: list[str] = []

    async def effect_for_approval(self, goal_id: Any, approval_ref: str) -> uuid.UUID:
        return EFFECT

    async def record(self, goal_id, effect_id, owner, decision, shown_envelope=None):
        if self.refuse:
            raise OwnerDecisionRefused(self.refuse)
        self.recorded.append(decision)
        return SimpleNamespace(
            effect_id=effect_id, outcome="approved" if decision == "approve" else "rejected"
        )

    async def drive(self, decided: Any) -> None:
        # Another connection sees only committed state: the subject must already be decided.
        row = await self.pool.fetchrow(
            "SELECT state, decision FROM public.owner_delivery_subjects WHERE source_ref = $1",
            str(self.action_id),
        )
        self.seen_when_driven = (row["state"], row["decision"])


async def _goal_action(pool: Any) -> tuple[uuid.UUID, dict[str, od.Presentation]]:
    action_id = await _park(pool, card=True)
    await pool.execute(
        "UPDATE pending_actions SET goal_id = $2, goal_invocation_id = $3, goal_depth = 0, "
        "goal_exposed = false, goal_origin = 'owner' WHERE id = $1",
        action_id,
        GOAL,
        uuid.uuid4(),
    )
    _, cards = await _present(pool, action_id, "telegram")
    return action_id, cards


async def _approve(pool: Any, action_id: uuid.UUID, token: str, decisions: Any) -> Any:
    return await routes.approve_owning_action(
        parsed_id=action_id,
        actor_id="owner:synthetic",
        edits=None,
        action_butler="relationship",
        target_pool=pool,
        db_mgr=object(),
        mcp_mgr=object(),
        owner_delivery_token=token,
        owner_delivery_surface="telegram",
        owner_decisions=decisions,
    )


async def _state(pool: Any, action_id: uuid.UUID, token: str) -> tuple[Any, ...]:
    subject = await pool.fetchrow(
        "SELECT state, generation FROM public.owner_delivery_subjects WHERE source_ref = $1",
        str(action_id),
    )
    consumed = await pool.fetchval(
        "SELECT consumed_at IS NOT NULL FROM public.owner_delivery_tokens WHERE verifier = $1",
        od.token_verifier(token),
    )
    status = await pool.fetchval("SELECT status FROM pending_actions WHERE id = $1", action_id)
    return subject["state"], subject["generation"], consumed, status


async def test_a_refused_owner_decision_rolls_the_subject_back_and_keeps_the_token(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, cards = await _goal_action(pool)
    token = cards["telegram"].tokens["approve"]
    before = await _state(pool, action_id, token)

    with pytest.raises(HTTPException) as refused:
        await _approve(pool, action_id, token, _Decisions(pool, action_id, "stale"))

    assert refused.value.detail == {"error": "owner_delivery_refused", "reason": "decision_stale"}
    assert await _state(pool, action_id, token) == before
    assert before[0] != "decided" and before[2] is False

    # The same token still decides once the refusal's cause is gone.
    decisions = _Decisions(pool, action_id)
    await _approve(pool, action_id, token, decisions)
    assert decisions.recorded == ["approve"]
    assert (await _state(pool, action_id, token))[:3] == ("decided", before[1] + 1, True)


async def test_the_decision_is_driven_only_after_the_redeem_committed(ledger_pool) -> None:  # noqa: F811
    pool = ledger_pool
    action_id, cards = await _goal_action(pool)
    decisions = _Decisions(pool, action_id)

    await _approve(pool, action_id, cards["telegram"].tokens["approve"], decisions)

    assert decisions.seen_when_driven == ("decided", "approve")


async def test_a_failing_audit_append_leaves_the_decision_unrecorded(ledger_pool) -> None:  # noqa: F811
    """The decision is the last write before the commit: nothing earlier may still roll it back."""
    from unittest.mock import AsyncMock, patch

    from butlers.api.routers.audit import AuditTableNotAvailableError

    pool = ledger_pool
    action_id, cards = await _goal_action(pool)
    token = cards["telegram"].tokens["approve"]
    before = await _state(pool, action_id, token)
    decisions = _Decisions(pool, action_id)

    with (
        patch.object(
            routes.audit_router, "append", AsyncMock(side_effect=AuditTableNotAvailableError)
        ),
        pytest.raises(AuditTableNotAvailableError),
    ):
        await _approve(pool, action_id, token, decisions)

    assert decisions.recorded == [] and decisions.seen_when_driven is None
    assert await _state(pool, action_id, token) == before

    await _approve(pool, action_id, token, decisions)  # the token is still redeemable
    assert decisions.recorded == ["approve"]


async def test_an_unexpected_error_while_recording_is_a_409_and_rolls_back(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, cards = await _goal_action(pool)
    token = cards["telegram"].tokens["approve"]
    before = await _state(pool, action_id, token)

    class _Broken(_Decisions):
        async def record(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("database went away")

    with pytest.raises(HTTPException) as refused:
        await _approve(pool, action_id, token, _Broken(pool, action_id))

    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "error": "owner_delivery_refused",
        "reason": "decision_unavailable",
    }
    assert await _state(pool, action_id, token) == before
