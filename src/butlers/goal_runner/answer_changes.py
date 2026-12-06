"""Tell the owner a settled invite's accept no longer holds (bu-5ii4gj.8.1).

A goal that settled on an attendee's accept is finished and stays finished. Until the event ends
the echo store keeps being read; when the answer the settle relied on is no longer ``accepted``
the owner gets one ``calendar:invite_answer_changed`` condition for that flip. The condition
carries ids and the closed response value only (never a name, address or title), never reopens
the goal and sends nothing itself.

One condition per flip: the identity is the goal, effect, attendee position and echo revision, so
a later change is a new flip and a repeat pass confirms the same episode. An episode ends when
the event ends or the answer is accepted again (the identity drops out of a complete snapshot),
or when the owner resolves it, after which that flip is never raised again. A pass that could not
read raises nothing and resolves nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from uuid import UUID

import asyncpg

from butlers.core.owner_conditions import Observation, compute_fingerprint, reconcile_snapshot

logger = logging.getLogger(__name__)

CONDITION_SOURCE = "calendar:invite_answer_changed"
IDENTITY_VERSION = 1
Flip = tuple[UUID, UUID, int, str, int]  # goal, effect, attendee index, response, revision


def fingerprint(flip: Flip) -> str:
    goal, effect, index, _, revision = flip
    return compute_fingerprint(
        CONDITION_SOURCE,
        IDENTITY_VERSION,
        {"goal": str(goal), "effect": str(effect), "attendee": index, "revision": revision},
    )


def build_observations(flips: Sequence[Flip]) -> list[Observation]:
    return [
        Observation(
            fingerprint=fingerprint(flip),
            identity_version=IDENTITY_VERSION,
            summary="An invitee's answer changed after you were told they accepted",
            metadata={
                "goal_id": str(flip[0]),
                "effect_id": str(flip[1]),
                "attendee_index": flip[2],
                "response": flip[3],
                "echo_revision": flip[4],
            },
        )
        for flip in flips
    ]


async def raise_answer_changes(pool: asyncpg.Pool, flips: Sequence[Flip], *, complete: bool) -> int:
    """Raise one condition per flip not yet answered by the owner; returns how many were opened.

    ``complete`` is true only when every settled goal's echoes were read and the flip list was
    not truncated: only then may an identity that is no longer a flip resolve.
    """
    resolved = await pool.fetch(
        "SELECT fingerprint FROM public.owner_conditions WHERE source = $1 "
        "AND state = 'resolved' AND fingerprint = ANY($2::text[])",
        CONDITION_SOURCE,
        [fingerprint(f) for f in flips],
    )
    answered = {row["fingerprint"] for row in resolved}
    observations = [o for o in build_observations(flips) if o.fingerprint not in answered]
    transitions = await reconcile_snapshot(
        pool,
        source=CONDITION_SOURCE,
        observations=observations,
        snapshot_complete=complete,
        initial_grace_seconds=0.0,
    )
    return sum(1 for t in transitions if t.transition in ("opened", "reopened"))
