"""Read perception transitions for ``transition`` leaves, without a floor (RFC 0038 S4; dark).

bu-dhloi1.305 PR5c, gate H3. ``public.perception_timeline`` rows carry ``created_at``, the
insert-time ``clock_timestamp()``, not a commit order: a transaction that inserted a row early
can commit after one that inserted later. A reader that remembered "everything up to the last
``created_at`` I saw" would drop that late commit for good. This reader remembers nothing:

* every call reads the whole real-time window, ``[now - REALTIME_HORIZON - skew, now + skew)``,
  by the row's own ``at``, so a row that commits after an earlier read is returned by the next
  one as long as the evaluator would still accept it (it ignores a transition older than the
  horizon, so a narrower memory can lose nothing it would have counted);
* the instance it feeds is registered with no replay floor and no cursor, so nothing in the
  evaluator drops an event for arriving behind a position, and a redelivered row is the same
  event (its id is the row id) that a latched leaf ignores;
* a page loop that cannot finish within ``MAX_PAGES`` pages, or a read that fails, never reads as
  "no transition": the leaf's stream is returned ``incomplete`` and the caller feeds it as an
  unmeasurable event, which makes the leaf unknown, not false.

The caller owns the connection and the role: perception history is readable only as
``perception_owner_reader``, and no runtime role holds it until the situation reads go live, so
this reader takes an already-switched ``PerceptionStore`` and never switches role itself.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from butlers.conditions.evaluate import FUTURE_EVENT_SKEW, REALTIME_HORIZON
from butlers.conditions.model import ConditionEvent
from butlers.conditions.transitions import source_for, transition_event
from butlers.core.goal_labels import Label
from butlers.perception.store import PerceptionStore

PAGE = 100
MAX_PAGES = 5
#: Slack on the early edge of the window so a row exactly at the horizon is still read.
WINDOW_SLACK = FUTURE_EVENT_SKEW

Stream = tuple[str, UUID | None]  # a transition leaf's (kind, subject)


@dataclass(frozen=True)
class TimelineRead:
    """The transition events of the real-time window, and the streams that could not be read."""

    events: list[ConditionEvent]
    incomplete: frozenset[Stream] = frozenset()


def unmeasurable_event(stream: Stream, now: datetime, after: int = 0) -> ConditionEvent:
    """A stream that could not be read, as an event that makes its leaf unknown, never false.

    It is positioned after ``now`` and after ``after`` (the highest position read), so no row of
    the same batch, whatever the database clock says, sorts behind it and sets the leaf false.
    """
    kind, subject = stream
    return ConditionEvent(
        id=str(
            uuid5(NAMESPACE_URL, f"butlers:timeline-unreadable:{kind}:{subject}:{now.isoformat()}")
        ),
        source=source_for(kind),
        position=max(int(now.timestamp() * 1_000_000), after + 1),
        at=now,
        tag="transition",
        data={"kind": kind, "subject": None if subject is None else str(subject)},
        measurable=False,
        label=Label.unknown(),
    )


async def read_window(
    store: PerceptionStore, streams: Iterable[Stream], *, now: datetime
) -> TimelineRead:
    """Every transition of each stream inside the real-time window, newest first, paged.

    A stream whose pages do not finish within ``MAX_PAGES`` is ``incomplete``. Its rows so far
    are returned, followed by an unmeasurable event positioned after all of them (even after a
    row the database clock stamped ahead of ``now``), so the leaf reads unknown, never false. A
    leaf that a returned row already latched true is not undone by it: the evaluator keeps a
    latched leaf (``evaluate._event_leaf``), and the wait fires on what was read. A failure of
    the read itself propagates to the caller, who reports the dependency and feeds every stream
    unmeasurable.
    """
    since = now - REALTIME_HORIZON - WINDOW_SLACK
    until = now + FUTURE_EVENT_SKEW
    events: dict[str, ConditionEvent] = {}
    incomplete: set[Stream] = set()
    for stream in sorted(set(streams), key=lambda s: (s[0], str(s[1]))):
        kind, subject = stream
        before: UUID | None = None
        for _ in range(MAX_PAGES):
            rows = await store.timeline(
                since=since,
                until=until,
                kind=kind,
                subject=subject,
                before=before,
                limit=PAGE,
            )
            if isinstance(rows, str):  # a connection without the jsonb codec
                rows = json.loads(rows)
            for row in rows:
                event = transition_event(row)
                if event is not None:
                    events[event.id] = event
            if len(rows) < PAGE:
                break
            before = UUID(str(rows[-1]["id"]))
        else:
            incomplete.add(stream)
    ordered = list(events.values())
    highest = max((event.position for event in ordered), default=0)
    ordered += [unmeasurable_event(stream, now, highest) for stream in sorted(incomplete, key=str)]
    return TimelineRead(ordered, frozenset(incomplete))
