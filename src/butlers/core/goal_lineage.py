"""Verified goal lineage: the ambient context of one broker-forwarded call (RFC 0038 D7).

A domain's assertion verifier (``butlers.capability_broker.verification``)
binds a ``VerifiedLineage`` around exactly one ``tools/call`` after checking the
broker's signed assertion against the raw wire arguments. Handlers and the
stores they write read lineage only from here:

* RFC 0028's executor binding and RFC 0021's approval replay
  (``modules.approvals.execution_context``) treat a lineage whose
  ``approval_ref`` covers the exact call as the approval;
* memory authority stamping derives authority from ``origin``/``exposed``
  instead of the spawner-derived routing context;
* every D6 store stamps ``taint_goal_id``/``taint_invocation_id`` from
  ``taint_stamp()`` when the call is exposed, and its readers report those
  stamps back to the broker (``core.stamp_account``);
* domain events and audit writes read ``event_lineage()``.

When the process enforces verification (the default-off switch), a
model-reachable call with no lineage bound for that tool is refused by the
core tool wrapper before its handler runs.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from butlers.core.capability_json import arguments_digest

#: Principal and fixed non-owner origin for in-process replay of owner-decided
#: non-goal pending actions (RFC 0038 D7, owner decision bu-m1u7zy.22).
APPROVED_REPLAY_PRINCIPAL = "approved_replay"
APPROVED_REPLAY_ORIGIN = "approved_replay"
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

#: Refusal returned by the core tool wrapper when enforcement finds no lineage.
UNVERIFIED_CALL_REFUSAL = {
    "status": "refused",
    "reason": "authentication",
    "retryable": False,
}


@dataclass(frozen=True, slots=True)
class CarriedSource:
    """The stamp and authority of a row whose text a new row keeps."""

    goal_id: uuid.UUID | None
    invocation_id: uuid.UUID | None
    content_authority: str | None
    authority_entity_id: uuid.UUID | None


_carried: contextvars.ContextVar[CarriedSource | None] = contextvars.ContextVar(
    "d6_carried_source", default=None
)


@dataclass(frozen=True, slots=True)
class VerifiedLineage:
    """The verified D7 assertion fields for one call.

    ``principal`` is ``goal`` for a broker-forwarded goal call (always naming
    its goal and invocation), ``dashboard`` for the owner acting directly
    through the authenticated dashboard (origin ``owner``, depth 0, unexposed,
    no goal, invocation, effect or approval), or ``approved_replay`` for an
    in-process domain replay of an owner-decided, still-pending-execution,
    non-goal approval row (fixed non-owner origin ``approved_replay``, depth 0,
    no goal, invocation or effect, ``approval_ref`` equal to the action UUID,
    exact-task bound, and optional D6 taint anchor carried from the parking
    call). Wire assertions accept only ``goal`` and ``dashboard``.
    """

    goal_id: uuid.UUID | None
    invocation_id: uuid.UUID | None
    depth: int
    origin: str
    exposed: bool
    capability: str
    args_digest: str
    call_id: uuid.UUID
    effect_id: uuid.UUID | None = None
    approval_ref: str | None = None
    principal: str = "goal"
    # A condition the domain checks at execution before it acts (RFC 0038 D13
    # replan exception): unmet, it writes nothing and declines, and the broker
    # parks the call. ``None`` for every unconditional call.
    conditional: str | None = None
    # Set only by the domain verifier, which checked ``args_digest`` against the raw wire
    # arguments of this very call before any coercion. A consumer inside the call's own
    # handler may rely on that match instead of re-deriving a digest from coerced kwargs.
    wire_verified: bool = False
    # D6 taint anchor carried from the parking call on an ``approved_replay`` lineage.
    # Both UUIDs set (only under exposure) or both None; always None on other principals.
    taint_goal_id: uuid.UUID | None = None
    taint_invocation_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        if self.principal == "goal":
            if self.goal_id is None or self.invocation_id is None:
                raise ValueError("a goal lineage names its goal and invocation")
            if self.origin == APPROVED_REPLAY_ORIGIN:
                raise ValueError("a goal lineage cannot carry approved_replay origin")
            if self.conditional is not None and self.approval_ref is not None:
                raise ValueError("an approved call is never conditional")
            if self.taint_goal_id is not None or self.taint_invocation_id is not None:
                raise ValueError("a goal lineage uses goal_id/invocation_id for taint")
        elif self.principal == "dashboard":
            if (
                self.conditional is not None
                or self.origin != "owner"
                or self.depth != 0
                or self.exposed is not False
                or self.goal_id is not None
                or self.invocation_id is not None
                or self.effect_id is not None
                or self.approval_ref is not None
                or self.taint_goal_id is not None
                or self.taint_invocation_id is not None
            ):
                raise ValueError("a dashboard lineage is the owner acting directly, with no goal")
        elif self.principal == APPROVED_REPLAY_PRINCIPAL:
            if (
                self.origin != APPROVED_REPLAY_ORIGIN
                or self.depth != 0
                or type(self.exposed) is not bool
                or self.goal_id is not None
                or self.invocation_id is not None
                or self.effect_id is not None
                or self.conditional is not None
                or self.wire_verified is not False
                or not isinstance(self.capability, str)
                or not self.capability
                or not isinstance(self.args_digest, str)
                or not _HEX64_RE.fullmatch(self.args_digest)
            ):
                raise ValueError("invalid approved_replay lineage shape")
            try:
                if (
                    not isinstance(self.approval_ref, str)
                    or str(uuid.UUID(self.approval_ref)) != self.approval_ref
                ):
                    raise ValueError("approval_ref must be a canonical UUID")
            except ValueError as exc:
                raise ValueError(
                    "approved_replay lineage requires a canonical action UUID"
                ) from exc
            taint_set = (
                self.taint_goal_id is not None,
                self.taint_invocation_id is not None,
            )
            if taint_set == (True, True):
                if (
                    not isinstance(self.taint_goal_id, uuid.UUID)
                    or not isinstance(self.taint_invocation_id, uuid.UUID)
                    or self.exposed is not True
                ):
                    raise ValueError("approved_replay taint anchor requires UUID pair and exposure")
            elif taint_set != (False, False):
                raise ValueError("approved_replay taint anchor must set both UUIDs or neither")
        else:
            raise ValueError("unknown lineage principal")

    @classmethod
    def from_payload(
        cls, payload: dict[str, Any], *, wire_verified: bool = False
    ) -> VerifiedLineage:
        if payload.get("principal") == APPROVED_REPLAY_PRINCIPAL:
            raise ValueError("approved_replay is never accepted from a wire assertion")
        effect = payload.get("effect_id")
        goal, invocation = payload["goal_id"], payload["invocation_id"]
        return cls(
            goal_id=uuid.UUID(goal) if goal is not None else None,
            invocation_id=uuid.UUID(invocation) if invocation is not None else None,
            depth=payload["depth"],
            origin=payload["origin"],
            exposed=payload["exposed"],
            capability=payload["capability"],
            args_digest=payload["args_digest"],
            call_id=uuid.UUID(payload["call_id"]),
            effect_id=uuid.UUID(effect) if effect else None,
            approval_ref=payload.get("approval_ref"),
            principal=payload["principal"],
            conditional=payload.get("conditional"),
            wire_verified=wire_verified,
        )

    def covers(self, tool_name: str, tool_args: dict[str, Any] | None) -> bool:
        """True when this lineage was verified for exactly this tool and arguments."""
        if tool_name != self.capability or tool_args is None:
            return False
        try:
            safe = json.loads(json.dumps(tool_args, default=str))
            return arguments_digest(safe) == self.args_digest
        except (TypeError, ValueError):
            return False

    def approves(self, tool_name: str, tool_args: dict[str, Any] | None) -> bool:
        """True when a broker-verified goal ``approval_ref`` covers this exact call.

        Only ``goal`` lineages carry broker-verified goal approvals. An
        ``approved_replay`` lineage is a non-goal replay whose executor binds
        ``ApprovalExecutionContext`` separately; returning False here keeps
        domain goal-claim branches strictly broker-only.

        A wire-verified lineage was matched against the raw wire arguments by the
        domain verifier, before any coercion or default filling, so for its own
        capability that match is carried instead of re-derived: a handler's coerced
        or default-filled arguments digest differently (a datetime, an Enum, a
        filled default) and would park an approved effect a second time. Any other
        lineage is judged by ``covers`` over the arguments given.

        Residual: the carried match binds the capability and the verified task, not
        the exact arguments of an in-handler check, so trusted handler code could ask
        about different arguments of the same tool and be told yes. A gate-wrapped
        tool is backstopped by the gate's claim of the stored action; a tool without
        the gate (calendar) relies on the broker's single dispatch (``begin_approved``)
        and on its handler comparing the stored action by ``goal_stored_args_match``.
        """
        if self.principal != "goal" or self.approval_ref is None or tool_args is None:
            return False
        if self.wire_verified:
            return tool_name == self.capability
        return self.covers(tool_name, tool_args)


_current: contextvars.ContextVar[VerifiedLineage | None] = contextvars.ContextVar(
    "verified_goal_lineage", default=None
)
# The task the call was verified in. Taint and lineage follow child tasks;
# approval authority does not (the RFC 0021 exact-task binding).
_verified_task: contextvars.ContextVar[asyncio.Task[Any] | None] = contextvars.ContextVar(
    "verified_goal_lineage_task", default=None
)
_enforced = False
# Explicit service-plane marker (RFC 0038 D7): bound only by the domain verifier
# around a declared service-only tool, whose caller is not a model. It names the
# one tool and the one task it covers, so a model-reachable call nested in the
# service tool, or made by a task spawned inside its scope, is still refused.
_service_plane: contextvars.ContextVar[tuple[str, asyncio.Task[Any] | None] | None] = (
    contextvars.ContextVar("goal_lineage_service_plane", default=None)
)
# One-shot invocation consumption marker for an ``approved_replay`` scope:
# admits exactly one wrapper check for its capability in the verified task,
# while keeping ``_current`` bound so the single running handler's authority
# and taint consumers keep reading the lineage.
_replay_consumed: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "goal_lineage_replay_consumed", default=None
)


def current_lineage() -> VerifiedLineage | None:
    """The lineage bound for the running call, or ``None``."""
    return _current.get()


def conditional_for(tool_name: str) -> str | None:
    """The verified condition on the running call of ``tool_name``, or ``None``.

    The verifier already checked the assertion's digest over this call's raw
    wire arguments; the handler re-checks the arguments it was given itself.
    """
    lineage = _current.get()
    if lineage is None or lineage.capability != tool_name:
        return None
    return lineage.conditional


def approving_lineage(
    tool_name: str | None, tool_args: dict[str, Any] | None
) -> VerifiedLineage | None:
    """The lineage whose ``approval_ref`` covers this exact call in its own task."""
    lineage = _current.get()
    if lineage is None or tool_name is None or not lineage.approves(tool_name, tool_args):
        return None
    return lineage if _in_verified_task() else None


def in_verified_task() -> bool:
    """True when the current asyncio task is the one the bound lineage was verified in."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    return task is not None and task is _verified_task.get()


