"""A goal's committed calendar invite records its attendees, and echoes keep a monotonic revision.

bu-5ii4gj.8.1 S1, sw_088. Synthetic addresses; the digest key is a test key.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from butlers.capability_broker.contracts import Catalog
from butlers.capability_broker.domains import ApprovalsParking, DomainReceipt, EchoUnavailable
from butlers.capability_broker.invites import (
    apply_answers,
    invite_record,
    next_echo,
    owner_positions,
    validate_echoes,
)
from butlers.capability_broker.service import Broker
from butlers.core.invite_ref import InviteKey
from tests.capability_broker.helpers import capability
from tests.capability_broker.test_broker_ledger import (
    OWNER,
    StaticCatalog,
    _grant,
    _law,
    docker_available,
    world,
)

pytest_plugins = ("tests.capability_broker.test_broker_ledger",)

END = datetime(2026, 12, 9, 11, 0, tzinfo=UTC)
KEY = InviteKey(b"synthetic-test-key")
# A recording capability stands in for calendar_create_event: same identity, direct commit.
INVITE = capability("calendar_create_event", "record", "calendar")
ARGS = {
    "title": "Coffee",
    "attendees": ["sarah@example.test", "room1@resource.calendar.google.com", "Priya@Example.test"],
    "calendar_id": "owner@example.test",
}
RESULT = {"status": "created", "calendar_id": "owner@example.test", "event": {"event_id": "evt-1"}}


def pg(test):
    for mark in (
        pytest.mark.integration,
        pytest.mark.asyncio(loop_scope="session"),
        pytest.mark.skipif(not docker_available, reason="Docker not available"),
    ):
        test = mark(test)
    return test


def test_a_room_and_the_owner_are_never_recorded_and_positions_are_the_lead_s_own() -> None:
    record = invite_record(
        "calendar__calendar_create_event", ARGS, RESULT, KEY, skip=frozenset({0})
    )

    assert record is not None and record.event_ref == "evt-1"
    assert record.key_version == KEY.version
    assert [i for i, _ in record.attendees] == [2]  # 0 is the owner, 1 is a room
    assert record.attendees[0][1] == KEY.ref("priya@example.test")


@pytest.mark.parametrize(
    "value",
    [
        {"status": "deferred", "event_id": "evt-1", "calendar_id": "owner@example.test"},
        {"status": "declined", "event_id": "evt-1", "calendar_id": "owner@example.test"},
        {"status": "error", "event_id": "evt-1", "calendar_id": "owner@example.test"},
        {"calendar_id": "owner@example.test", "event": {"event_id": "evt-1"}},
        {"status": "created", "calendar_id": "owner@example.test", "event_id": "evt-1"},
    ],
)
def test_a_result_the_domain_did_not_apply_records_nothing(value) -> None:
    # The event ref comes only from the applied event payload, never a bare ``event_id``.
    args = {**ARGS, "event_id": "evt-1"}
    assert invite_record("calendar__calendar_update_event", args, value, KEY) is None


def test_an_applied_update_records_its_attendees() -> None:
    value = {"status": "updated", "calendar_id": "owner@example.test", "event": {"event_id": "e9"}}
    record = invite_record("calendar__calendar_update_event", ARGS, value, KEY)

    assert record is not None and record.event_ref == "e9"
    assert [i for i, _ in record.attendees] == [0, 2]


def test_no_key_or_no_attendees_or_another_capability_records_nothing() -> None:
    assert invite_record("calendar__calendar_create_event", ARGS, RESULT, None) is None
    assert invite_record("calendar__calendar_create_event", {"title": "x"}, RESULT, KEY) is None
    assert invite_record("calendar__calendar_list_events", ARGS, RESULT, KEY) is None


def test_a_record_holds_no_address() -> None:
    record = invite_record("calendar__calendar_create_event", ARGS, RESULT, KEY)
    assert "sarah" not in repr(record).lower() and "priya" not in repr(record).lower()


async def test_the_owner_position_is_found_by_the_brokers_owner_match(monkeypatch) -> None:
    from butlers.capability_broker import recipients

    owner = uuid4()

    async def live_owner(_connection):
        return owner

    async def is_owner(_connection, value, who, channel):
        return who == owner and value == "owner@example.test" and channel == "email"

    monkeypatch.setattr(recipients, "live_owner", live_owner)
    monkeypatch.setattr(recipients, "_is_owner", is_owner)
    args = {"attendees": ["sarah@example.test", "owner@example.test"]}

    assert await owner_positions(object(), args) == frozenset({1})


def _echo(effect, index, response, end=None):
    return SimpleNamespace(
        effect_id=str(effect), attendee_index=index, response=response, event_end=end
    )


def test_a_reply_is_validated_against_the_recorded_attendees_and_never_coerced() -> None:
    effect, other = uuid4(), uuid4()
    recorded = {effect: {0, 2}}
    reply = [
        _echo(effect, 0, "accepted", END),
        _echo(effect, 2, "unknown"),
        _echo(effect, 1, "accepted"),  # an unrecorded index
        _echo(other, 0, "accepted"),  # an effect not recorded for the goal
        _echo(effect, 0, "maybe"),  # outside the closed set
        _echo(effect, True, "accepted"),  # a bool is not an index
        _echo(effect, "0", "accepted"),  # a string is not coerced
        _echo("not-a-uuid", 0, "accepted"),
        _echo(effect, 0, "accepted", "2026-12-09T11:00:00Z"),  # a string end is not coerced
        _echo(effect, 0, "accepted", datetime(2026, 12, 9, 11, 0)),  # a naive end is refused
    ]

    readings, unknown, dropped = validate_echoes(reply, recorded)

    assert readings == [(effect, 0, "accepted", END)]
    assert unknown == {(effect, 2)}
    assert dropped == 8
    # A response that is a list or a dict is dropped, not a TypeError from the set lookup.
    for odd in ([], {}, ["accepted"], {"a": 1}):
        assert validate_echoes([_echo(effect, 0, odd)], recorded) == ([], set(), 1)


class _Domains:
    """Delegates everything but the echo read to the world's real domains."""

    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.base = reply, fail, None

    def __getattr__(self, name):
        return getattr(self.base, name)

    async def effect_echoes(self, domain, goal_id, invites):
        if self.fail:
            raise EchoUnavailable("down")
        return self.reply(invites)


