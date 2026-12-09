"""``goal.wait_until`` on the goal's own leaves: the lead ends and a condition wakes the goal.

RFC 0038 S2.2 / S4 (bu-dhloi1.305 PR1). A lead waits on a closed predicate over its own parked
approvals and effects; no approval is needed. The ledger derives the grant and the registration
snapshot server-side, opens a ``conditions`` envelope and registers its condition instance in the
lead's transaction, so a predicate that already holds fires once, at once, and is admitted as one
successor. Anything outside the goal's own ledger is refused before anything is recorded.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest

from butlers.capability_broker.contracts import Reason
from butlers.capability_broker.owner_decisions import (
    DecisionSetResolver,
    OwnerContext,
    OwnerDecisionRefused,
    OwnerDecisions,
)
from butlers.conditions import ConditionEvaluator, ConditionEvent
from butlers.conditions.sql import PostgresConditionStore, intent_from_row
from butlers.core.decision_sets import DecisionSetLedger
from butlers.core.goal_admission import decode_grants, encode_grants, intersect
from butlers.core.wait_approval import envelope_digest
from tests.capability_broker.test_broker_ledger import NOTIFY, SEND, TO_OWNER
from tests.goal_runner.test_goal_runner import SEARCH, _grant, harness, refused
from tests.goal_runner.test_goal_wake_runner import waiting_on_conditions

pytestmark = pytest.mark.integration  # the harness module carries the shared marks
pytest_plugins = ("tests.capability_broker.test_broker_ledger",)


# A pinned evaluation instant. A wait's instance expires at a real deadline after the test
# starts, so this instant is always before expiry and the evaluation means the same at any hour.
AT = datetime(2026, 1, 1, 12, tzinfo=UTC)


def decision(effect: UUID, outcome: str = "approved") -> dict:
    return {"tag": "decision", "subject_id": str(effect), "outcome": outcome}


def settled(effect: UUID, *statuses: str) -> dict:
    return {
        "tag": "effect_settled",
        "effect_id": str(effect),
        "status_set": list(statuses or ("succeeded",)),
    }


def soon(minutes: int = 30) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat()


def wait_args(predicate, deadline: str | None = None, max_wakes=1) -> dict:
    return {"predicate": predicate, "deadline": deadline or soon(), "max_wakes": max_wakes}


async def wait_until(h, goal: UUID, token: str, args: dict) -> dict:
    """The runner's ``goal.wait_until`` path; the tool is dark to leads until PR2 (below)."""
    status = await h.runner.wait_until(
        goal,
        token,
        args.get("predicate"),
        args.get("deadline"),
        args.get("max_wakes"),
        None,
        args.get("approval_effect_id"),
    )
    return {"status": status}


async def parked(h, launch: int = 1):
    """A running goal whose lead (the harness's ``launch``-th) parked one effect for approval."""
    goal = await h.goal(_grant(NOTIFY), _grant(SEARCH))
    lead = await h.lead(goal, launch)
    args = {"entity_id": str(uuid4()), "message": "Running late", "channel": "telegram"}
    effect = await h.w.broker.call(goal, lead.token, NOTIFY.identity, args)
    assert effect.status == "parked"
    return goal, lead, effect.effect_id


async def envelope(h, goal: UUID):
    return await h.w.owner.fetchrow(
        "SELECT e.*, e.grant_snapshot::text AS snapshot, e.predicate::text AS body, "
        "g.condition_instance_ids FROM switchboard.wait_envelopes e "
        "JOIN switchboard.wait_generations g ON (g.goal_id, g.envelope_id) = (e.goal_id, e.id) "
        "WHERE e.goal_id = $1",
        goal,
    )


async def nothing_recorded(h, goal: UUID, lead) -> None:
    assert await h.goal_status(goal) == "running"
    assert (await h.row(lead.invocation_id))["status"] == "running"
    assert await envelope(h, goal) is None
    assert not await h.w.owner.fetchval(
        "SELECT count(*) FROM public.condition_instances WHERE goal_id = $1", str(goal)
    )


