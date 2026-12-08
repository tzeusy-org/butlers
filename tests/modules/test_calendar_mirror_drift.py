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
from butlers.modules.calendar.mirror_drift import view_snapshot

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
START = NOW + timedelta(days=1)
END = START + timedelta(minutes=30)
TASK_ID = "11111111-1111-1111-1111-111111111111"
EVENT_ID = "a" * 32


class _Pool:
    """Records writes; answers the receipt statements like the real table would."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        # idempotency key -> {"id", "status", "payload"}
        self.receipts: dict[str, dict[str, Any]] = {}

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "UPDATE 1"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "count(*)" in sql and "calendar_action_log" in sql:
            return sum(1 for r in self.receipts.values() if r["status"] == "applied")
        if "INSERT INTO calendar_action_log" in sql:
            key = args[0]
            if key in self.receipts:
                return None
            row = {
                "id": f"receipt-{len(self.receipts) + 1}",
                "status": "pending",
                "payload": args[2],
            }
            self.receipts[key] = row
            return row["id"]
        return None

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if "SET action_status = 'applied'" in sql:
            rows = [r for r in self.receipts.values() if r["status"] == "pending"]
            for row in rows:
                row["status"] = "applied"
            return [{"id": r["id"], "action_payload": r["payload"]} for r in rows]
        return []

    def statuses(self) -> list[str]:
        return [r["status"] for r in self.receipts.values()]


class _Provider:
    """A provider shaped like the real one: a deleted event reads as ``None`` and keeps its id."""

    def __init__(self, remote: CalendarEvent | None) -> None:
        self.remote = remote
        self.cancelled = False
        self.updates: list[Any] = []
        self.creates: list[Any] = []
        self.get_error: Exception | None = None
        self.update_error: Exception | None = None

    def google_delete(self) -> None:
        self.cancelled = True

    async def get_event(self, *, calendar_id: str, event_id: str) -> CalendarEvent | None:
        if self.get_error is not None:
            raise self.get_error
        return None if self.cancelled else self.remote

    async def update_event(self, *, calendar_id: str, event_id: str, patch: Any) -> CalendarEvent:
        self.updates.append(patch)
        if self.update_error is not None:
            raise self.update_error
        if self.remote is None:
            raise CalendarRequestError(status_code=404, message="gone")
        if self.cancelled:
            if patch.status != "confirmed":
                raise CalendarRequestError(status_code=200, message="returned a cancelled event")
            self.cancelled = False
        self.remote = self.remote.model_copy(
            update={"title": patch.title, "start_at": patch.start_at, "end_at": patch.end_at}
        )
        return self.remote

    async def create_event(self, *, calendar_id: str, payload: Any) -> CalendarEvent:
        self.creates.append(payload)
        if self.cancelled:
            raise CalendarRequestError(status_code=409, message="duplicate")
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
    fingerprint = f"{fingerprint}:{view_snapshot('Synthetic block', START, END)}"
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


LATER = NOW + timedelta(minutes=30)


async def test_an_unchanged_provider_copy_sends_nothing_and_writes_no_receipt() -> None:
    pool, provider = _Pool(), _Provider(_event())
    assert await _pass(_module(pool), provider, pool) is None
    assert provider.updates == [] and pool.receipts == {}


async def test_a_moved_event_is_put_back_and_the_receipt_applied_after_the_push(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    provider = _Provider(
        _event(start_at=START + timedelta(hours=2), end_at=END + timedelta(hours=2), etag='"rev2"')
    )
    outcome = await _pass(_module(pool), provider, pool)
    assert outcome == "updated"
    assert len(provider.updates) == 1
    assert provider.updates[0].start_at == START and provider.updates[0].end_at == END
    assert provider.updates[0].status == "confirmed"
    assert pool.statuses() == ["applied"]
    assert announced.await_count == 1


def _failed_record() -> dict[str, Any]:
    """The row after one failed push: terms unchanged since the last push that landed."""
    return {
        **_record(),
        "mirror_state": "failed",
        "mirror_attempts": 1,
        "mirror_attempted_at": NOW,
    }


async def test_a_failed_restore_does_not_switch_drift_detection_off(announced: AsyncMock) -> None:
    pool = _Pool()
    mod = _module(pool)
    provider = _Provider(_event())
    provider.google_delete()
    provider.update_error = CalendarRequestError(status_code=500, message="boom")
    assert await _pass(mod, provider, pool) is None  # the restore push fails
    assert pool.statuses() == ["pending"]

    provider.update_error = None
    outcome = await mod._mirror_one_task(provider, pool, "cal", _failed_record(), LATER)
    assert outcome == "updated"
    assert provider.cancelled is False
    assert pool.statuses() == ["applied"], "one receipt, settled once the restore lands"
    assert announced.await_count == 1


async def test_an_edit_made_while_the_push_is_failing_gets_its_own_receipt(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    mod = _module(pool)
    provider = _Provider(_event(title="First edit", etag='"rev2"'))
    provider.update_error = CalendarRequestError(status_code=500, message="boom")
    await _pass(mod, provider, pool)
    provider.remote = provider.remote.model_copy(update={"title": "Second edit", "etag": '"rev3"'})
    provider.update_error = None

    outcome = await mod._mirror_one_task(provider, pool, "cal", _failed_record(), LATER)

    assert outcome == "updated"
    assert pool.statuses() == ["applied", "applied"]
    assert announced.await_count == 2
    assert provider.remote.title == "Synthetic block"


async def test_a_mirror_patch_always_confirms_the_event() -> None:
    pool, provider = _Pool(), _Provider(_event(title="Edited", etag='"rev2"'))
    await _pass(_module(pool), provider, pool)
    assert provider.updates[0].status == "confirmed"


async def test_a_retitled_event_is_put_back() -> None:
    pool, provider = _Pool(), _Provider(_event(title="Something else", etag='"rev2"'))
    assert await _pass(_module(pool), provider, pool) == "updated"
    assert provider.updates[0].title == "Synthetic block"


async def test_sub_second_differences_are_not_a_divergence() -> None:
    pool = _Pool()
    provider = _Provider(_event(start_at=START.replace(microsecond=700_000)))
    assert await _pass(_module(pool), provider, pool) is None
    assert pool.receipts == {}


async def test_a_deleted_event_is_restored_under_its_own_id_by_confirming_it() -> None:
    pool, provider = _Pool(), _Provider(_event())
    provider.google_delete()
    assert await _pass(_module(pool), provider, pool) == "updated"
    assert provider.creates == []
    assert provider.updates[0].status == "confirmed"
    assert provider.cancelled is False
    assert pool.statuses() == ["applied"]


@pytest.mark.parametrize("error_status", [404, 410])
async def test_a_hard_gone_event_is_created_again(error_status: int) -> None:
    pool = _Pool()
    provider = _Provider(None)
    provider.get_error = CalendarRequestError(status_code=error_status, message="gone")
    outcome = await _pass(_module(pool), provider, pool)
    assert outcome == "pushed" and provider.creates
    assert pool.statuses() == ["applied"]


async def test_a_second_delete_after_a_restore_is_a_second_receipt_and_announcement(
    announced: AsyncMock,
) -> None:
    pool, provider = _Pool(), _Provider(_event())
    mod = _module(pool)
    provider.google_delete()
    await _pass(mod, provider, pool)
    provider.google_delete()
    await _pass(mod, provider, pool, LATER)
    assert pool.statuses() == ["applied", "applied"]
    assert announced.await_count == 2


async def test_a_failed_push_leaves_the_receipt_pending_and_announces_nothing(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    provider = _Provider(_event(title="Edited", etag='"rev2"'))
    provider.update_error = CalendarRequestError(status_code=500, message="boom")
    assert await _pass(_module(pool), provider, pool) is None
    assert pool.statuses() == ["pending"]
    announced.assert_not_awaited()


async def test_the_same_edit_seen_again_adds_no_second_receipt_and_one_announcement(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    mod = _module(pool)
    provider = _Provider(_event(title="Edited", etag='"rev2"'))
    provider.update_error = CalendarRequestError(status_code=500, message="boom")
    await _pass(mod, provider, pool)
    provider.update_error = None
    await _pass(mod, provider, pool, LATER)  # the same Google revision, push now lands
    assert len(pool.receipts) == 1
    assert pool.statuses() == ["applied"]
    assert announced.await_count == 1


async def test_a_new_edit_after_a_restore_is_a_new_receipt() -> None:
    pool = _Pool()
    mod = _module(pool)
    await _pass(mod, _Provider(_event(title="One", etag='"rev2"')), pool)
    await _pass(mod, _Provider(_event(title="Two", etag='"rev3"')), pool, LATER)
    assert pool.statuses() == ["applied", "applied"]


async def test_checks_are_throttled_per_task() -> None:
    pool, provider = _Pool(), _Provider(_event())
    mod = _module(pool)
    provider.get_event = AsyncMock(return_value=_event())
    await _pass(mod, provider, pool)
    await _pass(mod, provider, pool, NOW + timedelta(minutes=1))
    assert provider.get_event.await_count == 1
    await _pass(mod, provider, pool, LATER)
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


_PAYLOAD = {"title": "Synthetic block", "start": START.isoformat(), "reasons": ["moved"]}


def _row(receipt_id: str, attempts: int = 0) -> dict[str, Any]:
    return {
        "id": receipt_id,
        "action_payload": _PAYLOAD,
        "action_result": {"announced": False, "attempts": attempts},
    }


def _marks(pool: _Pool) -> list[tuple[Any, bool, int]]:
    return [(a[0], a[1], a[2]) for _sql, a in pool.executed]


async def test_the_sweep_marks_a_taken_receipt_done() -> None:
    from butlers.modules.calendar import mirror_drift

    pool = _SweepPool([_row("r1", 2)])
    await mirror_drift.announce_pending(pool, "general", AsyncMock(return_value="accepted"))
    assert _marks(pool) == [("r1", True, 2)]


async def test_a_receipt_that_always_raises_counts_attempts_and_never_blocks_the_rest() -> None:
    from butlers.modules.calendar import mirror_drift

    pool = _SweepPool([_row("r1", 2), _row("r2")])

    async def announcer(pool, receipt_id, payload, origin, now):
        if receipt_id == "r1":
            raise RuntimeError("broker down")
        return "accepted"

    await mirror_drift.announce_pending(pool, "general", announcer)
    assert _marks(pool) == [("r1", False, 3), ("r2", True, 0)]


async def test_a_skipped_announcement_is_transient_and_counted() -> None:
    from butlers.modules.calendar import mirror_drift

    pool = _SweepPool([_row("r1")])
    await mirror_drift.announce_pending(pool, "general", AsyncMock(return_value="skipped"))
    assert _marks(pool) == [("r1", False, 1)]


async def test_only_the_brokers_validation_error_is_terminal() -> None:
    from butlers.modules.calendar import mirror_drift

    pool = _SweepPool([_row("r1")])
    await mirror_drift.announce_pending(pool, "general", AsyncMock(return_value="error"))
    assert _marks(pool) == [("r1", False, mirror_drift.MAX_ANNOUNCE_ATTEMPTS)]


def test_the_sweep_query_only_reads_applied_receipts_under_the_cap() -> None:
    from butlers.modules.calendar import mirror_drift

    sql = mirror_drift._UNANNOUNCED_SQL
    assert "action_status = 'applied'" in sql and "< $1" in sql


def _renamed_record() -> dict[str, Any]:
    """The owner changed the task's own title in Butlers: a push is due."""
    return {**_record(), "display_title": "Retitled in Butlers"}