_in_verified_task = in_verified_task


@contextmanager
def lineage_scope(lineage: VerifiedLineage | None) -> Iterator[None]:
    """Bind ``lineage`` (or explicitly none) for the duration of one call.

    Binding a non-null lineage clears any enclosing service-plane marker for
    the duration of the scope so a replayed handler cannot borrow the outer
    service tool's exemption.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    token = _current.set(lineage)
    task_token = _verified_task.set(task if lineage is not None else None)
    service_token = _service_plane.set(None) if lineage is not None else None
    replay_token = _replay_consumed.set(
        [False]
        if (lineage is not None and lineage.principal == APPROVED_REPLAY_PRINCIPAL)
        else None
    )
    try:
        yield
    finally:
        _replay_consumed.reset(replay_token)
        if service_token is not None:
            _service_plane.reset(service_token)
        _verified_task.reset(task_token)
        _current.reset(token)


@contextmanager
def service_plane_scope(tool_name: str) -> Iterator[None]:
    """Mark one call of ``tool_name`` as service-plane: no lineage, exempt from the refusal.

    The exemption covers exactly that tool, in the task that entered the scope.
    """
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    with lineage_scope(None):
        token = _service_plane.set((tool_name, task))
        try:
            yield
        finally:
            _service_plane.reset(token)


def set_enforcement(enabled: bool) -> None:
    """Process-wide switch: refuse model-reachable calls without lineage."""
    global _enforced
    _enforced = enabled is True


def enforcement_enabled() -> bool:
    return _enforced


def unverified_call_refusal(tool_name: str) -> dict[str, Any] | None:
    """The wrapper's first step: refuse when enforcing and the call is unverified."""
    if not _enforced:
        return None
    marker = _service_plane.get()
    if marker is not None and marker[0] == tool_name:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is marker[1]:
            return None
    lineage = _current.get()
    if lineage is not None and lineage.capability == tool_name:
        if lineage.principal == APPROVED_REPLAY_PRINCIPAL:
            if not _in_verified_task():
                return dict(UNVERIFIED_CALL_REFUSAL)
            consumed = _replay_consumed.get()
            if consumed is None or consumed[0]:
                return dict(UNVERIFIED_CALL_REFUSAL)
            consumed[0] = True
            return None
        return None
    return dict(UNVERIFIED_CALL_REFUSAL)


