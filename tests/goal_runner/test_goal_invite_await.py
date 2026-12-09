"""A goal waits on the answer to its own calendar invite (bu-5ii4gj.8.1 S2), dark.

``attendee_response`` is registered under the goal-own checks (its own committed invite, a
recorded attendee, never a room or the owner), always includes ``cancelled``, and is fed from the
calendar domain's echoes. Everything is called at the runner seam: ``feed_conditions`` is dark (the sweep hook is off by default).
Synthetic ids only.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from butlers.capability_broker.contracts import Reason
from butlers.capability_broker.domains import EchoUnavailable
from butlers.core.goal_labels import Label
from butlers.core.invite_ref import InviteKey
from butlers.modules.calendar.effect_echoes import EchoRead
from tests.goal_runner.test_goal_runner import SEARCH, _grant, harness, refused
from tests.goal_runner.test_goal_wait_until import (
    envelope,
    nothing_recorded,
    wait_args,
    wait_until,
)

pytestmark = pytest.mark.integration  # the harness module carries the shared marks
pytest_plugins = ("tests.capability_broker.test_broker_ledger",)

KEY = InviteKey(b"synthetic-test-key")
# The settle reader only reports events that have not ended (event_ends_at > now()),
# so the fixture event must end in the future whenever the suite runs.
END = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)


def accepted(effect: UUID, index: int = 0, *answers: str) -> dict:
    return {
        "tag": "attendee_response",
        "effect_id": str(effect),
        "attendee_index": index,
        "response_in": list(answers or ("accepted",)),
    }


class Echoes:
    """The domain's answers, by ``(effect_id, attendee_index)``; delegates everything else."""

    def __init__(self, base, answers=None, fail=False):
        self.base, self.answers, self.fail = base, answers or {}, fail

    def __getattr__(self, name):
        return getattr(self.base, name)

    async def effect_echoes(self, domain, goal_id, invites):
        if self.fail:
            raise EchoUnavailable("down")
        return [
            EchoRead(invite.effect_id, index, self.answers.get((invite.effect_id, index)), END)
            for invite in invites
            for index, _, _ in invite.attendees
        ]


async def invited(h, *, positions=(0, 2), launch: int = 1):
    """A running goal whose lead sent one committed invite recording ``positions``."""
    goal = await h.goal(_grant(SEARCH))
    lead = await h.lead(goal, launch)
    effect = uuid4()
    await h.w.owner.execute(
        "INSERT INTO switchboard.effects (id, goal_id, invocation_id, capability, args_digest,"
        " status) VALUES ($1, $2, $3, 'calendar__calendar_create_event', 'digest', 'committed')",
        effect,
        goal,
        lead.invocation_id,
    )
    for index in positions:
        await h.w.owner.execute(
            "INSERT INTO switchboard.effect_attendees (effect_id, goal_id, attendee_index,"
            " attendee_ref, key_version, event_ref, calendar_ref)"
            " VALUES ($1, $2, $3, $4, $5, 'evt', 'cal')",
            effect,
            goal,
            index,
            f"{index:064x}",
            KEY.version,
        )
    return goal, lead, effect


async def echo_row(h, effect: UUID, index: int, response: str, revision: int = 1) -> None:
    goal = await h.w.owner.fetchval(
        "SELECT goal_id FROM switchboard.effect_attendees WHERE effect_id = $1", effect
    )
    await h.w.owner.execute(
        "INSERT INTO switchboard.effect_echoes (effect_id, attendee_index, goal_id, response,"
        " revision) VALUES ($1, $2, $3, $4, $5)",
        effect,
        index,
        goal,
        response,
        revision,
    )


def serve(h, answers=None, fail=False) -> Echoes:
    echoes = Echoes(h.w.broker.domains, answers, fail)
    h.w.broker.domains = echoes
    h.w.broker.invite_key = KEY
    return echoes


