"""A Google edit to a butler-owned event is noticed, put back and receipted (bu-5ii4gj.10 G1).

The mirror push is idempotent on the task's own fingerprint: an unchanged task sends nothing, so
the push alone can neither notice nor undo a drag, a retitle or a delete made on Google. This
module holds the pieces the mirror pass uses to close that gap:

* :func:`find_divergence` compares the provider copy with the task's own terms (title, start, end,
  or the copy being gone or cancelled; free-text fields are not compared, Google normalises them);
* :func:`write_receipt` records one ``calendar_action_log`` row (``mirror_revert``) per distinct
  provider revision, so a replayed pass adds nothing;
* :func:`announce` proposes the one insight candidate through the Switchboard broker, never a
  direct notify, and :func:`announce_pending` retries one the broker did not take.

Restoring the butler's state is the ordinary push: the caller falls through to it. Nothing here
raises: a provider that cannot be read is an unknown copy, never a divergence.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from .errors import CalendarRequestError
from .models import CalendarEvent, EventStatus

logger = logging.getLogger(__name__)

MIRROR_REVERT_ACTION = "mirror_revert"
#: One provider read per task at most this often (the pass itself runs on every sync).
CHECK_INTERVAL = timedelta(minutes=10)
#: An occurrence that ended longer ago than this is no longer worth reading back.
PAST_GRACE = timedelta(days=1)
MAX_ANNOUNCE_ATTEMPTS = 5
#: A change this close to starting is announced on the timed lane, otherwise in the digest.
TIMED_WITHIN = timedelta(hours=2)
CANDIDATE_PRIORITY = 55
CANDIDATE_CATEGORY = "calendar_reminder"

_UNANNOUNCED_SQL = """
SELECT id, action_payload, action_result
FROM calendar_action_log
WHERE action_type = 'mirror_revert'
  AND COALESCE(action_result ->> 'announced', 'false') = 'false'
  AND COALESCE((action_result ->> 'attempts')::int, 0) < $1
ORDER BY created_at
LIMIT 20
"""


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def find_divergence(
    remote: CalendarEvent | None, *, title: str, start: datetime, end: datetime
) -> dict[str, Any] | None:
    """What differs between the provider copy and the task's terms, or ``None`` when nothing."""
    if remote is None or remote.status == EventStatus.cancelled:
        return {
            "reasons": ["deleted"],
            "seen": None,
            "revision": f"deleted:{remote.etag if remote is not None else ''}",
        }
    reasons: list[str] = []
    if remote.start_at != start or remote.end_at != end:
        reasons.append("moved")
    if (remote.title or "").strip() != title.strip():
        reasons.append("retitled")
    if not reasons:
        return None
    seen = {"title": remote.title, "start": _iso(remote.start_at), "end": _iso(remote.end_at)}
    revision = remote.etag or hashlib.sha256(json.dumps(seen).encode()).hexdigest()
    return {"reasons": reasons, "seen": seen, "revision": revision}


async def read_remote(
    provider: Any, calendar_id: str, event_id: str
) -> tuple[bool, CalendarEvent | None]:
    """``(known, event)``: a missing or gone copy is known to be gone; anything else is unknown."""
    try:
        return True, await provider.get_event(calendar_id=calendar_id, event_id=event_id)
    except CalendarRequestError as exc:
        if exc.status_code in (404, 410):
            return True, None
        logger.debug("mirror drift: provider copy unreadable (%s)", exc.status_code)
    except Exception:
        logger.debug("mirror drift: provider copy unreadable", exc_info=True)
    return False, None


async def write_receipt(
    pool: Any,
    *,
    task_id: Any,
    title: str,
    start: datetime,
    end: datetime,
    divergence: dict[str, Any],
) -> Any:
    """Record the revert once per provider revision; the new row id, or ``None`` on a replay."""
    key = f"mirror-revert:{task_id}:{divergence['revision']}"
    payload = {
        "task_id": str(task_id),
        "reasons": divergence["reasons"],
        "title": title,
        "start": _iso(start),
        "end": _iso(end),
        "seen": divergence["seen"],
    }
    return await pool.fetchval(
        "INSERT INTO calendar_action_log "
        "(idempotency_key, action_type, action_status, action_payload, "
        "action_result, applied_at) "
        "VALUES ($1, $2, 'applied', $3::jsonb, "
        '\'{"announced": false, "attempts": 0}\'::jsonb, now()) '
        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
        key,
        MIRROR_REVERT_ACTION,
        json.dumps(payload),
    )


