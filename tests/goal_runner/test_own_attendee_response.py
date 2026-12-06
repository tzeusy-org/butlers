"""The ``attendee_response`` leaf at the goal-own seams (bu-5ii4gj.8.1 S2), no database.

What registration derives (grant, snapshot, label), what the feed stamps at ingestion, and what the
evaluator does with an echo: true only for a named answer, never for ``reset`` or an unreadable
echo.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from butlers.conditions import ConditionEvaluator
from butlers.conditions.evaluate import combine, initial_leaves
from butlers.conditions.memory import InMemoryConditionStore
from butlers.conditions.model import Tri
from butlers.conditions.predicate import SOURCE_INVITE, leaves, sources
from butlers.conditions.service import RegistrationRefused
from butlers.core.goal_labels import Label
from butlers.goal_runner.own_conditions import (
    OwnAttendee,
    events_for,
    grant_for,
    named,
    own_predicate,
    snapshot_for,
    snapshot_label,
)

NOW = datetime(2026, 12, 9, 9, tzinfo=UTC)
GOAL, EFFECT = str(uuid4()), str(uuid4())


def leaf(index: int = 0, *answers: str, effect: str = EFFECT) -> dict:
    return {
        "tag": "attendee_response",
        "effect_id": effect,
        "attendee_index": index,
        "response_in": list(answers or ["accepted"]),
    }


def attendee(index: int = 0, response=None, revision: int = 0, **kw) -> OwnAttendee:
    return OwnAttendee(EFFECT, index, response, revision, NOW + timedelta(minutes=revision), **kw)


def test_the_leaf_is_goal_own_and_always_includes_cancelled() -> None:
    assert own_predicate(leaf())["response_in"] == ["accepted", "cancelled"]
    both = own_predicate(leaf(0, "declined", "cancelled"))["response_in"]
    assert both == ["declined", "cancelled"]  # not added twice
    nested = own_predicate({"tag": "all", "children": [leaf(0), leaf(2, "declined")]})
    assert [c["response_in"] for c in nested["children"]] == [
        ["accepted", "cancelled"],
        ["declined", "cancelled"],
    ]


def test_the_source_and_the_named_attendees_are_derived_from_the_predicate() -> None:
    predicate = own_predicate({"tag": "any", "children": [leaf(0), leaf(2)]})

    assert sources(predicate) == {SOURCE_INVITE}
    assert named(predicate).attendees == {f"{EFFECT}:0", f"{EFFECT}:2"}


def test_the_grant_holds_only_the_recorded_attendees() -> None:
    grant = grant_for(GOAL, own_predicate(leaf()), [], [attendee(0), attendee(2)])

    assert grant.attendees == {f"{EFFECT}:0", f"{EFFECT}:2"}
    # An empty attendee grant leaves every earlier grant digest unchanged.
    assert (
        grant_for(GOAL, own_predicate(leaf()), []).digest
        == grant_for(GOAL, own_predicate(leaf()), [], []).digest
    )


async def test_registration_refuses_an_attendee_outside_the_grant() -> None:
    evaluator = ConditionEvaluator(InMemoryConditionStore())
    predicate = own_predicate(leaf(5))

    with pytest.raises(RegistrationRefused):
        await evaluator.register(
            instance_id=f"goal:{GOAL}:conditions:{uuid4()}",
            predicate=predicate,
            grant=grant_for(GOAL, predicate, [], [attendee(0)]),
            goal_id=GOAL,
            label=Label.owner(),
            snapshot=snapshot_for(NOW, [], attendees=[attendee(0)]),
            expires_at=NOW + timedelta(days=1),
        )


@pytest.mark.parametrize(
    ("echo", "expected"),
    [
        (None, Tri.FALSE),
        ("accepted", Tri.TRUE),
        ("declined", Tri.FALSE),
        ("tentative", Tri.FALSE),
        ("reset", Tri.FALSE),  # an accept the event's move cancelled never counts
        ("cancelled", Tri.TRUE),  # a deletion is in every attendee leaf's fire set
    ],
)
def test_the_snapshot_is_true_only_for_a_named_answer(echo, expected) -> None:
    predicate = own_predicate(leaf())
    snap = snapshot_for(NOW, [], attendees=[attendee(0, echo, 1)])

    assert combine(predicate, initial_leaves(predicate, snap)) is expected


def test_an_echo_is_labelled_at_ingestion_and_never_as_the_owner() -> None:
    (event,) = events_for([], (), [attendee(0, "accepted", 2)])

    assert event.source == SOURCE_INVITE and event.tag == "attendee_response"
    assert event.data == {
        "effect_id": EFFECT,
        "attendee_index": 0,
        "response": "accepted",
        "revision": 2,
    }
    assert event.label is not None and event.label.exposed
    assert event.label.data == {f"external:attendee-{EFFECT}-0"}
    assert "owner" not in event.label.instr | event.label.data
    # The same echo again is the same event; a new revision is a new one.
    (again,) = events_for([], (), [attendee(0, "accepted", 2)])
    (next_one,) = events_for([], (), [attendee(0, "accepted", 3)])
    assert event.id == again.id != next_one.id


def test_no_answer_yet_is_no_event_and_an_unmatched_echo_is_an_unmeasurable_one() -> None:
    assert events_for([], (), [attendee(0, None)]) == []
    (unknown,) = events_for([], (), [attendee(0, None, measurable=False)])
    assert unknown.measurable is False and unknown.data["response"] == "unknown"


def test_a_registration_snapshot_holding_the_leaf_is_labelled_by_the_attendee() -> None:
    predicate = own_predicate(leaf())

    label = snapshot_label(predicate, [], (), [attendee(0, "accepted", 1)])

    assert label is not None and label.data == {f"external:attendee-{EFFECT}-0"}
    assert snapshot_label(predicate, [], (), [attendee(0, None)]) is None


def test_every_leaf_of_the_wait_reads_from_the_one_source() -> None:
    predicate = own_predicate({"tag": "any", "children": [leaf(0), leaf(2)]})

    assert {lf.source for lf in leaves(predicate)} == {SOURCE_INVITE}
