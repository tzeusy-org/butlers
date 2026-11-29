"""The calendar side of invite-and-await (bu-5ii4gj.8.1 S1): explicit responses only.

Real migrated Postgres, synthetic people and addresses.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from butlers.core.invite_ref import InviteKey
from butlers.modules.calendar.effect_echoes import (
    InviteRead,
    goal_effect_echoes,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

CAL = "owner@example.test"
START = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
KEY = InviteKey(b"synthetic-test-key")
SARAH = "sarah@example.test"
PRIYA = "priya@example.test"


async def _event(pool, ref: str, attendees: list[dict], *, status: str = "confirmed") -> None:
    source = await pool.fetchval(
        "INSERT INTO calendar_sources (source_key, source_kind, lane, provider, calendar_id,"
        " time_role) VALUES ($1, 'provider_event', 'user', 'double', $2, 'owner')"
        " ON CONFLICT (source_key) DO UPDATE SET calendar_id = EXCLUDED.calendar_id RETURNING id",
        "owner-cal",
        CAL,
    )
    await pool.execute(
        "INSERT INTO calendar_events (source_id, origin_ref, title, timezone, starts_at, ends_at,"
        " status, metadata, source_butler) VALUES ($1, $2, 'Coffee', 'UTC', $3, $4, $5,"
        " $6::text::jsonb, 'relationship')",
        source,
        ref,
        START,
        START + timedelta(hours=1),
        status,
        json.dumps({"attendee_status_provenance": attendees}),
    )


def _who(email: str, status: str, explicit: bool) -> dict:
    return {"email": email, "response_status": status, "response_status_explicit": explicit}


def _invite(effect: str, ref: str, *emails: str) -> InviteRead:
    return InviteRead(
        effect, CAL, ref, tuple((i, KEY.ref(e), KEY.version) for i, e in enumerate(emails))
    )


async def test_an_explicit_response_is_reported_and_a_default_is_not(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(
        pool,
        "evt-1",
        [_who(SARAH, "accepted", explicit=True), _who(PRIYA, "needsAction", explicit=False)],
    )

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-1", SARAH, PRIYA)], KEY)

    assert [(e.attendee_index, e.response) for e in echoes] == [
        (0, "accepted"),
        (1, "needs_action"),
    ]


async def test_a_response_the_provider_defaulted_is_never_an_echo(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    # A default "accepted" (the provider's own default, not the attendee's answer) is not explicit.
    await _event(pool, "evt-2", [_who(SARAH, "accepted", explicit=False)])

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-2", SARAH)], KEY)

    assert [e.response for e in echoes] == ["needs_action"]


async def test_each_attendee_is_matched_by_its_own_digest_and_case_is_ignored(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(
        pool,
        "evt-3",
        [_who("SARAH@Example.test", "declined", explicit=True), _who(PRIYA, "tentative", True)],
    )

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-3", SARAH, PRIYA)], KEY)

    assert [e.response for e in echoes] == ["declined", "tentative"]


async def test_the_ref_is_keyed_and_holds_no_address() -> None:
    assert KEY.ref(SARAH) == KEY.ref(" Sarah@Example.TEST ")
    assert SARAH not in KEY.ref(SARAH)
    # Another key gives another ref: a known-address list does not confirm it.
    assert KEY.ref(SARAH) != InviteKey(b"other").ref(SARAH)
    assert "synthetic" not in repr(KEY)


async def test_attendees_are_matched_by_ref_not_by_position(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    # The provider returns the attendees in the opposite order to the one the lead passed.
    await _event(pool, "evt-5", [_who(PRIYA, "declined", True), _who(SARAH, "accepted", True)])

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-5", SARAH, PRIYA)], KEY)

    assert [(e.attendee_index, e.response) for e in echoes] == [(0, "accepted"), (1, "declined")]


async def test_a_ref_from_another_key_version_reads_unknown(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(pool, "evt-6", [_who(SARAH, "accepted", True)])
    old = InviteKey(b"rotated-out")
    invite = InviteRead(effect, CAL, "evt-6", ((0, old.ref(SARAH), old.version),))

    echoes = await goal_effect_echoes(pool, [invite], KEY)

    assert [e.response for e in echoes] == ["unknown"]


async def test_a_deleted_event_reports_every_attendee_cancelled(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(pool, "evt-4", [_who(SARAH, "accepted", True)], status="cancelled")

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-4", SARAH, PRIYA)], KEY)

    assert [e.response for e in echoes] == ["cancelled", "cancelled"]


async def test_an_event_the_projection_lacks_reports_nothing(db) -> None:
    pool = await db("core")

    echoes = await goal_effect_echoes(pool, [_invite(str(uuid.uuid4()), "missing", SARAH)], KEY)

    assert [e.response for e in echoes] == [None]


async def test_an_attendee_removed_from_a_projected_event_reads_cancelled(db) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(pool, "evt-7", [_who(SARAH, "accepted", True)])

    echoes = await goal_effect_echoes(pool, [_invite(effect, "evt-7", SARAH, PRIYA)], KEY)

    # Priya's ref is gone from an event that is still projected: removed, not "not projected".
    assert [e.response for e in echoes] == ["accepted", "cancelled"]


async def test_an_event_with_no_attendee_account_reports_nothing_and_the_end_is_returned(
    db,
) -> None:
    pool = await db("core")
    effect = str(uuid.uuid4())
    await _event(pool, "evt-8", [_who(SARAH, "accepted", True)])
    await pool.execute(
        "UPDATE calendar_events SET metadata = '{}'::jsonb WHERE origin_ref = 'evt-8'"
    )
    await _event(pool, "evt-9", [_who(SARAH, "declined", True)])

    bare = await goal_effect_echoes(pool, [_invite(effect, "evt-8", SARAH)], KEY)
    full = await goal_effect_echoes(pool, [_invite(effect, "evt-9", SARAH)], KEY)

    assert [e.response for e in bare] == [None]
    assert full[0].event_end == START + timedelta(hours=1)
