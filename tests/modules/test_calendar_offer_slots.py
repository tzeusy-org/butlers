"""offer_slots: three spread slots on distinct local days (REQ-calendar-time-asks-002)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from butlers.modules.calendar.conflicts import DEFAULT_MIN_NOTICE, offer_slots

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)  # a Monday
HALF_HOUR = timedelta(minutes=30)


def _slot(day_offset: int, hour: int, minute: int = 0) -> tuple[datetime, datetime]:
    start = datetime(2026, 12, 7 + day_offset, hour, minute, tzinfo=UTC)
    return start, start + HALF_HOUR


def _free(*specs: tuple[int, int]) -> list[tuple[datetime, datetime]]:
    return [_slot(d, h) for d, h in specs]


def _days(result) -> list[int]:
    return [datetime.fromisoformat(s["start_at"]).day for s in result.slots]


def test_three_slots_land_on_three_distinct_days() -> None:
    free = _free(*[(d, h) for d in (1, 2, 3, 4, 5) for h in (9, 14)])
    result = offer_slots(free, now=NOW, bucket="b1")
    assert len(result.slots) == 3
    assert len(set(_days(result))) == 3


def test_slots_come_from_different_parts_of_the_day_when_available() -> None:
    free = _free(*[(d, h) for d in (1, 2, 3) for h in (9, 14, 18)])
    result = offer_slots(free, now=NOW, bucket="b1")
    hours = [datetime.fromisoformat(s["start_at"]).hour for s in result.slots]
    assert len({"morning" if h < 12 else "afternoon" if h < 17 else "evening" for h in hours}) == 3


def test_consecutive_days_are_skipped_when_a_later_day_exists() -> None:
    free = _free(*[(d, 10) for d in (1, 2, 3, 4, 5)])
    assert _days(offer_slots(free, now=NOW, bucket="b")) == [8, 10, 12]


def test_minimum_notice_drops_a_slot_that_starts_too_soon() -> None:
    soon = (NOW + timedelta(hours=2), NOW + timedelta(hours=2, minutes=30))
    later = _slot(3, 10)
    result = offer_slots([soon, later], now=NOW, bucket="b")
    assert [s["start_at"] for s in result.slots] == [later[0].isoformat()]
    assert DEFAULT_MIN_NOTICE == timedelta(hours=18)


def test_fewer_days_than_k_returns_what_exists_and_nothing_when_empty() -> None:
    assert len(offer_slots(_free((1, 9), (1, 14)), now=NOW, bucket="b").slots) == 1
    empty = offer_slots([], now=NOW, bucket="b")
    assert empty.slots == []


def test_the_digest_is_stable_and_moves_with_the_slots_or_the_bucket() -> None:
    free = _free(*[(d, 10) for d in (1, 3, 5)])
    first = offer_slots(free, now=NOW, bucket="b1")
    assert offer_slots(list(reversed(free)), now=NOW, bucket="b1").slot_set_digest == (
        first.slot_set_digest
    )
    assert offer_slots(free, now=NOW, bucket="b2").slot_set_digest != first.slot_set_digest
    assert offer_slots(free[:2], now=NOW, bucket="b1").slot_set_digest != first.slot_set_digest


def test_local_days_decide_distinctness_not_utc_days() -> None:
    zone = ZoneInfo("Pacific/Auckland")  # UTC+13 in December
    # 23:00Z and 02:00Z the next day are the same Auckland day (12:00 and 15:00).
    a = (datetime(2026, 12, 8, 23, 0, tzinfo=UTC), datetime(2026, 12, 8, 23, 30, tzinfo=UTC))
    b = (datetime(2026, 12, 9, 2, 0, tzinfo=UTC), datetime(2026, 12, 9, 2, 30, tzinfo=UTC))
    result = offer_slots([a, b], now=NOW, bucket="b", display_timezone="Pacific/Auckland")
    assert len(result.slots) == 1
    assert result.slots[0]["timezone"] == "Pacific/Auckland"
    assert zone.key == "Pacific/Auckland"