def _line(payload: dict[str, Any], zone: Any = UTC) -> str:
    from butlers.jobs.meeting_card import inert_text

    title = inert_text(payload.get("title"), 80) or "your event"
    reasons = payload.get("reasons") or []
    if "deleted" in reasons:
        return f"{title} was deleted on Google. I put it back."
    start = datetime.fromisoformat(payload["start"]).astimezone(zone)
    if "moved" in reasons:
        return f"{title} was moved on Google. I put it back at {start:%a %d %b %H:%M %Z}."
    return f"{title} was renamed on Google. I put the name back."


async def announce(
    pool: Any, receipt_id: Any, payload: dict[str, Any], origin_butler: str, now: datetime
) -> str:
    """Propose the one candidate for a receipt. Returns the broker's status (or ``skipped``)."""
    try:
        broker = importlib.import_module("butlers.tools.switchboard.insight.broker")
    except Exception:
        logger.warning("mirror drift: insight broker unavailable", exc_info=True)
        return "skipped"
    from butlers.jobs.briefing import owner_briefing_zone

    zone = await owner_briefing_zone(pool)
    starts = datetime.fromisoformat(payload["start"])
    common: dict[str, Any] = {
        "origin_butler": origin_butler,
        "priority": CANDIDATE_PRIORITY,
        "category": CANDIDATE_CATEGORY,
        "dedup_key": f"{origin_butler}:mirror-revert:{receipt_id}",
        "message": _line(payload, zone),
        "premise": None,
        "now": now,
    }
    if now <= starts <= now + TIMED_WITHIN:
        result = await broker.propose_insight_candidate(
            pool,
            expires_at=starts + timedelta(minutes=30),
            lane="timed",
            deliver_after=now,
            **common,
        )
        if result.get("status") != "error":
            return str(result.get("status"))
    result = await broker.propose_insight_candidate(
        pool, expires_at=max(starts, now) + timedelta(days=1), **common
    )
    return str(result.get("status"))


async def mark_announced(pool: Any, receipt_id: Any, *, attempts: int, done: bool) -> None:
    await pool.execute(
        "UPDATE calendar_action_log SET action_result = "
        "jsonb_build_object('announced', $2::boolean, 'attempts', $3::int) WHERE id = $1",
        receipt_id,
        done,
        attempts,
    )


async def announce_pending(pool: Any, origin_butler: str, announcer: Any = None) -> None:
    """Announce every receipt the broker has not taken. Never raises; stops at the first outage."""
    try:
        rows = await pool.fetch(_UNANNOUNCED_SQL, MAX_ANNOUNCE_ATTEMPTS)
    except Exception:
        logger.warning("mirror drift: unannounced receipts unreadable", exc_info=True)
        return
    announcer = announcer or announce
    now = datetime.now(UTC)
    for row in rows:
        payload = row["action_payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        try:
            status = await announcer(pool, row["id"], payload, origin_butler, now)
            # A broker that answers error or skipped has refused it: not retried.
            done = status not in ("error", "skipped")
            await mark_announced(
                pool, row["id"], attempts=MAX_ANNOUNCE_ATTEMPTS if not done else 0, done=done
            )
        except Exception:
            logger.warning("mirror drift: announcement failed", exc_info=True)
            result = row["action_result"]
            if isinstance(result, str):
                result = json.loads(result)
            tried = int((result or {}).get("attempts") or 0)
            try:
                await mark_announced(pool, row["id"], attempts=tried + 1, done=False)
            except Exception:
                logger.warning("mirror drift: attempt not counted", exc_info=True)
            return
