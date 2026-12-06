"""The reader's pure behaviour: what an unreadable stream feeds (bu-dhloi1.305 gate H3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from butlers.conditions import ConditionEvaluator, Grant, Snapshot
from butlers.conditions.memory import InMemoryConditionStore
from butlers.conditions.timeline_reader import MAX_PAGES, PAGE, read_window
from butlers.core.goal_labels import CATEGORIES, Label

NOW = datetime(2026, 11, 11, 12, tzinfo=UTC)
PLACE = uuid5(NAMESPACE_URL, "place")
OTHER = uuid5(NAMESPACE_URL, "other")
GOAL = str(uuid5(NAMESPACE_URL, "goal"))
STORED = {
    "version": 1,
    "label_instr": ["p", "world"],
    "label_data": ["p", "world"],
    "label_sens": sorted(CATEGORIES),
}


def leaf(subject: UUID, to: str = "known") -> dict:
    return {
        "tag": "transition",
        "kind": "owner.place",
        "subject": str(subject),
        "from": "unknown",
        "to": to,
    }


def row(subject: UUID, to: str, *, at: datetime, created: datetime) -> dict:
    return {
        "id": str(uuid4()),
        "source": "home-assistant",
        "event_key": str(uuid4()),
        "kind": "owner.place",
        "subject_entity": str(subject),
        "class": "transition",
        "operation": "assert",
        "retracts_event_id": None,
        "at": at.isoformat(),
        "confirmed_at": at.isoformat(),
        "late": False,
        "from_state": "unknown",
        "to_state": to,
        "labels": STORED,
        "created_at": created.isoformat(),
        "retracted": False,
        "retraction_event_id": None,
    }


class Pages:
    """A store whose timeline returns the given pages in turn."""

    def __init__(self, *pages: list[dict]) -> None:
        self.pages = list(pages)

    async def timeline(self, **_) -> list[dict]:
        return self.pages.pop(0)


async def registered(predicate: dict) -> ConditionEvaluator:
    evaluator = ConditionEvaluator(InMemoryConditionStore())
    await evaluator.register(
        instance_id="c1",
        predicate=predicate,
        grant=Grant(
            goal_id=GOAL,
            sources=frozenset({"perception:owner.place"}),
            subjects=frozenset({str(PLACE), str(OTHER)}),
        ),
        goal_id=GOAL,
        label=Label.owner(),
        snapshot=Snapshot(now=NOW),
        expires_at=NOW + timedelta(hours=1),
    )
    return evaluator


def filler() -> list[dict]:
    """A full page of non-matching rows of the stream, stamped by a database clock ahead of now."""
    ahead = NOW + timedelta(seconds=30)
    return [row(PLACE, "away", at=NOW, created=ahead) for _ in range(PAGE)]


async def test_an_unfinished_stream_reads_unknown_even_with_rows_stamped_after_now():
    pages = [filler() for _ in range(MAX_PAGES)]
    read = await read_window(Pages(*pages), [("owner.place", PLACE)], now=NOW)  # type: ignore[arg-type]
    assert read.incomplete == {("owner.place", PLACE)}
    unmeasurable = read.events[-1]
    assert not unmeasurable.measurable
    assert unmeasurable.position > max(e.position for e in read.events[:-1])
    evaluator = await registered(leaf(PLACE))
    out = await evaluator.evaluate("c1", read.events, now=NOW)
    assert out.intent is None
    assert out.instance.leaves["0"].value == "unknown"  # never false


async def test_a_leaf_a_read_row_latched_is_not_undone_by_the_unfinished_tail():
    match = row(PLACE, "known", at=NOW, created=NOW + timedelta(seconds=1))
    pages = [[match, *filler()[: PAGE - 1]]] + [filler() for _ in range(MAX_PAGES - 1)]
    read = await read_window(Pages(*pages), [("owner.place", PLACE)], now=NOW)  # type: ignore[arg-type]
    assert read.incomplete
    evaluator = await registered(leaf(PLACE))
    out = await evaluator.evaluate("c1", read.events, now=NOW)
    assert out.intent is not None and out.intent.reason == "fired:event"