def taint_stamp() -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """``(taint_goal_id, taint_invocation_id)`` for a write.

    Set under exposure, or when the write carries forward a stamped row's text.
    An ``approved_replay`` lineage carries the parking call's taint anchor when
    one was recorded; an unrecorded exposed replay falls through to any carried
    source or ``(None, None)`` while still landing as ``third_party``.
    """
    lineage = _current.get()
    if lineage is not None and lineage.exposed:
        if lineage.principal == APPROVED_REPLAY_PRINCIPAL:
            if lineage.taint_goal_id is not None and lineage.taint_invocation_id is not None:
                return lineage.taint_goal_id, lineage.taint_invocation_id
        else:
            return lineage.goal_id, lineage.invocation_id
    carried = _carried.get()
    if carried is not None:
        return carried.goal_id, carried.invocation_id
    return None, None


def is_exposed_lineage() -> bool:
    """True when the running call is exposed, even without a goal taint pointer."""
    lineage = _current.get()
    if lineage is not None and lineage.exposed:
        return True
    return taint_stamp()[0] is not None


@dataclass(frozen=True, slots=True)
class TaintInsert:
    """The taint part of one INSERT, empty unless the write is exposed.

    Shared ``public`` stores are also built by pinned-revision and stand-in
    schemas that predate core_313, so an unexposed write names no taint column
    and stays byte-identical to the pre-switch statement.
    """

    columns: str = ""
    placeholders: str = ""
    values: tuple[uuid.UUID, ...] = ()


