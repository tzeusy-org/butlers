"""What ``goal.wait_until`` may wait on: the goal's own ledger (RFC 0038 S2.2, S4).

bu-dhloi1.305 PR1 and PR2b. A lead may end its turn waiting on a closed S4 predicate over its own
goal:

* ``decision``: the owner's decision on one of its parked approvals;
* ``effect_settled``: the settlement of one of its effects;
* ``owner_input``: the owner's reply to one of its live prompts. Wake admission joins that reply
  to the waiting goal as an unread inbox row, and the feed turns the row into the leaf's event.

* ``attendee_response``: a third party's answer to the goal's own calendar invite, as a closed
  enum only (bu-5ii4gj.8.1). The echo is stamped at ingestion with the label of "attendee #n of
  effect X", which is never the owner, so a wake from it is exposed.

Those leaves need no approval, since they read only rows this goal already owns and can wake it
on nothing another principal controls. ``at`` and ``transition`` are clock and perception
subscriptions: the goal schedules a follow-up, so the ledger admits them only with the owner's tap
(``core/wait_approval``, bu-dhloi1.305 T1), and a transition names only the live owner.

The grant and the registration snapshot are derived from the goal's ledger rows, never from the
model:

* the decisions a leaf may name are the effects that went through approval;
* the effects it may name are all of the goal's effects;
* the prompts it may name are the goal's committed owner prompts still accepting input.

Each effect status maps to the S4 value it already shows. A prompt shows input while a reply to
it sits unread in the goal's inbox, so a reply a lead already read never wakes the goal again.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from butlers.conditions import ConditionEvent, Grant, PredicateError, Snapshot
from butlers.conditions import predicate as ast
from butlers.core.goal_labels import Label

#: The most wakes one wait may grant its goal, and how far past admission it may run.
MAX_WAKES = 6
HORIZON = timedelta(days=45)
OWN_TAGS = frozenset(
    {"decision", "effect_settled", "owner_input", "attendee_response", "at", "transition"}
)
#: Every attendee leaf also fires on a deletion: the owner removing the event is an ordinary fire
#: that wakes one lead, never a silent end (REQ-calendar-invite-await-004, 007).
CANCELLED = "cancelled"

# An approval effect's status as the owner's decision: past ``parked`` the call was approved,
# whatever its dispatch did since; the domain's ends are the decision itself. ``refused`` is
# policy, not a decision.
_DECIDED = {
    "approved": "approved",
    "dispatched": "approved",
    "committed": "approved",
    "failed": "approved",
    "unknown": "approved",
    "rejected": "rejected",
    "expired": "expired",
    "cancelled": "cancelled",
}
# An effect's status once it can no longer change (D11): an effect that never ran is cancelled.
_SETTLED = {
    "committed": "succeeded",
    "failed": "failed",
    "unknown": "unknown",
    "cancelled": "cancelled",
    "rejected": "cancelled",
    "expired": "cancelled",
    "refused": "cancelled",
}


#: The decision an owner edit records on the stored call. It is neither approval nor refusal of
#: that call, so no S4 outcome matches it; the edited call is a new effect of its own.
EDITED = "edited"


@dataclass(frozen=True, slots=True)
class OwnEffect:
    """One of the goal's effect rows: canonical id, status, whether it parked for approval,
    whether it is a live owner prompt (committed, to the owner, still accepting input), and
    whether the owner edited it (recorded ``rejected``, the edit dispatched as a new effect
    under the same approval)."""

    id: str
    status: str
    approval: bool
    prompt: bool = False
    edited: bool = False
    label: Label | None = None  # the effect row's S1 label; None is missing provenance

    @property
    def decision(self) -> str | None:
        """The owner's decision this approval effect shows, if any."""
        if not self.approval:
            return None
        return EDITED if self.edited else _DECIDED.get(self.status)


@dataclass(frozen=True, slots=True)
class OwnReply:
    """An unread owner reply in the goal's inbox: the row id, the prompt it answers, and when."""

    id: str
    goal_id: str
    binding: str
    at: datetime
    # The inbox row's S1 label: the answered prompt's, the owner's, and any outside content the
    # reply carried (a forwarded or quoted span exposes it). None is missing provenance.
    label: Label | None = None


@dataclass(frozen=True, slots=True)
class OwnAttendee:
    """A recorded attendee of one of the goal's committed invites and its current echo.

    ``response`` is None until an explicit answer exists. ``measurable`` is False when the echo
    read could not be matched (a ref written under another key version): its leaf is unknown.
    """

    effect_id: str
    index: int
    response: str | None = None
    revision: int = 0
    changed_at: datetime | None = None
    measurable: bool = True

    @property
    def key(self) -> str:
        return f"{self.effect_id}:{self.index}"

    @property
    def label(self) -> Label:
        """An opaque external principal, "attendee #n of effect X": no address, never the owner."""
        principal = frozenset({f"external:attendee-{self.effect_id}-{self.index}"})
        return Label(principal, principal, frozenset())


