"""Runner SQL over the sw_047/sw_062 goal ledger, one locked goal row per step.

Every method runs inside the caller's transaction on a ``butler_switchboard_rw``
connection and takes the goal row ``FOR UPDATE`` first, the order the broker's
per-call transaction and Stop use (D14). So a delegation, a launch or a
completion either commits before a Stop or is refused after it, and two
children racing the last unit of budget serialise on the goal. No method does
network I/O.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from butlers.capability_broker.boundaries import BoundaryLedger
from butlers.capability_broker.contracts import BrokerRefused, Catalog, Principal, Reason
from butlers.capability_broker.ledger import BrokerLedger
from butlers.capability_broker.recipients import live_owner
from butlers.capability_broker.typed import TypedSchema, parse_schema
from butlers.conditions import (
    ConditionEvaluator,
    ConditionsUnavailable,
    FireIntent,
    RegistrationRefused,
    Tri,
    validate,
)
from butlers.conditions.evaluate import combine, initial_leaves
from butlers.conditions.predicate import SOURCE_INVITE, leaves
from butlers.conditions.predicate import digest as predicate_digest
from butlers.conditions.predicate import sources as predicate_sources
from butlers.conditions.sql import ConnectionConditionStore
from butlers.core.decision_sets import DecisionSet, DecisionSetLedger, DecisionSetRefused
from butlers.core.goal_admission import Grant, decode_grants, digest, encode_grants, intersect
from butlers.core.goal_labels import Label, LabelRefused
from butlers.core.goal_waiting import WaitLedger
from butlers.core.goal_wake import WakeAdmission
from butlers.core.spend_pools import SpendPools
from butlers.core.wait_approval import TAPPED_SQL, envelope_digest, envelope_fact, needs_tap

from . import evidence as evidence_rules
from .contracts import (
    GoalBudgetView,
    GoalEnded,
    InvocationBudgetExhausted,
    InvocationShare,
    LaunchFacts,
    LedgerSummary,
    PlanSummary,
    Role,
)
from .delegation import DelegationRequest, child_grant
from .own_conditions import (
    CANCELLED,
    HORIZON,
    OwnAttendee,
    OwnEffect,
    OwnReply,
    armed_against,
    grant_for,
    named,
    settles_on_accept,
    snapshot_for,
    snapshot_label,
)

logger = logging.getLogger(__name__)

LIVE = ("launching", "running")
# Goal states a Stop fences (RFC 0038 S2: a waiting goal is stoppable too).
_STOPPABLE = ("admitted", "running", "waiting")
# Goal states a failed lead or exhausted budget ends (never waiting: its lead is done).
_ACTIVE = ("admitted", "running")
_TERMINAL = ("completed", "partial", "failed", "stopped", "budget_exhausted")
# Pending inbox ids a summary lead's packet lists; the count covers the rest.
INBOX_LISTED = 20
# Effects that may still change: settling waits for them (D11).
_UNSETTLED = ("requested", "parked", "approved", "dispatched")
Outcome = Literal["completed", "partial", "failed"]
# goal.plan: references per list (the sw_063 column bound is 64) and the goal-owned rows each
# reference kind names. A reference is ``<kind>:<id>``; every id is checked against this goal.
MAX_PLAN_REFS = 32
_PLAN_REF_ROWS = {
    "effect": "SELECT id::text FROM switchboard.effects WHERE goal_id = $1 AND id = ANY($2)",
    "inbox": "SELECT id::text FROM switchboard.goal_inbox WHERE goal_id = $1 AND id = ANY($2)",
    "child": "SELECT id::text FROM switchboard.invocations "
    "WHERE goal_id = $1 AND depth = 1 AND id = ANY($2)",
}
_SET_REFUSALS = {"goal": Reason.GOAL, "resource": Reason.RESOURCE, "policy": Reason.POLICY}


def _check_own(
    goal_id: UUID,
    predicate: dict,
    effects: list[OwnEffect],
    attendees: list[OwnAttendee] | None = None,
    owner: UUID | None = None,
) -> None:
    """RESOURCE unless every row the predicate names is this goal's: a decision on one of its
    approval effects, a settlement of one of its effects, input on one of its live prompts, an
    answer of one of the attendees recorded for its committed invites (a room, the owner and an
    unrecorded position are not among them), and a perception transition of the live owner
    alone (never another person, and never "any subject")."""
    refs = named(predicate)
    if (
        not refs.decisions <= {e.id for e in effects if e.approval}
        or not refs.effects <= {e.id for e in effects}
        or not refs.inputs <= {e.id for e in effects if e.prompt}
        or not refs.goals <= {str(goal_id)}
        or not refs.attendees <= {a.key for a in attendees or ()}
        or not refs.subjects <= ({str(owner)} if owner is not None else set())
    ):
        raise BrokerRefused(Reason.RESOURCE)


def plan_refs(value: Any) -> tuple[str, ...]:
    """One ``goal.plan`` reference list, canonical and bounded, or a POLICY refusal.

    Only the closed ``effect:|inbox:|child:<uuid>`` and ``plan:<version>`` spellings are
    references; anything else (free text included) is refused, as is a repeat or a list past
    ``MAX_PLAN_REFS``. Ownership is the ledger's check, in the goal's transaction.
    """
    if type(value) is not list or len(value) > MAX_PLAN_REFS:
        raise BrokerRefused(Reason.POLICY)
    refs: list[str] = []
    for item in value:
        kind, _, ident = item.partition(":") if type(item) is str else ("", "", "")
        if kind == "plan":
            valid = ident.isascii() and ident.isdigit() and not ident.startswith("0")
        elif kind in _PLAN_REF_ROWS:
            try:
                valid = str(UUID(ident)) == ident
            except ValueError:
                valid = False
        else:
            valid = False
        if not valid or item in refs:
            raise BrokerRefused(Reason.POLICY)
        refs.append(item)
    return tuple(refs)


def published(grants: tuple[Grant, ...], catalog: Catalog) -> tuple[Grant, ...]:
    """The grants current policy still allows: published, and not transact (admission's set)."""
    # Kept equal to admission's eligible set (goal_admission ``c.presentable and not transact``):
    # the broker catalog holds only ``item.grantable`` descriptors (BrokerCatalogReader.load in
    # core/capability_catalog.py), the same flag admission reads as ``presentable``.
    return tuple(
        grant
        for grant in grants
        if (capability := catalog.get(grant.capability)) is not None
        and capability.effect_class != "transact"
    )


def _row_label(row: Any) -> Label | None:
    """A ledger row's stored S1 label, or None (missing provenance) when it has none."""
    try:
        return Label.from_row(
            row["label_version"], row["label_instr"], row["label_data"], row["label_sens"]
        )
    except LabelRefused:
        return None


def _own_effect(row: Any) -> OwnEffect:
    return OwnEffect(
        row["id"], row["status"], row["approval"], row["prompt"], row["edited"], _row_label(row)
    )


@dataclass(frozen=True, slots=True)
class Started:
    """A launched invocation, as the ledger recorded it (D17 attributes)."""

    goal_id: UUID
    invocation_id: UUID
    depth: int
    epoch: int
    token: str
    origin: str
    exposed: bool


@dataclass(frozen=True, slots=True)
class WakeClaim:
    """A claimed wake intent: the one successor epoch a fire minted (RFC 0038 S2.2)."""

    goal_id: UUID
    intent_id: UUID
    epoch: int


@dataclass(frozen=True, slots=True)
class Leaderless:
    """A running or recovering goal whose latest lead ended with no successor (D14)."""

    goal_id: UUID
    lead_id: UUID
    end_reason: str | None
    role: Role
    tier: str | None
    relaunch_of: UUID | None
    deferred_seconds: float | None = None
    """For a lead the host had no room for: how long since the first such lead in a row."""
    relaunch_spent: bool = False
    """A lead in that row was a D14 relaunch, so its replacement must not relaunch again."""


@dataclass(frozen=True, slots=True)
class Expired:
    """An invocation whose lease lapsed, and whether its goal now recovers (D14)."""

    invocation_id: UUID
    depth: int
    role: Role
    tier: str | None
    recover: bool


@dataclass(frozen=True, slots=True)
class TimerCard:
    """The owner card a registered timer wait must replace, handed to the caller to apply.

    The owning domain is another store, so the replacement runs after this transaction commits
    (``Runner.wait_until``); until it has, no card shows the envelope and the wait stays held.
    """

    domain: str
    approval_ref: str
    fact: dict[str, Any]


class RunnerLedger:
    def __init__(self, connection: Any):
        self.connection = connection
        self.broker = BrokerLedger(connection)
        #: Set by ``wait_until`` for a timer wait that rides on a parked effect.
        self.timer_card: TimerCard | None = None

    # -- locking --------------------------------------------------------------

    async def lock(self, goal_id: UUID):
        """The goal row ``FOR UPDATE`` (verifies the runtime role first)."""
        return await self.broker._lock_goal(goal_id)

    async def _goal(self, goal_id: UUID, statuses: tuple[str, ...]):
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] not in statuses:
            raise GoalEnded("goal_not_running")
        return goal

    # -- invocation rows ------------------------------------------------------

    async def _reserve_invocation(self, goal_id: UUID) -> None:
        """D10: every launch, relaunch, replacement and escalation draws one invocation."""
        budget = await self.connection.fetchrow(
            "SELECT max_invocations, used_invocations, reserved_invocations, "
            "deadline > clock_timestamp() AS live FROM switchboard.budgets "
            "WHERE goal_id = $1 FOR UPDATE",
            goal_id,
        )
        if budget is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        if (
            budget["live"] is not True
            or budget["used_invocations"] + budget["reserved_invocations"]
            >= budget["max_invocations"]
        ):
            raise InvocationBudgetExhausted("invocation_budget_exhausted")
        await self.connection.execute(
            "UPDATE switchboard.budgets SET used_invocations = used_invocations + 1, "
            "updated_at = now() WHERE goal_id = $1",
            goal_id,
        )

    async def has_invocation_room(self, goal_id: UUID) -> bool:
        await self.lock(goal_id)
        return bool(
            await self.connection.fetchval(
                "SELECT used_invocations + reserved_invocations < max_invocations "
                "AND deadline > clock_timestamp() FROM switchboard.budgets WHERE goal_id = $1",
                goal_id,
            )
        )

    async def _insert(
        self,
        goal_id: UUID,
        *,
        depth: int,
        parent: UUID | None,
        epoch: int,
        grants: tuple[Grant, ...],
        max_turns: int,
        max_tokens: int,
        role: Role,
        tier: str,
        model_id: str | None = None,
        max_calls: int | None = None,
        deadline_seconds: int | None = None,
        relaunch_of: UUID | None = None,
        label: Label | None = None,
        exposure_cause: str | None = None,
    ) -> UUID:
        """Insert a launching invocation. ``label`` is joined onto the start label the ledger
        trigger derives (it can only widen it); ``exposure_cause`` names why, when it exposes."""
        await self._reserve_invocation(goal_id)
        invocation_id, snapshot = uuid4(), encode_grants(grants)
        _, instr, data, sens = label.to_row() if label is not None else (None, None, None, None)
        await self.connection.execute(
            "INSERT INTO switchboard.invocations (id, goal_id, parent_invocation_id, depth, role, "
            "lead_epoch, status, grant_snapshot, grant_digest, max_turns, max_tokens, max_calls, "
            "deadline, model_role, model_tier, model_id, relaunch_of, label_instr, label_data, "
            "label_sens, exposure_cause) VALUES ($1, $2, $3, $4, $5, "
            "$6, 'launching', $7::jsonb, $8, $9, $10, $11, "
            "CASE WHEN $12::bigint IS NULL THEN NULL "
            "ELSE clock_timestamp() + make_interval(secs => $12::bigint) END, "
            "$13, $14, $15, $16, $17::text[], $18::text[], $19::text[], $20)",
            invocation_id,
            goal_id,
            parent,
            depth,
            "lead" if depth == 0 else "child",
            epoch,
            snapshot,
            digest(snapshot),
            max_turns,
            max_tokens,
            max_calls,
            deadline_seconds,
            role,
            tier,
            model_id,
            relaunch_of,
            instr,
            data,
            sens,
            exposure_cause,
        )
        return invocation_id

    async def _start(self, goal, invocation_id: UUID, lease_seconds: float) -> Started:
        """launching -> running with a fresh token and lease, in this transaction."""
        token = await self.broker.issue_token(goal["id"], invocation_id)
        row = await self.connection.fetchrow(
            "UPDATE switchboard.invocations SET status = 'running', "
            "started_at = clock_timestamp(), "
            "lease_expires_at = clock_timestamp() + make_interval(secs => $3::float8), "
            "updated_at = now() WHERE goal_id = $1 AND id = $2 AND status = 'launching' "
            "RETURNING depth, lead_epoch, exposed",
            goal["id"],
            invocation_id,
            lease_seconds,
        )
        if row is None:
            raise GoalEnded("invocation_not_launching")
        return Started(
            goal["id"],
            invocation_id,
            row["depth"],
            row["lead_epoch"],
            token,
            goal["origin"],
            row["exposed"],
        )

    async def _lead_grants(
        self, goal, wake: WakeClaim | None, catalog: Catalog | None
    ) -> tuple[Grant, ...]:
        """The new lead's grant: the ceiling narrowed by its wake or its predecessor (S2.2)."""
        ceiling = decode_grants(goal["ceiling"])
        if wake is not None:
            assert catalog is not None
            snapshot = await self.connection.fetchval(
                "SELECT e.grant_snapshot FROM switchboard.wake_intents w "
                "JOIN switchboard.wait_envelopes e ON e.goal_id = w.goal_id "
                "AND e.id = w.envelope_id WHERE w.goal_id = $1 AND w.id = $2",
                goal["id"],
                wake.intent_id,
            )
            if snapshot is None:
                raise GoalEnded("wake_envelope_missing")
            return published(intersect(ceiling, decode_grants(snapshot)), catalog)
        latest = await self.connection.fetchval(
            "SELECT grant_snapshot FROM switchboard.invocations WHERE goal_id = $1 "
            "AND depth = 0 ORDER BY lead_epoch DESC, created_at DESC LIMIT 1",
            goal["id"],
        )
        if latest is None:
            return ceiling
        return intersect(ceiling, decode_grants(latest))

    async def open_lead(
        self,
        goal_id: UUID,
        *,
        role: Role,
        tier: str,
        model_id: str,
        max_turns: int,
        max_tokens: int,
        lease_seconds: float,
        relaunch_of: UUID | None = None,
        wake: WakeClaim | None = None,
        catalog: Catalog | None = None,
    ) -> Started:
        """Launch a lead: on admission, wake, recovery, relaunch or escalation (D8, D14, D16).

        A wake lead runs at the epoch its fire minted and marks that claimed wake intent
        launched in the same transaction, so a crash either leaves the intent claimed (the
        sweep retries the same intent) or the lead recorded (recovery owns it): never two.

        The epoch is one past every earlier lead of the goal, so the new lead's
        insert is what revokes any predecessor's token (D14). Exposure and labels come from
        the ledger triggers. The grant only ever narrows (RFC 0038 S2.2, bu-dhloi1.305):

        - the goal's first lead takes the goal ceiling;
        - a wake lead takes the ceiling ∩ the fired envelope's grant snapshot ∩ current policy
          (``catalog``, the live published catalog: what is still published and not transact,
          admission's eligible set), so a policy change while the goal waited narrows the wake;
        - any other successor (relaunch, recovery, escalation) takes the ceiling ∩ the latest
          lead's grant, so a failed narrowed lead's replacement stays narrowed.
        """
        if wake is not None and catalog is None:
            raise ValueError("a wake lead is narrowed by the live catalog")
        goal = await self._goal(goal_id, ("admitted", "running"))
        if await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM switchboard.invocations WHERE goal_id = $1 "
            "AND depth = 0 AND status = ANY($2::text[]))",
            goal_id,
            list(LIVE),
        ):
            raise GoalEnded("lead_active")
        if relaunch_of is not None and not await self.connection.fetchval(
            # D14: one relaunch, of the latest lead only, never twice.
            "SELECT (SELECT id FROM switchboard.invocations WHERE goal_id = $1 AND depth = 0 "
            "ORDER BY lead_epoch DESC, created_at DESC LIMIT 1) = $2 "
            "AND NOT EXISTS (SELECT 1 FROM switchboard.invocations WHERE goal_id = $1 "
            "AND relaunch_of = $2)",
            goal_id,
            relaunch_of,
        ):
            raise GoalEnded("relaunch_unavailable")
        epoch = await self.connection.fetchval(
            "SELECT COALESCE(max(lead_epoch) + 1, 0) FROM switchboard.invocations "
            "WHERE goal_id = $1 AND depth = 0",
            goal_id,
        )
        if wake is not None and wake.epoch != epoch:
            raise GoalEnded("wake_epoch_mismatch")
        if wake is not None and not await self.connection.fetchval(
            "UPDATE switchboard.wake_intents SET state = 'launched', claimed_by = NULL, "
            "claim_expires_at = NULL, updated_at = now() WHERE goal_id = $1 AND id = $2 "
            "AND state = 'claimed' AND claim_expires_at > clock_timestamp() RETURNING id",
            goal_id,
            wake.intent_id,
        ):
            raise GoalEnded("wake_not_claimed")
        grants = await self._lead_grants(goal, wake, catalog)
        label, cause = (None, None) if wake is None else await self._wake_label(goal_id, epoch)
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'running', updated_at = now() "
            "WHERE id = $1 AND status <> 'running'",
            goal_id,
        )
        invocation_id = await self._insert(
            goal_id,
            depth=0,
            parent=None,
            epoch=epoch,
            grants=grants,
            max_turns=max_turns,
            max_tokens=max_tokens,
            role=role,
            tier=tier,
            model_id=model_id,
            relaunch_of=relaunch_of,
            label=label,
            exposure_cause=cause,
        )
        return await self._start(goal, invocation_id, lease_seconds)

    async def _wake_label(self, goal_id: UUID, epoch: int) -> tuple[Label, str | None]:
        """A wake lead's starting label and, when it exposes the lead, why (bu-dhloi1.305).

        The wake epoch's label is what woke the goal: the wait's registered label and the
        fire's evidence, written by wake admission. The lead starts with it, so an exposed fire
        starts an exposed lead; a later relaunch or recovery lead inherits it through the start
        label of earlier leads. A missing epoch label is missing provenance, so unknown.
        The grant is not touched: a wake is narrowed by its envelope and policy only.
        """
        row = await self.connection.fetchrow(
            "SELECT label_version, label_instr, label_data, label_sens "
            "FROM switchboard.goal_epochs WHERE goal_id = $1 AND epoch = $2",
            goal_id,
            epoch,
        )
        label = (_row_label(row) if row is not None else None) or Label.unknown()
        if not label.exposed:
            return label, None
        # The start label's own cause (ingress, recovery) wins; else the fire's inbox row.
        start = await self.connection.fetchval(
            "SELECT cause FROM switchboard.goal_label_start($1, NULL, $2)", goal_id, epoch
        )
        return label, start or "inbox"

    async def delegate(
        self,
        principal: Principal,
        catalog: Catalog,
        request: DelegationRequest,
        *,
        max_turns: int,
    ) -> UUID | BrokerRefused:
        """D9: admit one child, conditional on the goal running and the lead's epoch.

        ``principal`` was authenticated in this transaction, so the epoch is
        current. Depth comes from the caller's row, never from the request.
        Budget exhaustion is *returned* so the caller commits the goal's
        ``budget_exhausted`` transition before refusing.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        if catalog.digest != principal.catalog_digest:
            raise BrokerRefused(Reason.CATALOG)
        grants = child_grant(request.capabilities, principal.grants, catalog)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        budget = await self.connection.fetchrow(
            "SELECT max_children, max_calls - used_calls - reserved_calls AS calls_left, "
            "max_tokens - used_tokens - reserved_tokens AS tokens_left, "
            "extract(epoch FROM deadline - clock_timestamp()) AS seconds_left "
            "FROM switchboard.budgets WHERE goal_id = $1 FOR UPDATE",
            principal.goal_id,
        )
        active = await self.connection.fetchval(
            "SELECT count(*) FROM switchboard.invocations WHERE goal_id = $1 AND depth = 1 "
            "AND status = ANY($2::text[])",
            principal.goal_id,
            list(LIVE),
        )
        share = request.share
        if (
            budget is None
            or active >= budget["max_children"]
            or share.calls > budget["calls_left"]
            or share.tokens > budget["tokens_left"]
            or share.wall_seconds > (budget["seconds_left"] or 0)
        ):
            raise BrokerRefused(Reason.BUDGET)
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        try:
            child_id = await self._insert(
                principal.goal_id,
                depth=1,
                parent=principal.invocation_id,
                epoch=epoch,
                grants=grants,
                max_turns=max_turns,
                max_tokens=share.tokens,
                role="child",
                tier=request.model_tier,
                max_calls=share.calls,
                deadline_seconds=share.wall_seconds,
            )
        except InvocationBudgetExhausted:
            raise BrokerRefused(Reason.BUDGET) from None
        await BoundaryLedger(self.broker).fix_result_schema(
            principal.goal_id, child_id, request.result_schema
        )
        return child_id

    async def start_child(
        self, goal_id: UUID, child_id: UUID, model_id: str, lease_seconds: float
    ) -> Started:
        """Bind the resolved model to a delegated child and start it."""
        goal = await self._goal(goal_id, ("running",))
        bound = await self.connection.fetchval(
            "UPDATE switchboard.invocations SET model_id = $3, updated_at = now() "
            "WHERE goal_id = $1 AND id = $2 AND depth = 1 AND status = 'launching' "
            "AND model_id IS NULL RETURNING true",
            goal_id,
            child_id,
            model_id,
        )
        if bound is not True:
            raise GoalEnded("invocation_not_launching")
        return await self._start(goal, child_id, lease_seconds)

    async def relaunch_child(
        self, goal_id: UUID, failed_id: UUID, model_id: str, lease_seconds: float
    ) -> Started:
        """D14: the failed child's one relaunch, as a new invocation with its share."""
        goal = await self._goal(goal_id, ("running",))
        old = await self.connection.fetchrow(
            "SELECT i.*, r.result_schema::text AS schema_text FROM switchboard.invocations i "
            "LEFT JOIN switchboard.goal_child_results r "
            "ON (r.goal_id, r.invocation_id) = (i.goal_id, i.id) "
            "WHERE i.goal_id = $1 AND i.id = $2 AND i.depth = 1 AND i.status = 'failed' "
            "AND i.end_reason = 'runtime_failure'",
            goal_id,
            failed_id,
        )
        if old is None or old["schema_text"] is None:
            raise GoalEnded("relaunch_unavailable")
        seconds = None
        if old["deadline"] is not None:
            seconds = await self.connection.fetchval(
                "SELECT greatest(ceil(extract(epoch FROM $1::timestamptz - clock_timestamp())), 1)"
                "::bigint",
                old["deadline"],
            )
        child_id = await self._insert(
            goal_id,
            depth=1,
            parent=old["parent_invocation_id"],
            epoch=old["lead_epoch"],
            grants=decode_grants(old["grant_snapshot"]),
            max_turns=old["max_turns"],
            max_tokens=old["max_tokens"],
            role="child",
            tier=old["model_tier"],
            model_id=model_id,
            max_calls=old["max_calls"],
            deadline_seconds=seconds,
            relaunch_of=failed_id,
        )
        schema: TypedSchema = parse_schema(json.loads(old["schema_text"]))
        await BoundaryLedger(self.broker).fix_result_schema(goal_id, child_id, schema)
        return await self._start(goal, child_id, lease_seconds)

    async def end(self, goal_id: UUID, invocation_id: UUID, status: str, reason: str) -> bool:
        """End a live invocation and revoke its token; False if it had already ended.

        An invocation the ledger ended another way (``goal.return``, Stop,
        escalation, a lapsed lease) keeps that end; only its token is cleared.
        """
        await self.lock(goal_id)
        ended = await self.connection.fetchval(
            "UPDATE switchboard.invocations SET status = $3, end_reason = $4, "
            "ended_at = clock_timestamp(), token_hash = NULL, updated_at = now() "
            "WHERE goal_id = $1 AND id = $2 AND status = ANY($5::text[]) RETURNING true",
            goal_id,
            invocation_id,
            status,
            reason,
            list(LIVE),
        )
        if ended is not True:
            await self.connection.execute(
                "UPDATE switchboard.invocations SET token_hash = NULL, updated_at = now() "
                "WHERE goal_id = $1 AND id = $2 AND token_hash IS NOT NULL",
                goal_id,
                invocation_id,
            )
        return ended is True

    async def defer(self, goal_id: UUID, invocation_id: UUID) -> bool:
        """End a launch the session host had no room for; nothing of it ran.

        The invocation ends ``launch_failed`` and its token is revoked, and the
        invocation it drew goes back to the budget (D10 charges only launches that
        ran). False when the ledger had already ended it (Stop, a lapsed lease),
        which keeps that end and its charge.
        """
        if not await self.end(goal_id, invocation_id, "failed", "launch_failed"):
            return False
        await self.connection.execute(
            "UPDATE switchboard.budgets SET used_invocations = used_invocations - 1, "
            "updated_at = now() WHERE goal_id = $1 AND used_invocations > 0",
            goal_id,
        )
        return True

    async def goal_status(self, goal_id: UUID) -> str | None:
        return await self.connection.fetchval(
            "SELECT status FROM switchboard.goals WHERE id = $1", goal_id
        )

    async def status_of(self, goal_id: UUID, invocation_id: UUID) -> str | None:
        return await self.connection.fetchval(
            "SELECT status FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            goal_id,
            invocation_id,
        )

    async def recorded_calls(self, goal_id: UUID, invocation_id: UUID) -> list[dict[str, str]]:
        """Every broker call made with the invocation's token (D14), names only.

        Charged calls, effect rows and refusal records all count: a refused call
        still reached the broker, and a relaunch must never follow one.
        """
        used = await self.connection.fetchval(
            "SELECT used_calls FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            goal_id,
            invocation_id,
        )
        names = [
            row["capability"]
            for row in await self.connection.fetch(
                "SELECT capability FROM switchboard.effects WHERE goal_id = $1 "
                "AND invocation_id = $2 UNION ALL SELECT capability "
                "FROM switchboard.broker_refusals WHERE goal_id = $1 AND invocation_id = $2",
                goal_id,
                invocation_id,
            )
        ]
        calls = [{"name": name} for name in names]
        if (used or 0) > len(calls):
            calls.append({"name": "broker_call"})
        return calls

    # -- goal tools -----------------------------------------------------------

    async def model_of(self, principal: Principal) -> tuple[Role, str | None]:
        row = await self.connection.fetchrow(
            "SELECT model_role, model_tier FROM switchboard.invocations "
            "WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        return (row["model_role"] or "lead"), row["model_tier"]

    async def stop_child(self, principal: Principal, child_id: Any) -> UUID:
        """``goal.stop_child``: the lead stops one child of its goal."""
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        try:
            identity = UUID(child_id) if type(child_id) is str else None
        except ValueError:
            identity = None
        if identity is None or str(identity) != child_id:
            raise BrokerRefused(Reason.RESOURCE)
        child = await self.connection.fetchrow(
            "SELECT status FROM switchboard.invocations WHERE goal_id = $1 AND id = $2 "
            "AND depth = 1",
            principal.goal_id,
            identity,
        )
        if child is None:
            raise BrokerRefused(Reason.RESOURCE)
        await self.connection.execute(
            "UPDATE switchboard.invocations SET status = 'stopped', end_reason = 'child_stopped', "
            "ended_at = clock_timestamp(), token_hash = NULL, updated_at = now() "
            "WHERE goal_id = $1 AND id = $2 AND status = ANY($3::text[])",
            principal.goal_id,
            identity,
            list(LIVE),
        )
        return identity

    async def escalate(self, principal: Principal) -> bool:
        """``goal.escalate``: end the current lead ``escalated`` (D16)."""
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        return await self.end(principal.goal_id, principal.invocation_id, "escalated", "escalated")

    async def complete(
        self,
        principal: Principal,
        outcome: Outcome,
        relied: tuple[UUID, ...],
        reply: UUID | None,
    ) -> list[UUID] | BrokerRefused:
        """``goal.complete``: record the outcome; the goal settles (D11, D12).

        Live children are stopped with it (returned for termination). The goal
        enters ``waiting`` on a settle envelope and reaches its final state once no effect
        can still change; ``resolve`` runs at once for a goal with nothing outstanding.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        named = set(relied) | ({reply} if reply else set())
        if named:
            found = await self.connection.fetchval(
                "SELECT count(*) FROM switchboard.effects WHERE goal_id = $1 "
                "AND id = ANY($2::uuid[])",
                principal.goal_id,
                sorted(named),
            )
            if found != len(named):
                raise BrokerRefused(Reason.RESOURCE)
        if reply is not None and not await self._owner_delivery(principal.goal_id, reply):
            raise BrokerRefused(Reason.RESOURCE)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        await self.connection.execute(
            "INSERT INTO switchboard.goal_outcomes "
            "(goal_id, invocation_id, outcome, relied_effects, reply_effect_id) "
            "VALUES ($1, $2, $3, $4::uuid[], $5)",
            principal.goal_id,
            principal.invocation_id,
            outcome,
            sorted(set(relied)),
            reply,
        )
        children = await self._end_live(principal.goal_id, "stopped", "goal_ended", depth=1)
        await self.end(principal.goal_id, principal.invocation_id, "returned", "completed")
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        if await WaitLedger(self.connection).open_settle(principal.goal_id, epoch) is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'waiting', updated_at = now() WHERE id = $1",
            principal.goal_id,
        )
        await self.resolve(principal.goal_id)
        return children

    async def wait_approval(
        self, principal: Principal, effect_id: UUID
    ) -> list[UUID] | BrokerRefused:
        """``goal.wait_approval``: the lead ends and the goal waits on one parked effect.

        The effect must be parked for this goal with an approval to wait on. Live children are
        stopped with the lead (returned for termination). The goal enters ``waiting`` on an
        ``approval`` envelope bound to the exact effect; ``approval_waits`` finds it settled.
        """
        return await self._wait(principal, effect_id, approval=True)

    async def wait_owner(self, principal: Principal, effect_id: UUID) -> list[UUID] | BrokerRefused:
        """``goal.wait_owner``: the lead ends and the goal waits for the owner's answer.

        The effect must be this goal's committed owner delivery that accepts input and has not
        expired. The goal enters ``waiting`` on an ``owner_answer`` envelope bound to that prompt;
        the exact reply, admitted by the owner thread binding, is the wait's one wake.
        """
        return await self._wait(principal, effect_id, approval=False)

    async def wait_until(
        self,
        principal: Principal,
        predicate: dict,
        deadline: datetime,
        max_wakes: int,
        settle_reply: UUID | None = None,
        approval_effect: UUID | None = None,
    ) -> tuple[list[UUID], bool, bool] | BrokerRefused:
        """``goal.wait_until``: the lead ends and the goal waits on its own conditions (S2.2).

        ``predicate`` is a canonical goal-own predicate (``own_predicate``). Every decision it
        names must be one of this goal's approval effects, every effect one of its effects and
        every owner input this goal's live prompt to the owner, else RESOURCE; a deadline past
        ``HORIZON`` from admission or not in the future is POLICY. Nothing is recorded on a
        refusal. Otherwise, in this transaction, live children stop, the lead ends, a
        ``conditions`` envelope opens and its condition instance registers against a snapshot
        read under the goal lock. A predicate that already holds (an unread reply counts as
        input) fires at registration and is admitted here as the wait's wake, exactly once.
        A wait on ``at`` or ``transition`` is a follow-up the goal schedules, so it must name
        ``approval_effect``, one of this goal's parked effects (RESOURCE otherwise, POLICY when
        it is missing, or given for a wait that needs none). The envelope then stores the digest
        of the envelope the owner must see on that effect's card, and wakes nothing until the
        owner's approval records that digest (``core/wait_approval``, bu-dhloi1.305 T1).
        Returns the stopped children and whether the goal was woken.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        effects = await self._own_effect_rows(principal.goal_id)
        attendees = await self.own_attendees(principal.goal_id)
        owner = await live_owner(self.connection) if named(predicate).subjects else None
        _check_own(principal.goal_id, predicate, effects, attendees, owner)
        tags = {leaf.tag for leaf in leaves(predicate)}
        if needs_tap(tags) != (approval_effect is not None):
            raise BrokerRefused(Reason.POLICY)
        effect_digest = None
        card: tuple[str, str] | None = None
        if approval_effect is not None:
            effect_row = await self.connection.fetchrow(
                "SELECT args_digest, capability, approval_ref FROM switchboard.effects "
                "WHERE goal_id = $1 AND id = $2 "
                "AND status = 'parked' AND approval_ref IS NOT NULL",
                principal.goal_id,
                approval_effect,
            )
            if effect_row is None:
                raise BrokerRefused(Reason.RESOURCE)
            effect_digest = effect_row["args_digest"]
            card = (effect_row["capability"].split("__", 1)[0], effect_row["approval_ref"])
        # The settle marker: a committed owner reply of this goal, and a leaf that waits on
        # acceptance alone. Anything else is refused with nothing recorded.
        if settle_reply is not None and not (
            settles_on_accept(predicate) and await self._committed_owner_reply(goal, settle_reply)
        ):
            raise BrokerRefused(Reason.RESOURCE)
        replies = await self.own_replies(principal.goal_id)
        unread = {reply.binding for reply in replies}
        bounds = await self.connection.fetchrow(
            "SELECT now() AS now, b.deadline AS budget, g.created_at + $2::interval AS horizon, "
            "g.label_version, g.label_instr, g.label_data, g.label_sens "
            "FROM switchboard.goals g JOIN switchboard.budgets b ON b.goal_id = g.id "
            "WHERE g.id = $1",
            principal.goal_id,
            HORIZON,
        )
        if bounds is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        if deadline > bounds["horizon"]:
            raise BrokerRefused(Reason.POLICY)
        expires = min(deadline, bounds["budget"])
        if expires <= bounds["now"]:
            raise BrokerRefused(Reason.POLICY)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        children = await self._end_live(principal.goal_id, "stopped", "goal_ended", depth=1)
        await self.end(principal.goal_id, principal.invocation_id, "returned", "completed")
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        # Generation-owned and not derived from the envelope id, which the ledger mints.
        instance = f"goal:{principal.goal_id}:conditions:{uuid4()}"
        armed = armed_against(predicate, attendees)
        opened = await WaitLedger(self.connection).open_conditions(
            principal.goal_id,
            epoch,
            predicate,
            predicate_digest(predicate),
            sorted(predicate_sources(predicate)),
            expires,
            max_wakes,
            instance,
            settle_reply,
            {k: v for k, v in armed.items() if v},
            approval_effect,
            None
            if effect_digest is None
            else envelope_digest(
                effect_digest, predicate_digest(predicate), expires, max_wakes, tags
            ),
        )
        if opened is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        if card is not None and effect_digest is not None:
            self.timer_card = TimerCard(
                card[0],
                card[1],
                envelope_fact(
                    envelope_digest(
                        effect_digest, predicate_digest(predicate), expires, max_wakes, tags
                    ),
                    expires,
                    max_wakes,
                    tags,
                ),
            )
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'waiting', updated_at = now() WHERE id = $1",
            principal.goal_id,
        )
        evaluator = ConditionEvaluator(ConnectionConditionStore(self.connection))
        try:
            registered = await evaluator.register(
                instance_id=instance,
                predicate=predicate,
                grant=grant_for(str(principal.goal_id), predicate, effects, attendees),
                goal_id=str(principal.goal_id),
                cursors=armed["cursors"],
                label=Label.from_row(
                    bounds["label_version"],
                    bounds["label_instr"],
                    bounds["label_data"],
                    bounds["label_sens"],
                ),
                # A registration fire carries the label of the rows that hold it (bu-dhloi1.305).
                snapshot=snapshot_for(
                    bounds["now"],
                    effects,
                    unread,
                    label=snapshot_label(predicate, effects, replies, attendees),
                    attendees=attendees,
                ),
                expires_at=expires,
            )
        except RegistrationRefused:
            raise BrokerRefused(Reason.RESOURCE) from None
        except ConditionsUnavailable:
            raise BrokerRefused(Reason.UNAVAILABLE) from None
        woken = settled = False
        if registered.intent is not None:
            if settled := await self.settle_invite(registered.intent):
                return children, False, True
            wake = await WakeAdmission(self.connection).admit(registered.intent)
            woken = wake.state == "admitted"
        return children, woken, settled

    async def wait_again(self, principal: Principal) -> list[UUID] | BrokerRefused:
        """``goal.wait_again``: the woken lead ends and its conditions wait re-arms (S2.2).

        The goal's fired ``conditions`` envelope opens its next generation on unchanged bounds:
        the same predicate, deadline, cumulative wake count and grant snapshot, nothing from the
        model. The new condition instance registers against a snapshot of the goal's own ledger
        with no replay floor. The snapshot and the feed's events are one derivation over the same
        rows, so an old decision, settlement or reply fed again changes no leaf, however its
        row's time moves; only a new fact can flip a leaf and wake the goal.

        Refused, with nothing recorded: RESOURCE when no conditions wait of the goal has fired
        (or its successor never launched); POLICY when the wake count is spent, the deadline
        passed, an owner reply sits unread (the lead reads what woke it first, so the same
        reply never wakes it twice), or the snapshot alone already holds the predicate (old
        facts cannot make another wake). These checks run before the call is charged or the lead
        ends; ``WaitLedger.rearm``'s own fences (its SQL compare-and-set included) run after, in
        the same transaction, so a refusal there rolls the charge and the end back. Returns the
        stopped children.

        The goal row is locked ``FOR UPDATE`` and then the envelope, the order reply admission
        takes, before the unread replies are read. So a concurrent reply either commits first
        (it is unread here and refuses the rearm) or waits and then finds the goal waiting on
        the next generation, which it joins.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        env = await self.connection.fetchrow(
            "SELECT id, predicate::text AS predicate, deadline, consumed_wakes, max_wakes, "
            "now() AS now FROM switchboard.wait_envelopes "
            "WHERE goal_id = $1 AND kind = 'conditions' AND state = 'fired' FOR UPDATE",
            principal.goal_id,
        )
        if env is None:
            raise BrokerRefused(Reason.RESOURCE)
        if env["consumed_wakes"] >= env["max_wakes"] or env["deadline"] <= env["now"]:
            raise BrokerRefused(Reason.POLICY)
        if await self.own_replies(principal.goal_id):
            raise BrokerRefused(Reason.POLICY)
        # Canonical as register makes it, so the check below is the evaluator's own.
        predicate = validate(json.loads(env["predicate"]))
        effects = await self._own_effect_rows(principal.goal_id)
        attendees = await self.own_attendees(principal.goal_id)
        owner = await live_owner(self.connection) if named(predicate).subjects else None
        _check_own(principal.goal_id, predicate, effects, attendees, owner)
        snapshot = snapshot_for(
            env["now"],
            effects,
            label=snapshot_label(predicate, effects, attendees=attendees),
            attendees=attendees,
        )
        if combine(predicate, initial_leaves(predicate, snapshot)) is Tri.TRUE:
            raise BrokerRefused(Reason.POLICY)  # before any charge or end: the lead runs on
        label = await self.connection.fetchrow(
            "SELECT label_version, label_instr, label_data, label_sens "
            "FROM switchboard.goals WHERE id = $1",
            principal.goal_id,
        )
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        children = await self._end_live(principal.goal_id, "stopped", "goal_ended", depth=1)
        await self.end(principal.goal_id, principal.invocation_id, "returned", "completed")
        instance = f"goal:{principal.goal_id}:conditions:{uuid4()}"
        # The floor is per source, not per attendee, so concurrent sync_echoes for one goal can
        # hide a later-committed answer below it (known, recorded: bu-5ii4gj.8.1 review L1).
        # No position floor for effects: their positions are transaction-start times, not commit
        # order. An invite echo's position is its change time, so this generation is armed
        # against the echoes it already counted, and their revisions go in the registration
        # cursor (REQ-calendar-invite-await-008).
        armed = armed_against(predicate, attendees)
        generation = await WaitLedger(self.connection).rearm(
            principal.goal_id, env["id"], [instance], {k: v for k, v in armed.items() if v}
        )
        if generation is None:
            raise BrokerRefused(Reason.RESOURCE)
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'waiting', updated_at = now() WHERE id = $1",
            principal.goal_id,
        )
        evaluator = ConditionEvaluator(ConnectionConditionStore(self.connection))
        try:
            registered = await evaluator.register(
                instance_id=instance,
                predicate=predicate,
                grant=grant_for(str(principal.goal_id), predicate, effects, attendees),
                goal_id=str(principal.goal_id),
                cursors=armed["cursors"],
                label=Label.from_row(
                    label["label_version"],
                    label["label_instr"],
                    label["label_data"],
                    label["label_sens"],
                ),
                snapshot=snapshot,
                expires_at=env["deadline"],
            )
        except RegistrationRefused:
            raise BrokerRefused(Reason.RESOURCE) from None
        except ConditionsUnavailable:
            raise BrokerRefused(Reason.UNAVAILABLE) from None
        if registered.intent is not None:
            # Unreachable after the check above (same snapshot, same evaluator); should it
            # ever fire, raising rolls the whole rearm back, charge and end included.
            raise BrokerRefused(Reason.POLICY)
        return children

    async def _wait(
        self, principal: Principal, effect_id: UUID, *, approval: bool
    ) -> list[UUID] | BrokerRefused:
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        if approval:
            digest = await self.connection.fetchval(
                "SELECT args_digest FROM switchboard.effects WHERE goal_id = $1 AND id = $2 "
                "AND status = 'parked' AND approval_ref IS NOT NULL",
                principal.goal_id,
                effect_id,
            )
            expires = None
        else:
            digest = None
            expires = await self.connection.fetchval(
                "SELECT prompt_expires_at FROM switchboard.effects WHERE goal_id = $1 AND id = $2 "
                "AND status = 'committed' AND prompt_accepts_input "
                "AND prompt_expires_at > now()",
                principal.goal_id,
                effect_id,
            )
            if expires is not None and not await self._owner_delivery(principal.goal_id, effect_id):
                expires = None
        if digest is None and expires is None:
            raise BrokerRefused(Reason.RESOURCE)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        children = await self._end_live(principal.goal_id, "stopped", "goal_ended", depth=1)
        await self.end(principal.goal_id, principal.invocation_id, "returned", "completed")
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        waits = WaitLedger(self.connection)
        if digest is not None:
            opened = await waits.open_approval(principal.goal_id, epoch, effect_id, digest)
        else:
            opened = await waits.open_owner_answer(principal.goal_id, epoch, effect_id, expires)
        if opened is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'waiting', updated_at = now() WHERE id = $1",
            principal.goal_id,
        )
        return children

    async def plan(
        self,
        principal: Principal,
        premise: tuple[str, ...],
        evidence: tuple[str, ...],
        steps: tuple[str, ...],
        requirements: tuple[str, ...] = (),
    ) -> int | BrokerRefused:
        """``goal.plan``: record the lead's plan as the goal's next version (RFC 0038 S2).

        Only a running goal's lead plans. Every reference must name a row this goal owns, else
        RESOURCE and nothing is recorded. Identical content keeps the current version (a retry);
        changed content appends the next version with its predecessor, so the version an open
        or fired wait bound stays as it was approved. The version records the lead's epoch.

        With completion evidence live (PR-C), ``requirements`` names the lead's own requirements
        (``effect:``/``child:``/``inbox:`` refs of this goal) and the version also records every
        owner anchor the server derives (``owner_anchors``) and every one its predecessor kept.
        Dark, any requirement is refused POLICY and the version records none.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        live = evidence_rules.EVIDENCE_COMPLETION_LIVE
        if requirements and not live:
            raise BrokerRefused(Reason.POLICY)
        try:
            lead = [evidence_rules.lead_requirement(ref) for ref in requirements]
        except evidence_rules.RequirementError:
            raise BrokerRefused(Reason.POLICY) from None
        named: dict[str, set[str]] = {}
        for ref in (*premise, *evidence, *steps, *requirements):
            kind, _, ident = ref.partition(":")
            named.setdefault(kind, set()).add(ident)
        for kind, idents in named.items():
            if kind == "plan":
                found = await self.connection.fetchval(
                    "SELECT count(*) FROM switchboard.goal_plans "
                    "WHERE goal_id = $1 AND version = ANY($2::bigint[])",
                    principal.goal_id,
                    sorted(int(ident) for ident in idents),
                )
            else:
                rows = await self.connection.fetch(
                    _PLAN_REF_ROWS[kind], principal.goal_id, [UUID(i) for i in idents]
                )
                found = len(rows)
            if found != len(idents):
                raise BrokerRefused(Reason.RESOURCE)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        recorded = None
        if live:
            kept = await self._kept_owner_anchors(principal.goal_id)
            try:
                # Only the lead's own requirements past its budget refuse; growing owner
                # anchors never do (recorded ones stop at the reserve, the rest are derived
                # again at settle).
                merged = evidence_rules.plan_requirements(
                    lead, await self.owner_anchors(principal.goal_id), kept
                )
            except evidence_rules.RequirementError:
                raise BrokerRefused(Reason.POLICY) from None
            recorded = evidence_rules.to_json(merged)
        version = await WaitLedger(self.connection).append_plan(
            principal.goal_id, epoch, premise, evidence, steps, recorded
        )
        if version is None:
            raise BrokerRefused(Reason.GOAL)
        return version

    async def owner_anchors(self, goal_id: UUID) -> tuple[evidence_rules.Requirement, ...]:
        """The owner-anchored requirements the server derives from its own facts (PR-C).

        Never model text: the reply an owner-origin goal owes (D11), each effect the owner
        approved (an owner decision receipt), and each owner reply that reached the goal. Every
        source is durable, so the set only grows.
        """
        goal = await self.connection.fetchrow(
            "SELECT origin, source_kind FROM switchboard.goals WHERE id = $1", goal_id
        )
        anchors: list[evidence_rules.Requirement] = []
        if goal is not None and goal["origin"] == "owner" and goal["source_kind"] == "message":
            anchors.append(
                evidence_rules.Requirement(evidence_rules.REPLY, "owner_delivered", "owner")
            )
        approved = await self.connection.fetch(
            "SELECT effect_id FROM switchboard.owner_decision_items "
            "WHERE goal_id = $1 AND outcome = 'approved'",
            goal_id,
        )
        anchors += [
            evidence_rules.Requirement(f"effect:{row['effect_id']}", "committed", "owner")
            for row in approved
        ]
        replies = await self.connection.fetch(
            "SELECT id FROM switchboard.goal_inbox "
            "WHERE goal_id = $1 AND input_kind = 'owner_reply'",
            goal_id,
        )
        anchors += [
            evidence_rules.Requirement(f"inbox:{row['id']}", "consumed", "owner") for row in replies
        ]
        return tuple(anchors)

    async def _kept_owner_anchors(self, goal_id: UUID) -> tuple[evidence_rules.Requirement, ...]:
        """The owner anchors the goal's latest plan version recorded (a later one keeps them)."""
        recorded = await self.connection.fetchval(
            "SELECT p.requirements::text FROM switchboard.goal_plans p "
            "JOIN switchboard.goals g ON (g.id, g.plan_version) = (p.goal_id, p.version) "
            "WHERE g.id = $1",
            goal_id,
        )
        kept = evidence_rules.from_json(json.loads(recorded or "[]"))
        return tuple(req for req in kept if req.anchor == "owner")

    async def decide_together(
        self, principal: Principal, effect_ids: tuple[UUID, ...], catalog: Catalog
    ) -> DecisionSet | BrokerRefused:
        """``goal.decide_together``: group parked calls into one decision set (M7, D13).

        Only a running goal's lead groups calls. Each capability's selection class comes from
        the live catalog, never the caller: an ``administer`` item is explicit-only. The set
        grants nothing; each item stays an individually parked, digest-bound call.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        classes = {c.identity: c.effect_class == "administer" for c in catalog.capabilities}
        try:
            return await DecisionSetLedger(self.connection).create(
                principal.goal_id, principal.invocation_id, effect_ids, classes
            )
        except DecisionSetRefused as refused:
            raise BrokerRefused(_SET_REFUSALS[refused.reason]) from None

    async def approval_waits(self) -> list[UUID]:
        """Waiting goals whose open approval envelope is bound to a parked effect (to sync)."""
        rows = await self.connection.fetch(
            "SELECT g.id FROM switchboard.goals g WHERE g.status = 'waiting' AND EXISTS "
            "(SELECT 1 FROM switchboard.wait_envelopes e WHERE e.goal_id = g.id "
            "AND e.kind = 'approval' AND e.state = 'open') ORDER BY g.id"
        )
        return [row["id"] for row in rows]

    async def decided_approvals(self, goal_id: UUID) -> tuple[UUID, UUID, str, str | None] | None:
        """``(envelope_id, effect_id, status, instance_id)`` once the waited-on effect settled.

        Settled means past ``requested``, ``parked``, ``approved`` and ``dispatched``: the
        approval ran to a terminal effect state, or the domain ended it. ``instance_id`` is the
        envelope's current-generation condition instance id, the one name its wake is keyed on:
        ``approval:<effect>`` for a wait opened by ``goal.wait_approval`` and
        ``legacy:awaiting_approval:<goal>`` for one ``sw_064`` converted.
        """
        row = await self.connection.fetchrow(
            "SELECT e.id AS envelope_id, f.id AS effect_id, f.status, "
            "g.condition_instance_ids[1] AS instance_id FROM "
            "switchboard.wait_envelopes e JOIN switchboard.effects f "
            "ON (f.goal_id, f.id) = (e.goal_id, e.approval_effect_id) "
            "LEFT JOIN switchboard.wait_generations g ON (g.goal_id, g.envelope_id, g.generation) "
            "= (e.goal_id, e.id, e.generation) "
            "WHERE e.goal_id = $1 AND e.kind = 'approval' AND e.state = 'open' "
            "AND f.status <> ALL($2::text[])",
            goal_id,
            list(_UNSETTLED),
        )
        if row is None:
            return None
        return row["envelope_id"], row["effect_id"], row["status"], row["instance_id"]

    async def wait_decision_set(
        self, principal: Principal, set_id: UUID
    ) -> list[UUID] | BrokerRefused:
        """``goal.wait_decision_set``: the lead ends and the goal waits on one decision set.

        The set's latest version must be this goal's, open, proposed at this lead's epoch under
        the goal's current plan, with every item still parked (else RESOURCE). Live children
        are stopped, the lead returns, and the goal waits in a ``decision_set`` envelope bound
        to that exact version; ``decision_set_outcome`` resolves it.
        """
        goal = await self.lock(principal.goal_id)
        if goal is None or goal["status"] != "running":
            raise BrokerRefused(Reason.GOAL)
        if principal.depth != 0:
            raise BrokerRefused(Reason.CAPABILITY)
        epoch = await self.connection.fetchval(
            "SELECT lead_epoch FROM switchboard.invocations WHERE goal_id = $1 AND id = $2",
            principal.goal_id,
            principal.invocation_id,
        )
        shown = await DecisionSetLedger(self.connection).waitable(principal.goal_id, set_id, epoch)
        if shown is None:
            raise BrokerRefused(Reason.RESOURCE)
        exhausted = await self.broker.charge_call(principal)
        if exhausted is not None:
            return exhausted
        children = await self._end_live(principal.goal_id, "stopped", "goal_ended", depth=1)
        await self.end(principal.goal_id, principal.invocation_id, "returned", "completed")
        opened = await WaitLedger(self.connection).open_decision_set(
            principal.goal_id, epoch, shown.set_id, shown.version, shown.expires_at
        )
        if opened is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'waiting', updated_at = now() WHERE id = $1",
            principal.goal_id,
        )
        return children

    async def decision_set_waits(self) -> list[UUID]:
        """Waiting goals with an open decision-set envelope (to resolve)."""
        rows = await self.connection.fetch(
            "SELECT g.id FROM switchboard.goals g WHERE g.status = 'waiting' AND EXISTS "
            "(SELECT 1 FROM switchboard.wait_envelopes e WHERE e.goal_id = g.id "
            "AND e.kind = 'decision_set' AND e.state = 'open') ORDER BY g.id"
        )
        return [row["id"] for row in rows]

    async def decision_set_outcome(
        self, goal_id: UUID
    ) -> tuple[UUID, UUID, int, str, str | None] | None:
        """``(envelope_id, set_id, version, outcome, instance_id)`` once the waited set resolved.

        Under the goal lock; ``outcome`` is ``DecisionSetLedger.wait_outcome``'s (``decided``,
        ``rejected``, ``stale`` or ``expired``), None while the version is still pending or the
        goal no longer waits. A stale open version is cancelled in this transaction (N3).
        """
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] != "waiting":
            return None
        env = await self.connection.fetchrow(
            "SELECT e.id, e.decision_set_id, e.decision_set_version, "
            "g.condition_instance_ids[1] AS instance_id FROM switchboard.wait_envelopes e "
            "LEFT JOIN switchboard.wait_generations g ON (g.goal_id, g.envelope_id, g.generation) "
            "= (e.goal_id, e.id, e.generation) "
            "WHERE e.goal_id = $1 AND e.kind = 'decision_set' AND e.state = 'open'",
            goal_id,
        )
        if env is None:
            return None
        outcome = await DecisionSetLedger(self.connection).wait_outcome(
            env["decision_set_id"], env["decision_set_version"]
        )
        if outcome is None:
            return None
        return (
            env["id"],
            env["decision_set_id"],
            env["decision_set_version"],
            outcome,
            env["instance_id"],
        )

    async def expired_waits(self) -> list[UUID]:
        """Waiting goals whose open envelope passed its deadline without firing (S2.2)."""
        rows = await self.connection.fetch(
            "SELECT g.id FROM switchboard.goals g WHERE g.status = 'waiting' AND EXISTS "
            "(SELECT 1 FROM switchboard.wait_envelopes e WHERE e.goal_id = g.id "
            "AND e.state = 'open' AND e.deadline <= now()) ORDER BY g.id"
        )
        return [row["id"] for row in rows]

    async def expire_wait(self, goal_id: UUID) -> str | None:
        """End a waiting goal whose envelope expired: ``failed``, or ``partial`` after an outcome.

        The envelope closes ``expired`` and its undelivered wake intents cancel ``expired``. A
        settle wait expiring leaves its recorded outcome resolved ``partial``; every other kind
        (conditions, owner answer, approval, a held legacy approval) never produced one, so the
        goal ``failed``. Returns the final status, or None when nothing had expired.
        """
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] != "waiting":
            return None
        expired = await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM switchboard.wait_envelopes WHERE goal_id = $1 "
            "AND state = 'open' AND deadline <= now())",
            goal_id,
        )
        if not expired:
            return None
        await WaitLedger(self.connection).cancel_waits(goal_id, "expired")
        resolved = await self.connection.fetchval(
            "UPDATE switchboard.goal_outcomes SET final_status = 'partial', "
            "resolved_at = clock_timestamp() WHERE goal_id = $1 AND final_status IS NULL "
            "RETURNING true",
            goal_id,
        )
        final = "partial" if resolved else "failed"
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = $2, updated_at = now() WHERE id = $1",
            goal_id,
            final,
        )
        return final

    async def end_approval_wait(self, goal_id: UUID, envelope_id: UUID, final: str) -> bool:
        """Close a wait that will launch nothing and end the goal ``partial`` or ``failed``.

        A decline, a domain expiry or a cancel ends ``partial``; a wake refused because the
        envelope's deadline passed ends ``failed``. An envelope already closed stays as it is.
        A decision-set wait ends the same way (a rejected set ``partial``, an expired one
        ``failed``).
        """
        if final not in ("partial", "failed"):
            raise ValueError("an approval wait ends partial or failed")
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] != "waiting":
            return False
        await WaitLedger(self.connection).close_envelope(goal_id, envelope_id, "cancelled")
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = $2, updated_at = now() WHERE id = $1",
            goal_id,
            final,
        )
        return True

    async def _owner_delivery(self, goal_id: UUID, effect_id: UUID) -> bool:
        """The effect is the goal's communication to the live owner (D11).

        The broker records the owner as recipient only for a communicate
        capability whose every party it resolved to the owner.
        """
        owner = await live_owner(self.connection)
        return owner is not None and bool(
            await self.connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM switchboard.effects WHERE goal_id = $1 "
                "AND id = $2 AND recipient_entity = $3)",
                goal_id,
                effect_id,
                owner,
            )
        )

    async def resolve(self, goal_id: UUID) -> str | None:
        """waiting (settle) -> completed | partial | failed once no effect can change (D11).

        A goal admitted from an owner message completes only if its reply is an
        owner delivery that committed; otherwise it ends ``partial`` with the
        delivery failure recorded.
        """
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] != "waiting":
            return None
        if await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM switchboard.effects WHERE goal_id = $1 "
            "AND status = ANY($2::text[]))",
            goal_id,
            list(_UNSETTLED),
        ):
            return None
        # The settle fire: one wake, resolved here with no LLM epoch (RFC 0038 S2.2).
        if not await WaitLedger(self.connection).fire_settle(goal_id):
            return None
        row = await self.connection.fetchrow(
            "SELECT o.outcome, o.reply_effect_id, o.relied_effects, g.source_kind, "
            "e.status AS reply_status "
            "FROM switchboard.goal_outcomes o JOIN switchboard.goals g ON g.id = o.goal_id "
            "LEFT JOIN switchboard.effects e "
            "ON (e.goal_id, e.id) = (o.goal_id, o.reply_effect_id) WHERE o.goal_id = $1",
            goal_id,
        )
        if row is None:
            final, failure = "failed", None
        else:
            final, failure = row["outcome"], None
            owner_reply = goal["origin"] == "owner" and row["source_kind"] == "message"
            if final == "completed" and owner_reply:
                if row["reply_effect_id"] is None:
                    final, failure = "partial", "reply_missing"
                elif not await self._owner_delivery(goal_id, row["reply_effect_id"]):
                    final, failure = "partial", "reply_not_owner_delivery"
                elif row["reply_status"] != "committed":
                    final, failure = "partial", "reply_not_committed"
            # Dark (PR-C): with completion evidence live, receipts decide, not the lead's claim.
            verdict = None
            if evidence_rules.EVIDENCE_COMPLETION_LIVE:
                verdict = await self._judge(goal_id, final, row)
                final = verdict.final
            await self.connection.execute(
                "UPDATE switchboard.goal_outcomes SET final_status = $2, delivery_failure = $3, "
                "resolved_at = clock_timestamp() WHERE goal_id = $1",
                goal_id,
                final,
                failure,
            )
            if verdict is not None:
                await self.connection.execute(
                    "INSERT INTO switchboard.goal_outcome_evidence "
                    "(goal_id, final_status, satisfied, missing) "
                    "VALUES ($1, $2, $3::text::jsonb, $4::text::jsonb)",
                    goal_id,
                    final,
                    # Capped to the column bounds with a truncation marker: the verdict
                    # itself is judged in full and never fails on size.
                    json.dumps(evidence_rules.persisted(evidence_rules.to_json(verdict.satisfied))),
                    json.dumps(
                        evidence_rules.persisted([missing.to_json() for missing in verdict.missing])
                    ),
                )
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = $2, updated_at = now() WHERE id = $1",
            goal_id,
            final,
        )
        return final

    async def _judge(self, goal_id: UUID, outcome: str, row: Any) -> evidence_rules.Verdict:
        """Read the goal's receipts and apply ``evidence.judge`` (PR-C), under the goal lock.

        The requirements are the latest plan version's plus every owner anchor derived now (a
        decision may have landed after the last plan); the lead's relied effects must commit.
        """
        recorded = await self.connection.fetchval(
            "SELECT p.requirements::text FROM switchboard.goal_plans p "
            "JOIN switchboard.goals g ON (g.id, g.plan_version) = (p.goal_id, p.version) "
            "WHERE g.id = $1",
            goal_id,
        )
        requirements = evidence_rules.merge(
            evidence_rules.from_json(json.loads(recorded or "[]")),
            await self.owner_anchors(goal_id),
        )
        owner = await live_owner(self.connection)
        effects = await self.connection.fetch(
            "SELECT id::text AS id, status, recipient_entity FROM switchboard.effects "
            "WHERE goal_id = $1",
            goal_id,
        )
        children = await self.connection.fetch(
            "SELECT id::text AS id, status FROM switchboard.invocations "
            "WHERE goal_id = $1 AND depth = 1",
            goal_id,
        )
        consumed = await self.connection.fetch(
            "SELECT id::text AS id FROM switchboard.goal_inbox "
            "WHERE goal_id = $1 AND consumed_at IS NOT NULL",
            goal_id,
        )
        statuses = {e["id"]: e["status"] for e in effects}
        delivered = frozenset(
            e["id"] for e in effects if owner is not None and e["recipient_entity"] == owner
        )
        reply = row["reply_effect_id"]
        receipts = evidence_rules.Receipts(
            effects=statuses,
            owner_delivered=delivered,
            children={c["id"]: c["status"] for c in children},
            consumed=frozenset(c["id"] for c in consumed),
            reply_delivered=reply is not None
            and statuses.get(str(reply)) == "committed"
            and str(reply) in delivered,
        )
        relied = [str(effect) for effect in row["relied_effects"] or ()]
        return evidence_rules.judge(outcome, requirements, relied, receipts)

    # -- Stop, fencing and recovery (D14) -------------------------------------

    async def _end_live(
        self, goal_id: UUID, status: str, reason: str, *, depth: int | None = None
    ) -> list[UUID]:
        rows = await self.connection.fetch(
            "UPDATE switchboard.invocations SET status = $2, end_reason = $3, "
            "ended_at = clock_timestamp(), token_hash = NULL, updated_at = now() "
            "WHERE goal_id = $1 AND status = ANY($4::text[]) AND ($5::smallint IS NULL "
            "OR depth = $5::smallint) RETURNING id",
            goal_id,
            status,
            reason,
            list(LIVE),
            depth,
        )
        return [row["id"] for row in rows]

    async def stop(self, goal_id: UUID) -> tuple[bool, list[UUID]]:
        """Owner Stop in one transaction: stopped, every token revoked (D14).

        Returns whether this Stop ended the goal and the invocations whose
        process domains must be terminated. Stop is idempotent: an already
        ended goal keeps its status, and anything of it still live is fenced.
        """
        goal = await self.lock(goal_id)
        if goal is None:
            raise BrokerRefused(Reason.GOAL)
        if goal["status"] not in _STOPPABLE:
            return False, await self._end_live(goal_id, "stopped", "goal_ended")
        await self.connection.execute(
            "UPDATE switchboard.goals SET status = 'stopped', updated_at = now() WHERE id = $1",
            goal_id,
        )
        await self._cancel_conditions(goal_id)
        await WaitLedger(self.connection).cancel_waits(goal_id, "stopped")
        live = await self._end_live(goal_id, "stopped", "stopped")
        await self.connection.execute(
            "UPDATE switchboard.invocations SET token_hash = NULL, updated_at = now() "
            "WHERE goal_id = $1 AND token_hash IS NOT NULL",
            goal_id,
        )
        return True, live

    async def condition_waits(self) -> list[tuple[UUID, str]]:
        """``(goal, instance id)`` of every waiting goal's open conditions envelope generation."""
        rows = await self.connection.fetch(
            "SELECT e.goal_id, unnest(g.condition_instance_ids) AS instance_id "
            "FROM switchboard.wait_envelopes e JOIN switchboard.goals o ON o.id = e.goal_id "
            "JOIN switchboard.wait_generations g "
            "ON (g.goal_id, g.envelope_id, g.generation) = (e.goal_id, e.id, e.generation) "
            "WHERE e.kind = 'conditions' AND e.state = 'open' AND o.status = 'waiting' "
            f"AND {TAPPED_SQL} "
            "ORDER BY e.goal_id"
        )
        return [(row["goal_id"], row["instance_id"]) for row in rows]

    async def own_effects(self, goal_id: UUID) -> list[tuple[OwnEffect, datetime]]:
        """The goal's effects as the conditions feed reads them, with their last change."""
        rows = await self._effect_rows(goal_id)
        return [(_own_effect(row), row["updated_at"]) for row in rows]

    async def own_attendees(self, goal_id: UUID) -> list[OwnAttendee]:
        """The attendees recorded for the goal's committed invites, with each current echo.

        An attendee is a position of an invite the goal itself sent (a committed calendar create
        or update); the owner and rooms were never recorded, so none is here. ``response`` is
        None until an explicit answer exists (bu-5ii4gj.8.1).
        """
        rows = await self.connection.fetch(
            "SELECT a.effect_id::text AS effect_id, a.attendee_index, c.response, c.revision, "
            "c.changed_at FROM switchboard.effect_attendees a "
            "JOIN switchboard.effects e ON e.goal_id = a.goal_id AND e.id = a.effect_id "
            "LEFT JOIN switchboard.effect_echoes c "
            "ON c.effect_id = a.effect_id AND c.attendee_index = a.attendee_index "
            "WHERE a.goal_id = $1 AND e.status = 'committed' "
            "ORDER BY a.effect_id, a.attendee_index",
            goal_id,
        )
        return [
            OwnAttendee(
                r["effect_id"],
                r["attendee_index"],
                r["response"],
                r["revision"] or 0,
                r["changed_at"],
            )
            for r in rows
        ]

    async def _committed_owner_reply(self, goal: Any, effect_id: UUID) -> bool:
        """The effect is this goal's committed delivery to the live owner."""
        return await self._owner_delivery(goal["id"], effect_id) and bool(
            await self.connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM switchboard.effects WHERE goal_id = $1 "
                "AND id = $2 AND status = 'committed')",
                goal["id"],
                effect_id,
            )
        )

    async def settle_invite(self, fire: FireIntent) -> bool:
        """Settle the goal on an accepted invite with no model launch (REQ-006), or decline to.

        Only a ``conditions`` wait registered with a settle marker, whose fire has exactly one true
        leaf, an attendee leaf whose echo is ``accepted`` now, with a still-committed owner reply
        and no effect left to change, settles. Anything else returns False and the fire wakes a
        lead as usual. On a settle the envelope's one wake is consumed, the fire is answered by a
        not-admitted ``settled`` intent (no epoch, nothing to launch), the outcome is the fixed
        ``completed`` template (ids only, bound to the registering lead, citing the reply, the
        invite effect and the echo revision), and the ordinary settle resolution runs.
        """
        wake = WakeAdmission(self.connection)
        if await wake._stored(fire.fire_key) is not None:
            return False
        found = await self.connection.fetchrow(
            "SELECT goal_id, envelope_id, generation, registration_cursor::text AS armed "
            "FROM switchboard.wait_generations "
            "WHERE $1 = ANY(condition_instance_ids) ORDER BY created_at DESC LIMIT 1",
            fire.instance_id,
        )
        if found is None:
            return False
        goal = await self.lock(found["goal_id"])
        envelope = await self.connection.fetchrow(
            "SELECT *, now() >= deadline AS past_deadline FROM switchboard.wait_envelopes "
            "WHERE goal_id = $1 AND id = $2 FOR UPDATE",
            found["goal_id"],
            found["envelope_id"],
        )
        if goal is None or envelope is None or envelope["settle_reply_effect_id"] is None:
            return False
        if WakeAdmission._refusal(goal, envelope, found["generation"]) is not None:
            return False  # the ordinary admission refuses it for its own reason
        reply = envelope["settle_reply_effect_id"]
        if not await self._committed_owner_reply(goal, reply):
            return False
        if await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM switchboard.effects WHERE goal_id = $1 "
            "AND status = ANY($2::text[]))",
            goal["id"],
            list(_UNSETTLED),
        ):
            return False
        async with ConnectionConditionStore(self.connection).transaction() as tx:
            instance = await tx.get_instance(fire.instance_id)
        if instance is None:
            return False
        true_leaves = [
            leaf
            for leaf in leaves(instance.predicate)
            if instance.leaves.get(leaf.path) is Tri.TRUE
        ]
        if len(true_leaves) != 1 or true_leaves[0].tag != "attendee_response":
            return False
        body = true_leaves[0].body
        # The one true leaf is the accept-only leaf (answers exactly accepted and cancelled), not
        # another attendee leaf that also happens to hold a settle-eligible echo.
        if set(body["response_in"]) != {"accepted", CANCELLED}:
            return False
        echo = await self.connection.fetchrow(
            "SELECT response, revision FROM switchboard.effect_echoes "
            "WHERE effect_id = $1 AND attendee_index = $2 AND goal_id = $3",
            UUID(body["effect_id"]),
            body["attendee_index"],
            goal["id"],
        )
        if echo is None or echo["response"] != "accepted":
            return False
        # Settle on the value that fired, not on whatever the echo reads now: a fire on a
        # deletion whose admission is delayed past a restore must still wake a lead.
        if fire.reason == "fired:registration":
            armed = json.loads(found["armed"]).get("revisions", {})
            fired_on = armed.get(f"{body['effect_id']}:{body['attendee_index']}")
        else:
            fired_on = None
            expected = uuid5(
                NAMESPACE_URL,
                f"butlers:goal-event:{SOURCE_INVITE}:{body['effect_id']}:{body['attendee_index']}:"
                f"accepted:{echo['revision']}",
            )
            if fire.event_id == expected:
                fired_on = echo["revision"]
        if fired_on != echo["revision"]:
            return False
        invocation = await self.connection.fetchval(
            "SELECT id FROM switchboard.invocations WHERE goal_id = $1 AND depth = 0 "
            "AND lead_epoch = $2 ORDER BY created_at DESC LIMIT 1",
            goal["id"],
            envelope["original_epoch"],
        )
        if invocation is None:
            return False
        fired = await self.connection.fetchval(
            "UPDATE switchboard.wait_envelopes SET state = 'fired', "
            "consumed_wakes = consumed_wakes + 1, updated_at = now() "
            "WHERE goal_id = $1 AND id = $2 AND state = 'open' AND generation = $3 "
            "AND consumed_wakes < max_wakes RETURNING id",
            goal["id"],
            envelope["id"],
            found["generation"],
        )
        if fired is None:
            return False
        await wake._refuse(fire, goal["id"], envelope["id"], found["generation"], "settled")
        await self.connection.execute(
            "INSERT INTO switchboard.goal_outcomes (goal_id, invocation_id, outcome, "
            "relied_effects, reply_effect_id, relied_echo_revision, relied_echo_index) "
            "VALUES ($1, $2, 'completed', $3::uuid[], $4, $5, $6)",
            goal["id"],
            invocation,
            [UUID(body["effect_id"])],
            reply,
            echo["revision"],
            body["attendee_index"],
        )
        if await WaitLedger(self.connection).open_settle(goal["id"], envelope["original_epoch"]):
            await self.resolve(goal["id"])
        return True

    async def settled_watch(self, limit: int = 100) -> list[UUID]:
        """Settled goals whose relied-on invite has not yet ended: the post-settle read set.

        The echo store is kept current for them until ``event_ends_at`` (REQ-008); a goal whose
        echo carries no end instant stays watched.
        """
        rows = await self.connection.fetch(
            "SELECT o.goal_id FROM switchboard.goal_outcomes o "
            "JOIN switchboard.effect_echoes c ON c.goal_id = o.goal_id "
            "AND c.effect_id = o.relied_effects[1] AND c.attendee_index = o.relied_echo_index "
            "WHERE o.relied_echo_revision IS NOT NULL AND o.final_status IS NOT NULL "
            "AND (c.event_ends_at IS NULL OR c.event_ends_at > now()) "
            "ORDER BY o.goal_id LIMIT $1",
            limit,
        )
        return [r["goal_id"] for r in rows]

    async def settled_flips(self, limit: int = 100) -> list[tuple[UUID, UUID, int, str, int]]:
        """Goals settled on an accepted invite whose attendee has since stopped accepting.

        ``(goal_id, effect_id, attendee_index, response, revision)``, ids and closed values only
        (REQ-008): the answer the settle relied on is no longer the stored one. Nothing here
        reopens the goal or sends anything; the caller decides how the owner is told.
        """
        rows = await self.connection.fetch(
            "SELECT o.goal_id, o.relied_effects[1] AS effect_id, o.relied_echo_index AS idx, "
            "c.response, c.revision FROM switchboard.goal_outcomes o "
            "JOIN switchboard.effect_echoes c ON c.goal_id = o.goal_id "
            "AND c.effect_id = o.relied_effects[1] AND c.attendee_index = o.relied_echo_index "
            "WHERE o.relied_echo_revision IS NOT NULL AND o.final_status IS NOT NULL "
            "AND c.response <> 'accepted' "
            "AND (c.event_ends_at IS NULL OR c.event_ends_at > now()) "
            "ORDER BY o.goal_id LIMIT $1",
            limit,
        )
        return [
            (r["goal_id"], r["effect_id"], r["idx"], r["response"], r["revision"]) for r in rows
        ]

    async def own_replies(self, goal_id: UUID) -> list[OwnReply]:
        """The owner's replies to the goal's prompts that no lead has read yet, oldest first."""
        rows = await self.connection.fetch(
            "SELECT id::text AS id, reply_effect_id::text AS binding, created_at, "
            "label_version, label_instr, label_data, label_sens "
            "FROM switchboard.goal_inbox WHERE goal_id = $1 AND consumed_at IS NULL "
            "AND reply_effect_id IS NOT NULL ORDER BY created_at, id",
            goal_id,
        )
        # Each reply carries its own inbox row's label: the answered prompt's, the owner's, and
        # any outside content the reply forwarded, so a forwarded reply wakes its goal exposed.
        return [
            OwnReply(r["id"], str(goal_id), r["binding"], r["created_at"], _row_label(r))
            for r in rows
        ]

    async def released_replies(self, goal_id: UUID) -> int:
        """How many owner replies the goal joined but never read before it ended (sw_070).

        A count only: the reply itself is never read here. The goal's transition into a
        terminal status records each such row, so an ended goal never swallows one silently.
        The count is recorded; reporting it to the owner follows in bu-dhloi1.323.
        """
        return await self.connection.fetchval(
            "SELECT count(*) FROM switchboard.goal_inbox_releases WHERE goal_id = $1", goal_id
        )

    async def _own_effect_rows(self, goal_id: UUID) -> list[OwnEffect]:
        return [_own_effect(row) for row in await self._effect_rows(goal_id)]

    async def _effect_rows(self, goal_id: UUID) -> list[Any]:
        # A prompt is a binding only while a reply to it can still join the goal: committed,
        # accepting input, unexpired, and delivered to the live owner (as goal.wait_owner).
        # An owner edit is marked by its own write (BrokerLedger.begin_approved): the stored call
        # becomes ``rejected`` and the edited call is a second effect of this goal under the same
        # approval reference. Nothing else shares an approval reference, so the pair is the mark.
        # The stored call's reference is its own id (the broker parks it so); requiring that
        # keeps a foreign reference a domain returns from turning a real refusal into an edit.
        return await self.connection.fetch(
            "SELECT e.id::text AS id, e.status, e.approval_ref IS NOT NULL AS approval, "
            "e.updated_at, COALESCE(e.status = 'committed' AND e.prompt_accepts_input "
            "AND e.prompt_expires_at > now() AND e.recipient_entity = $2, false) AS prompt, "
            "(e.status = 'rejected' AND e.approval_ref = e.id::text "
            "AND EXISTS (SELECT 1 FROM switchboard.effects s "
            "WHERE s.goal_id = e.goal_id AND s.approval_ref = e.approval_ref "
            "AND s.id <> e.id)) AS edited, "
            "e.label_version, e.label_instr, e.label_data, e.label_sens "
            "FROM switchboard.effects e WHERE e.goal_id = $1",
            goal_id,
            await live_owner(self.connection),
        )

    async def _cancel_conditions(self, goal_id: UUID) -> None:
        """Stop cancels the condition instances of the goal's live waits, in Stop's transaction.

        Nothing is left for the evaluator to fire. A generation id with no stored instance of
        this goal (one admitted without the evaluator) is skipped. If a cancel fails for any
        reason, Stop still commits: a later fire is refused ``stopped`` by wake admission.
        """
        instances = await self.connection.fetch(
            "SELECT unnest(g.condition_instance_ids) AS id FROM switchboard.wait_envelopes e "
            "JOIN switchboard.wait_generations g "
            "ON (g.goal_id, g.envelope_id, g.generation) = (e.goal_id, e.id, e.generation) "
            "WHERE e.goal_id = $1 AND e.kind = 'conditions' AND e.state IN ('open', 'fired')",
            goal_id,
        )
        if not instances:
            return
        now = await self.connection.fetchval("SELECT now()")
        store = ConnectionConditionStore(self.connection)
        evaluator = ConditionEvaluator(store)
        for row in instances:
            try:
                async with store.transaction() as tx:
                    stored = await tx.get_instance(row["id"])
                # Instance ids are global; only this goal's own instance is its to cancel.
                if stored is None or stored.goal_id != str(goal_id):
                    continue
                await evaluator.cancel(row["id"], now=now)
            except Exception:
                # Stop is the owner's kill switch and always commits; each store unit is its
                # own savepoint, so a failed cancel leaves Stop's transaction usable.
                logger.warning("goal stop could not cancel condition goal=%s", goal_id)

    async def end_goal(self, goal_id: UUID, status: str, reason: str) -> list[UUID]:
        """End an active goal ``failed`` or ``budget_exhausted`` and fence it."""
        if status not in ("failed", "budget_exhausted"):
            raise ValueError("goal_end_status")
        goal = await self.lock(goal_id)
        if goal is None:
            return []
        if goal["status"] in _ACTIVE:
            await self.connection.execute(
                "UPDATE switchboard.goals SET status = $2, updated_at = now() WHERE id = $1",
                goal_id,
                status,
            )
        elif goal["status"] not in _TERMINAL:
            return []
        return await self._end_live(goal_id, "stopped", reason)

    async def renew(self, goal_id: UUID, invocation_id: UUID, lease_seconds: float) -> bool:
        """Extend a live lease; a lapsed lease is never revived."""
        renewed = await self.connection.fetchval(
            "UPDATE switchboard.invocations SET "
            "lease_expires_at = clock_timestamp() + make_interval(secs => $3::float8), "
            "updated_at = now() WHERE goal_id = $1 AND id = $2 AND status = 'running' "
            "AND lease_expires_at > clock_timestamp() RETURNING true",
            goal_id,
            invocation_id,
            lease_seconds,
        )
        return renewed is True

    async def lapsed(self) -> list[tuple[UUID, UUID]]:
        rows = await self.connection.fetch(
            "SELECT goal_id, id FROM switchboard.invocations WHERE status = 'running' "
            "AND lease_expires_at <= clock_timestamp() ORDER BY goal_id, id"
        )
        return [(row["goal_id"], row["id"]) for row in rows]

    async def expire(self, goal_id: UUID, invocation_id: UUID) -> Expired | None:
        """A lapsed lease ends its invocation; a lapsed lead puts the goal in recovery."""
        goal = await self.lock(goal_id)
        if goal is None:
            return None
        row = await self.connection.fetchrow(
            "UPDATE switchboard.invocations SET status = 'timed_out', end_reason = 'lease_lapsed', "
            "ended_at = clock_timestamp(), token_hash = NULL, updated_at = now() "
            "WHERE goal_id = $1 AND id = $2 AND status = 'running' "
            "AND lease_expires_at <= clock_timestamp() "
            "RETURNING depth, model_role, model_tier",
            goal_id,
            invocation_id,
        )
        if row is None:
            return None
        recover = row["depth"] == 0 and goal["status"] == "running"
        if recover:
            # The recovery intent is this ended lead with no successor (see ``leaderless``).
            await self.connection.execute(
                "UPDATE switchboard.goals SET status = 'admitted', updated_at = now() "
                "WHERE id = $1",
                goal_id,
            )
        return Expired(
            invocation_id, row["depth"], row["model_role"] or "lead", row["model_tier"], recover
        )

    async def overdue(self) -> list[tuple[UUID, UUID]]:
        """Running children past their D9 wall-time share."""
        rows = await self.connection.fetch(
            "SELECT goal_id, id FROM switchboard.invocations WHERE status = ANY($1::text[]) "
            "AND deadline <= clock_timestamp() ORDER BY goal_id, id",
            list(LIVE),
        )
        return [(row["goal_id"], row["id"]) for row in rows]

    async def goals_to_fence(self) -> list[tuple[UUID, str]]:
        """Goals past their deadline, or ended while an invocation still lives.

        Returns ``(goal_id, status_to_set)``; an already-ended goal keeps its
        status (``""``), a running goal past its deadline becomes
        ``budget_exhausted`` (D10).
        """
        rows = await self.connection.fetch(
            "SELECT g.id, g.status, b.deadline <= clock_timestamp() AS overdue "
            "FROM switchboard.goals g JOIN switchboard.budgets b ON b.goal_id = g.id "
            "WHERE (g.status = ANY($1::text[]) AND b.deadline <= clock_timestamp()) "
            "OR (g.status = ANY($2::text[]) AND EXISTS (SELECT 1 FROM switchboard.invocations i "
            "WHERE i.goal_id = g.id AND i.status = ANY($3::text[]))) ORDER BY g.id",
            list(_ACTIVE),
            list(_TERMINAL),
            list(LIVE),
        )
        return [(row["id"], "budget_exhausted" if row["status"] in _ACTIVE else "") for row in rows]

    async def fence_ended(self, goal_id: UUID) -> list[UUID]:
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] not in _TERMINAL:
            return []
        return await self._end_live(goal_id, "stopped", "goal_ended")

    async def stopped_with_parked(self) -> list[UUID]:
        """Stopped goals whose parked effects a failed cancellation left (D14)."""
        rows = await self.connection.fetch(
            "SELECT DISTINCT g.id FROM switchboard.goals g JOIN switchboard.effects e "
            "ON e.goal_id = g.id WHERE g.status = 'stopped' "
            "AND e.status IN ('requested', 'parked', 'approved') ORDER BY g.id"
        )
        return [row["id"] for row in rows]

    async def lead_wanted(self, goal_id: UUID) -> bool:
        """A lead may open: the goal is runnable and no lead of it is live.

        A pre-check only; ``open_lead`` decides under the goal-row lock.
        """
        return bool(
            await self.connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM switchboard.goals g WHERE g.id = $1 "
                "AND g.status IN ('admitted', 'running') "
                "AND NOT EXISTS (SELECT 1 FROM switchboard.invocations i "
                "WHERE i.goal_id = g.id AND i.depth = 0 AND i.status = ANY($2::text[])))",
                goal_id,
                list(LIVE),
            )
        )

    async def wakes_due(self) -> list[tuple[UUID, UUID]]:
        """Wake intents ready to launch: new, failed before an invocation, or claim lapsed."""
        rows = await self.connection.fetch(
            "SELECT w.goal_id, w.id FROM switchboard.wake_intents w "
            "JOIN switchboard.goals g ON g.id = w.goal_id JOIN switchboard.wait_envelopes e "
            "ON (e.goal_id, e.id) = (w.goal_id, w.envelope_id) "
            "WHERE g.status = 'admitted' AND w.epoch IS NOT NULL AND e.deadline > now() "
            "AND (w.state IN ('pending', 'failed') OR "
            "(w.state = 'claimed' AND w.claim_expires_at <= clock_timestamp())) "
            "ORDER BY w.created_at, w.id"
        )
        return [(row["goal_id"], row["id"]) for row in rows]

    async def claim_wake(
        self, goal_id: UUID, intent_id: UUID, worker: str, lease_seconds: float
    ) -> WakeClaim | None:
        """Claim one due intent for ``worker`` under the goal lock; None if not claimable."""
        goal = await self.lock(goal_id)
        if goal is None or goal["status"] != "admitted":
            return None
        await self.connection.execute(
            # A lapsed claim returns to pending first: the intent never skips its state machine.
            "UPDATE switchboard.wake_intents SET state = 'pending', claimed_by = NULL, "
            "claim_expires_at = NULL, updated_at = now() WHERE goal_id = $1 AND id = $2 "
            "AND state = 'claimed' AND claim_expires_at <= clock_timestamp()",
            goal_id,
            intent_id,
        )
        epoch = await self.connection.fetchval(
            "UPDATE switchboard.wake_intents SET state = 'claimed', claimed_by = $3, "
            "claim_expires_at = clock_timestamp() + make_interval(secs => $4::float8), "
            "attempts = attempts + 1, updated_at = now() WHERE goal_id = $1 AND id = $2 "
            "AND state IN ('pending', 'failed') AND epoch IS NOT NULL RETURNING epoch",
            goal_id,
            intent_id,
            worker,
            lease_seconds,
        )
        return None if epoch is None else WakeClaim(goal_id, intent_id, epoch)

    async def fail_wake(self, goal_id: UUID, intent_id: UUID) -> None:
        """A launch that opened no invocation: the same intent is tried again by the sweep."""
        await self.lock(goal_id)
        await self.connection.execute(
            "UPDATE switchboard.wake_intents SET state = 'failed', claimed_by = NULL, "
            "claim_expires_at = NULL, updated_at = now() WHERE goal_id = $1 AND id = $2 "
            "AND state = 'claimed'",
            goal_id,
            intent_id,
        )

    async def lapse_wakes(self) -> int:
        """Cancel undelivered wake intents whose envelope deadline passed (S2.2 expiry).

        A claim whose lease lapsed is undelivered too: its runner died, and a goal must not sit
        admitted behind an intent nobody can launch.
        """
        rows = await self.connection.fetch(
            "UPDATE switchboard.wake_intents w SET state = 'cancelled', "
            "cancelled_reason = 'expired', claimed_by = NULL, claim_expires_at = NULL, "
            "updated_at = now() FROM switchboard.wait_envelopes e "
            "WHERE (e.goal_id, e.id) = (w.goal_id, w.envelope_id) AND e.deadline <= now() "
            "AND (w.state IN ('pending', 'failed') OR "
            "(w.state = 'claimed' AND w.claim_expires_at <= clock_timestamp())) RETURNING w.id"
        )
        return len(rows)

    async def child_wanted(self, goal_id: UUID, child_id: UUID) -> bool:
        """A delegated child still waits for its launch (pre-check only)."""
        return (
            await self.connection.fetchval(
                "SELECT status FROM switchboard.invocations WHERE goal_id = $1 AND id = $2 "
                "AND depth = 1",
                goal_id,
                child_id,
            )
            == "launching"
        )

    async def unlaunched(self, grace_seconds: float) -> list[UUID]:
        """Admitted goals no lead was ever opened for, admitted over ``grace_seconds`` ago.

        Admission commits before the runner starts the goal, so a process that
        dies between the two leaves the goal admitted with no invocation; the
        start right after admission opens well inside the grace (bu-dhloi1.206).
        """
        rows = await self.connection.fetch(
            "SELECT g.id FROM switchboard.goals g WHERE g.status = 'admitted' "
            "AND g.created_at <= clock_timestamp() - make_interval(secs => $1::float8) "
            "AND NOT EXISTS (SELECT 1 FROM switchboard.invocations i "
            "WHERE i.goal_id = g.id AND i.depth = 0) ORDER BY g.id",
            grace_seconds,
        )
        return [row["id"] for row in rows]

    async def leaderless(self, grace_seconds: float) -> list[Leaderless]:
        """Running goals, or admitted ones recovering, whose latest lead ended long enough ago.

        A runner that dies between ending a lead (lease expiry, escalation, a
        runtime failure) and launching its successor leaves the goal here; an
        in-process successor opens well inside the grace.
        """
        rows = await self.connection.fetch(
            "SELECT g.id AS goal_id, l.id, l.end_reason, l.model_role, l.model_tier, "
            "l.relaunch_of, d.deferred_seconds, d.relaunch_spent FROM switchboard.goals g "
            "JOIN LATERAL (SELECT * FROM switchboard.invocations i WHERE i.goal_id = g.id "
            "AND i.depth = 0 ORDER BY i.lead_epoch DESC, i.created_at DESC LIMIT 1) l ON true "
            # The unbroken run of leads the host had no room for, ending at the latest.
            "LEFT JOIN LATERAL (SELECT "
            "extract(epoch FROM clock_timestamp() - min(b.created_at))::float8 "
            "AS deferred_seconds, bool_or(b.relaunch_of IS NOT NULL) AS relaunch_spent "
            "FROM switchboard.invocations b WHERE b.goal_id = g.id AND b.depth = 0 "
            "AND b.end_reason = 'launch_failed' AND b.lead_epoch > COALESCE((SELECT "
            "max(n.lead_epoch) FROM switchboard.invocations n WHERE n.goal_id = g.id "
            "AND n.depth = 0 AND n.end_reason IS DISTINCT FROM 'launch_failed'), -1)) d "
            "ON l.end_reason = 'launch_failed' "
            "WHERE g.status IN ('running', 'admitted') "
            # A fired wait's lead is the wake's to launch, not recovery's to replace.
            "AND NOT EXISTS (SELECT 1 FROM switchboard.wake_intents w WHERE w.goal_id = g.id "
            "AND w.state IN ('pending', 'claimed', 'failed')) "
            "AND l.status <> ALL($1::text[]) "
            "AND l.ended_at <= clock_timestamp() - make_interval(secs => $2::float8) "
            "AND NOT EXISTS (SELECT 1 FROM switchboard.goal_outcomes o WHERE o.goal_id = g.id) "
            "ORDER BY g.id",
            list(LIVE),
            grace_seconds,
        )
        return [
            Leaderless(
                row["goal_id"],
                row["id"],
                row["end_reason"],
                row["model_role"] or "lead",
                row["model_tier"],
                row["relaunch_of"],
                row["deferred_seconds"],
                bool(row["relaunch_spent"]),
            )
            for row in rows
        ]

    async def end_leaderless(
        self, goal_id: UUID, lead_id: UUID, status: str, reason: str
    ) -> list[UUID]:
        """End a leaderless goal, only if ``lead_id`` is still its latest, ended lead."""
        await self.lock(goal_id)
        latest = await self.connection.fetchrow(
            "SELECT id, status FROM switchboard.invocations WHERE goal_id = $1 AND depth = 0 "
            "ORDER BY lead_epoch DESC, created_at DESC LIMIT 1",
            goal_id,
        )
        if latest is None or latest["id"] != lead_id or latest["status"] in LIVE:
            return []
        return await self.end_goal(goal_id, status, reason)

    async def settling(self) -> list[UUID]:
        """Waiting goals on an open settle envelope: the runner resolves them as effects settle."""
        return await WaitLedger(self.connection).open_settle_goals()

    async def summary(self, goal_id: UUID, lead_id: UUID) -> LedgerSummary | None:
        """What an earlier lead left for lead ``lead_id``, identifiers only (D14).

        ``None`` when no earlier lead of the goal ran (each ended ``launch_failed``:
        the host had no room for it), so the lead starts as a first lead. Pending
        inbox replies are stated by id and count, never consumed: the lead reads
        them through ``goal.inbox``, which joins their labels.
        """
        ran = await self.connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM switchboard.invocations WHERE goal_id = $1 "
            "AND depth = 0 AND id <> $2 AND end_reason IS DISTINCT FROM 'launch_failed')",
            goal_id,
            lead_id,
        )
        if not ran:
            return None
        inbox = await self.broker.pending_inbox(goal_id, INBOX_LISTED)
        pending = await self.broker.pending_inbox_count(goal_id) if inbox else 0
        effects = await self.connection.fetch(
            "SELECT id, capability, status FROM switchboard.effects WHERE goal_id = $1 "
            "ORDER BY created_at, id",
            goal_id,
        )
        children = await self.connection.fetch(
            "SELECT id, status FROM switchboard.invocations WHERE goal_id = $1 AND depth = 1 "
            "ORDER BY created_at, id",
            goal_id,
        )
        plan = await self.connection.fetchrow(
            "SELECT p.version, p.premise_refs::text AS premise, p.evidence_refs::text AS evidence, "
            "p.step_refs::text AS steps FROM switchboard.goals g JOIN switchboard.goal_plans p "
            "ON (p.goal_id, p.version) = (g.id, g.plan_version) WHERE g.id = $1",
            goal_id,
        )
        return LedgerSummary(
            tuple((str(e["id"]), e["capability"], e["status"]) for e in effects),
            tuple((str(c["id"]), c["status"]) for c in children),
            tuple(str(row["id"]) for row in inbox),
            pending,
            None
            if plan is None
            else PlanSummary(
                plan["version"],
                tuple(json.loads(plan["premise"])),
                tuple(json.loads(plan["evidence"])),
                tuple(json.loads(plan["steps"])),
            ),
        )

    async def launch_facts(self, goal_id: UUID, invocation_id: UUID) -> LaunchFacts:
        """The invocation's grant and share and the goal's remaining budget, for its packet.

        Read from the ledger rows the broker enforces, so the packet states exactly what a
        call will be checked against. A child's fixed result schema comes with them (D9).
        """
        row = await self.connection.fetchrow(
            "SELECT i.grant_snapshot, i.depth, i.max_calls, i.used_calls, i.max_turns, "
            "i.max_tokens, "
            "ceil(extract(epoch FROM i.deadline - clock_timestamp()))::bigint AS seconds_left, "
            "r.result_schema::text AS schema_text, "
            "b.max_calls AS goal_max_calls, b.used_calls AS goal_used_calls, "
            "b.max_tokens AS goal_max_tokens, b.used_tokens AS goal_used_tokens, "
            "ceil(extract(epoch FROM b.deadline - clock_timestamp()))::bigint AS goal_seconds "
            "FROM switchboard.invocations i "
            "JOIN switchboard.budgets b ON b.goal_id = i.goal_id "
            "LEFT JOIN switchboard.goal_child_results r "
            "ON (r.goal_id, r.invocation_id) = (i.goal_id, i.id) "
            "WHERE i.goal_id = $1 AND i.id = $2",
            goal_id,
            invocation_id,
        )
        if row is None:
            raise GoalEnded("invocation_not_found")
        schema = None if row["schema_text"] is None else json.loads(row["schema_text"])
        return LaunchFacts(
            decode_grants(row["grant_snapshot"]),
            InvocationShare(
                row["max_calls"],
                row["used_calls"],
                row["max_turns"],
                row["max_tokens"],
                row["seconds_left"],
            ),
            GoalBudgetView(
                row["goal_max_calls"],
                row["goal_used_calls"],
                row["goal_max_tokens"],
                row["goal_used_tokens"],
                row["goal_seconds"],
            ),
            schema,
        )

    # -- usage metering (D10) -------------------------------------------------

    async def meter(
        self,
        goal_id: UUID,
        invocation_id: UUID,
        *,
        turns: int,
        tokens: int,
        spend: Decimal,
    ) -> tuple[str, list[UUID]]:
        """Charge model usage; fail closed on any limit.

        Returns ``("ok", [])``, ``("invocation_exhausted", [invocation])`` when
        the invocation's turns or tokens are spent, or ``("goal_exhausted",
        live)`` when the goal's tokens or spend are, which ends the goal
        ``budget_exhausted`` with whatever results and effects exist. The
        counters never pass their limits (sw_047 checks); usage beyond a limit
        is recorded at the limit and ends the work instead.
        """
        if turns < 0 or tokens < 0 or spend < 0 or not spend.is_finite():
            raise ValueError("usage")
        goal = await self.lock(goal_id)
        if goal is None:
            raise BrokerRefused(Reason.GOAL)
        budget = await self.connection.fetchrow(
            "SELECT used_tokens + $2 <= max_tokens - reserved_tokens "
            "AND used_spend + $3 <= max_spend - reserved_spend AS fits "
            "FROM switchboard.budgets WHERE goal_id = $1 FOR UPDATE",
            goal_id,
            tokens,
            spend,
        )
        invocation = await self.connection.fetchrow(
            "SELECT used_turns + $3 <= max_turns AS turns_fit, "
            "used_tokens + $4 <= max_tokens AS tokens_fit FROM switchboard.invocations "
            "WHERE goal_id = $1 AND id = $2 FOR UPDATE",
            goal_id,
            invocation_id,
            turns,
            tokens,
        )
        if budget is None or invocation is None:
            raise BrokerRefused(Reason.UNAVAILABLE)
        await self.connection.execute(
            "UPDATE switchboard.budgets SET "
            "used_tokens = least(used_tokens + $2, max_tokens - reserved_tokens), "
            "used_spend = least(used_spend + $3, max_spend - reserved_spend), updated_at = now() "
            "WHERE goal_id = $1",
            goal_id,
            tokens,
            spend,
        )
        # The monthly pools move in this transaction too (bu-jv1moa.1).
        await SpendPools(self.connection).charge(goal_id, spend, tokens=tokens)
        await self.connection.execute(
            "UPDATE switchboard.invocations SET used_turns = least(used_turns + $3, max_turns), "
            "used_tokens = least(used_tokens + $4, max_tokens), updated_at = now() "
            "WHERE goal_id = $1 AND id = $2",
            goal_id,
            invocation_id,
            turns,
            tokens,
        )
        if budget["fits"] is not True:
            return "goal_exhausted", await self.end_goal(
                goal_id, "budget_exhausted", "budget_exhausted"
            )
        if invocation["turns_fit"] is not True or invocation["tokens_fit"] is not True:
            reason = (
                "turns_exhausted" if invocation["turns_fit"] is not True else "tokens_exhausted"
            )
            ended = await self.end(goal_id, invocation_id, "failed", reason)
            return "invocation_exhausted", [invocation_id] if ended else []
        return "ok", []
