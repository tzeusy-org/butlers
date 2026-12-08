"""Which edits on Google may be adopted as the owner's own (bu-5ii4gj.10 G3, REQ-module-calendar-065). Synthetic data."""

from __future__ import annotations

import pytest

from butlers.modules.calendar.owner_edit import adoptable

_SEEN = {
    "title": "Synthetic",
    "start": "2026-12-09T10:00:00+00:00",
    "end": "2026-12-09T10:30:00+00:00",
}


@pytest.mark.parametrize(
    ("divergence", "rule", "expected"),
    [
        ({"reasons": ["moved"], "seen": _SEEN}, None, True),
        ({"reasons": ["deleted"], "seen": None}, None, True),
        ({"reasons": ["moved"], "seen": _SEEN}, "RRULE:FREQ=WEEKLY", False),
        ({"reasons": ["deleted"], "seen": None}, "RRULE:FREQ=DAILY", False),
        ({"reasons": ["retitled"], "seen": _SEEN}, None, False),
        ({"reasons": ["moved", "retitled"], "seen": _SEEN}, None, False),
        ({"reasons": ["moved"], "seen": None}, None, False),
        ({"reasons": ["moved"], "seen": {**_SEEN, "end": _SEEN["start"]}}, None, False),
        ({"reasons": ["moved"], "seen": {**_SEEN, "start": "not a time"}}, None, False),
    ],
)
def test_only_a_pure_move_or_delete_of_a_one_off_has_the_adoptable_shape(
    divergence, rule, expected
) -> None:
    assert adoptable(divergence, recurrence_rule=rule) is expected
