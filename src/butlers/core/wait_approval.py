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
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from butlers.core.delivery_rendering import defang_delivery_text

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


FACT_VERSION = 1
_DIGEST = re.compile(r"[0-9a-f]{64}")
_KIND = re.compile(r"[a-z_]{1,24}")
_FACT_KEYS = frozenset({"v", "approval_digest", "deadline", "max_wakes", "kinds"})


def envelope_fact(
    approval_digest: str, deadline: datetime, max_wakes: int, tags: Iterable[str]
) -> dict[str, Any]:
    """The server-built terms of a timer wait, as the effect's card carries them.

    Only closed, daemon-derived values: the horizon, the wake cap, the leaf kinds and the digest
    the owner's approval must record. No model-authored text, so nothing on the card is a lure.
    """
    if deadline.tzinfo is None:
        raise ValueError("an aware deadline is required")
    return {
        "v": FACT_VERSION,
        "approval_digest": approval_digest,
        "deadline": deadline.astimezone(UTC).isoformat(),
        "max_wakes": max_wakes,
        "kinds": sorted(set(tags)),
    }


def parse_envelope_fact(raw: object) -> dict[str, Any] | None:
    """The fact when it is exactly well formed, else None (the card then shows no envelope)."""
    if not isinstance(raw, Mapping) or set(raw) != _FACT_KEYS or raw["v"] != FACT_VERSION:
        return None
    digest, deadline, wakes, kinds = (
        raw[k] for k in ("approval_digest", "deadline", "max_wakes", "kinds")
    )
    if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
        return None
    if type(wakes) is not int or wakes < 1:
        return None
    if not isinstance(kinds, list) or not kinds:
        return None
    if not all(isinstance(k, str) and _KIND.fullmatch(k) for k in kinds):
        return None
    try:
        moment = datetime.fromisoformat(deadline)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        return None
    return dict(raw)


def render_envelope_fact(fact: Mapping[str, Any]) -> list[str]:
    """The card lines for a well-formed fact; kinds are defanged so no client links them."""
    moment = datetime.fromisoformat(fact["deadline"]).astimezone(UTC)
    return [
        f"Wakes this goal on its own, no later than {moment:%Y-%m-%d %H:%M} UTC",
        f"At most {fact['max_wakes']} wakes",
        "Wakes on: " + ", ".join(defang_delivery_text(kind) for kind in fact["kinds"]),
    ]
