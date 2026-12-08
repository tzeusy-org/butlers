"""A Google edit to a butler-owned event is detected, reverted and receipted (bu-5ii4gj.10 G1).

Unit level: a fake pool and a fake provider drive ``_mirror_one_task``. The fingerprint gate of the
push means an unchanged task sends nothing, so before this slice an edit made on Google was neither
reverted nor noticed. Synthetic data only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from butlers.modules.calendar import CalendarEvent, CalendarModule
from butlers.modules.calendar.errors import CalendarRequestError
from butlers.modules.calendar.internal_projection import _mirror_fingerprint

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
START = NOW + timedelta(days=1)
END = START + timedelta(minutes=30)
TASK_ID = "11111111-1111-1111-1111-111111111111"
EVENT_ID = "a" * 32


class _Pool:
    """Records writes; the receipt insert answers like ``INSERT ... RETURNING id``."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.receipts: dict[str, dict[str, Any]] = {}

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "UPDATE 1"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "calendar_action_log" in sql and "INSERT" in sql:
            key = args[0]
            if key in self.receipts:
                return None
            self.receipts[key] = {"payload": args}
            return f"receipt-{len(self.receipts)}"
        return None

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return []


class _Provider:
    def __init__(self, remote: CalendarEvent | None) -> None:
        self.remote = remote
        self.updates: list[Any] = []
        self.creates: list[Any] = []
        self.get_error: Exception | None = None

    async def get_event(self, *, calendar_id: str, event_id: str) -> CalendarEvent | None:
        if self.get_error is not None:
            raise self.get_error
        return self.remote

    async def update_event(self, *, calendar_id: str, event_id: str, patch: Any) -> CalendarEvent:
        self.updates.append(patch)
        if self.remote is None:
            raise CalendarRequestError(status_code=404, message="gone")
        self.remote = self.remote.model_copy(
            update={"title": patch.title, "start_at": patch.start_at, "end_at": patch.end_at}
        )
        return self.remote

    async def create_event(self, *, calendar_id: str, payload: Any) -> CalendarEvent:
        self.creates.append(payload)
        self.remote = CalendarEvent(
            event_id=payload.event_id or EVENT_ID,
            title=payload.title,
            start_at=payload.start_at,
            end_at=payload.end_at,
            timezone=payload.timezone or "UTC",
        )
        return self.remote


def _event(**changes: Any) -> CalendarEvent:
    base = {
        "event_id": EVENT_ID,
        "title": "Synthetic block",
        "start_at": START,
        "end_at": END,
        "timezone": "UTC",
        "etag": '"rev1"',
    }
    return CalendarEvent(**{**base, **changes})


def _record() -> dict[str, Any]:
    fingerprint = _mirror_fingerprint("Synthetic block", START, END, "UTC", None, None)
    return {
        "id": TASK_ID,
        "name": "synthetic",
        "cron": None,
        "timezone": "UTC",
        "start_at": START,
        "end_at": END,
        "display_title": "Synthetic block",
        "description": None,
        "location": None,
        "calendar_event_id": EVENT_ID,
        "enabled": True,
        "mirror_state": "mirrored",
        "mirror_fingerprint": fingerprint,
        "mirror_attempts": 0,
        "mirror_attempted_at": None,
        "mirror_attempt_fingerprint": None,
        "delete_requested_at": None,
    }


