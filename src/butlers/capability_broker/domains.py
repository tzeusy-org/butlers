"""The broker's seam to owning domains: forward, park, cancel and mirror owner decisions.

``Domains`` is a trusted constructor input. Parking always goes through the
owning domain's approvals module; ``ApprovalsParking`` is the in-process
adapter over that module's goal-park API. Dispatch goes through
``forwarder.HttpForwarder``, which carries ``X-Butlers-Assertion`` to the
domain's verification middleware (``verification``); nothing constructs either
until the M6 switch.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import UUID

from butlers.modules.approvals.goal_park import (
    GoalLineage,
    cancel_goal_effects,
    decide_goal_effect,
    goal_action_states,
    park_goal_effect,
    record_goal_outcome,
    supersede_goal_card,
)

from .contracts import BrokerRefused, Reason, Reservation

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Delivery:
    """Where a committed communication landed, as its domain reports it (S2.1, S2.2).

    ``ref`` is the provider's delivery reference, the key a reply to it binds to.
    ``prompt_expires_at`` is set only for a message that asks for an answer and accepts one until
    then; the broker honours it only for an owner delivery. The recipient and channel are not the
    domain's to report: the broker recorded them at reserve. Both are written once, at commit.
    """

    ref: str
    prompt_expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DeliveryReport:
    """What a domain says about where a committed message landed (a claim, never an identity).

    The broker turns a report into a ``Delivery`` itself at settle: the reply ref is derived from
    this scope and the owner entity and channel the broker recorded at reserve, so a domain cannot
    steer which identity a reply binds to. ``prompt_expires_at`` is a ceiling the broker clamps to
    the call's own ``awaits_reply_seconds``.
    """

    transport: str
    endpoint: str
    conversation: str
    locator: str
    prompt_expires_at: datetime | None = None


class EchoUnavailable(Exception):
    """The domain cannot answer an echo read: no key, no pool or a failed read."""


@dataclass(frozen=True, slots=True)
class DomainReceipt:
    # ``not_received`` needs affirmative transport evidence; a timeout is unknown.
    # ``declined``: a conditional call whose condition the domain found unmet;
    # it wrote nothing, so the broker may still park it (D13 replan exception).
    status: Literal["committed", "failed", "unknown", "not_received", "declined"]
    receipt_ref: str | None = None
    value: object = field(default=None, repr=False)
    # The owning store's complete stamp account of stamped output (D6, S1):
    # every returned item is owner-authoritative and untainted, except those
    # whose writer pointer (taint_goal_id, taint_invocation_id) is listed in
    # ``stamped_writers``. Without the account the output is of unknown
    # provenance and sensitivity.
    stamped_owner_untainted: bool = False
    stamped_writers: tuple[tuple[Any, Any], ...] = ()
    # A communication's delivery binding (owner deliveries only are recorded as a reply target).
    delivery: Delivery | None = None
    # A domain's untrusted account of the delivery; the broker resolves it to a ``Delivery``.
    report: DeliveryReport | None = None


@dataclass(frozen=True, slots=True)
class ParkReceipt:
    approval_ref: str
    # A standing rule the owner created matched at park time (D13).
    approved_by_rule: bool = False


@dataclass(frozen=True, slots=True)
class DomainDecision:
    """The domain action's status after an owner decision, with its stored call if approved."""

    status: str
    arguments: dict[str, Any] | None = None


class Domains(Protocol):
    async def dispatch(
        self,
        reservation: Reservation,
        args: dict[str, Any],
        assertion: str,
        *,
        idempotency_key: str | None,
    ) -> DomainReceipt:
        """Forward once. Never retries an ambiguous delivery itself."""
        ...

    async def park(
        self, reservation: Reservation, args: dict[str, Any], assertion: str
    ) -> ParkReceipt: ...

    async def cancel(self, domain: str, goal_id: UUID, approval_refs: list[str]) -> None: ...

    async def record_outcome(
        self,
        domain: str,
        goal_id: UUID,
        approval_ref: str,
        status: str,
        receipt_ref: str | None,
    ) -> None:
        """Write a settled approved effect back to its domain action."""
        ...

    async def action_states(
        self, domain: str, goal_id: UUID, approval_refs: list[str]
    ) -> dict[str, str]:
        """The domain's current decision state for each named approval."""
        ...

    async def effect_echoes(self, domain: str, goal_id: UUID, invites: list[Any]) -> list[Any]:
        """The domain's current explicit answer of each recorded attendee of the named invites.

        Read-only, ids and closed enum values only (bu-5ii4gj.8.1); ``invites`` are the
        calendar domain's ``InviteRead`` and the answers its ``EchoRead``.
        """
        ...

    async def decide(
        self, domain: str, goal_id: UUID, approval_ref: str, *, approve: bool, decided_by: str
    ) -> DomainDecision | None:
        """Mirror an owner decision the broker already recorded onto the domain action.

        Idempotent. None when the domain holds no such action of the goal.
        """
        ...

    async def supersede_card(
        self, domain: str, goal_id: UUID, approval_ref: str, fact: dict[str, Any]
    ) -> bool:
        """Replace a parked effect's owner card with one that shows a timer wait's envelope.

        Every token of the earlier card goes stale; the new card carries ``fact`` (the server-built
        envelope fact) and the digest the owner's approval must record. Idempotent. False when the
        domain holds no such pending action or refuses the fact.
        """
        ...


