"""The D8 goal tools, as the broker's goal endpoint serves them.

They are not domain capabilities. The lead holds ``goal.delegate``,
``goal.await``, ``goal.stop_child``, ``goal.complete``, ``goal.wait_approval``,
``goal.wait_owner``, ``goal.wait_until``, ``goal.wait_again``, ``goal.plan``, ``goal.escalate``,
``goal.decide_together`` and ``goal.wait_decision_set`` (both dark) and ``goal.inbox``;
a child holds only ``goal.return``. Each is listed by the calling invocation's
depth, read from its ledger row under the goal lock, and each handler checks
that depth again in its own transaction, so a child can neither list nor call
a lead's tool. MCP names use the catalog's ``<namespace>__<tool>`` spelling
(``goal__delegate``); the ``goal`` namespace is reserved, so no published
capability can shadow a goal tool.

``context.search`` (``context__search``) is served to both depths when a
``ContextSearch`` is configured; its ``context`` namespace is reserved the same way.
``guidance.search`` and ``guidance.load`` (``guidance__search``, ``guidance__load``)
are served to both depths when a ``Guidance`` is configured; ``guidance`` is
reserved too. The packet's ``refs`` name exactly the optional tools served.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from butlers.capability_broker.contracts import BrokerRefused, Reason
from butlers.capability_broker.service import Broker
from butlers.core.decision_sets import MAX_SET_ITEMS, MIN_SET_ITEMS

from .context_search import TOOL as CONTEXT_SEARCH
from .context_search import ContextSearch
from .guidance import LOAD_TOOL as GUIDANCE_LOAD
from .guidance import SEARCH_TOOL as GUIDANCE_SEARCH
from .guidance import Guidance
from .ledger import MAX_PLAN_REFS
from .own_conditions import MAX_WAKES
from .packet import PacketComposer
from .runner import GoalRunner

NAMESPACE = "goal"
RESERVED_NAMESPACES = (NAMESPACE, "context", "guidance")
# Served only when configured; an unserved one is refused CAPABILITY.
_OPTIONAL = frozenset({CONTEXT_SEARCH, GUIDANCE_SEARCH, GUIDANCE_LOAD})
# goal.wait_until stays dark until the goal-event feed is wired live (GoalRunner.feed_conditions,
# bu-dhloi1.305 PR2) by the PR5b flip, after PR5a's wake-lead labels; until then a
# wait that is not already true can only expire. Dark tools are neither listed nor callable
# (CAPABILITY); the runner and ledger paths exist and are tested directly. Flip with the feed.
# goal.wait_again re-arms a fired goal.wait_until envelope, so it goes live with it.
WAIT_UNTIL_LIVE = False
# goal.decide_together (M7 decision sets, bu-4c7nvp.1.3) stays dark until the owner can reach
# the resolver (the card and its od1 token, bu-jv1moa.27); a set nobody can decide would only
# strand calls. goal.wait_decision_set waits on such a set, so it goes live with it.
DECIDE_TOGETHER_LIVE = False
_DARK = frozenset(
    ({"goal__wait_until", "goal__wait_again"} if not WAIT_UNTIL_LIVE else set())
    | ({"goal__decide_together", "goal__wait_decision_set"} if not DECIDE_TOGETHER_LIVE else set())
)

_UUID = {"type": "string", "format": "uuid"}


@dataclass(frozen=True, slots=True)
class GoalTool:
    name: str
    depths: tuple[int, ...]
    description: str
    input_schema: dict[str, Any]


_TOOLS = (
    GoalTool(
        "goal__delegate",
        (0,),
        "Start one focused child with a brief, requested capabilities (a subset of your "
        "grant), a model tier and a budget share. Returns the child's id.",
        {
            "type": "object",
            "properties": {
                "brief": {"type": "object"},
                "capabilities": {"type": "array", "items": {"type": "object"}},
                "model_tier": {"type": "string"},
                "budget_share": {"type": "object"},
            },
            "required": ["brief", "capabilities", "model_tier", "budget_share"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__await",
        (0,),
        "Read a child's status, end reason (launch_failed: it never ran), typed result and "
        "effect statuses.",
        {
            "type": "object",
            "properties": {"child_id": _UUID},
            "required": ["child_id"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__stop_child",
        (0,),
        "Stop one child of this goal.",
        {
            "type": "object",
            "properties": {"child_id": _UUID},
            "required": ["child_id"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__complete",
        (0,),
        "Record the goal outcome and the effects it relies on, including the owner reply.",
        {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": ["completed", "partial", "failed"]},
                "relied_effects": {"type": "array", "items": _UUID},
                "reply_effect_id": _UUID,
            },
            "required": ["outcome"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__wait_approval",
        (0,),
        "End your turn and wait for the owner's decision on one effect parked for approval. "
        "A successor continues the goal once the approved effect has run; a decline ends it.",
        {
            "type": "object",
            "properties": {"effect_id": _UUID},
            "required": ["effect_id"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__decide_together",
        (0,),
        "Group calls of this goal that are parked for the owner's approval into one decision "
        "set, so the owner sees every exact call and recipient together and decides them in one "
        "place. Each call keeps its own approval; the set grants nothing. Calling again with "
        "different calls replaces the open set with a new version.",
        {
            "type": "object",
            "properties": {
                "effect_ids": {
                    "type": "array",
                    "items": _UUID,
                    "minItems": MIN_SET_ITEMS,
                    "maxItems": MAX_SET_ITEMS,
                    "uniqueItems": True,
                }
            },
            "required": ["effect_ids"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__wait_decision_set",
        (0,),
        "End your turn and wait for the owner's decision on the decision set you proposed with "
        "goal__decide_together. A successor continues the goal once the owner decided it and "
        "the approved calls have run, or once the set went stale (a call in it was decided on "
        "its own); a rejection ends the goal.",
        {
            "type": "object",
            "properties": {"set_id": _UUID},
            "required": ["set_id"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__wait_owner",
        (0,),
        "End your turn and wait for the owner's answer to a prompt you delivered (a committed "
        "owner message that accepts input and has not expired). The owner's reply to that "
        "prompt starts your successor; no other message wakes the goal.",
        {
            "type": "object",
            "properties": {"effect_id": _UUID},
            "required": ["effect_id"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__wait_until",
        (0,),
        "End your turn and wait until a condition over this goal's own effects holds: the "
        "owner's decision on an effect parked for approval ({tag: decision, subject_id, "
        "outcome}), an effect settling ({tag: effect_settled, effect_id, status_set}), the "
        "owner's reply to your prompt ({tag: owner_input, goal_id, binding_ref: the prompt's "
        "effect id}) or an attendee's answer to your own calendar invite ({tag: "
        "attendee_response, effect_id: the invite's effect, attendee_index: the attendee's "
        "position in the list you sent, response_in: accepted, declined, tentative, cancelled}; "
        "a deleted event always counts), combined with all/any. "
        "The goal ends if the deadline passes first. "
        "Returns woken when the condition already holds. Optional settle_reply_effect_id: the "
        "committed owner reply of this goal; with a leaf that waits only on an attendee's "
        "accepted, that acceptance completes the goal without waking you.",
        {
            "type": "object",
            "properties": {
                "predicate": {"type": "object"},
                "deadline": {"type": "string", "format": "date-time"},
                "max_wakes": {"type": "integer", "minimum": 1, "maximum": MAX_WAKES},
                "settle_reply_effect_id": {"type": "string"},
                "approval_effect_id": {"type": "string"},
            },
            "required": ["predicate", "deadline", "max_wakes"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__wait_again",
        (0,),
        "After goal__wait_until woke you, end your turn and wait on the same condition again. "
        "Only something new wakes the goal, within the wait's deadline and wake count. Read "
        "goal__inbox first: an unread reply refuses this, as does a condition already true.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    GoalTool(
        "goal__plan",
        (0,),
        "Record your plan as the goal's next version: the premise it rests on, the evidence and "
        "the steps, each a reference to something of this goal (effect:<id>, inbox:<id>, "
        "child:<id> or plan:<version>), never text. The same content keeps the current "
        "version; a changed premise records a new one. A wait keeps the version it opened on.",
        {
            "type": "object",
            "properties": {
                name: {"type": "array", "items": {"type": "string"}, "maxItems": MAX_PLAN_REFS}
                for name in ("premise_refs", "evidence_refs", "step_refs")
            },
            "required": ["premise_refs", "evidence_refs", "step_refs"],
            "additionalProperties": False,
        },
    ),
    GoalTool(
        "goal__inbox",
        (0,),
        "Take the owner's replies to this goal's prompts that arrived since your last call. "
        "Each reply is delivered once; call it between steps while you wait on an answer.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    GoalTool(
        "goal__escalate",
        (0,),
        "Hand this goal to a lead on the next model tier; refused at the top of the ladder.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
    GoalTool(
        "goal__return",
        (1,),
        "Return your result in the brief's fixed schema and end.",
        {
            "type": "object",
            "properties": {"result": {"type": "object"}},
            "required": ["result"],
            "additionalProperties": False,
        },
    ),
)

_CONTEXT_SEARCH = GoalTool(
    CONTEXT_SEARCH,
    (0, 1),
    "Search the memory and facts of the domains your grant covers. Returns whole items, each "
    "with its source, reference, authority and a bounded excerpt.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "anchors": {"type": "array", "items": _UUID},
            "as_of": {"type": "string", "format": "date-time"},
            "since": {"type": "string", "format": "date-time"},
            "until": {"type": "string", "format": "date-time"},
            "regions": {"type": "array", "items": {"type": "string"}},
            "kinds": {"type": "array", "items": {"type": "string"}},
            "k": {"type": "integer", "minimum": 1},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)

Handler = Callable[[UUID, str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _closed(arguments: Any, keys: set[str], required: set[str]) -> dict[str, Any]:
    if type(arguments) is not dict or not required <= set(arguments) or not set(arguments) <= keys:
        raise BrokerRefused(Reason.POLICY)
    return arguments


_GUIDANCE_SEARCH = GoalTool(
    GUIDANCE_SEARCH,
    (0, 1),
    "Find guidance documents of the domains your grant covers. Returns references; an "
    "owner-authored, untainted document also carries a bounded excerpt.",
    {
        "type": "object",
        "properties": {"query": {"type": "string"}, "k": {"type": "integer", "minimum": 1}},
        "required": ["query"],
        "additionalProperties": False,
    },
)

_GUIDANCE_LOAD = GoalTool(
    GUIDANCE_LOAD,
    (0, 1),
    "Load one guidance document by reference (<domain>:<name>), as search returns it and as "
    "a brief's guidance_refs name it. Only owner-authored, untainted text is returned.",
    {
        "type": "object",
        "properties": {"ref": {"type": "string"}},
        "required": ["ref"],
        "additionalProperties": False,
    },
)


class GoalTools:
    def __init__(
        self,
        broker: Broker,
        runner: GoalRunner,
        context: ContextSearch | None = None,
        *,
        guidance: Guidance | None = None,
    ):
        self.broker = broker
        self.runner = runner
        self.context = context
        self.guidance = guidance
        self._optional: tuple[GoalTool, ...] = (
            *(() if context is None else (_CONTEXT_SEARCH,)),
            *(() if guidance is None else (_GUIDANCE_SEARCH, _GUIDANCE_LOAD)),
        )
        # The packet's refs point at exactly the context tools this endpoint serves.
        if isinstance(runner.composer, PacketComposer):
            runner.composer = runner.composer.serving(tuple(t.name for t in self._optional))
        self._handlers: dict[str, Handler] = {
            "goal__delegate": self._delegate,
            "goal__await": self._await,
            "goal__stop_child": self._stop_child,
            "goal__complete": self._complete,
            "goal__wait_approval": self._wait_approval,
            "goal__decide_together": self._decide_together,
            "goal__wait_decision_set": self._wait_decision_set,
            "goal__wait_owner": self._wait_owner,
            "goal__wait_until": self._wait_until,
            "goal__wait_again": self._wait_again,
            "goal__plan": self._plan,
            "goal__escalate": self._escalate,
            "goal__inbox": self._inbox,
            "goal__return": self._return,
            CONTEXT_SEARCH: self._context_search,
            GUIDANCE_SEARCH: self._guidance_search,
            GUIDANCE_LOAD: self._guidance_load,
        }

    @staticmethod
    def reserved(name: str) -> bool:
        return name.startswith(tuple(f"{ns}__" for ns in RESERVED_NAMESPACES))

    def listed(self, depth: int) -> tuple[GoalTool, ...]:
        return tuple(
            tool
            for tool in (*_TOOLS, *self._optional)
            if depth in tool.depths and tool.name not in _DARK
        )

    async def call(self, goal_id: UUID, token: str, name: str, arguments: Any) -> dict[str, Any]:
        handler = self._handlers.get(name)
        unserved = name in _OPTIONAL and name not in {t.name for t in self._optional}
        if handler is None or unserved or name in _DARK:
            raise BrokerRefused(Reason.CAPABILITY)
        return await handler(goal_id, token, arguments)

    async def _delegate(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        child = await self.runner.delegate(goal_id, token, arguments)
        return {"status": "delegated", "child_id": str(child)}

    async def _await(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"child_id"}, {"child_id"})
        return await self.broker.goal_await(goal_id, token, args["child_id"])

    async def _stop_child(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"child_id"}, {"child_id"})
        child = await self.runner.stop_child(goal_id, token, args["child_id"])
        return {"status": "stopped", "child_id": str(child)}

    async def _complete(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"outcome", "relied_effects", "reply_effect_id"}, {"outcome"})
        status = await self.runner.complete(
            goal_id,
            token,
            args["outcome"],
            args.get("relied_effects"),
            args.get("reply_effect_id"),
        )
        return {"status": status}

    async def _wait_approval(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"effect_id"}, {"effect_id"})
        return {"status": await self.runner.wait_approval(goal_id, token, args["effect_id"])}

    async def _decide_together(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"effect_ids"}, {"effect_ids"})
        proposed = await self.runner.decide_together(goal_id, token, args["effect_ids"])
        return {
            "status": "proposed",
            "set_id": str(proposed.set_id),
            "version": proposed.version,
            "items": len(proposed.items),
        }

    async def _wait_decision_set(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"set_id"}, {"set_id"})
        return {"status": await self.runner.wait_decision_set(goal_id, token, args["set_id"])}

    async def _wait_owner(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"effect_id"}, {"effect_id"})
        return {"status": await self.runner.wait_owner(goal_id, token, args["effect_id"])}

    async def _wait_until(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        keys = {"predicate", "deadline", "max_wakes"}
        args = _closed(arguments, keys | {"settle_reply_effect_id", "approval_effect_id"}, keys)
        status = await self.runner.wait_until(
            goal_id,
            token,
            args["predicate"],
            args["deadline"],
            args["max_wakes"],
            args.get("settle_reply_effect_id"),
            args.get("approval_effect_id"),
        )
        return {"status": status}

    async def _wait_again(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        _closed(arguments, set(), set())
        return {"status": await self.runner.wait_again(goal_id, token)}

    async def _plan(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        keys = {"premise_refs", "evidence_refs", "step_refs"}
        args = _closed(arguments, keys, keys)
        version = await self.runner.plan(
            goal_id, token, args["premise_refs"], args["evidence_refs"], args["step_refs"]
        )
        return {"status": "planned", "plan_version": version}

    async def _escalate(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        _closed(arguments, set(), set())
        tier = await self.runner.escalate(goal_id, token)
        return {"status": "escalated", "tier": tier}

    async def _inbox(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        _closed(arguments, set(), set())
        return await self.broker.goal_inbox(goal_id, token)

    async def _return(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        args = _closed(arguments, {"result"}, {"result"})
        await self.runner.goal_return(goal_id, token, args["result"])
        return {"status": "returned"}

    async def _context_search(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        assert self.context is not None
        return await self.context.search(goal_id, token, arguments)

    async def _guidance_search(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        assert self.guidance is not None
        return await self.guidance.search(goal_id, token, arguments)

    async def _guidance_load(self, goal_id: UUID, token: str, arguments: Any) -> dict[str, Any]:
        assert self.guidance is not None
        return await self.guidance.load(goal_id, token, arguments)