async def test_a_wait_may_name_only_a_recorded_attendee_of_its_own_invite(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        _, _, foreign = await invited(h, launch=2)
        for predicate in (
            accepted(effect, 1),  # a position the invite never recorded (a room, or the owner)
            accepted(effect, 3),
            accepted(uuid4()),  # no such effect
            accepted(foreign),  # another goal's invite
        ):
            reason = await refused(wait_until(h, goal, lead.token, wait_args(predicate)))
            assert reason is Reason.RESOURCE, predicate
        await nothing_recorded(h, goal, lead)


async def test_a_registered_attendee_leaf_always_includes_cancelled(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)

        status = await wait_until(h, goal, lead.token, wait_args(accepted(effect, 2)))

        assert status == {"status": "waiting"}
        stored = json.loads((await envelope(h, goal))["body"])
        assert stored["response_in"] == ["accepted", "cancelled"]


async def test_an_answer_already_echoed_fires_at_registration(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        await echo_row(h, effect, 0, "accepted")

        status = await wait_until(h, goal, lead.token, wait_args(accepted(effect)))

        assert status == {"status": "woken"}


async def test_a_stale_accept_after_a_move_is_reset_and_does_not_count(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        await echo_row(h, effect, 0, "reset", revision=2)  # accepted, then the event moved
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        serve(h, {(str(effect), 0): "accepted"})  # a fresh explicit accept

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"
        row = await h.w.owner.fetchrow(
            "SELECT response, revision FROM switchboard.effect_echoes WHERE effect_id = $1", effect
        )
        assert (row["response"], row["revision"]) == ("accepted", 3)


async def test_an_accept_fed_to_the_wait_wakes_one_exposed_lead_once(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()
        await h.runner.feed_conditions()  # the same echo again is the same event

        assert await h.goal_status(goal) == "admitted"
        assert (
            await h.w.owner.fetchval(
                "SELECT count(*) FROM switchboard.wake_intents WHERE goal_id = $1", goal
            )
            == 1
        )
        await h.runner.supervise_once()
        woken = await h.launched(2)
        row = await h.row(woken.invocation_id)
        assert row["exposed"] is True
        principal = f"external:attendee-{effect}-0"
        label = Label.from_row(1, row["label_instr"], row["label_data"], row["label_sens"])
        # The wake label joins the goal's own label with the echo's: the attendee is in it, as an
        # external principal that is not the owner, so the lead is exposed.
        assert principal in label.data and principal != "owner"


async def test_a_decline_does_not_fire_an_accept_wait_but_a_deletion_does(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        echoes = serve(h, {(str(effect), 0): "declined"})

        await h.runner.feed_conditions()
        assert await h.goal_status(goal) == "waiting"

        echoes.answers[(str(effect), 0)] = "cancelled"
        await h.runner.feed_conditions()
        assert await h.goal_status(goal) == "admitted"


@pytest.mark.parametrize("stored", ["accepted", "declined"])
@pytest.mark.parametrize("failure", ["down", "unmatched"])
async def test_an_unreadable_echo_is_unknown_even_beside_a_stored_answer(
    broker_db_url, failure, stored
):
    """A stored echo is not evidence while its read is down: it neither fires nor goes false."""
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        (instance,) = (await envelope(h, goal))["condition_instance_ids"]
        await echo_row(h, effect, 0, stored)  # kept from an earlier read, after the wait armed
        if failure == "down":
            serve(h, fail=True)
        else:
            serve(h, {(str(effect), 0): "unknown"})  # a ref written under another key version

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "waiting"  # a stored accept never fires
        assert (await envelope(h, goal))["state"] == "open"
        leaves = json.loads(
            await h.w.owner.fetchval(
                "SELECT leaves::text FROM public.condition_instances WHERE id = $1", instance
            )
        )
        assert set(leaves.values()) == {"unknown"}  # and a stored decline is not a definite false


async def test_a_readable_stored_echo_still_decides_its_leaf(broker_db_url):
    """The control: with the read working, the same stored accept does fire."""
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        await echo_row(h, effect, 0, "accepted")
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "admitted"


async def test_a_stopped_goal_ignores_a_later_answer(broker_db_url):
    async with harness(broker_db_url) as h:
        goal, lead, effect = await invited(h)
        assert await wait_until(h, goal, lead.token, wait_args(accepted(effect))) == {
            "status": "waiting"
        }
        await h.runner.stop(goal)
        serve(h, {(str(effect), 0): "accepted"})

        await h.runner.feed_conditions()

        assert await h.goal_status(goal) == "stopped"
        assert (
            await h.w.owner.fetchval(
                "SELECT count(*) FROM switchboard.wake_intents WHERE goal_id = $1", goal
            )
            == 0
        )