@pytest.mark.parametrize(
    ("stored", "answer", "expected"),
    [
        (None, None, None),
        (None, "needs_action", None),
        (None, "accepted", "accepted"),
        ("accepted", "accepted", None),
        ("accepted", "declined", "declined"),
        ("accepted", "needs_action", "reset"),
        ("reset", "needs_action", None),
        ("reset", "accepted", "accepted"),
        ("accepted", "cancelled", "cancelled"),
        ("accepted", "bogus", None),
    ],
)
def test_the_echo_transition_table(stored, answer, expected) -> None:
    assert next_echo(stored, answer) == expected


@pg
async def test_a_commit_writes_its_attendees_once_and_revisions_are_monotonic(
    broker_db_url,
) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        broker = Broker(
            w.broker.pool,
            StaticCatalog(Catalog("catalog-v1", (INVITE,))),
            w.broker.domains,
            w.signer,
            invite_key=KEY,
        )
        w.forwarder.receipt = DomainReceipt("committed", "r", RESULT)
        goal = await w.goal(_grant(INVITE))
        _, token = await w.invocation(goal, _grant(INVITE))

        result = await broker.call(goal, token, INVITE.identity, ARGS)

        rows = await w.owner.fetch(
            "SELECT * FROM switchboard.effect_attendees WHERE effect_id = $1 ORDER BY 3",
            result.effect_id,
        )
        assert [r["attendee_index"] for r in rows] == [0, 2]
        assert {r["event_ref"] for r in rows} == {"evt-1"}
        assert all(
            "sarah" not in str(dict(r)).lower() and "priya" not in str(dict(r)).lower()
            for r in rows
        )

        async def echo(answer):
            async with w.owner.acquire() as c:
                await apply_answers(c, goal, [(result.effect_id, 0, answer, END)])
            return await w.owner.fetchrow(
                "SELECT response, revision FROM switchboard.effect_echoes"
                " WHERE effect_id = $1 AND attendee_index = 0",
                result.effect_id,
            )

        assert (await echo("needs_action")) is None
        assert tuple(await echo("accepted")) == ("accepted", 1)
        assert tuple(await echo("accepted")) == ("accepted", 1)
        assert tuple(await echo("needs_action")) == ("reset", 2)
        assert tuple(await echo("accepted")) == ("accepted", 3)
        assert tuple(await echo("declined")) == ("declined", 4)
        ends = await w.owner.fetchval(
            "SELECT event_ends_at FROM switchboard.effect_echoes WHERE effect_id = $1",
            result.effect_id,
        )
        assert ends == END


@pg
async def test_a_failed_effect_records_no_attendee(broker_db_url) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        broker = Broker(
            w.broker.pool,
            StaticCatalog(Catalog("catalog-v1", (INVITE,))),
            w.broker.domains,
            w.signer,
            invite_key=KEY,
        )
        w.forwarder.receipt = DomainReceipt("failed")
        goal = await w.goal(_grant(INVITE))
        _, token = await w.invocation(goal, _grant(INVITE))

        await broker.call(goal, token, INVITE.identity, ARGS)

        assert await w.owner.fetchval("SELECT count(*) FROM switchboard.effect_attendees") == 0


async def _committed(w, key, domains=None):
    catalog = StaticCatalog(Catalog("catalog-v1", (INVITE,)))
    if domains is not None:
        domains.base = w.broker.domains
    broker = Broker(w.broker.pool, catalog, domains or w.broker.domains, w.signer, invite_key=key)
    w.forwarder.receipt = DomainReceipt("committed", "r", RESULT)
    goal = await w.goal(_grant(INVITE))
    _, token = await w.invocation(goal, _grant(INVITE))
    result = await broker.call(goal, token, INVITE.identity, ARGS)
    assert result.status == "committed", result
    return broker, goal, result


