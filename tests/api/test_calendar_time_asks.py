"""The time-ask routes (bu-5ii4gj.8 S1, REQ-calendar-time-asks-005/006).

The butler tools are faked at ``_call_mcp_tool``; the route's own job is mapping their answers to
HTTP, listing the ledger with a failed read as ``available=false``, and rendering the copy text.
The tools themselves run on real Postgres in tests/modules/test_calendar_time_asks.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from butlers.api.deps import get_db, get_mcp_manager
from butlers.api.routers import calendar_time_asks as route

pytestmark = pytest.mark.unit

ASK = uuid.uuid4()
START = datetime(2026, 12, 8, 14, 30, tzinfo=UTC)
DIGEST = "a" * 64
BASE = "/api/calendar/workspace/time-asks"


def _client(pool=None, *, owner: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[get_db] = lambda: MagicMock(pool=lambda name: pool)
    app.dependency_overrides[get_mcp_manager] = lambda: MagicMock()

    @app.middleware("http")
    async def _state(request, call_next):
        if owner:
            request.state.owner_authority = object()
        return await call_next(request)

    return TestClient(app)


def _row(**over):
    row = {
        "id": ASK,
        "state": "offered",
        "duration_minutes": 30,
        "mode": "unspecified",
        "window_start": START,
        "window_end": START + timedelta(days=7),
        "offer_revision": 1,
        "version": 3,
        "hold_expires_at": START + timedelta(hours=72),
        "created_at": START,
        "canonical_name": "Priya Example",
    }
    row.update(over)
    return row


def _slot_row(no: int, day: int, **over):
    start = START + timedelta(days=day)
    row = {
        "ask_id": ASK,
        "slot_no": no,
        "start_at": start,
        "end_at": start + timedelta(minutes=30),
        "timezone": "UTC",
        "hold_state": "placed",
        "lost_reason": None,
    }
    row.update(over)
    return row


def _pool(rows, slots):
    pool = MagicMock()
    pool.fetch = AsyncMock(side_effect=[rows, slots])
    return pool


def test_the_list_shows_open_asks_with_held_slots_and_the_exact_copy_text() -> None:
    pool = _pool([_row()], [_slot_row(1, 0), _slot_row(2, 2), _slot_row(3, 4, hold_state="lost")])

    body = _client(pool).get(BASE).json()["data"]

    assert body["available"] is True and body["next_cursor"] is None
    (item,) = body["items"]
    assert item["counterparty_name"] == "Priya Example" and item["held"] == 2
    assert [s["hold_state"] for s in item["slots"]] == ["placed", "placed", "lost"]
    assert item["copy_text"] == (
        "Hi Priya, I could do 30 minutes on Tue 8 Dec, 14:30 UTC, Thu 10 Dec, 14:30 UTC "
        "or Sat 12 Dec, 14:30 UTC. Let me know which suits you."
    )


def test_a_draft_has_no_copy_text_and_a_full_page_carries_a_cursor() -> None:
    rows = [_row(state="draft", id=uuid.uuid4()), _row(id=uuid.uuid4())]
    pool = _pool(rows, [])

    body = _client(pool).get(BASE, params={"limit": 1}).json()["data"]

    assert len(body["items"]) == 1 and body["items"][0]["copy_text"] is None
    assert body["next_cursor"]


def test_an_unreadable_ledger_is_unavailable_not_empty() -> None:
    pool = MagicMock()
    pool.fetch = AsyncMock(side_effect=asyncpg.UndefinedTableError("gone"))

    body = _client(pool).get(BASE).json()["data"]

    assert body["available"] is False and body["items"] == []
    assert body["sources_degraded"] == ["time asks"]


def test_a_non_owner_caller_is_refused() -> None:
    assert _client(owner=False).get(BASE).status_code == 401
    assert (
        _client(owner=False).post(f"{BASE}/{ASK}/withdraw", json={"version": 1}).status_code == 401
    )


def _tool(monkeypatch, result: dict) -> AsyncMock:
    call = AsyncMock(return_value=result)
    monkeypatch.setattr(route, "_call_mcp_tool", call)
    return call


OPEN_BODY = {
    "counterparty_entity_id": str(uuid.uuid4()),
    "duration_minutes": 30,
    "window_start": "2026-12-08T00:00:00+00:00",
    "window_end": "2026-12-15T00:00:00+00:00",
}


def test_open_previews_through_the_preview_tool(monkeypatch) -> None:
    call = _tool(
        monkeypatch,
        {
            "status": "ok",
            "available": True,
            "ask_id": str(ASK),
            "version": 1,
            "slot_set_digest": DIGEST,
            "slots": [
                {"start_at": START.isoformat(), "end_at": START.isoformat(), "timezone": "UTC"}
            ],
            "copy_text": "Hi Priya, ...",
        },
    )

    response = _client(MagicMock()).post(BASE, json=OPEN_BODY)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["ask_id"] == str(ASK) and data["slot_set_digest"] == DIGEST
    assert call.await_args.args[1:3] == ("relationship", "calendar_time_ask_preview")
    assert call.await_args.args[3]["counterparty_entity_id"] == OPEN_BODY["counterparty_entity_id"]


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("no_contact", 422),
        ("unresolved_counterparty", 422),
        ("open_cap", 409),
        ("no_slots", 409),
    ],
)
def test_a_refused_ask_answers_with_its_typed_reason(monkeypatch, reason, code) -> None:
    _tool(monkeypatch, {"status": "refused", "reason": reason, "oldest_open": [str(ASK)]})

    response = _client(MagicMock()).post(BASE, json=OPEN_BODY)

    assert response.status_code == code
    assert response.json()["detail"]["reason"] == reason


def test_an_unreadable_calendar_previews_as_unavailable(monkeypatch) -> None:
    _tool(monkeypatch, {"status": "ok", "available": False, "slots": [], "ask_id": None})

    data = _client(MagicMock()).post(BASE, json=OPEN_BODY).json()["data"]

    assert data["available"] is False and data["slots"] == []


def test_a_stale_offer_is_409_with_the_new_slots(monkeypatch) -> None:
    _tool(
        monkeypatch,
        {
            "status": "stale",
            "slot_set_digest": "b" * 64,
            "version": 1,
            "slots": [{"start_at": "x", "end_at": "y", "timezone": "UTC"}],
        },
    )

    response = _client(MagicMock()).post(
        f"{BASE}/{ASK}/offer", json={"slot_set_digest": DIGEST, "version": 1}
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["reason"] == "stale" and detail["slot_set_digest"] == "b" * 64


def test_a_half_placed_offer_reads_as_a_draft_to_retry(monkeypatch) -> None:
    _tool(
        monkeypatch,
        {
            "status": "draft",
            "reason": "hold_failed",
            "ask_id": str(ASK),
            "version": 2,
            "slot_set_digest": DIGEST,
            "slots": [],
        },
    )

    data = (
        _client(MagicMock())
        .post(f"{BASE}/{ASK}/offer", json={"slot_set_digest": DIGEST, "version": 1})
        .json()["data"]
    )

    assert data["state"] == "draft" and data["reason"] == "hold_failed"


def test_only_copy_delivery_exists_in_this_slice(monkeypatch) -> None:
    call = _tool(monkeypatch, {"status": "ok"})

    response = _client(MagicMock()).post(
        f"{BASE}/{ASK}/offer", json={"slot_set_digest": DIGEST, "version": 1, "delivery": "send"}
    )

    assert response.status_code == 422
    call.assert_not_awaited()


def test_withdraw_reports_a_delete_that_is_still_pending(monkeypatch) -> None:
    call = _tool(
        monkeypatch,
        {"status": "ok", "ask_id": str(ASK), "state": "withdrawn", "released": 2, "pending": 1},
    )

    data = _client(MagicMock()).post(f"{BASE}/{ASK}/withdraw", json={"version": 3}).json()["data"]

    assert (data["state"], data["released"], data["pending"]) == ("withdrawn", 2, 1)
    assert call.await_args.args[2] == "calendar_time_ask_withdraw"
