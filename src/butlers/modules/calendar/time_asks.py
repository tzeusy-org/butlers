"""Time-ask ledger operations: preview, offer, withdraw, release (bu-5ii4gj.8 S1).

Deterministic and model-free. The dashboard reaches these through owner-only tools; the S2 job
reuses :func:`release_holds`. Every state change is a compare-and-set on the ask's ``version`` and
appends a receipt. A hold lives on the Butlers subcalendar only, is tentative and opaque, has no
attendee, and carries a server-composed title with the owner-verified entity name and nothing a
counterparty wrote.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from butlers.core.entity_posture import fetch_entity_posture

from .conflicts import _parse_slot_constraints, offer_slots
from .constants import BUTLER_GENERATED_PRIVATE_KEY
from .errors import CalendarAuthError, CalendarRequestError
from .invitation_guard import pool_of
from .models import CalendarEventCreate, EventStatus

if TYPE_CHECKING:
    from . import CalendarModule

logger = logging.getLogger(__name__)

DURATIONS = (15, 20, 30, 45, 60, 90, 120)
MODES = ("call", "in_person", "unspecified")
OPEN_STATES = ("draft", "offered", "picked", "countered")
RELEASING_STATES = {
    "declined": "declined",
    "withdrawn": "withdrawn",
    "booked": "booked",
    "booked_elsewhere": "booked_elsewhere",
    "expired": "expired",
}
MAX_WINDOW = timedelta(days=30)
#: How many candidate slots the picker may choose from: enough tiles for a 30-day window.
CANDIDATE_LIMIT = 600
#: Offered slots start on this boundary with whole seconds, so a time read back from the provider
#: (whole seconds) equals the time the ledger holds, and the copy text reads cleanly.
SLOT_ALIGNMENT_MINUTES = 15
HOLD_PRIVATE_ASK = "butlers_time_ask"
HOLD_PRIVATE_SLOT = "butlers_time_ask_slot"
#: The hold's original start and end, so a projected copy tells an untouched hold from a moved one
#: without reading the ledger (ids and timestamps only).
HOLD_PRIVATE_START = "butlers_time_ask_start"
HOLD_PRIVATE_END = "butlers_time_ask_end"
HOLD_ACTION = "time_ask_hold"

ONE_SLOT_TEMPLATE = "Hi {first_name}, I could do {duration} on {slot_1}. Does that work for you?"
DEFAULT_TEMPLATE = "Hi {first_name}, I could do {duration} on {slots}. Let me know which suits you."


def hold_title(display_name: str, slot_no: int, total: int) -> str:
    return f"Held · {display_name} ({slot_no}/{total})"


def _duration_words(minutes: int) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return "1 hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} minutes"


def _slot_words(slot: dict[str, str]) -> str:
    start = datetime.fromisoformat(slot["start_at"]).astimezone(ZoneInfo(slot["timezone"]))
    return f"{start.strftime('%a')} {start.day} {start.strftime('%b, %H:%M %Z')}"


def render_offer_text(first_name: str, slots: list[dict[str, str]], duration_minutes: int) -> str:
    """The copy text, rendered from typed slots only: no model text, no counterparty text."""
    words = [_slot_words(slot) for slot in slots]
    if len(words) == 1:
        return ONE_SLOT_TEMPLATE.format(
            first_name=first_name, duration=_duration_words(duration_minutes), slot_1=words[0]
        )
    joined = words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]
    return DEFAULT_TEMPLATE.format(
        first_name=first_name, duration=_duration_words(duration_minutes), slots=joined
    )


def _refused(reason: str, **extra: Any) -> dict[str, Any]:
    return {"status": "refused", "reason": reason, **extra}


def _slot_payload(row: Any) -> dict[str, Any]:
    return {
        "slot_no": row["slot_no"],
        "start_at": row["start_at"].isoformat(),
        "end_at": row["end_at"].isoformat(),
        "timezone": row["timezone"],
        "hold_state": row["hold_state"],
        "lost_reason": row["lost_reason"],
    }


async def _entity(pool: Any, entity_id: uuid.UUID) -> tuple[str, str] | None:
    row = await pool.fetchrow("SELECT canonical_name FROM public.entities WHERE id = $1", entity_id)
    if row is None or not (row["canonical_name"] or "").strip():
        return None
    name = row["canonical_name"].strip()
    return name, name.split()[0]


def _bucket(candidates: list[tuple[datetime, datetime]]) -> str:
    material = ",".join(f"{s.isoformat()}/{e.isoformat()}" for s, e in sorted(candidates))
    return hashlib.sha256(material.encode()).hexdigest()


async def _compute_offer(
    module: CalendarModule,
    *,
    duration_minutes: int,
    window_start: datetime,
    window_end: datetime,
    constraints: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Free/busy to a spread offer. ``available=False`` when free/busy cannot be read."""
    found = await module._find_free_slots(
        duration_minutes=duration_minutes,
        search_start=max(window_start, now),
        search_end=window_end,
        constraints=constraints or None,
        limit=CANDIDATE_LIMIT,
        align_minutes=SLOT_ALIGNMENT_MINUTES,
    )
    if found.get("status") == "error":
        return {"available": False, "slots": [], "slot_set_digest": None}
    candidates = [
        (datetime.fromisoformat(s["start_at"]), datetime.fromisoformat(s["end_at"]))
        for s in found["slots"]
    ]
    config = module._require_config()
    offer = offer_slots(
        candidates,
        now=now,
        min_notice=timedelta(hours=config.time_asks.min_notice_hours),
        display_timezone=config.timezone,
        bucket=_bucket(candidates),
    )
    return {
        "available": True,
        "slots": offer.slots,
        "slot_set_digest": offer.slot_set_digest,
        "candidates": found["slots"],
    }