def taint_insert(first_param: int) -> TaintInsert:
    """``, taint_goal_id, taint_invocation_id`` and ``, $n, $n+1`` under exposure only."""
    goal_id, invocation_id = taint_stamp()
    if goal_id is None or invocation_id is None:
        return TaintInsert()
    return TaintInsert(
        ", taint_goal_id, taint_invocation_id",
        f", ${first_param}, ${first_param + 1}",
        (goal_id, invocation_id),
    )


@dataclass(frozen=True, slots=True)
class TaintUpdate:
    """The taint part of one text-writing UPDATE, empty unless the write is exposed."""

    assignments: str = ""
    values: tuple[uuid.UUID, ...] = ()


def taint_update(first_param: int) -> TaintUpdate:
    """``, taint_goal_id = $n, taint_invocation_id = $n+1`` under exposure only.

    The row's text is now this writer's, so it takes the pointer from any earlier
    writer. An unexposed update names neither column and leaves a pointer in place.
    """
    goal_id, invocation_id = taint_stamp()
    if goal_id is None or invocation_id is None:
        return TaintUpdate()
    return TaintUpdate(
        f", taint_goal_id = ${first_param}, taint_invocation_id = ${first_param + 1}",
        (goal_id, invocation_id),
    )


@contextmanager
def carrying_forward(source: Mapping[str, Any]) -> Iterator[None]:
    """Facts written in this block keep text copied from the ``source`` row.

    A successor must not launder its source: an unexposed writer keeps the source's
    writer pointer, and its authority follows ``content_authority.successor_authority``.
    ``source`` must have selected both stamp columns and both authority columns.
    """
    token = _carried.set(
        CarriedSource(
            source["taint_goal_id"],
            source["taint_invocation_id"],
            source["content_authority"],
            source["authority_entity_id"],
        )
    )
    try:
        yield
    finally:
        _carried.reset(token)


