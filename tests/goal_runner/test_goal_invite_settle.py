"""A goal settles on its invite's accept with no model launch, and wakes on anything else (S3).

bu-5ii4gj.8.1, REQ-calendar-invite-await-006 to 008, at the runner seam on real PostgreSQL.
``settle_reply_effect_id`` marks a wait whose accept-only leaf settles the goal through the
ordinary settle resolution; a decline, a deletion, a second true leaf or an unsettled effect wakes
one exposed lead instead. Synthetic ids only; dark with the rest of ``goal__wait_until``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from butlers.capability_broker.contracts import Reason
from butlers.conditions.predicate import SOURCE_INVITE
from butlers.core.goal_wake import WakeAdmission
from butlers.goal_runner.own_conditions import OwnAttendee, armed_against
from tests.capability_broker.test_broker_ledger import OWNER
from tests.goal_runner.test_goal_invite_await import (
    accepted,
    echo_row,
    invited,
    serve,
)
from tests.goal_runner.test_goal_runner import harness, refused
from tests.goal_runner.test_goal_wait_until import envelope, nothing_recorded, soon

pytestmark = pytest.mark.integration  # the harness module carries the shared marks
pytest_plugins = ("tests.capability_broker.test_broker_ledger",)


async def reply_effect(h, goal: UUID, lead, *, status="committed", owner=True) -> UUID:
    """A delivery of the goal's to the owner (or, with ``owner=False``, to no one)."""
    effect = uuid4()
    await h.w.owner.execute(
        "INSERT INTO switchboard.effects (id, goal_id, invocation_id, capability, args_digest,"
        " status, recipient_entity) VALUES ($1, $2, $3, 'general__notify', 'digest', $4, $5)",
        effect,
        goal,
        lead.invocation_id,
        status,
        OWNER if owner else None,
    )
    return effect


async def wait(h, goal, lead, predicate, reply=None, max_wakes=3):
    return await h.runner.wait_until(
        goal, lead.token, predicate, soon(), max_wakes, None if reply is None else str(reply)
    )


async def wake_epochs(h, goal: UUID):
    return await h.w.owner.fetch(
        "SELECT w.state, w.epoch, w.not_admitted_reason FROM switchboard.wake_intents w "
        "WHERE w.goal_id = $1 ORDER BY w.created_at",
        goal,
    )


