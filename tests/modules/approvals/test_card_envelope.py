"""The Telegram card shows a timer wait's server-built terms (bu-dhloi1.305.4)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from butlers.core.wait_approval import envelope_digest, envelope_fact
from butlers.modules.approvals.notifications import (
    CARD_FIT_BUDGET,
    _utf16_units,
    render_approval_card,
)
from tests.modules.approvals.test_lineage_facts import _row

pytestmark = pytest.mark.unit

DEADLINE = datetime(2026, 12, 20, 14, 30, tzinfo=UTC)


def _fact(kinds=("at",)) -> dict:
    digest = envelope_digest("a" * 64, "b" * 64, DEADLINE, 2, set(kinds))
    return envelope_fact(digest, DEADLINE, 2, set(kinds))


def test_a_card_with_a_fact_shows_the_terms_and_names_their_digest() -> None:
    fact = _fact()
    card = render_approval_card({**_row(), "goal_envelope": fact})

    assert card.offer_decision is True
    assert "Follow-up this approval allows:" in card.message
    assert "no later than 2026-12-20 14:30 UTC" in card.message
    assert "At most 2 wakes" in card.message
    assert card.envelope_digest == fact["approval_digest"]


def test_a_card_without_a_fact_shows_none_and_names_no_digest() -> None:
    card = render_approval_card(_row())
    assert "Follow-up this approval allows" not in card.message
    assert card.envelope_digest is None


@pytest.mark.parametrize("stored", ["{}", {"v": 1}, {**_fact(), "kinds": ["https://x.example"]}])
def test_a_malformed_stored_fact_shows_and_records_nothing(stored) -> None:
    card = render_approval_card({**_row(), "goal_envelope": stored})
    assert "Follow-up this approval allows" not in card.message
    assert card.envelope_digest is None


def test_a_fact_that_does_not_fit_is_left_out_whole_and_not_recorded() -> None:
    # The call alone fits; the call plus the block does not.
    base = render_approval_card(_row()).message
    pad = "x" * (CARD_FIT_BUDGET - _utf16_units(base) - 40)
    row = {**_row(), "tool_args": {**_row()["tool_args"], "message": pad}}
    plain = render_approval_card(row)
    assert _utf16_units(plain.message) <= CARD_FIT_BUDGET

    card = render_approval_card({**row, "goal_envelope": _fact()})

    assert card.message == plain.message
    assert card.envelope_digest is None


def test_the_digest_is_named_only_when_the_block_is_in_the_text() -> None:
    card = render_approval_card({**_row(), "goal_envelope": _fact(("at", "transition"))})
    assert ("Follow-up this approval allows:" in card.message) == (card.envelope_digest is not None)
    assert "at, transition" in card.message
