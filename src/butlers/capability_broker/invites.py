"""The attendees of a goal's calendar invite and their current answers (bu-5ii4gj.8.1 S1).

Three seams, all ids and closed enums, none model-visible:

* :func:`invite_record` builds the rows a committed ``calendar_create_event`` or
  ``calendar_update_event`` effect records, in the transaction that commits it. An attendee is its
  position in the list the lead passed (for labels) and a keyed ref (``core/invite_ref.py``); the
  owner's own entry and a room are never recorded, and with no key nothing is.
* :func:`insert_attendees` writes them once.
* :func:`apply_answers` folds the calendar domain's current reading of each attendee into
  ``switchboard.effect_echoes``, advancing the revision by one on each change and recording the
  closed value ``reset`` when an explicit answer is followed by a default (a move re-asks).

The producer is dark: nothing calls :func:`apply_answers` until the goal-event feed is live.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from butlers.core.invite_ref import MAX_ATTENDEES, InviteKey, is_resource_address

INVITE_CAPABILITIES = frozenset(
    {"calendar__calendar_create_event", "calendar__calendar_update_event"}
)
APPLIED = frozenset({"created", "updated"})
ANSWERS = frozenset({"accepted", "declined", "tentative", "cancelled"})
NEEDS_ACTION = "needs_action"
_EXPLICIT = ("accepted", "declined", "tentative")


@dataclass(frozen=True, slots=True)
class EchoSync:
    """The outcome of one echo read. ``unavailable`` is ``unknown`` to the evaluator, never false.

    ``unknown`` names the ``(effect_id, attendee_index)`` pairs the domain could not match (a ref
    written under another key version); ``dropped`` counts reply items the broker refused.
    """

    changed: int = 0
    unavailable: bool = False
    unknown: frozenset[tuple[UUID, int]] = frozenset()
    dropped: int = 0


@dataclass(frozen=True, slots=True)
class InviteRecord:
    """What one committed invite effect records: its event and its attendees by position."""

    event_ref: str
    calendar_ref: str
    key_version: str
    attendees: tuple[tuple[int, str], ...]  # (attendee_index, attendee_ref)


def invite_record(
    capability: str,
    args: dict[str, Any],
    value: object,
    key: InviteKey | None,
    skip: frozenset[int] = frozenset(),
) -> InviteRecord | None:
    """The record for a committed invite effect, or ``None`` when it records nothing.

    ``skip`` holds the positions that resolve to the owner, who is never a waitable attendee.
    """
    if capability not in INVITE_CAPABILITIES or key is None or not isinstance(value, dict):
        return None
    listed = args.get("attendees")
    if not isinstance(listed, list) or not listed:
        return None
    # Only a result the domain applied records anything: an update can answer ``deferred``, a
    # decline or an error that still carries an ``event_id``, none of which changed the event.
    if value.get("status") not in APPLIED:
        return None
    event = value.get("event")
    event_ref = event.get("event_id") if isinstance(event, dict) else None
    calendar_ref = value.get("calendar_id") or args.get("calendar_id")
    if not isinstance(event_ref, str) or not isinstance(calendar_ref, str):
        return None
    rows = tuple(
        (index, key.ref(email))
        for index, email in enumerate(listed[:MAX_ATTENDEES])
        if isinstance(email, str)
        and "@" in email
        and index not in skip
        and not is_resource_address(email)
    )
    return InviteRecord(event_ref, calendar_ref, key.version, rows) if rows else None


async def insert_attendees(
    connection: Any, goal_id: UUID, effect_id: UUID, record: InviteRecord
) -> None:
    for index, ref in record.attendees:
        await connection.execute(
            "INSERT INTO switchboard.effect_attendees (effect_id, goal_id, attendee_index,"
            " attendee_ref, key_version, event_ref, calendar_ref)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT DO NOTHING",
            effect_id,
            goal_id,
            index,
            ref,
            record.key_version,
            record.event_ref,
            record.calendar_ref,
        )


async def invite_targets(connection: Any, goal_id: UUID) -> list[Any]:
    """The goal's recorded attendees of committed invite effects, grouped by the reader."""
    return await connection.fetch(
        "SELECT a.effect_id, a.attendee_index, a.attendee_ref, a.key_version, a.event_ref,"
        " a.calendar_ref"
        " FROM switchboard.effect_attendees a JOIN switchboard.effects e"
        " ON e.goal_id = a.goal_id AND e.id = a.effect_id"
        " WHERE a.goal_id = $1 AND e.status = 'committed' ORDER BY a.effect_id, a.attendee_index",
        goal_id,
    )


