"""The time-ask job: sweep through the butler, reconcile the stale-ask condition (bu-5ii4gj.8 S2)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from butlers.jobs import calendar_time_asks as job

pytestmark = pytest.mark.unit

A, B = str(uuid.uuid4()), str(uuid.uuid4())


@pytest.fixture
def parts(monkeypatch):
    marks: list[str] = []
    monkeypatch.setattr(job, "mark_tick_incomplete", lambda: marks.append("incomplete"))
    reconcile = AsyncMock(return_value=[])
    monkeypatch.setattr(job, "reconcile_snapshot", reconcile)
    db = MagicMock()
    db.pool.return_value = MagicMock()
    return db, reconcile, marks


def _sweep(**over):
    base = {
        "complete": True,
        "expired": 0,
        "booked_elsewhere": 0,
        "lost": 0,
        "released": 0,
        "pending": 0,
        "stale_ask_ids": [],
    }
    return AsyncMock(return_value={**base, **over})


async def test_each_stale_ask_is_one_observation_carrying_ids_only(parts) -> None:
    db, reconcile, marks = parts

    result = await job.run_calendar_time_asks_check(db, _sweep(stale_ask_ids=[B, A, A]))

    assert result["reconciled"] is True and marks == []
    kwargs = reconcile.await_args.kwargs
    assert kwargs["source"] == "calendar:time_ask_stale" and kwargs["snapshot_complete"] is True
    observations = kwargs["observations"]
    assert len(observations) == 2
    assert {o.fingerprint for o in observations} == {job.fingerprint(A), job.fingerprint(B)}
    assert all(set(o.metadata) == {"butler", "ask_id"} for o in observations)


async def test_an_incomplete_orphan_listing_still_reconciles_the_stale_condition(parts) -> None:
    db, reconcile, marks = parts

    result = await job.run_calendar_time_asks_check(
        db, _sweep(orphans_complete=False, stale_ask_ids=[A])
    )

    assert result["complete"] is True and result["orphans_complete"] is False
    assert reconcile.await_args.kwargs["snapshot_complete"] is True
    assert len(reconcile.await_args.kwargs["observations"]) == 1
    assert marks == ["incomplete"]  # tick health still reads the partial orphan pass


async def test_an_incomplete_sweep_reconciles_nothing_by_omission(parts) -> None:
    db, reconcile, marks = parts

    result = await job.run_calendar_time_asks_check(db, _sweep(complete=False))

    assert result["reconciled"] is True and result["complete"] is False
    assert marks == ["incomplete"]
    assert reconcile.await_args.kwargs["snapshot_complete"] is False


@pytest.mark.parametrize(
    "call",
    [AsyncMock(side_effect=RuntimeError("down")), AsyncMock(return_value={"status": "error"})],
)
async def test_an_unreachable_butler_is_an_incomplete_tick_that_reconciles_nothing(
    parts, call
) -> None:
    db, reconcile, marks = parts

    result = await job.run_calendar_time_asks_check(db, call)

    assert result["reconciled"] is False and marks == ["incomplete"]
    reconcile.assert_not_awaited()


async def test_a_failed_reconcile_is_not_a_clean_tick(parts) -> None:
    db, reconcile, marks = parts
    reconcile.side_effect = RuntimeError("db")

    result = await job.run_calendar_time_asks_check(db, _sweep())

    assert result == {"reconciled": False, "reason": "reconcile_failed"} and marks == ["incomplete"]


async def test_no_switchboard_pool_is_incomplete(parts) -> None:
    db, _reconcile, marks = parts
    db.pool.side_effect = KeyError("switchboard")

    result = await job.run_calendar_time_asks_check(db, _sweep())

    assert result["reconciled"] is False and marks == ["incomplete"]


async def test_the_loop_rejects_a_non_positive_interval() -> None:
    with pytest.raises(ValueError):
        await job.run_calendar_time_asks_loop(MagicMock(), AsyncMock(), interval_s=0)
