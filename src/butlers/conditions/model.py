"""Immutable values crossing the conditions evaluator seams (RFC 0038 S4)."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import NAMESPACE_URL, UUID, uuid5

from butlers.core.goal_labels import Label
from butlers.perception.model import canonical


class Tri(StrEnum):
    """Three-valued result. ``unknown`` is never collapsed into ``false``."""

    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"


class State(StrEnum):
    OPEN = "open"
    FIRED = "fired"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Grant:
    """What a goal may subscribe to. Server-derived by the caller, never model-supplied."""

    goal_id: str
    sources: frozenset[str]
    decisions: frozenset[str] = frozenset()
    effects: frozenset[str] = frozenset()
    bindings: frozenset[str] = frozenset()
    subjects: frozenset[str | None] = frozenset()
    # ``<effect_id>:<attendee_index>`` of the goal's own recorded invite attendees (bu-5ii4gj.8.1).
    attendees: frozenset[str] = frozenset()

    @property
    def digest(self) -> str:
        body = {
            "goal_id": self.goal_id,
            "sources": sorted(self.sources),
            "decisions": sorted(self.decisions),
            "effects": sorted(self.effects),
            "bindings": sorted(self.bindings),
            "subjects": sorted(s or "" for s in self.subjects),
            "null_subject": None in self.subjects,
        }
        if self.attendees:  # absent when empty, so every earlier grant digest is unchanged
            body["attendees"] = sorted(self.attendees)
        return hashlib.sha256(canonical(body).encode()).hexdigest()


@dataclass(frozen=True)
class ConditionEvent:
    """A trusted source event. Producers (perception, goal ledger) own authenticity."""

    id: str
    source: str
    position: int
    at: datetime
    tag: str  # decision | owner_input | effect_settled | attendee_response | transition
    data: Mapping[str, object]
    measurable: bool = True
    late: bool = False
    retracted: bool = False
    record: bool = False  # a retraction record itself, never a transition
    # The S1 label of the row the producer read it from. None (an unlabelled producer) is
    # missing provenance: a fire it holds joins the unknown label.
    label: Label | None = None

    def __post_init__(self) -> None:
        if str(UUID(self.id)) != self.id:
            raise ValueError("condition event id must be a canonical UUID")


@dataclass(frozen=True)
class ClockReading:
    zone: str
    basis: str  # owner | home | utc_fallback
    source: str
    observed_at: datetime


@dataclass(frozen=True)
class Snapshot:
    """Current consistent state used at registration to avoid a lost wake."""

    now: datetime
    decisions: Mapping[str, str] = field(default_factory=dict)
    inputs: frozenset[str] = frozenset()
    effects: Mapping[str, str] = field(default_factory=dict)
    # ``<effect_id>:<attendee_index>`` to the attendee's current echo value (bu-5ii4gj.8.1).
    attendees: Mapping[str, str] = field(default_factory=dict)
    unmeasurable: frozenset[str] = frozenset()  # source names
    generation: int = 0  # source snapshot generation recorded in the receipt
    # The S1 label of the rows read for it; None is missing provenance (the unknown label).
    label: Label | None = None


@dataclass(frozen=True)
class Instance:
    id: str
    predicate: dict
    predicate_digest: str
    goal_id: str
    grant_digest: str
    source_boundary: tuple[str, ...]
    starts_at: datetime
    expires_at: datetime
    generation: int
    state: State = State.OPEN
    result: Tri = Tri.FALSE
    leaves: Mapping[str, Tri] = field(default_factory=dict)
    cursors: Mapping[str, int] = field(
        default_factory=dict
    )  # advancing high-water, receipts/resume
    floor: Mapping[str, int] = field(default_factory=dict)  # immutable exclusive replay floor
    version: int = 0
    # S1 label snapshot taken at registration. Immutable and part of the boundary; a fire and
    # every receipt carry exactly this label, never a wider or narrower one. Unknown by default
    # so an unlabelled path is never authoritative.
    label: Label = field(default_factory=Label.unknown)
    # Per-leaf provenance (bu-dhloi1.305 gate T): the join of the labels of the events that
    # latched each data leaf true. It only widens, so a later, cleaner event holding the same leaf
    # never launders the taint of the one that latched it; a fire joins it. A leaf latched
    # by a registration snapshot or the clock has no entry (the snapshot's own label covers it).
    leaf_labels: Mapping[str, Label] = field(default_factory=dict)

    @property
    def fire_key(self) -> UUID:
        """One fire intent per instance generation, whatever event wins the race."""
        return uuid5(NAMESPACE_URL, f"butlers:condition-fire:{self.id}:{self.generation}")

    def synthetic_event_id(self, kind: str) -> UUID:
        """Stable fire-event UUID for fires no source event caused (registration, clock)."""
        return uuid5(
            NAMESPACE_URL, f"butlers:condition-fire-event:{self.id}:{self.generation}:{kind}"
        )


@dataclass(frozen=True)
class FireIntent:
    fire_key: UUID
    instance_id: str
    generation: int
    event_id: UUID  # the causing source event, or a synthetic fire-event UUID
    reason: str
    fired_at: datetime
    snapshot_generation: int
    cursors: Mapping[str, int]
    claimed_by: str | None = None
    label: Label = field(default_factory=Label.unknown)  # the instance's registered snapshot

    @property
    def occurrence(self) -> str:
        """RFC 0038 condition_fire occurrence: ``gen:<generation>:event:<fire-event UUID>``."""
        return f"gen:{self.generation}:event:{self.event_id}"


@dataclass(frozen=True)
class Receipt:
    instance_id: str
    generation: int
    kind: str  # register | evaluate | expire | cancel
    result: Tri
    state: State
    reason: str
    trigger: str | None
    cursors: Mapping[str, int]
    at: datetime
    snapshot_generation: int = 0
    clock: ClockReading | None = None
    label: Label = field(default_factory=Label.unknown)  # the instance's registered snapshot