async def test_a_predicate_that_already_holds_wakes_one_successor_at_once(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        await h.w.owner.execute(
            "UPDATE switchboard.effects SET status = 'approved' WHERE id = $1", effect
        )

        result = await wait_until(h, goal, lead.token, wait_args(decision(effect)))

        assert result == {"status": "woken"}
        assert (await h.row(lead.invocation_id))["status"] == "returned"
        assert await h.goal_status(goal) == "admitted"
        env = await envelope(h, goal)
        assert (env["kind"], env["state"], env["consumed_wakes"]) == ("conditions", "fired", 1)
        (instance,) = env["condition_instance_ids"]
        fire = await h.w.owner.fetchrow(
            "SELECT fire_key, instance_id, generation, event_id, reason, fired_at, "
            "snapshot_generation, cursors::text AS cursors, claimed_by, label_version, "
            "label_instr, label_data, label_sens FROM public.condition_fire_intents "
            "WHERE instance_id = $1",
            instance,
        )
        assert fire["reason"] == "fired:registration"
        # Admitting the committed fire again changes nothing: one wake, one successor.
        replay = await h.runner.admit_wake(intent_from_row(fire))
        assert replay.replayed and replay.state == "admitted"
        assert (
            await h.w.owner.fetchval(
                "SELECT count(*) FROM switchboard.wake_intents WHERE goal_id = $1", goal
            )
            == 1
        )

        await h.runner.supervise_once()
        woken = await h.launched(2)
        (item,) = (await h.call(goal, woken.token, "goal__inbox", {}))["replies"]
        assert item["kind"] == "condition_fire"


async def test_a_predicate_not_yet_true_waits_until_its_event_fires(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        predicate = {"tag": "any", "children": [decision(effect), decision(effect, "rejected")]}

        result = await wait_until(h, goal, lead.token, wait_args(predicate))

        assert result == {"status": "waiting"}
        assert await h.goal_status(goal) == "waiting"
        assert (await h.row(lead.invocation_id))["status"] == "returned"
        env = await envelope(h, goal)
        assert (env["kind"], env["state"], env["max_wakes"]) == ("conditions", "open", 1)
        assert json.loads(env["body"]) == predicate
        assert env["source_set"] == ["goal.decision"]
        (instance,) = env["condition_instance_ids"]
        assert (
            await h.w.owner.fetchval(
                "SELECT state FROM public.condition_instances WHERE id = $1", instance
            )
            == "open"
        )

        event = ConditionEvent(
            id=str(uuid4()),
            source="goal.decision",
            position=1,
            at=AT,
            tag="decision",
            data={"subject_id": str(effect), "outcome": "rejected"},
        )
        evaluator = ConditionEvaluator(PostgresConditionStore(h.w.broker.pool))
        fired = await evaluator.evaluate(instance, [event], now=AT)
        assert fired.intent is not None
        admitted = await h.runner.admit_wake(fired.intent)
        assert admitted.state == "admitted"
        await h.runner.supervise_once()
        await h.launched(2)


async def test_the_envelope_is_bound_by_the_waiting_lead_and_the_goal(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        # A later deadline than the goal's budget is held to the budget.
        args = wait_args(decision(effect), deadline=soon(60 * 24 * 10), max_wakes=6)

        assert await wait_until(h, goal, lead.token, args) == {"status": "waiting"}

        env = await envelope(h, goal)
        budget = await h.budget(goal)
        assert env["deadline"] == budget["deadline"] and env["max_wakes"] == 6
        row = await h.row(lead.invocation_id)
        ceiling = await h.w.owner.fetchval(
            "SELECT ceiling::text FROM switchboard.goals WHERE id = $1", goal
        )
        lead_grant = row["grant_snapshot"]
        held = decode_grants(json.loads(lead_grant) if isinstance(lead_grant, str) else lead_grant)
        expected = encode_grants(intersect(held, decode_grants(json.loads(ceiling))))
        assert json.loads(env["snapshot"]) == expected


async def test_a_leaf_outside_the_goals_own_ledger_is_refused_as_resource(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, _ = await parked(h)
        _, _, foreign = await parked(h, launch=2)
        for predicate in (
            decision(uuid4()),  # no such effect
            decision(foreign),  # another goal's approval
            settled(foreign),  # another goal's effect
        ):
            reason = await refused(wait_until(h, goal, lead.token, wait_args(predicate)))
            assert reason is Reason.RESOURCE, predicate
        await nothing_recorded(h, goal, lead)


async def test_a_decision_on_an_effect_that_needed_no_approval_is_refused(broker_db_url):
    async with harness(broker_db_url) as h:
        goal = await h.goal(_grant(SEND))
        lead = await h.lead(goal)
        sent = await h.w.broker.call(goal, lead.token, SEND.identity, TO_OWNER)
        assert sent.effect_id is not None

        reason = await refused(wait_until(h, goal, lead.token, wait_args(decision(sent.effect_id))))

        assert reason is Reason.RESOURCE
        await nothing_recorded(h, goal, lead)


async def test_an_unbounded_or_foreign_shaped_wait_is_refused_as_policy(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        naive = (datetime.now() + timedelta(minutes=30)).isoformat()
        cases = [
            wait_args("when the owner approves"),
            wait_args(decision(effect), max_wakes=7),
            wait_args(decision(effect), max_wakes=0),
            wait_args(decision(effect), max_wakes=True),
            wait_args(decision(effect), deadline=soon(60 * 24 * 46)),  # past the 45-day horizon
            wait_args(decision(effect), deadline=soon(-1)),
            wait_args(decision(effect), deadline=naive),
            wait_args(decision(effect), deadline="tomorrow"),
            {"predicate": decision(effect), "max_wakes": 1},
        ]
        for args in cases:
            reason = await refused(wait_until(h, goal, lead.token, args))
            assert reason is Reason.POLICY, args
        await nothing_recorded(h, goal, lead)


async def test_stop_while_waiting_cancels_the_wait_and_its_fire(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        assert await wait_until(h, goal, lead.token, wait_args(decision(effect))) == {
            "status": "waiting"
        }
        (instance,) = (await envelope(h, goal))["condition_instance_ids"]

        await h.runner.stop(goal)

        assert await h.goal_status(goal) == "stopped"
        assert (await envelope(h, goal))["state"] == "cancelled"
        # Stop cancelled the condition instance in its own transaction: nothing can fire.
        state = await h.w.owner.fetchval(
            "SELECT state FROM public.condition_instances WHERE id = $1", instance
        )
        assert state == "cancelled"
        event = ConditionEvent(
            id=str(uuid4()),
            source="goal.decision",
            position=1,
            at=AT,
            tag="decision",
            data={"subject_id": str(effect), "outcome": "approved"},
        )
        evaluator = ConditionEvaluator(PostgresConditionStore(h.w.broker.pool))
        fired = await evaluator.evaluate(instance, [event], now=AT)
        assert fired.intent is None
        await h.runner.supervise_once()
        assert len(h.host.launches) == 1


async def test_stop_commits_even_when_cancelling_the_condition_fails(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        assert await wait_until(h, goal, lead.token, wait_args(decision(effect))) == {
            "status": "waiting"
        }
        failing = AsyncMock(side_effect=RuntimeError("store down"))

        with patch.object(ConditionEvaluator, "cancel", failing):
            await h.runner.stop(goal)

        failing.assert_awaited()
        # Stop is the owner's kill switch: it committed although the cancel failed.
        assert await h.goal_status(goal) == "stopped"
        assert (await envelope(h, goal))["state"] == "cancelled"


async def test_stop_leaves_another_goals_instance_of_the_same_id_alone(broker_db_url):
    async with harness(broker_db_url) as h:
        other, other_lead, other_effect = await parked(h)
        assert await wait_until(h, other, other_lead.token, wait_args(decision(other_effect))) == {
            "status": "waiting"
        }
        (theirs,) = (await envelope(h, other))["condition_instance_ids"]
        # This goal's generation names the other goal's instance id: not its to cancel.
        goal = await h.goal(_grant(SEARCH))
        lead = await h.lead(goal, 2)
        await waiting_on_conditions(h, goal, lead, instance=theirs)

        await h.runner.stop(goal)

        state = await h.w.owner.fetchval(
            "SELECT state FROM public.condition_instances WHERE id = $1", theirs
        )
        assert state == "open"


async def test_the_tool_is_dark_to_leads_until_goal_events_feed_the_evaluator(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        assert "goal__wait_until" not in [t.name for t in h.tools.listed(0)]

        reason = await refused(
            h.call(goal, lead.token, "goal__wait_until", wait_args(decision(effect)))
        )

        assert reason is Reason.CAPABILITY
        await nothing_recorded(h, goal, lead)


def transition(subject) -> dict:
    return {
        "tag": "transition",
        "kind": "owner.place",
        "subject": None if subject is None else str(subject),
        "from": "unknown",
        "to": "known",
    }


def at_leaf(minutes: int = 10) -> dict:
    return {
        "tag": "at",
        "instant": (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(),
        "zone": "UTC",
    }


class NoRows:
    """A timeline reader that reads nothing and finishes every stream."""

    async def read(self, streams, *, now):
        return type("Read", (), {"events": [], "incomplete": frozenset()})()


def tapped(predicate, effect: UUID, **kw) -> dict:
    return {**wait_args(predicate, **kw), "approval_effect_id": str(effect)}


async def owner_entity(h) -> UUID:
    return await h.w.owner.fetchval("SELECT id FROM public.entities WHERE 'owner'=ANY(roles)")


async def tap_wait(h, goal, lead, effect, predicate=None):
    """Register a tapped ``at`` wait on ``effect``; returns the envelope row."""
    args = tapped(predicate or at_leaf(), effect, max_wakes=2)
    assert (await wait_until(h, goal, lead.token, args))["status"] == "waiting"
    return await envelope(h, goal)


async def receipt(h, goal, effect, digest: str | None, outcome: str = "approved") -> None:
    row = await h.w.owner.fetchrow(
        "SELECT approval_ref, args_digest FROM switchboard.effects WHERE id = $1", effect
    )
    decision = uuid4()
    await h.w.owner.execute(
        "INSERT INTO switchboard.owner_decisions (id, goal_id, decision, decided_by, via) "
        "VALUES ($1, $2, 'approve', 'owner', 'test')",
        decision,
        goal,
    )
    await h.w.owner.execute(
        "INSERT INTO switchboard.owner_decision_items (decision_id, goal_id, effect_id, "
        "approval_ref, args_digest, outcome, envelope_digest) VALUES ($1,$2,$3,$4,$5,$6,$7)",
        decision,
        goal,
        effect,
        row["approval_ref"],
        row["args_digest"],
        outcome,
        digest,
    )


def _at_instants(node: dict) -> list[str]:
    """The instants of every ``at`` leaf in a stored predicate: the wait names its own clock."""
    found = [node["instant"]] if node.get("tag") == "at" else []
    for child in node.get("children", []):
        found += _at_instants(child)
    return found


async def clock_fire(h, env):
    """The fire the evaluator makes once the wait's ``at`` instant has passed."""
    (instance,) = env["condition_instance_ids"]
    evaluator = ConditionEvaluator(PostgresConditionStore(h.w.broker.pool))
    instant = max(datetime.fromisoformat(at) for at in _at_instants(json.loads(env["body"])))
    fired = await evaluator.evaluate(instance, [], now=instant + timedelta(minutes=1))
    assert fired.intent is not None
    return fired.intent


async def test_an_at_wait_needs_a_parked_effect_of_its_goal_to_approve_it(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        _, _, foreign = await parked(h, launch=2)
        cases = [
            (wait_args(at_leaf()), Reason.POLICY),  # no approval effect at all
            (tapped(decision(effect), effect), Reason.POLICY),  # a goal-own wait needs none
            (tapped(at_leaf(), uuid4()), Reason.RESOURCE),  # no such effect
            (tapped(at_leaf(), foreign), Reason.RESOURCE),  # another goal's effect
        ]
        for args, expected in cases:
            assert await refused(wait_until(h, goal, lead.token, args)) is expected, args
        await h.w.owner.execute(
            "UPDATE switchboard.effects SET status = 'approved' WHERE id = $1", effect
        )  # no longer parked: the owner already decided it without any envelope
        reason = await refused(wait_until(h, goal, lead.token, tapped(at_leaf(), effect)))
        assert reason is Reason.RESOURCE
        await nothing_recorded(h, goal, lead)


async def test_a_tapped_wait_stores_the_envelope_digest_it_must_be_approved_against(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        args_digest = await h.w.owner.fetchval(
            "SELECT args_digest FROM switchboard.effects WHERE id = $1", effect
        )
        assert env["approval_effect_id"] == effect
        assert env["approval_digest"] == envelope_digest(
            args_digest, env["predicate_digest"], env["deadline"], 2, {"at"}
        )


async def test_a_tapped_wait_hands_its_effect_card_the_envelope_fact(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        stored = await h.w.domain.fetchrow(
            "SELECT goal_envelope::text AS fact FROM pending_actions WHERE id = $1", effect
        )
        fact = json.loads(stored["fact"])
        assert fact["approval_digest"] == env["approval_digest"]
        assert (fact["max_wakes"], fact["kinds"]) == (2, ["at"])
        assert fact["deadline"] == env["deadline"].isoformat()
        # The fact is derived, not authored: a goal-own wait hands over nothing.
        goal2, lead2, effect2 = await parked(h, launch=2)
        await wait_until(h, goal2, lead2.token, wait_args(decision(effect2)))
        assert (
            await h.w.domain.fetchval(
                "SELECT goal_envelope FROM pending_actions WHERE id = $1", effect2
            )
            is None
        )


async def test_a_card_that_could_not_be_replaced_leaves_the_wait_held(broker_db_url, caplog):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        domains = h.runner.broker._live_domains
        with patch.object(type(domains), "supersede_card", AsyncMock(side_effect=OSError)):
            env = await tap_wait(h, goal, lead, effect)
        assert "timer wait card not superseded" in caplog.text
        assert (await envelope(h, goal))["state"] == "open"
        fire = await clock_fire(h, env)
        # Approved on the card that showed no envelope: the wait wakes nothing.
        await OwnerDecisions(h.w.broker, live=True).approve(goal, effect, OWNER_CTX)
        assert (await h.runner.admit_wake(fire)).state == "held"


async def test_a_tapped_wait_wakes_nothing_without_a_receipt_that_shows_its_envelope(
    broker_db_url,
):
    async with harness(broker_db_url) as h:
        # Approved on a card that showed no envelope, or a different one: neither is the tap.
        for launch, digest in ((1, None), (2, "0" * 64)):
            goal, lead, effect = await parked(h, launch=launch)
            env = await tap_wait(h, goal, lead, effect)
            fire = await clock_fire(h, env)
            await receipt(h, goal, effect, digest)
            held = await h.runner.admit_wake(fire)
            assert held.state == "held" and held.reason == "awaiting_owner_approval"
            assert (await envelope(h, goal))["state"] == "open"
            assert await h.goal_status(goal) == "waiting"
        assert (await h.w.owner.fetchval("SELECT count(*) FROM switchboard.wake_intents")) == 0


async def test_a_receipt_for_the_exact_digest_admits_the_held_fire_once(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)
        assert (await h.runner.admit_wake(fire)).state == "held"

        await receipt(h, goal, effect, env["approval_digest"])
        admitted = await h.runner.admit_wake(fire)
        assert admitted.state == "admitted"
        assert (await h.runner.admit_wake(fire)).replayed
        assert (await h.w.owner.fetchval("SELECT count(*) FROM switchboard.wake_intents")) == 1


async def test_a_rejection_never_satisfies_the_tap(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)
        await receipt(h, goal, effect, env["approval_digest"], outcome="rejected")
        assert (await h.runner.admit_wake(fire)).state == "held"


async def test_the_feed_reads_only_approved_timer_waits(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        async with h.runner._txn() as ledger:
            assert await ledger.condition_waits() == []
            await receipt(h, goal, effect, env["approval_digest"])
            assert [g for g, _ in await ledger.condition_waits()] == [goal]


async def test_a_transition_may_name_only_the_live_owner(broker_db_url):
    async with harness(broker_db_url) as h:
        h.runner.timeline = NoRows()
        goal, lead, effect = await parked(h)
        owner = await owner_entity(h)
        for subject in (None, uuid4()):  # any subject, and another person
            args = tapped(transition(subject), effect)
            assert await refused(wait_until(h, goal, lead.token, args)) is Reason.RESOURCE
        await nothing_recorded(h, goal, lead)
        args = tapped(transition(owner), effect)
        assert (await wait_until(h, goal, lead.token, args))["status"] == "waiting"


async def test_a_transition_with_no_timeline_reader_is_refused_as_policy(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        owner = await owner_entity(h)
        args = tapped(transition(owner), effect)
        assert await refused(wait_until(h, goal, lead.token, args)) is Reason.POLICY
        await nothing_recorded(h, goal, lead)


async def test_a_receipt_for_another_effect_with_the_right_digest_is_not_the_tap(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        other = await h.w.broker.call(
            goal,
            lead.token,
            NOTIFY.identity,
            {"entity_id": str(uuid4()), "message": "Another", "channel": "telegram"},
        )
        assert other.status == "parked"
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)

        await receipt(h, goal, other.effect_id, env["approval_digest"])

        assert (await h.runner.admit_wake(fire)).state == "held"


OWNER_CTX = OwnerContext(decided_by="owner:test", via="test")


async def receipts(h, effect: UUID):
    return await h.w.owner.fetch(
        "SELECT outcome, envelope_digest FROM switchboard.owner_decision_items WHERE effect_id = $1",
        effect,
    )


async def test_an_approval_that_shows_the_exact_envelope_is_the_tap(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)
        assert (await h.runner.admit_wake(fire)).state == "held"

        decided = await OwnerDecisions(h.w.broker, live=True).approve(
            goal, effect, OWNER_CTX, shown_envelope=env["approval_digest"]
        )

        assert decided.outcome == "approved"
        assert [tuple(r) for r in await receipts(h, effect)] == [
            ("approved", env["approval_digest"])
        ]
        assert (await h.runner.admit_wake(fire)).state == "admitted"


async def test_an_approval_of_a_card_that_showed_no_envelope_does_not_wake_the_wait(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)

        decided = await OwnerDecisions(h.w.broker, live=True).approve(goal, effect, OWNER_CTX)

        assert decided.outcome == "approved"  # the call itself was approved as shown
        assert [tuple(r) for r in await receipts(h, effect)] == [("approved", None)]
        assert (await h.runner.admit_wake(fire)).state == "held"
        assert (await envelope(h, goal))["state"] == "open"


async def test_a_card_that_showed_another_envelope_is_stale_and_decides_nothing(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        decisions = OwnerDecisions(h.w.broker, live=True)

        with pytest.raises(OwnerDecisionRefused) as caught:
            await decisions.approve(goal, effect, OWNER_CTX, shown_envelope="0" * 64)

        assert caught.value.reason == "stale"
        assert await receipts(h, effect) == []
        status = await h.w.owner.fetchval(
            "SELECT status FROM switchboard.effects WHERE id = $1", effect
        )
        assert status == "parked"
        assert (await envelope(h, goal))["approval_digest"] == env["approval_digest"]


async def test_a_shown_envelope_for_an_effect_with_no_live_wait_is_stale(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, _, effect = await parked(h)
        with pytest.raises(OwnerDecisionRefused) as caught:
            await OwnerDecisions(h.w.broker, live=True).approve(
                goal, effect, OWNER_CTX, shown_envelope="a" * 64
            )
        assert caught.value.reason == "stale"


async def reject_wakes(h, goal: UUID, envelope_id: UUID, effect: UUID, lead) -> None:
    """The owner's rejection ended the wait and woke the goal once; the lead is told why."""
    assert await h.goal_status(goal) == "admitted"
    assert (await envelope(h, goal))["state"] == "fired"
    intents = await h.w.owner.fetch(
        "SELECT state FROM switchboard.wake_intents WHERE goal_id = $1 AND envelope_id = $2",
        goal,
        envelope_id,
    )
    assert [r["state"] for r in intents] == ["pending"]
    kind = await h.w.owner.fetchval(
        "SELECT input_kind FROM switchboard.goal_inbox WHERE goal_id = $1 AND envelope_id = $2",
        goal,
        envelope_id,
    )
    assert kind == "condition_fire"  # the stored row is a wake's; the lead's read tells it apart
    item = await lead_inbox(h, goal, envelope_id)
    assert item["rejected_effect_id"] == str(effect)
    assert set(item) <= {
        "inbox_id",
        "source_ref",
        "kind",
        "reply_effect_id",
        "received_at",
        "envelope_id",
        "event_id",
        "rejected_effect_id",
    }  # ids only: no content


async def lead_inbox(h, goal: UUID, envelope_id: UUID) -> dict:
    """What the successor lead reads for the rejection wake (it launches under its own token)."""
    await h.runner.supervise_once()  # launches the pending wake's lead
    successor = await h.launched(2)
    (item,) = (
        r
        for r in (await h.w.broker.goal_inbox(goal, successor.token))["replies"]
        if r.get("envelope_id") == str(envelope_id)
    )
    return item


async def test_rejecting_the_effect_ends_the_wait_and_wakes_the_goal(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        env = await tap_wait(h, goal, lead, effect)
        fire = await clock_fire(h, env)
        assert await h.goal_status(goal) == "waiting"

        rejected = await OwnerDecisions(h.w.broker, live=True).reject(goal, effect, OWNER_CTX)

        assert rejected.outcome == "rejected"
        await reject_wakes(h, goal, env["id"], effect, lead)
        # The timer fire that was already pending can no longer wake it a second time.
        late = await h.runner.admit_wake(fire)
        assert late.state == "not_admitted" and late.reason == "goal_not_waiting"


async def test_a_set_rejection_ends_the_wait_the_same_way(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await parked(h)
        args = {"entity_id": str(uuid4()), "message": "Another", "channel": "telegram"}
        other = await h.w.broker.call(goal, lead.token, NOTIFY.identity, args)
        async with h.w.owner.acquire() as connection, connection.transaction():
            proposed = await DecisionSetLedger(connection).create(
                goal, lead.invocation_id, [effect, other.effect_id], {NOTIFY.identity: False}
            )
        env = await tap_wait(h, goal, lead, effect)

        decided = await DecisionSetResolver(OwnerDecisions(h.w.broker, live=True)).decide(
            proposed.set_id,
            proposed.version,
            {item.effect_id: item.item_digest for item in proposed.items},
            {},
            "reject",
            OWNER_CTX,
        )

        assert [o.status for o in decided.outcomes] == ["rejected", "rejected"]
        await reject_wakes(h, goal, env["id"], effect, lead)
