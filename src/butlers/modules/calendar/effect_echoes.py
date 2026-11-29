"""What the projection says about the attendees of a goal's own invite (bu-5ii4gj.8.1 S1).

The goal runner's feed asks the calendar domain, through the broker's ``Domains`` protocol, for the
current explicit response of each attendee of an invite a goal sent. This is the domain side: a
read over the calendar projection that returns ids and closed-enum values only.

An attendee is matched by the keyed ref the broker recorded when the effect committed
(:class:`butlers.core.invite_ref.InviteKey`), never by position, because the provider does not keep
attendee order stable; the address itself never leaves the projection. A ref written under another
key version reads ``unknown``, never silence. Only an **explicit** response is an answer: the
provider's default is reported as ``needs_action`` so the ledger can tell a reset from
silence. A projected event the owner deleted reports every attendee ``cancelled``. An event the
projection does not have yet reports nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from butlers.core.invite_ref import InviteKey

UNKNOWN = "unknown"
RESPONSES = frozenset({"accepted", "declined", "tentative"})
NEEDS_ACTION = "needs_action"
CANCELLED = "cancelled"

# quarantine-exempt: the event is one the goal's own invite created, never a provider invitation.
_EVENT_SQL = (
    "-- quarantine-exempt: the event a goal's own invite created, never a provider invitation\n"
    "SELECT e.status, e.metadata, e.ends_at FROM calendar_events e"
    " JOIN calendar_sources s ON s.id = e.source_id"
    " WHERE s.calendar_id = $1 AND e.origin_ref = $2"
    " ORDER BY (e.status = 'cancelled'), e.updated_at DESC LIMIT 1"
)


@dataclass(frozen=True, slots=True)
class InviteRead:
    """One goal effect to read: its event and the digests of the attendees it invited."""

    effect_id: str
    calendar_id: str
    event_ref: str
    attendees: tuple[tuple[int, str, str], ...]  # (attendee_index, attendee_ref, key_version)


@dataclass(frozen=True, slots=True)
class EchoRead:
    """The explicit response of one attendee, or nothing yet. ``response`` is closed-enum."""

    effect_id: str
    attendee_index: int
    response: str | None
    event_end: datetime | None = None


async def goal_effect_echoes(
    pool: Any, invites: Iterable[InviteRead], key: InviteKey
) -> list[EchoRead]:
    """The current explicit response of each named attendee of each named invite."""
    out: list[EchoRead] = []
    for invite in invites:
        row = await pool.fetchrow(_EVENT_SQL, invite.calendar_id, invite.event_ref)
        deleted = row is not None and row["status"] == "cancelled"
        answers = None if row is None or deleted else _answers_by_ref(key, row["metadata"])
        end = None if row is None else row["ends_at"]
        for index, ref, version in invite.attendees:
            if version != key.version:
                answer: str | None = UNKNOWN  # Written under another key: never silence.
            elif deleted:
                answer = CANCELLED
            elif answers is None:
                answer = None  # Not projected yet, or no attendee account to read.
            else:
                # An attendee whose ref is gone from a still-projected event was removed.
                answer = answers.get(ref, CANCELLED)
            out.append(EchoRead(invite.effect_id, index, answer, end))
    return out


def _answers_by_ref(key: InviteKey, metadata: Any) -> dict[str, str] | None:
    if isinstance(metadata, str):
        import json

        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    rows = metadata.get("attendee_status_provenance") if isinstance(metadata, dict) else None
    if not isinstance(rows, list):
        return None
    found: dict[str, str] = {}
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        email, status = entry.get("email"), entry.get("response_status")
        if not isinstance(email, str):
            continue
        explicit = entry.get("response_status_explicit") is True
        found[key.ref(email)] = status if explicit and status in RESPONSES else NEEDS_ACTION
    return found
