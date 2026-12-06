"""The audience a goal's calendar update will reach, read at park time (RFC 0038 D13, bu-m1u7zy.24).

A calendar update notifies the event's existing attendees, its organizer and its rooms, none of
which the call's arguments name. The capability broker parks the call through the calendar
domain's pool, so this reads the domain's own projection (never the provider) and returns what
the owner is told about and the party gate later accepts. The owner sees every address recorded
here, so what is recorded is bounded and validated: a malformed address makes the whole audience
``UNREAD`` (never a shortened list), and an event with more parties than fit on an approval
card records no list.

The result is one of
- a sorted list of normalised addresses (possibly empty: nobody beyond the named parties),
- ``UNREAD``: the projection could not say (no such event, several calendars match, a failed
  read), or
- ``TOO_MANY``: more parties than can be listed.
The two markers authorise nothing: only the parties the arguments name can then be reached.
"""

from __future__ import annotations

import json
import re
from typing import Any

# quarantine-exempt: reads the event's own recipients for the approval card, never invitation text.
_EVENT_SQL = (
    "-- quarantine-exempt: the event's own recipients, shown to the owner, never invitation text\n"
    "SELECT e.source_id, e.metadata FROM calendar_events e"
    " JOIN calendar_sources s ON s.id = e.source_id"
    " WHERE e.origin_ref = $1 AND ($2::text IS NULL OR s.calendar_id = $2)"
    " AND e.status <> 'cancelled'"
)
# The longest list an approval card renders in full (the Telegram card budget is 3500 units).
MAX_AUDIENCE = 25
MAX_ADDRESS_CHARS = 80
UNREAD: dict[str, str] = {"unavailable": "unread"}
TOO_MANY: dict[str, str] = {"unavailable": "too_many"}
_ADDRESS = re.compile(r"[^\s@<>,;\"'`\\]{1,64}@[^\s@<>,;\"'`\\]{1,255}")


def normalize_address(value: str) -> str:
    return value.strip().lower()


def valid_address(value: str) -> bool:
    return len(value) <= MAX_ADDRESS_CHARS and _ADDRESS.fullmatch(value) is not None


def _addresses(metadata: Any) -> tuple[set[str], bool]:
    """The valid addresses of one event row, and whether any named address was unusable."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return set(), False
    if not isinstance(metadata, dict):
        return set(), False
    found: list[Any] = [metadata.get("organizer")]
    for key in ("attendees", "attendee_status_provenance"):
        entries = metadata.get(key)
        for entry in entries if isinstance(entries, list) else []:
            found.append(entry.get("email") if isinstance(entry, dict) else None)
    named = [normalize_address(item) for item in found if isinstance(item, str) and item.strip()]
    valid = {item for item in named if valid_address(item)}
    return valid, len(valid) != len(set(named))


async def goal_event_audience(
    pool: Any, calendar_id: str | None, event_id: Any
) -> list[str] | dict[str, str]:
    """Every party an update to this event reaches, or the marker saying why none is recorded."""
    if not isinstance(event_id, str) or not event_id:
        return dict(UNREAD)
    calendar = calendar_id if isinstance(calendar_id, str) and calendar_id.strip() else None
    rows = await pool.fetch(_EVENT_SQL, event_id, calendar.strip() if calendar else None)
    # An event on one calendar only: another source's event with the same reference is a
    # different event, so an ambiguous match (or none) records nothing.
    if not rows or len({row["source_id"] for row in rows}) != 1:
        return dict(UNREAD)
    found: set[str] = set()
    for row in rows:
        valid, dropped = _addresses(row["metadata"])
        if dropped:  # A shortened list would show the owner a false count.
            return dict(UNREAD)
        found |= valid
    if len(found) > MAX_AUDIENCE:
        return dict(TOO_MANY)
    return sorted(found)