@pytest.fixture(autouse=True)
def announced(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The broker, replaced: every proposal the module makes lands here."""
    from butlers.modules.calendar import mirror_drift

    mock = AsyncMock(return_value="accepted")
    monkeypatch.setattr(mirror_drift, "announce", mock)
    return mock


def _module(pool: _Pool) -> CalendarModule:
    mod = CalendarModule()
    mod._db = SimpleNamespace(pool=pool, db_schema="general", db_name="butlers")
    mod._butler_name = "general"
    return mod


async def _pass(mod: CalendarModule, provider: _Provider, pool: _Pool, at: datetime = NOW):
    return await mod._mirror_one_task(provider, pool, "cal", _record(), at)


async def test_an_unchanged_provider_copy_sends_nothing_and_writes_no_receipt() -> None:
    pool, provider = _Pool(), _Provider(_event())
    assert await _pass(_module(pool), provider, pool) is None
    assert provider.updates == [] and pool.receipts == {}


async def test_a_moved_event_is_put_back_with_one_receipt() -> None:
    pool = _Pool()
    provider = _Provider(
        _event(start_at=START + timedelta(hours=2), end_at=END + timedelta(hours=2), etag='"rev2"')
    )
    outcome = await _pass(_module(pool), provider, pool)
    assert outcome == "updated"
    assert len(provider.updates) == 1
    assert provider.updates[0].start_at == START and provider.updates[0].end_at == END
    assert len(pool.receipts) == 1


async def test_a_retitled_event_is_put_back() -> None:
    pool, provider = _Pool(), _Provider(_event(title="Something else", etag='"rev2"'))
    assert await _pass(_module(pool), provider, pool) == "updated"
    assert provider.updates[0].title == "Synthetic block"


@pytest.mark.parametrize("how", ["missing", "gone", "cancelled"])
async def test_a_deleted_event_is_created_again_with_one_receipt(how: str) -> None:
    pool = _Pool()
    if how == "cancelled":
        provider = _Provider(_event(status="cancelled", etag='"rev2"'))
    else:
        provider = _Provider(None)
        if how == "gone":
            provider.get_error = CalendarRequestError(status_code=410, message="gone")
    mod = _module(pool)
    outcome = await _pass(mod, provider, pool)
    assert outcome in ("pushed", "updated")
    assert provider.updates or provider.creates
    assert len(pool.receipts) == 1


async def test_the_same_edit_seen_again_adds_no_second_receipt_or_announcement(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    mod = _module(pool)
    moved = _event(start_at=START + timedelta(hours=2), end_at=END + timedelta(hours=2))
    first = _Provider(moved.model_copy())
    second = _Provider(moved.model_copy())
    await _pass(mod, first, pool)
    # The revert push failed to land (the same Google revision is still there): a later pass.
    await _pass(mod, second, pool, NOW + timedelta(minutes=30))
    assert len(pool.receipts) == 1
    assert announced.await_count == 1


async def test_a_new_edit_after_a_revert_is_a_new_receipt() -> None:
    pool = _Pool()
    mod = _module(pool)
    await _pass(mod, _Provider(_event(title="One", etag='"rev2"')), pool)
    await _pass(
        mod, _Provider(_event(title="Two", etag='"rev3"')), pool, NOW + timedelta(minutes=30)
    )
    assert len(pool.receipts) == 2


async def test_checks_are_throttled_per_task() -> None:
    pool, provider = _Pool(), _Provider(_event())
    mod = _module(pool)
    provider.get_event = AsyncMock(return_value=_event())
    await _pass(mod, provider, pool)
    await _pass(mod, provider, pool, NOW + timedelta(minutes=1))
    assert provider.get_event.await_count == 1
    await _pass(mod, provider, pool, NOW + timedelta(minutes=30))
    assert provider.get_event.await_count == 2


@pytest.mark.parametrize(
    "error", [RuntimeError("network"), CalendarRequestError(status_code=500, message="boom")]
)
async def test_an_unreadable_provider_copy_changes_nothing(error: Exception) -> None:
    pool, provider = _Pool(), _Provider(_event())
    provider.get_error = error
    assert await _pass(_module(pool), provider, pool) is None
    assert provider.updates == [] and pool.receipts == {}


async def test_a_past_event_is_not_checked() -> None:
    pool, provider = _Pool(), _Provider(_event(title="Moved", etag='"rev2"'))
    provider.get_event = AsyncMock(return_value=_event(title="Moved"))
    late = END + timedelta(days=3)
    assert await _pass(_module(pool), provider, pool, late) is None
    provider.get_event.assert_not_awaited()


def test_the_owner_line_names_what_happened_in_plain_words() -> None:
    from butlers.modules.calendar import mirror_drift

    base = {"title": "Synthetic block", "start": START.isoformat()}
    assert "deleted on Google" in mirror_drift._line({**base, "reasons": ["deleted"]})
    assert "moved on Google" in mirror_drift._line({**base, "reasons": ["moved"]})
    assert "renamed on Google" in mirror_drift._line({**base, "reasons": ["retitled"]})


class _SweepPool(_Pool):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.rows = rows

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        return self.rows


async def test_the_sweep_retries_an_unannounced_receipt_and_marks_it_done() -> None:
    from butlers.modules.calendar import mirror_drift

    payload = {"title": "Synthetic block", "start": START.isoformat(), "reasons": ["moved"]}
    pool = _SweepPool([{"id": "r1", "action_payload": payload, "action_result": {}}])
    announcer = AsyncMock(return_value="accepted")
    await mirror_drift.announce_pending(pool, "general", announcer)
    announcer.assert_awaited_once()
    assert pool.executed[-1][1][1:] == (True, 0)


async def test_the_sweep_stops_at_a_broker_outage_and_does_not_mark_done() -> None:
    from butlers.modules.calendar import mirror_drift

    payload = {"title": "Synthetic block", "start": START.isoformat(), "reasons": ["moved"]}
    pool = _SweepPool(
        [
            {"id": "r1", "action_payload": payload, "action_result": {"attempts": 2}},
            {"id": "r2", "action_payload": payload, "action_result": {}},
        ]
    )
    announcer = AsyncMock(side_effect=RuntimeError("broker down"))
    await mirror_drift.announce_pending(pool, "general", announcer)
    assert announcer.await_count == 1
    assert pool.executed[-1][1][1:] == (False, 3)


async def test_a_refusing_broker_is_not_retried() -> None:
    from butlers.modules.calendar import mirror_drift

    payload = {"title": "Synthetic block", "start": START.isoformat(), "reasons": ["moved"]}
    pool = _SweepPool([{"id": "r1", "action_payload": payload, "action_result": {}}])
    await mirror_drift.announce_pending(pool, "general", AsyncMock(return_value="skipped"))
    assert pool.executed[-1][1][1:] == (False, mirror_drift.MAX_ANNOUNCE_ATTEMPTS)