async def test_a_due_push_reads_the_copy_first_and_does_not_clobber_an_unseen_edit(
    announced: AsyncMock,
) -> None:
    pool = _Pool()
    mod = _module(pool)
    # Google was dragged since the last push; the throttle window is open (a read just happened).
    provider = _Provider(
        _event(start_at=START + timedelta(hours=3), end_at=END + timedelta(hours=3), etag='"rev2"')
    )
    from butlers.modules.calendar.internal_projection import _MIRROR_CHECKED_AT

    _MIRROR_CHECKED_AT.setdefault(mod, {})["11111111-1111-1111-1111-111111111111"] = NOW

    outcome = await mod._mirror_one_task(provider, pool, "cal", _renamed_record(), NOW)

    assert outcome == "updated"
    assert pool.statuses() == ["applied"], "the edit got its receipt before it was overwritten"
    assert announced.await_count == 1


async def test_a_due_push_over_a_deleted_event_restores_it_with_a_receipt() -> None:
    pool, provider = _Pool(), _Provider(_event())
    provider.google_delete()
    outcome = await mod_pass(_module(pool), provider, pool, _renamed_record())
    assert outcome == "updated" and provider.cancelled is False
    assert pool.statuses() == ["applied"]


async def test_a_due_push_with_no_edit_on_google_writes_no_receipt() -> None:
    pool, provider = _Pool(), _Provider(_event())
    outcome = await mod_pass(_module(pool), provider, pool, _renamed_record())
    assert outcome == "updated"
    assert pool.receipts == {}
    assert provider.updates[0].title == "Retitled in Butlers"


