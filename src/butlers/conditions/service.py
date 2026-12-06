"""register / evaluate / consume_fire: the one conditions API (RFC 0038 S4).

Deterministic infrastructure, not an LLM tool. The store seam is transactional: instance
state, receipts and the fire intent (the outbox row the goal runner consumes) commit together.
The runner (bu-u5s4w8 / bu-dhloi1.7) consumes ``consume_fire``; it never evaluates predicates.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Protocol
from uuid import UUID

from butlers.conditions import predicate as ast
from butlers.conditions.evaluate import advance, combine, initial_leaves
from butlers.conditions.model import (
    ClockReading,
    ConditionEvent,
    FireIntent,
    Grant,
    Instance,
    Receipt,
    Snapshot,
    State,
    Tri,
)
from butlers.core.goal_labels import Label

MAX_LIFETIME = timedelta(days=90)
DEPENDENCY = "system.dep.conditions"
CONFLICT_RETRIES = 5
MAX_ID_CHARS = 128  # the SQL store's CHECK; refused here so both stores behave alike


class ConditionsUnavailable(RuntimeError):
    """Persistence/evaluation is unavailable; accepted work is retained, nothing was invented."""


class RegistrationRefused(ValueError):
    """The request is outside its grant, boundary or the closed language."""


class StoreConflict(RuntimeError):
    """A CAS or commit lost a race; the service re-reads and returns the winner's outcome."""


class ConditionTx(Protocol):
    async def get_instance(self, instance_id: str) -> Instance | None:
        """Read with a row lock (``FOR UPDATE``) held to commit."""

    async def insert_instance(self, instance: Instance) -> tuple[Instance, bool]:
        """``INSERT .. ON CONFLICT DO NOTHING``: ``(stored row, inserted?)``.

        The flag, never object equality, says whether this call created the row.
        """
        ...

    async def save_instance(self, instance: Instance, expected_version: int) -> None:
        """CAS on version; raise ``StoreConflict`` on mismatch (also at commit)."""
        ...

    async def append_receipt(self, receipt: Receipt) -> None: ...

    async def insert_fire_intent(self, intent: FireIntent) -> FireIntent:
        """Unique per fire_key; a second insert returns the original."""
        ...

    async def get_fire_intent(self, fire_key: UUID) -> FireIntent | None: ...

    async def claim_fire_intent(self, fire_key: UUID, consumer: str) -> FireIntent | None:
        """First consumer wins; the same consumer re-reads its claim; others get None."""
        ...