@dataclass(frozen=True, slots=True)
class Named:
    """The ledger rows a predicate names, each checked against the goal before recording."""

    decisions: frozenset[str]
    effects: frozenset[str]
    inputs: frozenset[str]
    goals: frozenset[str]
    attendees: frozenset[str] = frozenset()
    #: Each transition leaf's subject; None (any subject) is named as ``None``.
    subjects: frozenset[str | None] = frozenset()


def own_predicate(value: object) -> dict:
    """The canonical predicate, or ``PredicateError`` when it is not S4 or not goal-own."""
    canonical = ast.validate(value)
    for leaf in ast.leaves(canonical):
        if leaf.tag not in OWN_TAGS:
            raise PredicateError(f"{leaf.tag} is not a goal-own leaf")
    return _with_cancelled(canonical)


def _with_cancelled(node: dict) -> dict:
    """Every attendee leaf also fires on ``cancelled``, whatever the model named."""
    if node["tag"] in ("all", "any"):
        return {**node, "children": [_with_cancelled(child) for child in node["children"]]}
    if node["tag"] == "attendee_response" and CANCELLED not in node["response_in"]:
        return {**node, "response_in": [*node["response_in"], CANCELLED]}
    return node


def settles_on_accept(predicate: dict) -> bool:
    """Whether the (canonical) predicate holds an attendee leaf that waits on acceptance only.

    Registration adds ``cancelled`` to every attendee leaf, so "accept-only" is the leaf whose
    answers are exactly ``accepted`` and ``cancelled``: the lead named nothing else.
    """
    return any(
        leaf.tag == "attendee_response" and set(leaf.body["response_in"]) == {"accepted", CANCELLED}
        for leaf in ast.leaves(predicate)
    )


def armed_against(predicate: dict, attendees: Iterable[OwnAttendee]) -> dict:
    """The echo state a generation is armed against, for its registration cursor (REQ-008).

    ``cursors`` is the per-source floor: an echo event at or below the change position of an echo
    the snapshot already counted never fires this generation again. ``revisions`` records the
    revision of each named attendee's echo, so a later reading can tell a flip from a repeat.
    Empty when no named attendee has answered.
    """
    keys = named(predicate).attendees
    armed = [a for a in attendees if a.key in keys and a.response is not None and a.changed_at]
    if not armed:
        return {"cursors": {}, "revisions": {}}
    position = max(int(a.changed_at.timestamp() * 1_000_000) for a in armed)  # type: ignore[union-attr]
    return {
        "cursors": {ast.SOURCE_INVITE: position},
        "revisions": {a.key: a.revision for a in armed},
    }


def named(predicate: dict) -> Named:
    """The decision subjects, effect ids, prompt bindings and goals the predicate names."""
    leaves = list(ast.leaves(predicate))
    inputs = [leaf.body for leaf in leaves if leaf.tag == "owner_input"]
    return Named(
        decisions=frozenset(leaf.body["subject_id"] for leaf in leaves if leaf.tag == "decision"),
        effects=frozenset(
            leaf.body["effect_id"] for leaf in leaves if leaf.tag == "effect_settled"
        ),
        inputs=frozenset(body["binding_ref"] for body in inputs),
        goals=frozenset(body["goal_id"] for body in inputs),
        attendees=frozenset(
            f"{leaf.body['effect_id']}:{leaf.body['attendee_index']}"
            for leaf in leaves
            if leaf.tag == "attendee_response"
        ),
        subjects=frozenset(leaf.body["subject"] for leaf in leaves if leaf.tag == "transition"),
    )


def transition_streams(predicate: dict) -> frozenset[tuple[str, UUID | None]]:
    """The ``(kind, subject)`` of each transition leaf: what the perception reader must read."""
    return frozenset(
        (leaf.body["kind"], None if leaf.body["subject"] is None else UUID(leaf.body["subject"]))
        for leaf in ast.leaves(predicate)
        if leaf.tag == "transition"
    )


def grant_for(
    goal_id: str,
    predicate: dict,
    effects: Iterable[OwnEffect],
    attendees: Iterable[OwnAttendee] = (),
) -> Grant:
    """The server-derived subscription grant: the predicate's sources over this goal's rows."""
    effects = tuple(effects)
    return Grant(
        goal_id=goal_id,
        sources=ast.sources(predicate),
        decisions=frozenset(e.id for e in effects if e.approval),
        effects=frozenset(e.id for e in effects),
        bindings=frozenset(e.id for e in effects if e.prompt),
        attendees=frozenset(a.key for a in attendees),
        # Which subjects a goal may watch is the ledger's check (the live owner only), made
        # before registration; the grant records what that check let through.
        subjects=named(predicate).subjects,
    )