def next_echo(stored: str | None, answer: str | None) -> str | None:
    """The value to store for a reading, or ``None`` to leave the stored echo alone.

    Nothing and ``needs_action`` with no prior answer produce no echo. An explicit answer, or
    ``cancelled``, replaces a different stored value. ``needs_action`` after an answered value
    becomes ``reset``, which no leaf accepts. A repeated reading changes nothing.
    """
    if answer is None:
        return None
    if answer == NEEDS_ACTION:
        return "reset" if stored in _EXPLICIT else None
    if answer not in ANSWERS or answer == stored:
        return None
    return answer


async def apply_answers(
    connection: Any, goal_id: UUID, readings: list[tuple[UUID, int, str | None, datetime | None]]
) -> int:
    """Fold ``(effect_id, attendee_index, answer, event_end)`` readings into the echo store.

    Returns the number of echoes that changed value; a changed event end alone is stored but is
    not a change.
    """
    changed = 0
    for effect_id, index, answer, end in readings:
        row = await connection.fetchrow(
            "SELECT response, revision, event_ends_at FROM switchboard.effect_echoes"
            " WHERE effect_id = $1 AND attendee_index = $2 FOR UPDATE",
            effect_id,
            index,
        )
        new = next_echo(None if row is None else row["response"], answer)
        if row is None:
            if new is None:
                continue
            await connection.execute(
                "INSERT INTO switchboard.effect_echoes (effect_id, attendee_index, goal_id,"
                " response, revision, event_ends_at) VALUES ($1, $2, $3, $4, 1, $5)"
                " ON CONFLICT DO NOTHING",
                effect_id,
                index,
                goal_id,
                new,
                end,
            )
            changed += 1
        elif new is not None:
            await connection.execute(
                "UPDATE switchboard.effect_echoes SET response = $3, revision = revision + 1,"
                " event_ends_at = COALESCE($4, event_ends_at), changed_at = clock_timestamp()"
                " WHERE effect_id = $1 AND attendee_index = $2",
                effect_id,
                index,
                new,
                end,
            )
            changed += 1
        elif end is not None and end != row["event_ends_at"]:
            await connection.execute(
                "UPDATE switchboard.effect_echoes SET event_ends_at = $3"
                " WHERE effect_id = $1 AND attendee_index = $2",
                effect_id,
                index,
                end,
            )
    return changed


async def owner_positions(connection: Any, args: dict[str, Any]) -> frozenset[int]:
    """Positions of the attendee list that resolve to the owner, by the broker's owner match."""
    from .recipients import _is_owner, live_owner

    listed = args.get("attendees")
    if not isinstance(listed, list):
        return frozenset()
    owner = await live_owner(connection)
    if owner is None:
        return frozenset()
    found: set[int] = set()
    for index, email in enumerate(listed[:MAX_ATTENDEES]):
        if isinstance(email, str) and await _is_owner(connection, email, owner, "email"):
            found.add(index)
    return frozenset(found)


def validate_echoes(
    echoes: object, recorded: dict[UUID, set[int]]
) -> tuple[list[tuple[UUID, int, str | None, datetime | None]], set[tuple[UUID, int]], int]:
    """Keep only well-formed answers about recorded attendees; nothing is coerced.

    Returns the readings, the ``unknown`` pairs and the number of dropped items. An item is
    dropped when its effect id is not one recorded for the goal, its index is not a recorded
    ``int``, or its value is outside the closed set (or nothing).
    """
    readings: list[tuple[UUID, int, str | None, datetime | None]] = []
    unknown: set[tuple[UUID, int]] = set()
    dropped = 0
    for echo in echoes if isinstance(echoes, list) else []:
        effect_id = getattr(echo, "effect_id", None)
        index = getattr(echo, "attendee_index", None)
        answer = getattr(echo, "response", None)
        end = getattr(echo, "event_end", None)
        try:
            effect = UUID(effect_id) if type(effect_id) is str else None
        except ValueError:
            effect = None
        if (
            effect is None
            or type(index) is not int
            or index not in recorded.get(effect, ())
            or not (end is None or (isinstance(end, datetime) and end.tzinfo is not None))
            or not (
                answer is None
                or (
                    isinstance(answer, str)
                    and (answer in ANSWERS or answer in (NEEDS_ACTION, "unknown"))
                )
            )
        ):
            dropped += 1
        elif answer == "unknown":
            unknown.add((effect, index))
        else:
            readings.append((effect, index, answer, end))
    return readings, unknown, dropped
