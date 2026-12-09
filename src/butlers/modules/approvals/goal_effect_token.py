"""A goal effect card token decides through the owner-decision path once live (bu-dhloi1.305.3).

A parked goal effect is a ``pending_actions`` row with goal lineage. Its owner card token used to
flip that row alone (``approvals_ops.approve_action`` / ``reject_action``), which left the goal's
own ledger without an owner-decision receipt: a timer wait the effect carried could never record
the envelope digest its card showed (``core/wait_approval``), and a rejection never ended the wait.

With ``OWNER_DECISIONS_LIVE`` on and an :class:`OwnerDecisions` wired, the token's decision is
instead recorded by :meth:`OwnerDecisions.record` (the receipt, the effect's ledger transition and
a rejected effect's timer wait, committed on the broker's own connection). The mirror to the
domain row and the dispatch are step 2 and 3 (:meth:`OwnerDecisions.drive`), run only after the
redeem's transaction has committed: the redeem holds the subject and the approval row, and the
domain mirror would wait on both. A crash in between is finished by ``redrive``. With the path
dark, nothing here runs and the legacy decision is unchanged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from butlers.capability_broker.owner_decisions import (
    Decided,
    OwnerContext,
    OwnerDecisionRefused,
    OwnerDecisions,
)
from butlers.modules.approvals.goal_fence import is_goal_effect

logger = logging.getLogger(__name__)


def routes_through_owner_decisions(decisions: OwnerDecisions | None, action_row: Any) -> bool:
    """Whether a card token for this action decides through the owner-decision path."""
    return decisions is not None and bool(decisions.live) and is_goal_effect(action_row)


@dataclass
class GoalEffectDecision:
    """One goal-effect card token's decision: step 1 inside the redeem, steps 2-3 after it."""

    decisions: OwnerDecisions
    goal_id: UUID
    action_id: UUID
    owner: OwnerContext
    shown_envelope: str | None = None
    decided: Decided | None = None

    async def record(self, action: str) -> dict[str, Any]:
        """Step 1 for the redeem's ``decide`` callback; raises :class:`OwnerDecisionRefused`."""
        try:
            effect_id = await self.decisions.effect_for_approval(self.goal_id, str(self.action_id))
            if effect_id is None:
                raise OwnerDecisionRefused("resource")
            self.decided = await self.decisions.record(
                self.goal_id,
                effect_id,
                self.owner,
                action,
                self.shown_envelope if action == "approve" else None,
            )
        except OwnerDecisionRefused:
            raise
        except Exception:
            # A broker refusal or a failed read or write is not a decision: answer 409 with a
            # closed reason, never 500, and let the caller roll the redeem back.
            logger.warning(
                "goal effect owner decision unavailable goal=%s", self.goal_id, exc_info=True
            )
            raise OwnerDecisionRefused("unavailable") from None
        return {"id": str(self.action_id), "status": self.decided.outcome}

    async def drive(self) -> None:
        """Steps 2 and 3 after the redeem committed. Never raises: ``redrive`` finishes it."""
        if self.decided is None:
            return
        try:
            await self.decisions.drive(self.decided)
        except Exception:
            logger.warning(
                "goal effect owner decision not driven yet goal=%s effect=%s",
                self.goal_id,
                self.decided.effect_id,
                exc_info=True,
            )


def refusal_reason(refused: OwnerDecisionRefused) -> str:
    """The closed ``owner_delivery_refused`` reason of a refused owner decision."""
    return f"decision_{refused.reason}"