class ConditionStore(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[ConditionTx]: ...


class DependencyReporter(Protocol):
    """Seam to the .14 system.dep projection; this module never writes perception itself."""

    async def report(self, dependency: str, state: str, reason: str) -> None: ...


@dataclass(frozen=True)
class Outcome:
    instance: Instance
    receipt: Receipt
    intent: FireIntent | None


def check_registration(
    predicate: object,
    grant: Grant,
    *,
    instance_id: str,
    goal_id: str,
    starts_at: datetime,
    expires_at: datetime,
) -> dict:
    """Refuse before any side effect. Returns the canonical predicate."""
    for what, value in (("instance id", instance_id), ("goal id", goal_id)):
        if not isinstance(value, str) or not 1 <= len(value) <= MAX_ID_CHARS:
            raise RegistrationRefused(f"{what} must be 1..{MAX_ID_CHARS} characters")
    try:
        canonical = ast.validate(predicate)
    except ast.PredicateError as exc:
        raise RegistrationRefused(str(exc)) from None
    if goal_id != grant.goal_id:
        raise RegistrationRefused("goal does not match grant")
    if not starts_at < expires_at <= starts_at + MAX_LIFETIME:
        raise RegistrationRefused("finite bounded expiry required")
    for leaf in ast.leaves(canonical):
        body = leaf.body
        if leaf.source not in grant.sources:
            raise RegistrationRefused(f"undeclared source {leaf.source}")
        if leaf.tag == "decision" and body["subject_id"] not in grant.decisions:
            raise RegistrationRefused("decision does not belong to the bound goal")
        if leaf.tag == "owner_input" and (
            body["goal_id"] != grant.goal_id or body["binding_ref"] not in grant.bindings
        ):
            raise RegistrationRefused("owner input does not belong to the bound goal")
        if leaf.tag == "effect_settled" and body["effect_id"] not in grant.effects:
            raise RegistrationRefused("effect does not belong to the bound goal")
        if (
            leaf.tag == "attendee_response"
            and f"{body['effect_id']}:{body['attendee_index']}" not in grant.attendees
        ):
            raise RegistrationRefused("attendee does not belong to the bound goal")
        if leaf.tag == "transition" and body["subject"] not in grant.subjects:
            raise RegistrationRefused("transition subject is outside the grant")
    return canonical


#: Fires caused by registration-snapshot or event data. Their provenance is what the producer
#: stamped (bu-dhloi1.305 PR5a); S1 makes missing provenance the unknown label.
_DATA_FIRES = frozenset({"fired:registration", "fired:event"})
#: Fires the clock completed. Any data leaf that also holds them carries its own evidence.
_CLOCK_FIRES = frozenset({"fired:clock", "fired:clock_late"})


def _outcome_label(inst: Instance, reason: str, evidence: tuple[Label, ...] | None = None) -> Label:
    """The label a fire intent or receipt carries: the registered snapshot, joined (S4).

    A data-caused fire joins its evidence: the labels of the labelled snapshot or of the
    events holding its true leaves. With no evidence (an unlabelled producer, or a true leaf no
    labelled event of the firing batch holds) it joins the unknown label and fails closed. A
    clock fire joins the evidence of any true data leaf the same way (``advance`` gives it the
    empty evidence when only clock leaves hold it, so it keeps the registered label). A receipt
    of no fire keeps the registered label. Never narrower.
    """
    if reason not in _DATA_FIRES | _CLOCK_FIRES:
        return inst.label
    label = inst.label
    for joined in (Label.unknown(),) if evidence is None else evidence:
        label = label.join(joined)
    return label


def _snapshot_evidence(snapshot: Snapshot) -> tuple[Label, ...] | None:
    return None if snapshot.label is None else (snapshot.label,)


def _boundary(inst: Instance) -> tuple:
    """The immutable part of an instance; a re-registration must match it exactly."""
    return (
        inst.predicate_digest,
        inst.grant_digest,
        inst.goal_id,
        inst.generation,
        inst.expires_at,
        tuple(inst.source_boundary),
        tuple(sorted(inst.floor.items())),
        inst.label,
    )


class ConditionEvaluator:
    def __init__(
        self,
        store: ConditionStore,
        *,
        reporter: DependencyReporter | None = None,
        clock: ClockReading | None = None,
    ) -> None:
        self.store = store
        self.reporter = reporter
        self.clock = clock

    async def _guard(self, coro_factory):
        for attempt in range(CONFLICT_RETRIES):
            try:
                return await coro_factory()
            except StoreConflict:
                if attempt == CONFLICT_RETRIES - 1:
                    raise ConditionsUnavailable("conditions store conflict not resolved") from None
            except (ConditionsUnavailable, RegistrationRefused, KeyError):
                raise
            except (OSError, TimeoutError, ConnectionError) as exc:
                if self.reporter is not None:
                    await self.reporter.report(DEPENDENCY, "down", type(exc).__name__)
                raise ConditionsUnavailable("conditions store unavailable") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def register(
        self,
        *,
        instance_id: str,
        predicate: object,
        grant: Grant,
        goal_id: str,
        label: Label,
        snapshot: Snapshot,
        expires_at: datetime,
        generation: int = 1,
        cursors: dict[str, int] | None = None,
    ) -> Outcome:
        """Validate, evaluate current state (no lost wake), persist, fire if already true.

        ``label`` is the S1 label snapshot of the registering wait envelope. It is stored with
        the instance and is part of its immutable boundary. A fire intent and its receipt carry
        that label joined (S4): with the unknown label for a data-caused fire, alone for a clock
        fire. They are never narrower than the registered label.
        """
        if not isinstance(label, Label):
            raise RegistrationRefused("a registered label snapshot is required")
        canonical = check_registration(
            predicate,
            grant,
            instance_id=instance_id,
            goal_id=goal_id,
            starts_at=snapshot.now,
            expires_at=expires_at,
        )
        inst = Instance(
            id=instance_id,
            predicate=canonical,
            predicate_digest=ast.digest(canonical),
            goal_id=goal_id,
            grant_digest=grant.digest,
            source_boundary=tuple(sorted(ast.sources(canonical))),
            starts_at=snapshot.now,
            expires_at=expires_at,
            generation=generation,
            leaves=initial_leaves(canonical, snapshot),
            cursors=dict(cursors or {}),
            floor=dict(cursors or {}),
            label=label,
        )
        inst = replace(inst, result=combine(canonical, dict(inst.leaves)))

        async def run() -> Outcome:
            async with self.store.transaction() as tx:
                stored, inserted = await tx.insert_instance(inst)
                if not inserted:
                    if _boundary(stored) != _boundary(inst):
                        raise RegistrationRefused("immutable condition instance changed")
                    return await self._reregister(tx, stored, inst.leaves, snapshot)
                if inst.result is Tri.TRUE:
                    fired = replace(inst, state=State.FIRED, version=1)
                    await tx.save_instance(fired, 0)
                    event_id = fired.synthetic_event_id("registration")
                    evidence = _snapshot_evidence(snapshot)
                    intent = await tx.insert_fire_intent(
                        self._intent(fired, event_id, "fired:registration", snapshot, evidence)
                    )
                    receipt = self._receipt(
                        fired, "register", "fired:registration", str(event_id), snapshot, evidence
                    )
                    await tx.append_receipt(receipt)
                    return Outcome(fired, receipt, intent)
                receipt = self._receipt(inst, "register", "pending", None, snapshot)
                await tx.append_receipt(receipt)
                return Outcome(inst, receipt, None)

        return await self._guard(run)

    async def evaluate(
        self,
        instance_id: str,
        events: Iterable[ConditionEvent],
        *,
        now: datetime,
        unmeasurable: frozenset[str] = frozenset(),
        snapshot_generation: int = 0,
    ) -> Outcome:
        """Advance the durable cursor with trusted events; at most one fire ever commits."""
        events = list(events)

        async def run() -> Outcome:
            async with self.store.transaction() as tx:
                inst = await tx.get_instance(instance_id)
                if inst is None:
                    raise KeyError(instance_id)
                snap = Snapshot(now=now, unmeasurable=unmeasurable, generation=snapshot_generation)
                result = advance(inst, events, now, unmeasurable=unmeasurable)
                if not result.changed:
                    return await self._existing(tx, inst, now, result.reason)
                await tx.save_instance(result.instance, inst.version)
                intent = None
                if result.trigger is not None:
                    intent = await tx.insert_fire_intent(
                        self._intent(
                            result.instance, result.trigger, result.reason, snap, result.evidence
                        )
                    )
                kind = "expire" if result.instance.state is State.EXPIRED else "evaluate"
                trigger = str(result.trigger) if result.trigger else None
                receipt = self._receipt(
                    result.instance, kind, result.reason, trigger, snap, result.evidence
                )
                await tx.append_receipt(receipt)
                return Outcome(result.instance, receipt, intent)

        return await self._guard(run)

    async def cancel(self, instance_id: str, *, now: datetime) -> Outcome:
        async def run() -> Outcome:
            async with self.store.transaction() as tx:
                inst = await tx.get_instance(instance_id)
                if inst is None:
                    raise KeyError(instance_id)
                if inst.state is not State.OPEN:
                    return await self._existing(tx, inst, now)
                new = replace(inst, state=State.CANCELLED, version=inst.version + 1)
                await tx.save_instance(new, inst.version)
                receipt = self._receipt(new, "cancel", "cancelled", None, Snapshot(now=now))
                await tx.append_receipt(receipt)
                return Outcome(new, receipt, None)

        return await self._guard(run)

    async def consume_fire(self, instance_id: str, consumer: str) -> FireIntent | None:
        """Claim the unique fire intent. Never an arbitrary launch command."""

        async def run() -> FireIntent | None:
            async with self.store.transaction() as tx:
                inst = await tx.get_instance(instance_id)
                if inst is None or inst.state is not State.FIRED:
                    return None
                return await tx.claim_fire_intent(inst.fire_key, consumer)

        return await self._guard(run)

    async def _reregister(
        self, tx: ConditionTx, stored: Instance, seen: Mapping[str, Tri], snapshot: Snapshot
    ) -> Outcome:
        """A register retry evaluates the caller's fresher snapshot against the stored instance.

        Only the leaves may move, and only upward (a ``true`` latches; nothing is downgraded by
        a stale snapshot). Floor, boundary and cursors are never touched, and the fire intent
        is the instance's one-per-generation row, so a retry can fire once and never twice.
        """
        if stored.state is not State.OPEN:
            return await self._existing(tx, stored, snapshot.now)
        leaves = {
            path: Tri.TRUE if seen.get(path) is Tri.TRUE else value
            for path, value in stored.leaves.items()
        }
        seeded = replace(stored, leaves=leaves, result=combine(stored.predicate, leaves))
        evidence: tuple[Label, ...] | None = None
        if seeded.result is Tri.TRUE:
            new = replace(seeded, state=State.FIRED, version=stored.version + 1)
            trigger, reason = new.synthetic_event_id("registration"), "fired:registration"
            # The stored leaves may hold facts of an earlier snapshot whose label is not this
            # one's; only a fire this snapshot alone holds may carry its label.
            if all(
                seen.get(path) is Tri.TRUE for path, value in leaves.items() if value is Tri.TRUE
            ):
                # A leaf an earlier event latched carries that event's taint; a clean snapshot
                # that now also sees it true does not launder it (bu-dhloi1.305 gate T).
                recorded = tuple(
                    stored.leaf_labels[path]
                    for path, value in leaves.items()
                    if value is Tri.TRUE and path in stored.leaf_labels
                )
                evidence = None if snapshot.label is None else (snapshot.label, *recorded)
        else:
            adv = advance(seeded, [], snapshot.now, unmeasurable=snapshot.unmeasurable)
            if adv.changed:
                new, trigger, reason = adv.instance, adv.trigger, adv.reason
                evidence = adv.evidence
            elif leaves != dict(stored.leaves):
                new = replace(seeded, version=stored.version + 1)
                trigger, reason = None, "pending"
            else:
                return await self._existing(tx, stored, snapshot.now)
        await tx.save_instance(new, stored.version)
        intent = None
        if trigger is not None:
            intent = await tx.insert_fire_intent(
                self._intent(new, trigger, reason, snapshot, evidence)
            )
        kind = "expire" if new.state is State.EXPIRED else "register"
        receipt = self._receipt(
            new, kind, reason, str(trigger) if trigger else None, snapshot, evidence
        )
        await tx.append_receipt(receipt)
        return Outcome(new, receipt, intent)

    async def _existing(
        self, tx: ConditionTx, inst: Instance, now: datetime, reason: str | None = None
    ) -> Outcome:
        intent = await tx.get_fire_intent(inst.fire_key) if inst.state is State.FIRED else None
        receipt = self._receipt(
            inst,
            "evaluate",
            reason or f"existing:{inst.state}",
            str(intent.event_id) if intent else None,
            Snapshot(now=now),
        )
        return Outcome(inst, receipt, intent)

    def _intent(
        self,
        inst: Instance,
        event_id: UUID,
        reason: str,
        snap: Snapshot,
        evidence: tuple[Label, ...] | None = None,
    ) -> FireIntent:
        return FireIntent(
            fire_key=inst.fire_key,
            instance_id=inst.id,
            generation=inst.generation,
            event_id=event_id,
            reason=reason,
            fired_at=snap.now,
            snapshot_generation=snap.generation,
            cursors=dict(inst.cursors),
            label=_outcome_label(inst, reason, evidence),
        )

    def _receipt(
        self,
        inst: Instance,
        kind: str,
        reason: str,
        trigger: str | None,
        snap: Snapshot,
        evidence: tuple[Label, ...] | None = None,
    ) -> Receipt:
        return Receipt(
            instance_id=inst.id,
            generation=inst.generation,
            kind=kind,
            result=inst.result,
            state=inst.state,
            reason=reason,
            trigger=trigger,
            cursors=dict(inst.cursors),
            at=snap.now,
            snapshot_generation=snap.generation,
            clock=self.clock,
            label=_outcome_label(inst, reason, evidence),
        )