def events_for(
    effects: Iterable[tuple[OwnEffect, datetime]],
    replies: Iterable[OwnReply] = (),
    attendees: Iterable[OwnAttendee] = (),
) -> list[ConditionEvent]:
    """The goal's own events, from each effect's current status and its unread replies.

    The same mappings as the registration snapshot. A decision event names the effect id as
    its ``subject_id``, which is what a ``decision`` leaf binds. Each effect event's id is
    derived from its source, effect and value, so a redelivered event is the same event; its
    position is the status change time in microseconds. The facts are monotonic (a decision is
    made once, a settled effect stays settled), so feeding current state never loses or invents
    a fire. The one exception is an approval that becomes an edit once ``execute_approved``
    records it; that flip is a real new fact and may fire (bu-dhloi1.325). A reply's event is
    its inbox row: one event per row, positioned at its arrival. An attendee's event is its
    current echo at its revision (the id names source, effect, attendee, value and revision, so a
    redelivery is the same event), positioned at the echo's last change and stamped here, at
    ingestion, with the "attendee #n of effect X" label, so nothing unlabelled reaches the
    evaluator. An attendee whose echo could not be matched is an unmeasurable event.
    """
    events: list[ConditionEvent] = []
    for effect, changed_at in effects:
        position = int(changed_at.timestamp() * 1_000_000)
        if (outcome := effect.decision) is not None:
            events.append(
                _event(ast.SOURCE_DECISION, "decision", effect, outcome, position, changed_at)
            )
        if (status := _SETTLED.get(effect.status)) is not None:
            events.append(
                _event(ast.SOURCE_EFFECT, "effect_settled", effect, status, position, changed_at)
            )
    for attendee in attendees:
        if attendee.response is None and attendee.measurable:
            continue  # no explicit answer yet: nothing happened
        # An unmeasurable reading happens now: its stored change position may sit at or below the
        # armed floor, which would drop it and let a stale FALSE stand through an outage.
        changed = (
            datetime.now(UTC)
            if not attendee.measurable
            else attendee.changed_at or datetime.now(UTC)
        )
        value = attendee.response or "unknown"
        events.append(
            ConditionEvent(
                id=str(
                    uuid5(
                        NAMESPACE_URL,
                        f"butlers:goal-event:{ast.SOURCE_INVITE}:{attendee.key}:{value}:"
                        f"{attendee.revision}",
                    )
                ),
                source=ast.SOURCE_INVITE,
                position=int(changed.timestamp() * 1_000_000),
                at=changed,
                tag="attendee_response",
                data={
                    "effect_id": attendee.effect_id,
                    "attendee_index": attendee.index,
                    "response": value,
                    "revision": attendee.revision,
                },
                measurable=attendee.measurable,
                label=attendee.label,
            )
        )
    for reply in replies:
        events.append(
            ConditionEvent(
                id=str(uuid5(NAMESPACE_URL, f"butlers:goal-event:{ast.SOURCE_INBOX}:{reply.id}")),
                source=ast.SOURCE_INBOX,
                position=int(reply.at.timestamp() * 1_000_000),
                at=reply.at,
                tag="owner_input",
                data={"goal_id": reply.goal_id, "binding_ref": reply.binding},
                label=reply.label,
            )
        )
    return events


def snapshot_label(
    predicate: dict,
    effects: Iterable[OwnEffect],
    replies: Iterable[OwnReply] = (),
    attendees: Iterable[OwnAttendee] = (),
) -> Label | None:
    """The S1 label of the rows a registration snapshot reads for ``predicate``: every effect
    it names and every unread reply to a prompt it names. None when any is unlabelled, or none
    is named (nothing it reads can hold a data leaf)."""
    refs = named(predicate)
    names = refs.decisions | refs.effects
    rows = [e.label for e in effects if e.id in names]
    rows += [r.label for r in replies if r.binding in refs.inputs and r.goal_id in refs.goals]
    # An echo already present when the wait registers holds its leaf with its own label.
    rows += [a.label for a in attendees if a.key in refs.attendees and a.response is not None]
    labels = [label for label in rows if label is not None]
    if not labels or len(labels) != len(rows):
        return None
    joined = labels[0]
    for label in labels[1:]:
        joined = joined.join(label)
    return joined


def _event(
    source: str, tag: str, effect: OwnEffect, value: str, position: int, at: datetime
) -> ConditionEvent:
    effect_id = effect.id
    data = (
        {"subject_id": effect_id, "outcome": value}
        if tag == "decision"
        else {"effect_id": effect_id, "status": value}
    )
    return ConditionEvent(
        id=str(uuid5(NAMESPACE_URL, f"butlers:goal-event:{source}:{effect_id}:{value}")),
        source=source,
        position=position,
        at=at,
        tag=tag,
        data=data,
        label=effect.label,
    )


def snapshot_for(
    now: datetime,
    effects: Iterable[OwnEffect],
    inputs: Iterable[str] = (),
    label: Label | None = None,
    attendees: Iterable[OwnAttendee] = (),
) -> Snapshot:
    """The registration snapshot, read under the goal lock: what each effect already shows, and
    ``inputs``, the prompts with an unread reply in the goal's inbox. ``label`` is the label of
    the rows read (``snapshot_label``); None is missing provenance."""
    decisions: dict[str, str] = {}
    settled: dict[str, str] = {}
    for effect in effects:
        if (outcome := effect.decision) is not None:
            decisions[effect.id] = outcome
        if (status := _SETTLED.get(effect.status)) is not None:
            settled[effect.id] = status
    return Snapshot(
        now=now,
        decisions=decisions,
        inputs=frozenset(inputs),
        effects=settled,
        attendees={a.key: a.response for a in attendees if a.response is not None},
        label=label,
    )