@pg
async def test_with_no_key_nothing_is_recorded(broker_db_url) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        _, _, result = await _committed(w, None)

        assert result.status == "committed"
        assert await w.owner.fetchval("SELECT count(*) FROM switchboard.effect_attendees") == 0


@pg
async def test_a_failed_read_is_unavailable_never_no_echo(broker_db_url) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        broker, goal, _ = await _committed(w, KEY, _Domains(fail=True))

        sync = await broker.sync_echoes(goal)

        assert sync.unavailable and sync.changed == 0
        assert await w.owner.fetchval("SELECT count(*) FROM switchboard.effect_echoes") == 0


@pg
async def test_a_reply_about_a_foreign_effect_is_dropped_and_unknown_is_reported(
    broker_db_url,
) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        probe = _Domains(lambda invites: [])
        broker, goal, result = await _committed(w, KEY, probe)
        effect = result.effect_id
        probe.reply = lambda invites: [
            _echo(effect, 0, "accepted"),
            _echo(effect, 2, "unknown"),
            _echo(uuid4(), 0, "accepted"),
        ]

        sync = await broker.sync_echoes(goal)

        assert (sync.changed, sync.dropped, sync.unavailable) == (1, 1, False)
        assert sync.unknown == {(effect, 2)}
        stored = await w.owner.fetch("SELECT attendee_index FROM switchboard.effect_echoes")
        assert [r["attendee_index"] for r in stored] == [0]


@pg
@pytest.mark.parametrize("reply", ["garbage", {"effect_id": "x"}, 7])
async def test_a_reply_that_is_not_a_list_is_unavailable_never_no_echo(
    broker_db_url, reply
) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        broker, goal, _ = await _committed(w, KEY, _Domains(lambda invites: reply))

        sync = await broker.sync_echoes(goal)

        assert sync.unavailable and sync.changed == 0 and sync.dropped == 0
        assert await w.owner.fetchval("SELECT count(*) FROM switchboard.effect_echoes") == 0


@pg
async def test_an_unhashable_response_in_a_reply_is_dropped_not_raised(broker_db_url) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        probe = _Domains(lambda invites: [])
        broker, goal, result = await _committed(w, KEY, probe)
        probe.reply = lambda invites: [
            _echo(result.effect_id, 0, ["accepted"]),
            _echo(result.effect_id, 2, {"accepted": 1}),
        ]

        sync = await broker.sync_echoes(goal)

        assert (sync.changed, sync.dropped, sync.unavailable) == (0, 2, False)


@pg
async def test_the_owner_s_own_address_is_not_recorded_on_a_real_database(broker_db_url) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        await w.owner.execute(
            "INSERT INTO relationship.entity_facts (subject, predicate, object, object_kind, src,"
            " conf, observed_at, validity, content_authority, verified) VALUES ($1, 'has-email',"
            " 'owner@example.test', 'literal', 'relationship', 1.0, now(), 'active', 'owner', true)",
            OWNER,
        )
        broker = Broker(
            w.broker.pool,
            StaticCatalog(Catalog("catalog-v1", (INVITE,))),
            w.broker.domains,
            w.signer,
            invite_key=KEY,
        )
        w.forwarder.receipt = DomainReceipt("committed", "r", RESULT)
        goal = await w.goal(_grant(INVITE))
        _, token = await w.invocation(goal, _grant(INVITE))
        args = {**ARGS, "attendees": ["sarah@example.test", "Owner@Example.test"]}

        result = await broker.call(goal, token, INVITE.identity, args)

        rows = await w.owner.fetch(
            "SELECT attendee_index FROM switchboard.effect_attendees WHERE effect_id = $1",
            result.effect_id,
        )
        assert [r["attendee_index"] for r in rows] == [0]


@pg
async def test_a_parked_invite_records_its_attendees_when_approved_and_committed(
    broker_db_url,
) -> None:
    async with world(broker_db_url, catalog=Catalog("catalog-v1", (INVITE,))) as w:
        broker = Broker(
            w.broker.pool,
            StaticCatalog(Catalog("catalog-v1", (INVITE,))),
            ApprovalsParking({"calendar": w.domain}, w.forwarder),
            w.signer,
            invite_key=KEY,
        )
        await _law(w, "capability", INVITE.identity, "always_ask")
        goal = await w.goal(_grant(INVITE))
        _, token = await w.invocation(goal, _grant(INVITE))

        parked = await broker.call(goal, token, INVITE.identity, ARGS)

        assert parked.status == "parked"
        assert await w.owner.fetchval("SELECT count(*) FROM switchboard.effect_attendees") == 0
        w.forwarder.receipt = DomainReceipt("committed", "r-2", RESULT)
        assert parked.effect_id is not None and parked.approval_ref is not None
        done = await broker.execute_approved(goal, parked.effect_id, parked.approval_ref, ARGS)

        assert done.status == "committed"
        rows = await w.owner.fetch(
            "SELECT attendee_index, event_ref FROM switchboard.effect_attendees"
            " WHERE effect_id = $1 ORDER BY 1",
            parked.effect_id,
        )
        assert [(r["attendee_index"], r["event_ref"]) for r in rows] == [(0, "evt-1"), (2, "evt-1")]
