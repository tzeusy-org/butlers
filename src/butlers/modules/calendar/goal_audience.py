"""The audience a goal's calendar update will reach, read at park time (RFC 0038 D13, bu-m1u7zy.24).

A calendar update notifies the event's existing attendees, its organizer and its rooms, none of
which the call's arguments name. The capability broker parks the call through the calendar
domain's pool, so this reads the domain's own projection (never the provider) and returns the
addresses the owner is told about and the party gate later accepts. An event the projection does
not hold yields an empty audience: only the parties the arguments name can then be reached, never
more (fail closed).
"""

from __future__ import annotations

import json
from typing import Any

# quarantine-exempt: reads the event's own recipients for the approval card, never invitation text.
_EVENT_SQL = (
    "-- quarantine-exempt: the event's own recipients, shown to the owner, never invitation text\n"
    "SELECT e.metadata FROM calendar_events e"
    " JOIN calendar_sources s ON s.id = e.source_id"
    " WHERE e.origin_ref = $1 AND ($2::text IS NULL OR s.calendar_id = $2)"
    " AND e.status <> 'cancelled'"
)
MAX_AUDIENCE = 200


def normalize_address(value: str) -> str:
    return value.strip().lower()


async def goal_event_audience(pool: Any, calendar_id: str | None, event_id: Any) -> list[str]:
    """Sorted, normalised addresses of every party an update to this event reaches."""
    if not isinstance(event_id, str) or not event_id:
        return []
    calendar = calendar_id if isinstance(calendar_id, str) and calendar_id else None
    found: set[str] = set()
    for row in await pool.fetch(_EVENT_SQL, event_id, calendar):
        metadata = row["metadata"]
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                continue
        if not isinstance(metadata, dict):
            continue
        organizer = metadata.get("organizer")
        if isinstance(organizer, str) and organizer.strip():
            found.add(normalize_address(organizer))
        for key in ("attendees", "attendee_status_provenance"):
            entries = metadata.get(key)
            for entry in entries if isinstance(entries, list) else []:
                email = entry.get("email") if isinstance(entry, dict) else None
                if isinstance(email, str) and email.strip():
                    found.add(normalize_address(email))
    return sorted(found)[:MAX_AUDIENCE]