def carried_source() -> CarriedSource | None:
    """The source row of the enclosing ``carrying_forward`` block, if any."""
    return _carried.get()


def taint_read(row_ref: str) -> str:
    """Select-list fragment returning the D6 stamp of ``row_ref``'s row, NULL before core_313.

    The same pinned-revision and stand-in schemas are read too, so a reader
    takes the stamp from the whole row (``to_jsonb``) instead of naming the
    columns: a table without them reads null rather than failing.
    """
    return ", ".join(
        f"(to_jsonb({row_ref}) ->> '{column}')::uuid AS {column}"
        for column in ("taint_goal_id", "taint_invocation_id")
    )


def event_lineage() -> dict[str, Any]:
    """Lineage columns for a domain event or audit row written by this call."""
    lineage = _current.get()
    if lineage is None:
        return {
            "goal_id": None,
            "goal_invocation_id": None,
            "goal_effect_id": None,
            "goal_exposed": None,
        }
    return {
        "goal_id": lineage.goal_id,
        "goal_invocation_id": lineage.invocation_id,
        "goal_effect_id": lineage.effect_id,
        "goal_exposed": lineage.exposed,
    }


class ExposedOwnerAuthorityError(PermissionError):
    """An owner-authority write was attempted under an exposed lineage."""


def refuse_owner_authority_under_exposure(authority: str | None) -> None:
    """Exposed content and approved_replay never wear owner authority (D6/D7)."""
    lineage = _current.get()
    if (
        lineage is not None
        and (lineage.exposed or lineage.origin == APPROVED_REPLAY_ORIGIN)
        and authority in {"owner", "owner_device"}
    ):
        raise ExposedOwnerAuthorityError(
            "owner authority is refused under an exposed or approved_replay lineage"
        )


__all__ = [
    "APPROVED_REPLAY_ORIGIN",
    "APPROVED_REPLAY_PRINCIPAL",
    "ExposedOwnerAuthorityError",
    "UNVERIFIED_CALL_REFUSAL",
    "VerifiedLineage",
    "approving_lineage",
    "conditional_for",
    "current_lineage",
    "enforcement_enabled",
    "event_lineage",
    "in_verified_task",
    "is_exposed_lineage",
    "lineage_scope",
    "refuse_owner_authority_under_exposure",
    "service_plane_scope",
    "set_enforcement",
    "taint_stamp",
    "unverified_call_refusal",
]
