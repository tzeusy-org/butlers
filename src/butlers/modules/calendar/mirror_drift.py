"""A Google edit to a butler-owned event is noticed, put back and receipted (bu-5ii4gj.10 G1).

The mirror push is idempotent on the task's own fingerprint: an unchanged task sends nothing, so
the push alone can neither notice nor undo a drag, a retitle or a delete made on Google. This
module holds the pieces the mirror pass uses to close that gap:

* :func:`find_divergence` compares the provider copy with the task's own terms (title, start, end,
  or the copy being gone or cancelled; free-text fields are not compared, Google normalises them);
* :func:`write_receipt` records one ``calendar_action_log`` row (``mirror_revert``, ``pending``)
  per distinct provider revision and per occurrence, so a replayed pass adds nothing and a second
  delete after a restore is a second receipt;
* :func:`settle` turns pending receipts into ``applied`` once the push that restores the butler's
  state has succeeded, and only then is the one insight candidate proposed through the Switchboard
  broker (never a direct notify) by :func:`attempt`; :func:`announce_pending` retries one the
  broker did not take.

Restoring the butler's state is the ordinary push: the caller falls through to it, with
``status: confirmed`` when the owner deleted the event (Google keeps the id, and a PATCH without
a status leaves it cancelled). Nothing here raises: a provider that cannot be read is an unknown
copy, never a divergence.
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

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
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
WHERE action_type IN ('mirror_revert', 'owner_edit_adopted')
  AND action_status = 'applied'
  AND COALESCE(action_result ->> 'announced', 'false') = 'false'
  AND COALESCE((action_result ->> 'attempts')::int, 0) < $1
ORDER BY created_at
LIMIT 20
"""
_APPLIED_COUNT_SQL = (
    "SELECT count(*) FROM calendar_action_log WHERE action_type = 'mirror_revert' "
    "AND action_status = 'applied' AND action_payload ->> 'subject_id' = $1"
)
_SETTLE_SQL = (
    "UPDATE calendar_action_log SET action_status = 'applied', applied_at = now(), "
    "updated_at = now() WHERE action_type = 'mirror_revert' AND action_status = 'pending' "
    "AND action_payload ->> 'subject_id' = $1 RETURNING id, action_payload"
)


def _iso(value: datetime | None) -> str | None:
    return _seconds(value).isoformat() if value is not None else None


def iso_seconds(value: datetime) -> str:
    """The whole-second UTC form every receipt records, so states compare equal."""
    return _seconds(value).isoformat()


def _seconds(value: datetime) -> datetime:
    """A whole-second UTC instant: Google stores seconds, the task may carry microseconds."""
    return value.astimezone(UTC).replace(microsecond=0)


def find_divergence(
    remote: CalendarEvent | None, *, title: str, start: datetime, end: datetime
) -> dict[str, Any] | None:
    """What differs between the provider copy and the row's terms, or ``None`` when nothing.

    A cancelled event reads as ``None`` through the real provider, so ``remote is None`` is the
    deleted case; a status of ``cancelled`` is handled the same for a provider that returns it.
    """
    if remote is None or remote.status == EventStatus.cancelled:
        return {
            "reasons": ["deleted"],
            "seen": None,
            "revision": f"deleted:{remote.etag if remote is not None else ''}",
        }
    reasons: list[str] = []
    if _seconds(remote.start_at) != _seconds(start) or _seconds(remote.end_at) != _seconds(end):
        reasons.append("moved")
    if (remote.title or "").strip() != title.strip():
        reasons.append("retitled")
    if not reasons:
        return None
    seen = {"title": remote.title, "start": _iso(remote.start_at), "end": _iso(remote.end_at)}
    revision = remote.etag or hashlib.sha256(json.dumps(seen).encode()).hexdigest()
    return {"reasons": reasons, "seen": seen, "revision": revision}


def view_snapshot(title: str, start: datetime, end: datetime) -> str:
    """What the owner sees of an event (title, start, end), as last pushed, as a compact string."""
    return json.dumps([title.strip(), _iso(start), _iso(end)], separators=(",", ":"))


def readable_view(stored_view: str | None) -> bool:
    """Whether a stored view can be compared (a bare or older fingerprint carries none)."""
    try:
        title, start, end = json.loads(stored_view or "")
        datetime.fromisoformat(start)
        datetime.fromisoformat(end)
        return isinstance(title, str)
    except (ValueError, TypeError):
        return False


