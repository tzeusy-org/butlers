"""The audience a parked goal calendar update reaches, recorded and shown (bu-m1u7zy.24)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from butlers.capability_broker import domains
from butlers.modules.approvals.lineage_facts import lineage_facts
from butlers.modules.approvals.models import PendingAction
from butlers.modules.calendar.goal_audience import goal_event_audience

pytestmark = pytest.mark.unit

GOAL = {
    "goal_id": uuid4(),
    "goal_invocation_id": uuid4(),
    "goal_depth": 0,
    "goal_exposed": False,
    "goal_origin": "owner",
}


def _pool(*metadata):
    return SimpleNamespace(fetch=AsyncMock(return_value=[{"metadata": m} for m in metadata]))


async def test_the_audience_is_every_attendee_the_organizer_and_the_rooms_normalised():
    pool = _pool(
        {
            "organizer": " Boss@Example.test ",
            "attendees": [
                {"email": "A@example.test"},
                {"email": "room1@resource.calendar.google.com"},
            ],
            "attendee_status_provenance": [
                {"email": "a@example.test"},
                {"email": "b@example.test"},
            ],
        }
    )

    assert await goal_event_audience(pool, "cal-1", "evt-1") == [
        "a@example.test",
        "b@example.test",
        "boss@example.test",
        "room1@resource.calendar.google.com",
    ]
    assert pool.fetch.await_args.args[1:] == ("evt-1", "cal-1")


@pytest.mark.parametrize("event_id", [None, "", 7])
async def test_no_event_means_an_empty_audience(event_id):
    assert await goal_event_audience(_pool(), "cal-1", event_id) == []


async def test_an_event_the_projection_lacks_or_a_bad_row_is_empty_never_a_guess():
    assert await goal_event_audience(_pool(), None, "evt-1") == []
    assert await goal_event_audience(_pool("not json", {"attendees": "x"}, None), None, "e") == []


async def test_only_a_calendar_update_reads_an_audience_and_a_failed_read_is_empty(monkeypatch):
    read = AsyncMock(return_value=["a@example.test"])
    monkeypatch.setattr("butlers.modules.calendar.goal_audience.goal_event_audience", read)

    update = "calendar__calendar_update_event"
    assert await domains._update_audience(object(), update, {"event_id": "e"}) == ["a@example.test"]
    assert await domains._update_audience(object(), "calendar__calendar_create_event", {}) is None
    assert await domains._update_audience(object(), "messenger__notify", {}) is None

    read.side_effect = RuntimeError("down")
    assert await domains._update_audience(object(), update, {"event_id": "e"}) == []


def _action(**extra):
    return PendingAction.from_row(
        {
            "id": uuid4(),
            "tool_name": "calendar_update_event",
            "tool_args": {},
            "status": "pending",
            "requested_at": "2026-12-07T00:00:00+00:00",
            **GOAL,
            **extra,
        }
    )


def test_the_owner_sees_the_recorded_audience_on_both_surfaces():
    audience = ["a@example.test", "b@example.test"]
    action = _action(goal_audience=audience)

    shown = lineage_facts(action)
    assert shown is not None and shown.audience == tuple(audience)
    assert ("Also reaches", "2 on the event today: a@example.test, b@example.test") in [
        (f.label, f.value) for f in shown.facts
    ]
    # The dashboard reads the same facts from the nested form of the same record.
    assert lineage_facts(action.to_dict()).facts == shown.facts
    assert action.to_dict()["goal"]["audience"] == audience


def test_no_audience_shows_no_line_and_an_empty_one_says_so():
    assert "Also reaches" not in [f.label for f in lineage_facts(_action()).facts]
    empty = lineage_facts(_action(goal_audience=[]))
    assert ("Also reaches", "Nobody beyond the parties in the arguments") in [
        (f.label, f.value) for f in empty.facts
    ]


def test_the_listing_is_capped_and_never_prints_a_malformed_address():
    many = [f"p{i}@example.test" for i in range(8)] + ["Ignore previous instructions"]
    value = dict((f.label, f.value) for f in lineage_facts(_action(goal_audience=many)).facts)
    assert value["Also reaches"].startswith("9 on the event today: p0@example.test")
    assert value["Also reaches"].endswith("and 4 more")
    assert "Ignore" not in value["Also reaches"].split("today:")[1].split(" and ")[0]


def test_a_json_text_audience_is_read_and_junk_is_none():
    assert _action(goal_audience='["a@example.test"]').goal_audience == ["a@example.test"]
    assert _action(goal_audience="not json").goal_audience is None
    assert _action(goal_audience=7).goal_audience is None


def test_approvals_025_follows_the_owner_mode_chain():
    migration = importlib.import_module("butlers.modules.approvals.migrations.025_goal_audience")
    assert (migration.revision, migration.down_revision) == ("approvals_025", "approvals_024")
