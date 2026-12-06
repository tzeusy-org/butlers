"""The owner's approval of a timer or evidence wait, bound to its effect (RFC 0038 S2.1, d7).

A goal never self-schedules a follow-up without the owner's approval (bu-qlx055 = A). A wait on a
clock instant or a perception transition is such a follow-up, so its ``conditions`` envelope names
one parked effect of its goal and a digest over exactly what the owner must see and approve:

* the effect's stored-arguments digest (the same call the card shows),
* the predicate's digest, the deadline and the wake cap,
* the sorted tags of its leaves (``at``, ``transition``, ...), the "condition kinds" of the card.

The owner's approve of that effect records the digest it was shown (``owner_decision_items``
``envelope_digest``). The wait wakes nothing until the effect's approved receipt carries the
envelope's own digest, so an approval given on a card that never showed the envelope, or showed a
different one, admits nothing. Waits on the goal's own ledger (decision, effect, owner input,
attendee answer) schedule nothing another principal controls and need no such approval (Q6).

Pure; the card (bu-dhloi1.305 T2) and the wake gate both call ``envelope_digest``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: Leaf tags whose wake a third party or the clock controls: a wait naming one needs the tap.
TIMER_TAGS = frozenset({"at", "transition"})


def needs_tap(tags: Iterable[str]) -> bool:
    return not TIMER_TAGS.isdisjoint(tags)


def envelope_digest(
    effect_args_digest: str,
    predicate_digest: str,
    deadline: datetime,
    max_wakes: int,
    tags: Iterable[str],
) -> str:
    """SHA-256 over the canonical envelope the owner approves together with the effect."""
    if deadline.tzinfo is None:
        raise ValueError("an aware deadline is required")
    body = {
        "v": 1,
        "effect": effect_args_digest,
        "predicate": predicate_digest,
        "deadline_us": (deadline.astimezone(UTC) - _EPOCH) // timedelta(microseconds=1),
        "max_wakes": max_wakes,
        "kinds": sorted(set(tags)),
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


#: SQL over a ``wait_envelopes`` row aliased ``e``: true when the envelope needs no tap or the owner
#: approved its effect against exactly this envelope's digest. It needs none only if it is not a
#: ``conditions`` wait, or names no approval effect *and* its stored predicate holds no timer leaf
#: (the tap-free arm fails closed on the predicate, not on a column a writer may have left NULL).
#: "The effect was approved" is never enough: only a receipt that records the digest counts.
TAPPED_SQL = (
    "(e.kind <> 'conditions' OR (e.approval_effect_id IS NULL AND NOT jsonb_path_exists("
    'e.predicate, \'$.** ? (@.tag == "at" || @.tag == "transition")\')) '
    "OR (e.approval_effect_id IS NOT NULL AND EXISTS ("
    "SELECT 1 FROM switchboard.owner_decision_items i "
    "WHERE i.goal_id = e.goal_id AND i.effect_id = e.approval_effect_id "
    "AND i.outcome = 'approved' AND i.envelope_digest = e.approval_digest)))"
)