async def mod_pass(mod, provider, pool, record, at=NOW):
    return await mod._mirror_one_task(provider, pool, "cal", record, at)


def test_a_reverted_task_move_says_the_schedule_owns_its_time() -> None:
    from butlers.modules.calendar.mirror_drift import _line

    payload = {"title": "Synthetic block", "reasons": ["moved"], "start": START.isoformat()}
    assert "schedule owns its time" in _line({**payload, "kind": "task"})
    assert "schedule owns its time" not in _line({**payload, "kind": "reminder"})


def _bare_fingerprint(record: dict[str, Any]) -> dict[str, Any]:
    """An older row: the fingerprint carries no view of the last push."""
    return {**record, "mirror_fingerprint": record["mirror_fingerprint"].split(":")[0]}


@pytest.mark.parametrize("state", ["failed", "mirrored"])
async def test_a_move_is_caught_even_with_a_bare_old_fingerprint(state: str) -> None:
    pool = _Pool()
    provider = _Provider(
        _event(start_at=START + timedelta(hours=2), end_at=END + timedelta(hours=2), etag='"rev2"')
    )
    backed_off = {**_failed_record(), "mirror_attempted_at": NOW - timedelta(hours=3)}
    record = _bare_fingerprint({**backed_off, "mirror_state": state})
    outcome = await _module(pool)._mirror_one_task(provider, pool, "cal", record, NOW)
    assert outcome == "updated" and provider.updates[0].start_at == START
    assert pool.statuses() == ["applied"]


async def test_a_retitle_is_caught_with_a_bare_old_fingerprint_on_a_failed_row() -> None:
    pool = _Pool()
    provider = _Provider(_event(title="Renamed by hand", etag='"rev2"'))
    record = _bare_fingerprint(
        {**_failed_record(), "mirror_attempted_at": NOW - timedelta(hours=3)}
    )
    await _module(pool)._mirror_one_task(provider, pool, "cal", record, NOW)
    assert provider.updates[0].title == "Synthetic block"
    assert pool.statuses() == ["applied"]


def test_a_deleted_task_line_says_the_schedule_owns_its_time_and_old_edited_receipts_read() -> None:
    from butlers.modules.calendar.mirror_drift import _line

    base = {"title": "Synthetic block", "start": START.isoformat()}
    assert "schedule owns its time" in _line({**base, "kind": "task", "reasons": ["deleted"]})
    assert "schedule owns its time" not in _line(
        {**base, "kind": "reminder", "reasons": ["deleted"]}
    )
    assert "changed on Google" in _line({**base, "kind": "task", "reasons": ["edited"]})