def _action_ids(approval_refs: list[str]) -> list[UUID]:
    action_ids = []
    for ref in approval_refs:
        try:
            action_ids.append(UUID(ref))
        except (TypeError, ValueError):
            continue  # Not an action the approvals module issued.
    return action_ids


async def _update_audience(
    pool: Any, identity: str, args: dict[str, Any]
) -> list[str] | dict[str, str] | None:
    """The parties a calendar update reaches beyond those it names, or ``None`` for any other call.

    Read from the calendar domain's own projection at park time and recorded on the parked action,
    so the owner sees it and the domain's party gate accepts exactly those parties (D13). A read
    that fails records the ``unread`` marker, which authorises nothing beyond the named parties.
    This pool's role needs SELECT on ``calendar_events`` and ``calendar_sources``.
    """
    if identity != "calendar__calendar_update_event":
        return None
    from butlers.modules.calendar.goal_audience import UNREAD, goal_event_audience

    try:
        return await goal_event_audience(pool, args.get("calendar_id"), args.get("event_id"))
    except Exception:  # noqa: BLE001 - an unreadable audience authorises nothing extra
        logger.warning("goal calendar audience could not be read at park", exc_info=True)
        return dict(UNREAD)


class ApprovalsParking:
    """Park and cancel through each owning domain's approvals module.

    ``pools`` maps a domain name to a pool on that domain's schema. Dispatch
    is delegated to ``forwarder``; without one, dispatch refuses.
    """

    def __init__(self, pools: Mapping[str, Any], forwarder: Any = None, invite_key: Any = None):
        self._pools = dict(pools)
        self._forwarder = forwarder
        self._invite_key = invite_key

    def _pool(self, domain: str):
        pool = self._pools.get(domain)
        if pool is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        return pool

    async def dispatch(self, reservation, args, assertion, *, idempotency_key):
        if self._forwarder is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        return await self._forwarder.dispatch(
            reservation, args, assertion, idempotency_key=idempotency_key
        )

    async def park(self, reservation, args, assertion) -> ParkReceipt:
        principal, capability = reservation.principal, reservation.capability
        pool = self._pool(capability.domain)
        outcome = await park_goal_effect(
            pool,
            lineage=GoalLineage(
                goal_id=principal.goal_id,
                invocation_id=principal.invocation_id,
                depth=principal.depth,
                exposed=principal.exposed,
                origin=principal.origin,
                effect_id=reservation.effect_id,
                exposure_cause=principal.exposure_cause,
            ),
            tool_name=capability.name,
            tool_args=args,
            allow_standing_rule=reservation.decision.allow_standing_rule,
            recipient_is_owner=reservation.recipient == "owner",
            recipient_args=capability.recipient_params.argument_names,
            safety_args=capability.safety_args,
            origin_butler=capability.domain,
            audience=await _update_audience(pool, capability.identity, args),
        )
        return ParkReceipt(str(outcome.action_id), outcome.rule_id is not None)

    async def cancel(self, domain: str, goal_id: UUID, approval_refs: list[str]) -> None:
        # Exactly the refs whose effects the broker cancelled: an action whose
        # effect was dispatched or settled is never ended here (D14).
        await cancel_goal_effects(self._pool(domain), goal_id, _action_ids(approval_refs))

    async def record_outcome(self, domain, goal_id, approval_ref, status, receipt_ref) -> None:
        for action_id in _action_ids([approval_ref]):
            await record_goal_outcome(
                self._pool(domain), goal_id, action_id, status=status, receipt_ref=receipt_ref
            )

    async def action_states(self, domain, goal_id, approval_refs) -> dict[str, str]:
        states = await goal_action_states(self._pool(domain), goal_id, _action_ids(approval_refs))
        return {str(action_id): status for action_id, status in states.items()}

    async def effect_echoes(self, domain, goal_id, invites):
        # Only the calendar domain has invites; the read is pool-side like action_states.
        if domain != "calendar":
            return []
        if self._invite_key is None:
            raise EchoUnavailable("no key")  # Unavailable, never "no echo".
        from butlers.modules.calendar.effect_echoes import goal_effect_echoes

        return await goal_effect_echoes(self._pool(domain), invites, self._invite_key)

    async def decide(self, domain, goal_id, approval_ref, *, approve, decided_by):
        for action_id in _action_ids([approval_ref]):
            decided = await decide_goal_effect(
                self._pool(domain), goal_id, action_id, approve=approve, decided_by=decided_by
            )
            if decided is not None:
                return DomainDecision(decided.status, decided.tool_args)
        return None

    async def supersede_card(self, domain, goal_id, approval_ref, fact) -> bool:
        for action_id in _action_ids([approval_ref]):
            return await supersede_goal_card(self._pool(domain), goal_id, action_id, fact)
        return False