async def _receipt(
    conn: Any,
    ask_id: uuid.UUID,
    kind: str,
    *,
    from_state: str | None,
    to_state: str | None,
    actor: str,
    revision: int | None,
) -> None:
    await conn.execute(
        "INSERT INTO calendar_time_ask_events (ask_id, kind, from_state, to_state, actor,"
        " offer_revision) VALUES ($1, $2, $3, $4, $5, $6)",
        ask_id,
        kind,
        from_state,
        to_state,
        actor,
        revision,
    )


async def _cas_state(
    conn: Any,
    ask: Any,
    new_state: str,
    *,
    actor: str,
    kind: str,
    extra_sql: str = "",
    extra_args: tuple[Any, ...] = (),
) -> int | None:
    """Move an ask to ``new_state`` iff its version is unchanged. Returns the new version."""
    row = await conn.fetchrow(
        f"UPDATE calendar_time_asks SET state = $3, version = version + 1, updated_at = now()"
        f"{extra_sql} WHERE id = $1 AND version = $2 RETURNING version",
        ask["id"],
        ask["version"],
        new_state,
        *extra_args,
    )
    if row is None:
        return None
    await _receipt(
        conn,
        ask["id"],
        kind,
        from_state=ask["state"],
        to_state=new_state,
        actor=actor,
        revision=ask["offer_revision"],
    )
    return row["version"]


async def _open_asks(pool: Any, now: datetime, draft_hours: int) -> list[Any]:
    """Open asks; a draft older than its lifetime no longer counts, even before the sweep."""
    return await pool.fetch(
        "SELECT id, state, created_at FROM calendar_time_asks"
        " WHERE state = ANY($1::text[])"
        " AND NOT (state = 'draft' AND created_at <= $2::timestamptz - make_interval(hours => $3))"
        " ORDER BY created_at ASC, id ASC",
        list(OPEN_STATES),
        now,
        draft_hours,
    )


