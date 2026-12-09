"""The envelope fact a timer-wait card shows the owner (bu-dhloi1.305.2)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from butlers.core.wait_approval import (
    envelope_digest,
    envelope_fact,
    parse_envelope_fact,
    render_envelope_fact,
)

DEADLINE = datetime(2026, 12, 20, 14, 30, tzinfo=UTC)
DIGEST = envelope_digest("a" * 64, "b" * 64, DEADLINE, 3, {"at", "decision"})


def test_fact_carries_the_digest_and_the_closed_terms() -> None:
    fact = envelope_fact(DIGEST, DEADLINE, 3, {"decision", "at"})
    assert fact == {
        "v": 1,
        "approval_digest": DIGEST,
        "deadline": "2026-12-20T14:30:00+00:00",
        "max_wakes": 3,
        "kinds": ["at", "decision"],
    }
    assert parse_envelope_fact(fact) == fact


def test_render_shows_horizon_wake_cap_and_kinds() -> None:
    lines = render_envelope_fact(envelope_fact(DIGEST, DEADLINE, 3, {"at", "transition"}))
    assert lines == [
        "Wakes this goal on its own, no later than 2026-12-20 14:30 UTC",
        "At most 3 wakes",
        "Wakes on: at, transition",
    ]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda f: {**f, "approval_digest": "xyz"},
        lambda f: {**f, "max_wakes": 0},
        lambda f: {**f, "max_wakes": True},
        lambda f: {**f, "deadline": "tomorrow"},
        lambda f: {**f, "deadline": "2026-12-20T14:30:00"},
        lambda f: {**f, "kinds": ["https://evil.example"]},
        lambda f: {**f, "kinds": []},
        lambda f: {**f, "extra": 1},
        lambda f: {**f, "v": 2},
    ],
)
def test_malformed_fact_is_refused(mutate) -> None:
    fact = envelope_fact(DIGEST, DEADLINE, 3, {"at"})
    assert parse_envelope_fact(mutate(fact)) is None


def test_non_mapping_is_refused() -> None:
    assert parse_envelope_fact(None) is None
    assert parse_envelope_fact("{}") is None
