"""Time asks on real Postgres with a stateful fake Google transport (bu-5ii4gj.8 S1).

REQ-calendar-time-asks-002/003/005/007: three spread slots, private tentative holds, a stale
digest writing nothing, a half-placed offer staying a draft, and withdraw releasing the holds.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from butlers.core.temporal.calendar_provenance import is_explicit_butler_generated
from butlers.modules.calendar import CalendarModule, time_asks
from butlers.modules.calendar.errors import CalendarAuthError, CalendarRequestError
from butlers.modules.calendar.google_mapping import _build_google_event_body
from butlers.modules.calendar.models import BusyWindow, CalendarConfig
from butlers.modules.calendar.provider import CalendarProvider

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

BUTLERS = "butlers@group.calendar.google.com"
NOW = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)  # a Monday
WINDOW = (NOW + timedelta(days=1), NOW + timedelta(days=8))


class _Provider(CalendarProvider):
    """Free/busy that counts the holds it holds; the provider assigns each event id."""

    def __init__(self, busy: list[BusyWindow] | None = None) -> None:
        self.busy = list(busy or [])
        self.events: dict[str, Any] = {}
        self.create_attempts = 0
        self.fail_attempts: set[int] = set()
        self.delete_fails = False
        self.free_busy_error: Exception | None = None

    @property
    def name(self) -> str:
        return "double"

    async def create_event(self, *, calendar_id, payload):
        self.create_attempts += 1
        if self.create_attempts in self.fail_attempts:
            raise CalendarRequestError(status_code=500, message="boom")
        assert payload.event_id is None  # nothing is passed to the provider as an event id
        event_id = f"evt-{len(self.events) + self.create_attempts}"
        self.events[event_id] = (calendar_id, payload)
        return SimpleNamespace(event_id=event_id)

    async def delete_event(self, *, calendar_id, event_id, send_updates=None, etag=None):
        if self.delete_fails:
            raise CalendarRequestError(status_code=500, message="boom")
        if event_id not in self.events:
            raise CalendarRequestError(status_code=404, message="gone")
        del self.events[event_id]

    async def get_free_busy(self, *, calendar_ids, start_at, end_at, timezone=None):
        if self.free_busy_error is not None:
            raise self.free_busy_error
        windows = list(self.busy)
        windows += [BusyWindow(p.start_at, p.end_at) for _, p in self.events.values()]
        return sorted(windows, key=lambda w: w.start_at)

    async def list_events(self, **kw):
        raise NotImplementedError

    async def get_event(self, **kw):
        raise NotImplementedError

    async def update_event(self, **kw):
        raise NotImplementedError

    async def add_attendees(self, **kw):
        raise NotImplementedError

    async def remove_attendees(self, **kw):
        raise NotImplementedError

    async def find_conflicts(self, **kw):
        raise NotImplementedError

    async def list_calendars(self, **kw):
        raise NotImplementedError

    async def shutdown(self) -> None:
        return None

    async def sync_incremental(self, **kw):
        raise NotImplementedError

    async def respond_to_invitation(self, **kw):
        raise NotImplementedError


async def _world(db, provider: _Provider | None = None, **config):
    pool = await db("core", "relationship", schema="relationship")
    module = CalendarModule()
    module._db = SimpleNamespace(pool=pool)
    module._config = CalendarConfig(provider="google", timezone="UTC", **config)
    module._provider = provider or _Provider()
    module._resolved_calendar_id = BUTLERS
    # The test schema lacks later projection columns the availability probe wants; the action log
    # table the hold idempotency key uses is present.
    module._projection_tables_available_cache = True
    return pool, module


async def _person(pool, name="Priya Example", posture="active") -> uuid.UUID:
    return await pool.fetchval(
        "INSERT INTO public.entities (canonical_name, posture) VALUES ($1, $2) RETURNING id",
        name,
        posture,
    )


async def _preview(module, entity, **over):
    args = {
        "counterparty_entity_id": entity,
        "duration_minutes": 30,
        "window_start": WINDOW[0],
        "window_end": WINDOW[1],
        "now": NOW,
    }
    args.update(over)
    return await time_asks.preview(module, **args)


async def test_a_preview_returns_three_slots_on_three_days_and_the_copy_text(db) -> None:
    pool, module = await _world(db)
    entity = await _person(pool)

    result = await _preview(module, entity)

    assert result["status"] == "ok" and result["available"] is True
    days = {datetime.fromisoformat(s["start_at"]).date() for s in result["slots"]}
    assert len(result["slots"]) == 3 and len(days) == 3
    assert result["copy_text"].startswith("Hi Priya, I could do 30 minutes on ")
    assert result["copy_text"].count(" or ") == 1
    ask = await pool.fetchrow("SELECT state, version FROM calendar_time_asks")
    assert (ask["state"], ask["version"]) == ("draft", 1)
    assert await pool.fetchval("SELECT count(*) FROM calendar_time_ask_slots") == 0


async def test_a_fully_busy_window_offers_nothing_and_an_outage_says_unavailable(db) -> None:
    provider = _Provider(busy=[BusyWindow(WINDOW[0] - timedelta(days=1), WINDOW[1])])
    pool, module = await _world(db, provider)
    entity = await _person(pool)

    busy = await _preview(module, entity)
    assert busy["available"] is True and busy["slots"] == []

    provider.free_busy_error = CalendarAuthError("down")
    down = await _preview(module, entity)
    assert down["available"] is False and down["slots"] == []
    assert provider.events == {}


async def test_an_offer_places_three_private_tentative_holds_once(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    entity = await _person(pool)
    preview = await _preview(module, entity)

    offered = await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )

    assert offered["status"] == "ok" and offered["state"] == "offered"
    assert len(provider.events) == 3
    for number, (calendar_id, payload) in enumerate(
        sorted(provider.events.values(), key=lambda v: v[1].title), start=1
    ):
        assert calendar_id == BUTLERS
        assert payload.title == f"Held · Priya Example ({number}/3)"
        assert payload.status == "tentative" and payload.attendees == []
        assert payload.private_metadata["butler_generated"] == "true"
        assert payload.private_metadata["butlers_time_ask"] == preview["ask_id"]
    hold_expires = datetime.fromisoformat(offered["hold_expires_at"])
    assert hold_expires == NOW + timedelta(hours=72)

    replay = await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )
    assert replay["state"] == "offered" and provider.create_attempts == 3  # no new event
    kinds = [r["kind"] for r in await pool.fetch("SELECT kind FROM calendar_time_ask_events")]
    assert kinds == ["opened", "offered"]


async def test_a_hold_is_not_load_and_is_not_offered_to_a_second_ask(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    entity = await _person(pool)
    first = await _preview(module, entity)
    await time_asks.offer(
        module,
        ask_id=uuid.UUID(first["ask_id"]),
        slot_set_digest=first["slot_set_digest"],
        version=first["version"],
        now=NOW,
    )

    second = await _preview(module, await _person(pool, "Sam Example"))

    held = [(datetime.fromisoformat(s["start_at"])) for s in first["slots"]]
    assert second["slots"] and not set(held) & {
        datetime.fromisoformat(s["start_at"]) for s in second["slots"]
    }
    # The marker the radar and day load already exclude on: a hold carries it.
    _, payload = next(iter(provider.events.values()))
    body = _build_google_event_body(payload)
    assert is_explicit_butler_generated(
        {"butler_generated": body["extendedProperties"]["private"]["butler_generated"]}
    )


async def test_a_stale_digest_writes_nothing_and_returns_the_new_slots(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    entity = await _person(pool)
    preview = await _preview(module, entity)
    # The owner books the first offered slot before tapping.
    first = preview["slots"][0]
    provider.busy.append(
        BusyWindow(
            datetime.fromisoformat(first["start_at"]), datetime.fromisoformat(first["end_at"])
        )
    )

    stale = await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )

    assert stale["status"] == "stale"
    assert stale["slot_set_digest"] != preview["slot_set_digest"]
    assert provider.create_attempts == 0 and provider.events == {}
    assert await pool.fetchval("SELECT count(*) FROM calendar_time_ask_slots") == 0


async def test_a_failed_hold_leaves_a_draft_and_a_retry_completes_only_the_missing(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    entity = await _person(pool)
    preview = await _preview(module, entity)
    provider.fail_attempts = {2}
    ask_id = uuid.UUID(preview["ask_id"])
    call = {
        "ask_id": ask_id,
        "slot_set_digest": preview["slot_set_digest"],
        "version": preview["version"],
        "now": NOW,
    }

    first = await time_asks.offer(module, **call)

    assert first["status"] == "draft" and first["reason"] == "hold_failed"
    assert [s["hold_state"] for s in first["slots"]] == ["placed", "failed", "placed"]
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "draft"
    assert len(provider.events) == 2

    retry = await time_asks.offer(module, **{**call, "slot_set_digest": first["slot_set_digest"]})

    assert retry["status"] == "ok" and retry["state"] == "offered"
    assert len(provider.events) == 3
    assert provider.create_attempts == 4  # three first tries (one failed) plus one retry


async def test_withdraw_deletes_the_holds_and_a_failed_delete_stays_pending(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    entity = await _person(pool)
    preview = await _preview(module, entity)
    ask_id = uuid.UUID(preview["ask_id"])
    offered = await time_asks.offer(
        module,
        ask_id=ask_id,
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )

    provider.delete_fails = True
    stuck = await time_asks.withdraw(module, ask_id=ask_id, version=offered["version"])
    assert stuck["state"] == "withdrawn" and stuck["pending"] == 3 and stuck["released"] == 0
    assert len(provider.events) == 3

    provider.delete_fails = False
    done = await time_asks.release_holds(module, ask_id)
    assert done == {"released": 3, "pending": 0}
    assert provider.events == {}
    states = {
        r["hold_state"] for r in await pool.fetch("SELECT hold_state FROM calendar_time_ask_slots")
    }
    assert states == {"released"}


async def test_a_counterparty_who_must_not_be_contacted_is_refused_with_a_reason(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)

    refused = await _preview(module, await _person(pool, posture="no_contact"))
    unknown = await _preview(module, uuid.uuid4())

    assert refused == {"status": "refused", "reason": "no_contact"}
    assert unknown["reason"] == "unresolved_counterparty"
    assert await pool.fetchval("SELECT count(*) FROM calendar_time_asks") == 0


async def test_the_open_ask_cap_refuses_and_names_the_oldest(db) -> None:
    pool, module = await _world(db)
    entity = await _person(pool)
    module._config = module._config.model_copy(
        update={"time_asks": module._config.time_asks.model_copy(update={"open_cap": 2})}
    )
    await _preview(module, entity)
    await _preview(module, entity)

    third = await _preview(module, entity)

    assert third["status"] == "refused" and third["reason"] == "open_cap"
    assert len(third["oldest_open"]) == 2


async def test_the_offer_text_names_only_typed_slots() -> None:
    slots = [
        {"start_at": "2026-12-08T14:30:00+00:00", "end_at": "x", "timezone": "UTC"},
        {"start_at": "2026-12-10T09:00:00+00:00", "end_at": "x", "timezone": "UTC"},
    ]
    assert time_asks.render_offer_text("Priya", slots, 60) == (
        "Hi Priya, I could do 1 hour on Tue 8 Dec, 14:30 UTC or Thu 10 Dec, 09:00 UTC. "
        "Let me know which suits you."
    )


async def test_the_offer_text_has_a_one_slot_form() -> None:
    slots = [{"start_at": "2026-12-08T14:30:00+00:00", "end_at": "x", "timezone": "UTC"}]
    assert time_asks.render_offer_text("Priya", slots, 30) == (
        "Hi Priya, I could do 30 minutes on Tue 8 Dec, 14:30 UTC. Does that work for you?"
    )
    assert time_asks.hold_title("Priya Example", 1, 2) == "Held · Priya Example (1/2)"


async def test_a_hold_is_created_once_per_idempotency_key(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    preview = await _preview(module, await _person(pool))
    await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest=preview["slot_set_digest"],
        version=preview["version"],
        now=NOW,
    )
    ask = await pool.fetchrow("SELECT * FROM calendar_time_asks")
    slot = await pool.fetchrow("SELECT * FROM calendar_time_ask_slots WHERE slot_no = 1")

    again = await time_asks._place_hold(module, ask, slot, "Priya Example", BUTLERS, 3)

    assert again == ("placed", slot["hold_provider_event_id"])
    assert provider.create_attempts == 3
    assert await pool.fetchval("SELECT count(*) FROM calendar_action_log") == 3


async def test_an_offer_with_no_slot_is_refused_and_places_nothing(db) -> None:
    provider = _Provider(busy=[BusyWindow(WINDOW[0] - timedelta(days=1), WINDOW[1])])
    pool, module = await _world(db, provider)
    preview = await _preview(module, await _person(pool))
    assert preview["slots"] == []

    refused = await time_asks.offer(
        module,
        ask_id=uuid.UUID(preview["ask_id"]),
        slot_set_digest="f" * 64,
        version=preview["version"],
        now=NOW,
    )

    assert refused == {"status": "refused", "reason": "no_slots"}
    assert provider.create_attempts == 0


async def test_the_hold_cap_allows_exactly_the_cap_and_refuses_one_more(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    module._config = module._config.model_copy(
        update={"time_asks": module._config.time_asks.model_copy(update={"hold_cap": 3})}
    )
    first = await _preview(module, await _person(pool))
    placed = await time_asks.offer(
        module,
        ask_id=uuid.UUID(first["ask_id"]),
        slot_set_digest=first["slot_set_digest"],
        version=first["version"],
        now=NOW,
    )
    assert placed["state"] == "offered"  # three placed against a cap of three

    second = await _preview(module, await _person(pool, "Sam Example"))
    refused = await time_asks.offer(
        module,
        ask_id=uuid.UUID(second["ask_id"]),
        slot_set_digest=second["slot_set_digest"],
        version=second["version"],
        now=NOW,
    )

    assert refused == {"status": "refused", "reason": "hold_cap"}
    assert len(provider.events) == 3


async def test_a_retry_after_the_calendar_changed_is_stale_and_places_nothing(db) -> None:
    provider = _Provider()
    pool, module = await _world(db, provider)
    preview = await _preview(module, await _person(pool))
    provider.fail_attempts = {2}
    call = {
        "ask_id": uuid.UUID(preview["ask_id"]),
        "slot_set_digest": preview["slot_set_digest"],
        "version": preview["version"],
        "now": NOW,
    }
    first = await time_asks.offer(module, **call)
    failed = next(s for s in first["slots"] if s["hold_state"] == "failed")
    provider.busy.append(
        BusyWindow(
            datetime.fromisoformat(failed["start_at"]), datetime.fromisoformat(failed["end_at"])
        )
    )
    attempts = provider.create_attempts

    retry = await time_asks.offer(module, **{**call, "slot_set_digest": first["slot_set_digest"]})

    assert retry["status"] == "stale" and retry["slots"]
    assert provider.create_attempts == attempts
    assert await pool.fetchval("SELECT state FROM calendar_time_asks") == "draft"