async def preview(
    module: CalendarModule,
    *,
    counterparty_entity_id: uuid.UUID,
    duration_minutes: int,
    window_start: datetime,
    window_end: datetime,
    mode: str = "unspecified",
    constraints: dict[str, Any] | None = None,
    ask_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Open (or refresh) a draft ask and return three spread slots plus the copy text."""
    now = now or datetime.now(UTC)
    if duration_minutes not in DURATIONS:
        return _refused("bad_duration")
    if mode not in MODES:
        return _refused("bad_mode")
    if window_start.tzinfo is None or window_end.tzinfo is None:
        return _refused("window_not_timezone_aware")
    if window_end <= window_start or window_end - window_start > MAX_WINDOW:
        return _refused("bad_window")
    try:
        part_of_day, avoid = _parse_slot_constraints(constraints)
    except ValueError:
        return _refused("bad_constraints")
    clean: dict[str, Any] = {}
    if part_of_day:
        clean["part_of_day"] = part_of_day
    if avoid:
        clean["avoid_weekdays"] = sorted(avoid)

    pool = pool_of(module)
    posture = await fetch_entity_posture(pool, counterparty_entity_id)
    entity = await _entity(pool, counterparty_entity_id)
    if posture is None or entity is None:
        return _refused("unresolved_counterparty")
    if posture in ("no_contact", "deceased"):
        return _refused(posture)

    if ask_id is not None:
        current = await pool.fetchrow(
            "SELECT counterparty_entity_id FROM calendar_time_asks WHERE id = $1", ask_id
        )
        if current is not None and current["counterparty_entity_id"] != counterparty_entity_id:
            return _refused("counterparty_changed")
    open_rows = await _open_asks(pool, now, module._require_config().time_asks.hold_hours)
    if ask_id is None and len(open_rows) >= module._require_config().time_asks.open_cap:
        return _refused(
            "open_cap",
            oldest_open=[str(r["id"]) for r in open_rows[:3]],
        )

    computed = await _compute_offer(
        module,
        duration_minutes=duration_minutes,
        window_start=window_start,
        window_end=window_end,
        constraints=clean,
        now=now,
    )
    if not computed["available"]:
        return {"status": "ok", "available": False, "slots": [], "ask_id": None}

    import json

    async with pool.acquire() as conn, conn.transaction():
        if ask_id is None:
            row = await conn.fetchrow(
                "INSERT INTO calendar_time_asks (origin, channel, counterparty_entity_id,"
                " duration_minutes, window_start, window_end, mode, constraints, state,"
                " slot_set_digest) VALUES ('owner_dashboard', 'other', $1, $2, $3, $4, $5,"
                " ($6::text)::jsonb, 'draft', $7) RETURNING id, version",
                counterparty_entity_id,
                duration_minutes,
                window_start,
                window_end,
                mode,
                json.dumps(clean),
                computed["slot_set_digest"],
            )
            await _receipt(
                conn,
                row["id"],
                "opened",
                from_state=None,
                to_state="draft",
                actor="owner",
                revision=0,
            )
        else:
            row = await conn.fetchrow(
                "UPDATE calendar_time_asks SET duration_minutes = $2, window_start = $3,"
                " window_end = $4, mode = $5, constraints = ($6::text)::jsonb,"
                " slot_set_digest = $7, version = version + 1, updated_at = now()"
                " WHERE id = $1 AND state = 'draft' RETURNING id, version",
                ask_id,
                duration_minutes,
                window_start,
                window_end,
                mode,
                json.dumps(clean),
                computed["slot_set_digest"],
            )
            if row is None:
                return _refused("not_a_draft")
    return {
        "status": "ok",
        "available": True,
        "ask_id": str(row["id"]),
        "version": row["version"],
        "slots": computed["slots"],
        "slot_set_digest": computed["slot_set_digest"],
        "copy_text": (
            render_offer_text(entity[1], computed["slots"], duration_minutes)
            if computed["slots"]
            else None
        ),
    }


def slot_key(ask_id: Any, revision: int, slot_no: int) -> str:
    """The private slot key a hold carries, ids only: the lookup key for adopt-before-create."""
    return f"{ask_id}:{revision}:{slot_no}"


async def _adopt(module: CalendarModule, calendar_id: str, slot: Any, key: str) -> str | None:
    """The event already on the calendar for this slot key, if any. Raises if the lookup fails."""
    events = await module._require_provider().list_events(
        calendar_id=calendar_id,
        start_at=_whole_seconds(slot["start_at"]),
        end_at=slot["end_at"],
        limit=50,
    )
    for event in events:
        if event.time_ask_slot == key:
            return event.event_id
    return None


async def _place_hold(
    module: CalendarModule, ask: Any, slot: Any, display_name: str, calendar_id: str, total: int
) -> tuple[str, str | None]:
    """Create one hold. Returns ``(hold_state, provider_event_id)``.

    Idempotent three ways: an applied record under the module's mutation idempotency key is
    reused; otherwise the calendar is searched for an event with this slot key and a match is
    adopted; only then is one created. A create whose outcome is unknown (a timeout or 5xx, after
    which the provider may have created the event) returns ``unknown`` so the retry adopts it; a
    lookup that fails creates nothing. Nothing is passed to the provider as an event id.
    """
    request_id = f"{ask['id']}:{slot['offer_revision']}:{slot['slot_no']}"
    key = module._mutation_idempotency_key(HOLD_ACTION, request_id)
    recorded = await module._load_projection_action(key)
    if recorded is not None and recorded[0] == "applied" and recorded[1]:
        recorded_id = recorded[1].get("provider_event_id")
        if recorded_id:
            return "placed", str(recorded_id)
    slot_marker = slot_key(ask["id"], slot["offer_revision"], slot["slot_no"])
    try:
        event_id = await _adopt(module, calendar_id, slot, slot_marker)
    except Exception:  # noqa: BLE001 - any failed lookup: create nothing, retry later
        logger.warning("time-ask hold lookup failed", exc_info=True)
        return "unknown", None
    if event_id is None:
        payload = CalendarEventCreate(
            title=hold_title(display_name, slot["slot_no"], total),
            start_at=slot["start_at"],
            end_at=slot["end_at"],
            timezone=slot["timezone"],
            status=EventStatus.tentative,
            private_metadata={
                BUTLER_GENERATED_PRIVATE_KEY: "true",
                HOLD_PRIVATE_ASK: str(ask["id"]),
                HOLD_PRIVATE_SLOT: slot_marker,
                HOLD_PRIVATE_START: _whole_seconds(slot["start_at"]).astimezone(UTC).isoformat(),
                HOLD_PRIVATE_END: _whole_seconds(slot["end_at"]).astimezone(UTC).isoformat(),
            },
        )
        try:
            created = await module._require_provider().create_event(
                calendar_id=calendar_id, payload=payload
            )
        except CalendarRequestError as exc:
            logger.warning("time-ask hold create failed (%s)", exc.status_code)
            return ("unknown" if exc.status_code >= 500 else "failed"), None
        except CalendarAuthError:
            logger.warning("time-ask hold create refused by the provider", exc_info=True)
            return "failed", None
        except Exception:  # noqa: BLE001 - a timeout or transport error: the outcome is unknown
            logger.warning("time-ask hold create outcome unknown", exc_info=True)
            return "unknown", None
        event_id = created.event_id
    await module._finalize_workspace_mutation(
        idempotency_key=key,
        action_type=HOLD_ACTION,
        request_id=request_id,
        action_status="applied",
        action_payload={"ask_id": str(ask["id"]), "slot_no": slot["slot_no"]},
        action_result={"provider_event_id": event_id, "calendar_id": calendar_id},
    )
    return "placed", event_id


async def _recheck_unplaced(
    module: CalendarModule, ask: Any, existing: Any, now: datetime
) -> dict[str, Any] | None:
    """On a retry, confirm every unplaced slot is still free; never place recorded slots blindly.

    Returns ``None`` when the retry may go on, else the answer to give: ``available=False`` when
    free/busy cannot be read, or ``stale`` with the new slots when an unplaced slot is taken. The
    ask's own placed holds are not compared, because they make their own slots busy.
    """
    unplaced = [r for r in existing if r["hold_state"] != "placed"]
    calendar_id = module._resolve_role_calendar_id("butlers")
    still_open = []
    for row in unplaced:
        try:
            adoptable = calendar_id and await _adopt(
                module, calendar_id, row, slot_key(ask["id"], row["offer_revision"], row["slot_no"])
            )
        except Exception:  # noqa: BLE001 - the placing loop marks the slot unknown
            return None
        if not adoptable:  # an event the provider already made is adopted, not rechecked
            still_open.append(row)
    unplaced = still_open
    if not unplaced:
        return None
    computed = await _compute_offer(
        module,
        duration_minutes=ask["duration_minutes"],
        window_start=ask["window_start"],
        window_end=ask["window_end"],
        constraints=_as_dict(ask["constraints"]),
        now=now,
    )
    if not computed["available"]:
        return {"status": "ok", "available": False, "slots": []}
    free = {
        (datetime.fromisoformat(c["start_at"]), datetime.fromisoformat(c["end_at"]))
        for c in computed["candidates"]
    }
    if all((r["start_at"], r["end_at"]) in free for r in unplaced):
        return None
    return {
        "status": "stale",
        "available": True,
        "slots": computed["slots"],
        "slot_set_digest": computed["slot_set_digest"],
        "version": ask["version"],
    }


async def _offer_locked(
    module: CalendarModule,
    *,
    ask_id: uuid.UUID,
    slot_set_digest: str,
    version: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Place the holds for a previewed draft and mark it offered (copy delivery only)."""
    now = now or datetime.now(UTC)
    pool = pool_of(module)
    ask = await pool.fetchrow("SELECT * FROM calendar_time_asks WHERE id = $1", ask_id)
    if ask is None:
        return _refused("not_found")
    entity = await _entity(pool, ask["counterparty_entity_id"])
    if entity is None:
        return _refused("unresolved_counterparty")
    posture = await fetch_entity_posture(pool, ask["counterparty_entity_id"])
    if posture in ("no_contact", "deceased"):
        return _refused(posture)

    existing = await pool.fetch(
        "SELECT * FROM calendar_time_ask_slots WHERE ask_id = $1 AND offer_revision = $2"
        " ORDER BY slot_no",
        ask_id,
        ask["offer_revision"],
    )
    resuming = ask["state"] == "draft" and ask["offer_revision"] > 0 and bool(existing)
    if ask["state"] == "offered" and ask["slot_set_digest"] == slot_set_digest:
        return await _offer_result(ask, existing, entity[1])  # a replayed tap
    if ask["state"] not in ("draft",):
        return _refused("not_a_draft")
    if ask["version"] != version:
        return _refused("version_conflict")

    if resuming and ask["slot_set_digest"] == slot_set_digest:
        unplaced_count = sum(1 for r in existing if r["hold_state"] != "placed")
        cap = module._require_config().time_asks.hold_cap
        placed_now = await pool.fetchval(
            "SELECT count(*) FROM calendar_time_ask_slots WHERE hold_state = 'placed'"
        )
        if placed_now + unplaced_count > cap:
            return _refused("hold_cap")
        recheck = await _recheck_unplaced(module, ask, existing, now)
        if recheck is not None:
            return recheck
        slots = existing
        revision = ask["offer_revision"]
    else:
        computed = await _compute_offer(
            module,
            duration_minutes=ask["duration_minutes"],
            window_start=ask["window_start"],
            window_end=ask["window_end"],
            constraints=_as_dict(ask["constraints"]),
            now=now,
        )
        if not computed["available"]:
            return {"status": "ok", "available": False, "slots": []}
        if not computed["slots"]:
            return _refused("no_slots")
        if computed["slot_set_digest"] != slot_set_digest:
            return {
                "status": "stale",
                "available": True,
                "slots": computed["slots"],
                "slot_set_digest": computed["slot_set_digest"],
                "version": ask["version"],
            }
        cap = module._require_config().time_asks.hold_cap
        placed = await pool.fetchval(
            "SELECT count(*) FROM calendar_time_ask_slots WHERE hold_state = 'placed'"
        )
        if placed + len(computed["slots"]) > cap:
            return _refused("hold_cap")
        revision = ask["offer_revision"] + 1
        hours = module._require_config().time_asks.hold_hours
        async with pool.acquire() as conn, conn.transaction():
            moved = await conn.fetchrow(
                "UPDATE calendar_time_asks SET offer_revision = $3, slot_set_digest = $4,"
                " hold_expires_at = $5, version = version + 1, updated_at = now()"
                " WHERE id = $1 AND version = $2 RETURNING version",
                ask_id,
                ask["version"],
                revision,
                computed["slot_set_digest"],
                now + timedelta(hours=hours),
            )
            if moved is None:
                return _refused("version_conflict")
            for number, slot in enumerate(computed["slots"], start=1):
                await conn.execute(
                    "INSERT INTO calendar_time_ask_slots (ask_id, offer_revision, slot_no,"
                    " start_at, end_at, timezone) VALUES ($1, $2, $3, $4, $5, $6)",
                    ask_id,
                    revision,
                    number,
                    datetime.fromisoformat(slot["start_at"]),
                    datetime.fromisoformat(slot["end_at"]),
                    slot["timezone"],
                )
        ask = await pool.fetchrow("SELECT * FROM calendar_time_asks WHERE id = $1", ask_id)
        slots = await pool.fetch(
            "SELECT * FROM calendar_time_ask_slots WHERE ask_id = $1 AND offer_revision = $2"
            " ORDER BY slot_no",
            ask_id,
            revision,
        )

    calendar_id = module._resolve_role_calendar_id("butlers")
    if not calendar_id:
        return _refused("no_butlers_calendar")
    for slot in slots:
        if slot["hold_state"] == "placed":
            continue
        state, event_id = await _place_hold(module, ask, slot, entity[0], calendar_id, len(slots))
        await pool.execute(
            "UPDATE calendar_time_ask_slots SET hold_state = $4, hold_calendar_id = $5,"
            " hold_provider_event_id = $6, updated_at = now()"
            " WHERE ask_id = $1 AND offer_revision = $2 AND slot_no = $3",
            ask_id,
            slot["offer_revision"],
            slot["slot_no"],
            state,
            calendar_id if state == "placed" else None,
            event_id,
        )
    slots = await pool.fetch(
        "SELECT * FROM calendar_time_ask_slots WHERE ask_id = $1 AND offer_revision = $2"
        " ORDER BY slot_no",
        ask_id,
        revision,
    )
    ask = await pool.fetchrow("SELECT * FROM calendar_time_asks WHERE id = $1", ask_id)
    if any(s["hold_state"] != "placed" for s in slots):
        # Nothing is offered until every hold exists; a retry places only the missing ones.
        return {
            "status": "draft",
            "reason": "hold_failed",
            "ask_id": str(ask_id),
            "version": ask["version"],
            "slot_set_digest": ask["slot_set_digest"],
            "slots": [_slot_payload(s) for s in slots],
        }
    async with pool.acquire() as conn, conn.transaction():
        new_version = await _cas_state(conn, ask, "offered", actor="owner", kind="offered")
    if new_version is None:
        return _refused("version_conflict")
    ask = await pool.fetchrow("SELECT * FROM calendar_time_asks WHERE id = $1", ask_id)
    return await _offer_result(ask, slots, entity[1])


async def offer(
    module: CalendarModule,
    *,
    ask_id: uuid.UUID,
    slot_set_digest: str,
    version: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Place the holds for a previewed draft and mark it offered (copy delivery only).

    Placement is serialized per ask by a session advisory lock on a dedicated connection, so two
    concurrent offers of one ask cannot both place holds: the second is refused ``in_progress``.
    """
    pool = pool_of(module)
    async with pool.acquire() as conn:
        locked = await conn.fetchval(
            "SELECT pg_try_advisory_lock(hashtextextended($1::text, 0))", f"time_ask:{ask_id}"
        )
        if not locked:
            return _refused("in_progress")
        try:
            return await _offer_locked(
                module, ask_id=ask_id, slot_set_digest=slot_set_digest, version=version, now=now
            )
        finally:
            await conn.execute(
                "SELECT pg_advisory_unlock(hashtextextended($1::text, 0))", f"time_ask:{ask_id}"
            )


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        import json

        value = json.loads(value)
    return dict(value or {})


async def _offer_result(ask: Any, slots: Any, first_name: str) -> dict[str, Any]:
    payload = [
        {
            "start_at": s["start_at"].isoformat(),
            "end_at": s["end_at"].isoformat(),
            "timezone": s["timezone"],
        }
        for s in slots
    ]
    return {
        "status": "ok",
        "available": True,
        "ask_id": str(ask["id"]),
        "state": ask["state"],
        "version": ask["version"],
        "offer_revision": ask["offer_revision"],
        "hold_expires_at": ask["hold_expires_at"].isoformat() if ask["hold_expires_at"] else None,
        "slot_set_digest": ask["slot_set_digest"],
        "slots": [_slot_payload(s) for s in slots],
        "copy_text": render_offer_text(first_name, payload, ask["duration_minutes"]),
    }


def _whole_seconds(moment: datetime) -> datetime:
    """Providers read times back at whole seconds; compare and stamp at that precision."""
    return moment.replace(microsecond=0)


def _is_untouched_hold(event: Any, slot: Any, total: int) -> bool:
    """True while the provider event is still exactly the hold we placed: tentative, nobody
    invited, the slot's own start and end, and the server-composed title for this slot."""
    return (
        event.status == EventStatus.tentative
        and not event.attendees
        and _whole_seconds(event.start_at) == _whole_seconds(slot["start_at"])
        and _whole_seconds(event.end_at) == _whole_seconds(slot["end_at"])
        and event.title.startswith("Held \u00b7 ")
        and event.title.endswith(f"({slot['slot_no']}/{total})")
    )


async def delete_hold_if_untouched(
    module: CalendarModule, pool: Any, slot: Any, *, final_state: str = "released"
) -> str:
    """Delete a placed hold only when the owner has not touched it.

    Reads the event first. Gone (absent or cancelled) counts as ``released``; a touched event
    (an attendee added, moved, retitled or confirmed) is the owner's now, is left alone and the
    slot becomes ``converted``. Returns ``released``, ``converted`` or ``pending`` (a read or
    delete failed; the slot stays ``placed`` for the next try). The caller records the new state.
    """
    provider = module._require_provider()
    try:
        event = await provider.get_event(
            calendar_id=slot["hold_calendar_id"], event_id=slot["hold_provider_event_id"]
        )
        if event is None or event.status == EventStatus.cancelled:
            return final_state  # already gone
        total = await pool.fetchval(
            "SELECT count(*) FROM calendar_time_ask_slots WHERE ask_id = $1"
            " AND offer_revision = $2",
            slot["ask_id"],
            slot["offer_revision"],
        )
        if not _is_untouched_hold(event, slot, total):
            return "converted"
        await provider.delete_event(
            calendar_id=slot["hold_calendar_id"],
            event_id=slot["hold_provider_event_id"],
            send_updates="none",
        )
    except CalendarRequestError as exc:
        if exc.status_code in (404, 410):
            return final_state
        logger.warning("time-ask hold release failed (%s)", exc.status_code)
        return "pending"
    except CalendarAuthError:
        logger.warning("time-ask hold release refused by the provider", exc_info=True)
        return "pending"
    return final_state


async def release_holds(
    module: CalendarModule, ask_id: uuid.UUID, *, lost_reason: str | None = None
) -> dict[str, int]:
    """Release every placed hold of an ask: delete the untouched ones, leave the owner's own
    (``converted``). A hold the provider no longer has counts as released; a failure leaves the
    slot ``placed`` (shown as release pending) for the next try."""
    pool = pool_of(module)
    rows = await pool.fetch(
        "SELECT ask_id, offer_revision, slot_no, start_at, end_at, hold_calendar_id,"
        " hold_provider_event_id FROM calendar_time_ask_slots"
        " WHERE ask_id = $1 AND hold_state = 'placed'",
        ask_id,
    )
    released = converted = pending = 0
    for row in rows:
        outcome = await delete_hold_if_untouched(module, pool, row)
        if outcome == "pending":
            pending += 1
            continue
        await pool.execute(
            "UPDATE calendar_time_ask_slots SET hold_state = $4, updated_at = now()"
            " WHERE ask_id = $1 AND offer_revision = $2 AND slot_no = $3",
            ask_id,
            row["offer_revision"],
            row["slot_no"],
            outcome,
        )
        if outcome == "converted":
            converted += 1
        else:
            released += 1
    return {"released": released, "converted": converted, "pending": pending}


async def withdraw(module: CalendarModule, *, ask_id: uuid.UUID, version: int) -> dict[str, Any]:
    pool = pool_of(module)
    ask = await pool.fetchrow("SELECT * FROM calendar_time_asks WHERE id = $1", ask_id)
    if ask is None:
        return _refused("not_found")
    if ask["state"] == "withdrawn":
        return {
            "status": "ok",
            "ask_id": str(ask_id),
            "state": "withdrawn",
            **await _tally(pool, ask_id),
        }
    if ask["state"] not in OPEN_STATES:
        return _refused("not_open")
    if ask["version"] != version:
        return _refused("version_conflict")
    async with pool.acquire() as conn, conn.transaction():
        new_version = await _cas_state(conn, ask, "withdrawn", actor="owner", kind="withdrawn")
    if new_version is None:
        return _refused("version_conflict")
    outcome = await release_holds(module, ask_id)
    return {"status": "ok", "ask_id": str(ask_id), "state": "withdrawn", **outcome}


async def _tally(pool: Any, ask_id: uuid.UUID) -> dict[str, int]:
    pending = await pool.fetchval(
        "SELECT count(*) FROM calendar_time_ask_slots WHERE ask_id = $1 AND hold_state = 'placed'",
        ask_id,
    )
    return {"released": 0, "pending": int(pending)}