async def test_an_accept_settles_the_goal_with_no_launch_and_cites_its_rows(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        env = await envelope(h, goal)
        assert env["settle_reply_effect_id"] == reply
        assert "settle" not in env["body"]  # a flag beside the predicate, never part of it
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "completed"
        outcome = await h.w.owner.fetchrow(
            "SELECT * FROM switchboard.goal_outcomes WHERE goal_id = $1", goal
        )
        assert outcome["outcome"] == "completed" and outcome["final_status"] == "completed"
        assert outcome["invocation_id"] == lead.invocation_id  # the registering lead's
        assert outcome["reply_effect_id"] == reply
        assert list(outcome["relied_effects"]) == [effect]
        assert (outcome["relied_echo_revision"], outcome["relied_echo_index"]) == (1, 0)
        intents = await wake_epochs(h, goal)
        assert [(i["state"], i["epoch"], i["not_admitted_reason"]) for i in intents] == [
            ("not_admitted", None, "settled")
        ]
        # The fire is answered, so the sweep does not offer it again and nothing launches.
        await h.runner.feed_conditions()
        await h.runner.supervise_once()
        assert await h.goal_status(goal) == "completed"
        assert len(await wake_epochs(h, goal)) == 1


async def test_an_accept_already_echoed_at_registration_settles_at_once(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        await echo_row(h, effect, 0, "accepted")

        assert await wait(h, goal, lead, accepted(effect), reply) == "settled"

        assert await h.goal_status(goal) == "completed"


@pytest.mark.parametrize(
    "case", ["uncommitted", "not_owner", "foreign", "not_accept_only", "no_attendee_leaf"]
)
async def test_a_bad_settle_marker_is_refused_resource_and_records_nothing(broker_db_url, case):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        predicate = accepted(effect)
        if case == "uncommitted":
            reply = await reply_effect(h, goal, lead, status="dispatched")
        elif case == "not_owner":
            reply = await reply_effect(h, goal, lead, owner=False)
        elif case == "foreign":
            reply = uuid4()  # an effect of no goal of this lead
        elif case == "not_accept_only":
            predicate = accepted(effect, 0, "accepted", "declined")
        else:
            predicate = {
                "tag": "effect_settled",
                "effect_id": str(effect),
                "status_set": ["failed"],
            }

        assert await refused(wait(h, goal, lead, predicate, reply)) is Reason.RESOURCE
        await nothing_recorded(h, goal, lead)


@pytest.mark.parametrize("answer", ["declined", "cancelled"])
async def test_a_decline_or_a_deletion_wakes_one_exposed_lead_and_does_not_settle(
    broker_db_url, answer
):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        predicate = accepted(effect, 0, "accepted", "declined")
        # A settle marker needs an accept-only leaf: pair it with a second attendee's.
        both = {"tag": "any", "children": [accepted(effect, 2), predicate]}
        assert await wait(h, goal, lead, both, reply) == "waiting"
        serve(h, {(str(effect), 0): answer})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"
        (intent,) = await wake_epochs(h, goal)
        assert intent["state"] == "pending" and intent["epoch"] is not None
        label = await h.w.owner.fetchval(
            "SELECT label_data FROM switchboard.goal_epochs WHERE goal_id = $1 AND epoch = $2",
            goal,
            intent["epoch"],
        )
        # Exposed to "attendee #n of effect X" and to nobody else: no address, no owner.
        assert f"external:attendee-{effect}-0" in label
        assert "@" not in json.dumps(list(label))
        assert (
            await h.w.owner.fetchval(
                "SELECT count(*) FROM switchboard.goal_outcomes WHERE goal_id = $1", goal
            )
            == 0
        )


async def test_an_accept_beside_another_true_leaf_wakes_instead_of_settling(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        # `all` holds only once both are true, so the fire has two true leaves, not one.
        both = {"tag": "all", "children": [accepted(effect, 0), accepted(effect, 2)]}
        assert await wait(h, goal, lead, both, reply) == "waiting"
        serve(h, {(str(effect), 0): "accepted", (str(effect), 2): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"
        assert [i["state"] for i in await wake_epochs(h, goal)] == ["pending"]


async def test_an_effect_still_to_settle_turns_an_accept_into_a_wake(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        await reply_effect(h, goal, lead, status="dispatched")
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"
        assert [i["state"] for i in await wake_epochs(h, goal)] == ["pending"]


async def test_a_wait_without_a_marker_wakes_on_an_accept_as_before(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait(h, goal, lead, accepted(effect)) == "waiting"
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"


async def test_a_tentative_answer_keeps_a_settle_wait_waiting(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        serve(h, {(str(effect), 0): "tentative"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "waiting"
        assert (await envelope(h, goal))["state"] == "open"


async def test_the_marker_and_the_armed_echoes_survive_the_next_generation(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        both = {
            "tag": "any",
            "children": [accepted(effect, 0), accepted(effect, 2, "declined")],
        }
        assert await wait(h, goal, lead, both, reply) == "waiting"
        echoes = serve(h, {(str(effect), 2): "declined"})
        await h.runner.feed_conditions()
        await h.runner.supervise_once()
        successor = await h.launched(2)
        # The attendee is re-asked (a move): the declined echo resets, so the wait can re-arm.
        echoes.answers[(str(effect), 2)] = "needs_action"
        await h.w.broker.sync_echoes(goal)

        assert await h.runner.wait_again(goal, successor.token) == "waiting"

        env = await envelope(h, goal)
        assert env["generation"] == 1 and env["settle_reply_effect_id"] == reply
        assert "settle" not in env["body"]
        cursor = json.loads(
            await h.w.owner.fetchval(
                "SELECT registration_cursor::text FROM switchboard.wait_generations "
                "WHERE goal_id = $1 AND generation = 1",
                goal,
            )
        )
        assert cursor["revisions"] == {f"{effect}:2": 2}
        assert cursor["cursors"][SOURCE_INVITE] > 0
        # The re-armed wait still settles the goal on the first attendee's accept.
        echoes.answers[(str(effect), 0)] = "accepted"
        await h.runner.feed_conditions()
        assert await h.goal_status(goal) == "completed"


async def test_a_settled_goal_whose_accept_flips_is_reported_as_a_flip(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        echoes = serve(h, {(str(effect), 0): "accepted"})
        await h.runner.feed_conditions()
        assert await h.goal_status(goal) == "completed"
        async with h.w.broker.pool.acquire() as connection:
            from butlers.goal_runner.ledger import RunnerLedger

            assert await RunnerLedger(connection).settled_flips() == []
            echoes.answers[(str(effect), 0)] = "declined"
            await h.w.broker.sync_echoes(goal)
            assert await RunnerLedger(connection).settled_flips() == [
                (goal, effect, 0, "declined", 2)
            ]
        assert await h.goal_status(goal) == "completed"  # shown, never reopened


def test_the_armed_echoes_are_the_named_attendees_that_have_answered() -> None:
    from datetime import UTC, datetime

    effect = str(uuid4())
    when = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    attendees = [
        OwnAttendee(effect, 0, "accepted", 3, when),
        OwnAttendee(effect, 1, None, 0, None),
        OwnAttendee(effect, 2, "declined", 1, when),
    ]
    predicate = accepted(UUID(effect), 0)

    armed = armed_against(predicate, attendees)

    assert armed == {
        "cursors": {SOURCE_INVITE: int(when.timestamp() * 1_000_000)},
        "revisions": {f"{effect}:0": 3},
    }
    assert armed_against(accepted(UUID(effect), 1), attendees) == {"cursors": {}, "revisions": {}}


# --- the owner is told of a flip after a settle (REQ-calendar-invite-await-008) ---

SOURCE = "calendar:invite_answer_changed"


async def settled_goal(h):
    """A goal settled on attendee 0's accept, with the owner-conditions table to hand."""
    from butlers.core.owner_conditions import create_owner_conditions_table

    await create_owner_conditions_table(h.w.owner)
    await h.w.owner.execute("TRUNCATE public.owner_conditions")
    role = await h.w.broker.pool.fetchval("SELECT current_user")
    await h.w.owner.execute(f'GRANT ALL ON public.owner_conditions TO "{role}"')
    goal, lead, effect = await invited(h)
    reply = await reply_effect(h, goal, lead)
    assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
    echoes = serve(h, {(str(effect), 0): "accepted"})
    await h.runner.feed_conditions()
    assert await h.goal_status(goal) == "completed"
    return goal, effect, echoes


async def conditions(h, state=None):
    rows = await h.w.broker.pool.fetch(
        "SELECT state, metadata, fingerprint FROM public.owner_conditions WHERE source = $1"
        " AND ($2::text IS NULL OR state = $2) ORDER BY episode",
        SOURCE,
        state,
    )
    return rows


async def test_a_flip_after_a_settle_raises_exactly_one_condition_with_ids_only(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        assert await h.runner.raise_answer_changes() == 0  # still accepted: nothing to say
        echoes.answers[(str(effect), 0)] = "declined"

        assert await h.runner.raise_answer_changes() == 1

        (row,) = await conditions(h)
        meta = {k: v for k, v in row["metadata"].items() if k != "identity_payload"}
        assert meta == {
            "goal_id": str(goal),
            "effect_id": str(effect),
            "attendee_index": 0,
            "response": "declined",
            "echo_revision": 2,
        }
        assert await h.goal_status(goal) == "completed"  # shown, never reopened
        assert len(await wake_epochs(h, goal)) == 1  # nothing woke or was sent


async def test_a_repeat_pass_does_not_duplicate_the_condition(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.answers[(str(effect), 0)] = "declined"
        assert await h.runner.raise_answer_changes() == 1
        assert await h.runner.raise_answer_changes() == 0
        assert await h.runner.raise_answer_changes() == 0
        assert len(await conditions(h)) == 1
        # A later change is a new flip: one more condition, the first still its own episode.
        echoes.answers[(str(effect), 0)] = "tentative"
        assert await h.runner.raise_answer_changes() == 1
        assert len(await conditions(h)) == 2


async def test_the_condition_resolves_at_event_end_and_the_goal_stays_completed(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.answers[(str(effect), 0)] = "declined"
        assert await h.runner.raise_answer_changes() == 1
        assert [r["state"] for r in await conditions(h, "resolved")] == []
        await h.w.owner.execute(
            "UPDATE switchboard.effect_echoes SET event_ends_at = now() - interval '1 minute' "
            "WHERE goal_id = $1",
            goal,
        )

        assert await h.runner.raise_answer_changes() == 0

        assert [r["state"] for r in await conditions(h)] == ["resolved"]
        assert await h.goal_status(goal) == "completed"
        # An ended event is never read or raised again.
        assert await h.runner.raise_answer_changes() == 0
        assert len(await conditions(h)) == 1


async def test_an_owner_acknowledgement_resolves_it_and_it_is_not_raised_again(broker_db_url):
    from butlers.core.owner_conditions import resolve_condition

    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.answers[(str(effect), 0)] = "declined"
        assert await h.runner.raise_answer_changes() == 1
        (row,) = await conditions(h)
        await resolve_condition(h.w.broker.pool, source=SOURCE, fingerprint=row["fingerprint"])

        assert await h.runner.raise_answer_changes() == 0

        assert [r["state"] for r in await conditions(h)] == ["resolved"]


async def test_an_unavailable_read_raises_nothing_and_resolves_nothing(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.answers[(str(effect), 0)] = "declined"
        assert await h.runner.raise_answer_changes() == 1
        echoes.fail = True
        # The stored echo reads accepted again, so the flip is gone from the store; with the read
        # down that cannot be told from a stale store, so the open condition must stay open.
        await h.w.owner.execute(
            "UPDATE switchboard.effect_echoes SET response = 'accepted', revision = revision + 1 "
            "WHERE goal_id = $1",
            goal,
        )

        assert await h.runner.raise_answer_changes() == 0

        assert [r["state"] for r in await conditions(h)] in (["open"], ["aging"])
        assert await h.goal_status(goal) == "completed"


async def test_an_unavailable_read_alone_opens_no_condition(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.fail = True

        assert await h.runner.raise_answer_changes() == 0

        assert await conditions(h) == []


async def test_an_attendee_wait_past_its_deadline_ends_the_goal_and_wakes_no_one(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        brief = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
        predicate = accepted(effect, 0, "accepted", "declined")
        assert await h.runner.wait_until(goal, lead.token, predicate, brief, 1) == "waiting"
        before = len(await wake_epochs(h, goal))
        await asyncio.sleep(2.5)  # the deadline is immutable once registered

        await h.runner._expire_waits()

        assert await h.goal_status(goal) == "failed"
        assert await h.w.owner.fetchval(
            "SELECT state FROM switchboard.wait_envelopes WHERE goal_id = $1", goal
        ) in ("expired", "cancelled")
        assert len(await wake_epochs(h, goal)) == before  # REQ-calendar-invite-await-007
        assert not any(i["state"] == "launched" for i in await wake_epochs(h, goal))


async def test_an_accept_on_a_leaf_that_is_not_accept_only_wakes_instead_of_settling(
    broker_db_url,
):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        # Attendee 2's leaf is the accept-only one; attendee 0's also takes a decline.
        either = {
            "tag": "any",
            "children": [accepted(effect, 2), accepted(effect, 0, "accepted", "declined")],
        }
        assert await wait(h, goal, lead, either, reply) == "waiting"
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"
        assert [i["state"] for i in await wake_epochs(h, goal)] == ["pending"]


async def test_a_deletion_fire_restored_before_admission_wakes_and_does_not_settle(
    broker_db_url,
):
    from unittest.mock import AsyncMock, patch

    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        echoes = serve(h, {(str(effect), 0): "cancelled"})
        with patch.object(h.runner, "admit_wake", AsyncMock(return_value=None)):
            await h.runner.feed_conditions()  # the deletion fires; admission is delayed
        echoes.answers[(str(effect), 0)] = "accepted"  # the event is restored meanwhile
        await h.w.broker.sync_echoes(goal)

        async with h.runner._txn() as ledger:
            (fire,) = await WakeAdmission(ledger.connection).unadmitted(0)
        await h.runner.admit_wake(fire)

        assert await h.goal_status(goal) == "admitted"  # a lead woke on the deletion
        assert [i["state"] for i in await wake_epochs(h, goal)] == ["pending"]
        assert (
            await h.w.owner.fetchval(
                "SELECT count(*) FROM switchboard.goal_outcomes WHERE goal_id = $1", goal
            )
            == 0
        )


async def test_the_first_generation_stores_the_revisions_it_was_armed_against(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        reply = await reply_effect(h, goal, lead)
        await echo_row(h, effect, 0, "tentative")
        assert await wait(h, goal, lead, accepted(effect), reply) == "waiting"
        cursor = await h.w.owner.fetchval(
            "SELECT registration_cursor::text FROM switchboard.wait_generations "
            "WHERE goal_id = $1 AND generation = 0",
            goal,
        )
        assert json.loads(cursor)["revisions"] == {f"{effect}:0": 1}


async def test_a_read_that_goes_down_after_arming_is_unknown_not_false(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        await echo_row(h, effect, 0, "declined")
        assert await wait(h, goal, lead, accepted(effect)) == "waiting"  # armed on the decline
        serve(h, fail=True)

        await h.runner.feed_conditions()

        env = await envelope(h, goal)
        (instance,) = env["condition_instance_ids"]
        leaves = json.loads(
            await h.w.owner.fetchval(
                "SELECT leaves::text FROM public.condition_instances WHERE id = $1", instance
            )
        )
        assert set(leaves.values()) == {"unknown"}  # not the stored decline's definite false


async def test_a_goal_whose_read_failed_this_pass_opens_no_condition(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, effect, echoes = await settled_goal(h)
        echoes.answers[(str(effect), 0)] = "declined"
        await h.w.broker.sync_echoes(goal)  # the flip is stored, e.g. by an earlier read
        echoes.fail = True

        assert await h.runner.raise_answer_changes() == 0

        assert await conditions(h) == []