def find_edit(remote: CalendarEvent | None, *, stored_view: str | None) -> dict[str, Any] | None:
    """An edit on Google relative to what the last landed push sent, before the next push.

    Used when Butlers' own terms changed, so the provider copy legitimately differs from them:
    the copy is compared with the *view of the last push* (:func:`view_snapshot`) instead, which
    yields the same reasons as :func:`find_divergence`. A copy that is gone is always a
    divergence; without a readable stored view (a first pass) only deletion is detectable.
    """
    if remote is None or remote.status == EventStatus.cancelled:
        return find_divergence(remote, title="", start=_EPOCH, end=_EPOCH)
    try:
        title, start, end = json.loads(stored_view or "")
        return find_divergence(
            remote,
            title=str(title),
            start=datetime.fromisoformat(start),
            end=datetime.fromisoformat(end),
        )
    except (ValueError, TypeError):
        return None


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
    subject_id: Any,
    kind: str,
    title: str,
    start: datetime,
    end: datetime,
    divergence: dict[str, Any],
) -> Any:
    """Record the divergence as a pending receipt, once per revision and occurrence.

    The key carries how many receipts of this subject were already applied, so the same Google
    revision seen again before the restore lands adds nothing, while a new edit or a second
    delete after a restore is a new receipt. Returns the new row id, or ``None`` on a replay.
    """
    applied = int(await pool.fetchval(_APPLIED_COUNT_SQL, str(subject_id)) or 0)
    key = f"mirror-revert:{subject_id}:{applied}:{divergence['revision']}"
    payload = {
        "subject_id": str(subject_id),
        "kind": kind,
        "reasons": divergence["reasons"],
        "title": title,
        "start": _iso(start),
        "end": _iso(end),
        "seen": divergence["seen"],
    }
    return await pool.fetchval(
        "INSERT INTO calendar_action_log "
        "(idempotency_key, action_type, action_status, action_payload, action_result) "
        "VALUES ($1, $2, 'pending', $3::text::jsonb, "
        '\'{"announced": false, "attempts": 0}\'::jsonb) '
        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
        key,
        MIRROR_REVERT_ACTION,
        json.dumps(payload),
    )


async def settle(pool: Any, subject_id: Any) -> list[Any]:
    """Mark the subject's pending receipts applied; the rows (``id``, ``action_payload``)."""
    return list(await pool.fetch(_SETTLE_SQL, str(subject_id)))


def _line(payload: dict[str, Any], zone: Any = UTC) -> str:
    from butlers.jobs.meeting_card import inert_text

    title = inert_text(payload.get("title"), 80) or "your event"
    reasons = payload.get("reasons") or []
    if payload.get("adopted"):
        if "deleted" in reasons:
            return f"{title} was deleted on Google. I followed your change and cancelled it here."
        start = _seconds(datetime.fromisoformat(payload["start"])).astimezone(zone)
        return (
            f"{title} was moved on Google. I followed your change: now {start:%a %d %b %H:%M %Z}."
        )
    schedule_note = (
        " A task's schedule owns its time; change the schedule to move it."
        if payload.get("kind") == "task"
        else ""
    )
    if "deleted" in reasons:
        return f"{title} was deleted on Google. I put it back.{schedule_note}"
    if "edited" in reasons:  # receipts written by an earlier version
        return f"{title} was changed on Google. I put it back."
    start = _seconds(datetime.fromisoformat(payload["start"])).astimezone(zone)
    if "moved" in reasons:
        return (
            f"{title} was moved on Google. I put it back at {start:%a %d %b %H:%M %Z}."
            f"{schedule_note}"
        )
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
        "UPDATE calendar_action_log SET action_result = COALESCE(action_result, '{}'::jsonb) || "
        "jsonb_build_object('announced', $2::boolean, 'attempts', $3::int) WHERE id = $1",
        receipt_id,
        done,
        attempts,
    )


async def attempt(
    pool: Any,
    receipt_id: Any,
    payload: dict[str, Any],
    prior_attempts: int,
    origin_butler: str,
    now: datetime,
    announcer: Any = None,
) -> str:
    """One try to announce a receipt; records the outcome and never raises.

    Taken by the broker: done. The broker's validation ``error`` is terminal (the line is refused,
    so no retry). ``skipped`` (an outage or an import failure) and an exception are transient: one
    more attempt is counted and the sweep tries again, up to ``MAX_ANNOUNCE_ATTEMPTS``.
    """
    announcer = announcer or announce
    try:
        status = str(await announcer(pool, receipt_id, payload, origin_butler, now))
    except Exception:
        logger.warning("mirror drift: announcement failed", exc_info=True)
        status = "skipped"
    try:
        if status == "error":
            await mark_announced(pool, receipt_id, attempts=MAX_ANNOUNCE_ATTEMPTS, done=False)
        elif status == "skipped":
            await mark_announced(pool, receipt_id, attempts=prior_attempts + 1, done=False)
        else:
            await mark_announced(pool, receipt_id, attempts=prior_attempts, done=True)
    except Exception:
        logger.warning("mirror drift: announcement outcome not recorded", exc_info=True)
    return status


async def announce_pending(pool: Any, origin_butler: str, announcer: Any = None) -> None:
    """Retry every applied receipt the broker has not taken. Never raises.

    One receipt that keeps failing counts its attempts and never blocks the ones after it.
    """
    try:
        rows = await pool.fetch(_UNANNOUNCED_SQL, MAX_ANNOUNCE_ATTEMPTS)
    except Exception:
        logger.warning("mirror drift: unannounced receipts unreadable", exc_info=True)
        return
    now = datetime.now(UTC)
    for row in rows:
        payload = row["action_payload"]
        result = row["action_result"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if isinstance(result, str):
            result = json.loads(result)
        tried = int((result or {}).get("attempts") or 0)
        await attempt(pool, row["id"], payload, tried, origin_butler, now, announcer)
