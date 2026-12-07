"""The park-time audience is stamped on the real row and cannot be changed after (bu-m1u7zy.24)."""

from __future__ import annotations

import importlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest

from butlers.modules.approvals.goal_park import GoalLineage, park_goal_effect
from butlers.modules.approvals.lineage_facts import lineage_facts
from butlers.modules.approvals.models import PendingAction
from butlers.modules.calendar.goal_audience import TOO_MANY, UNREAD, goal_event_audience
from tests.capability_broker.test_domain_gate_claim import _pool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

AUDIENCE = ["existing@example.test", "guest@example.test"]
ARGS = {"event_id": "e1", "attendees": ["guest@example.test"]}


async def _park(pool, audience):
    effect = uuid4()
    await park_goal_effect(
        pool,
        lineage=GoalLineage(uuid4(), uuid4(), 0, False, "owner", effect),
        tool_name="calendar_update_event",
        tool_args=ARGS,
        allow_standing_rule=False,
        recipient_is_owner=False,
        origin_butler="calendar",
        audience=audience,
    )
    return effect


async def _row(pool, effect):
    return await pool.fetchrow("SELECT * FROM pending_actions WHERE id = $1", effect)


async def test_the_park_stamps_the_audience_and_the_owner_is_shown_it(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, AUDIENCE)

        row = await _row(pool, effect)
        assert row["goal_audience"] == AUDIENCE and row["tool_args"] == ARGS  # Not in the args.
        facts = lineage_facts(PendingAction.from_row(row))
        assert facts is not None and facts.audience == tuple(AUDIENCE)
        assert ("Also reaches", "2 on the event today: " + ", ".join(AUDIENCE)) in [
            (f.label, f.value) for f in facts.facts
        ]


async def test_a_call_that_reaches_no_one_extra_records_nothing(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)

        assert (await _row(pool, effect))["goal_audience"] is None


async def test_a_recorded_audience_cannot_be_changed_or_cleared(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, AUDIENCE)

        for value in (["extra@example.test"], [], None):
            with pytest.raises(asyncpg.RaiseError, match="write-once"):
                await pool.execute(
                    "UPDATE pending_actions SET goal_audience = $2 WHERE id = $1", effect, value
                )
        await pool.execute(  # Unchanged is not a change.
            "UPDATE pending_actions SET goal_audience = $2, status = 'approved' WHERE id = $1",
            effect,
            AUDIENCE,
        )
        assert (await _row(pool, effect))["goal_audience"] == AUDIENCE


async def test_an_audience_cannot_be_recorded_once_the_action_is_decided(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)
        await pool.execute("UPDATE pending_actions SET status = 'approved' WHERE id = $1", effect)

        with pytest.raises(asyncpg.RaiseError, match="only while the action is pending"):
            await pool.execute(
                "UPDATE pending_actions SET goal_audience = $2 WHERE id = $1", effect, AUDIENCE
            )


async def test_an_audience_needs_a_goal_and_an_array(broker_db_url):
    async with _pool(broker_db_url) as pool:
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at,"
                " goal_audience) VALUES ($1, 't', '{}'::jsonb, 'pending', now(), '[]'::jsonb)",
                uuid4(),
            )


async def test_a_marker_is_stamped_and_shown_with_its_reason(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, UNREAD)

        row = await _row(pool, effect)
        assert row["goal_audience"] == UNREAD
        assert "could not be read" in str(lineage_facts(PendingAction.from_row(row)).facts)
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "UPDATE pending_actions SET goal_audience = $2 WHERE id = $1",
                (await _park(pool, None)),
                {"unavailable": "anything"},
            )


async def test_one_update_cannot_both_approve_and_stamp(broker_db_url):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)

        with pytest.raises(asyncpg.RaiseError, match="only while the action is pending"):
            await pool.execute(
                "UPDATE pending_actions SET goal_audience = $2, status = 'approved' WHERE id = $1",
                effect,
                AUDIENCE,
            )


async def test_the_downgrade_is_rerunnable_and_refuses_a_recorded_audience(broker_db_url):
    migration = importlib.import_module("butlers.modules.approvals.migrations.025_goal_audience")
    statements: list[str] = []
    original = migration.op
    migration.op = SimpleNamespace(execute=statements.append)
    try:
        migration.downgrade()
        migration.upgrade()
    finally:
        migration.op = original
    down, drop_fn = statements[0], statements[1]
    async with _pool(broker_db_url) as pool:
        async with pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute(
                    "INSERT INTO pending_actions (id, tool_name, tool_args, status, requested_at,"
                    " goal_id, goal_invocation_id, goal_depth, goal_exposed, goal_origin,"
                    " goal_audience) VALUES ($1, 't', '{}', 'pending', now(), $2, $3, 0, false,"
                    " 'owner', $4)",
                    uuid4(),
                    uuid4(),
                    uuid4(),
                    AUDIENCE,
                )
                with pytest.raises(asyncpg.RaiseError, match="Cannot downgrade"):
                    await conn.execute(down)
            finally:
                await tx.rollback()
            tx = conn.transaction()
            await tx.start()
            try:
                await conn.execute("DELETE FROM pending_actions WHERE goal_audience IS NOT NULL")
                await conn.execute(down)
                await conn.execute(drop_fn)
                await conn.execute(down)  # Already downgraded: a re-run changes nothing.
                await conn.execute(drop_fn)
            finally:
                await tx.rollback()


CAL = "owner@example.test"
START = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


async def _event(pool, key, calendar, ref, metadata, *, status="confirmed"):
    source = await pool.fetchval(
        "INSERT INTO calendar_sources (source_key, source_kind, lane, provider, calendar_id,"
        " time_role) VALUES ($1, 'provider_event', 'user', 'double', $2, 'owner')"
        " ON CONFLICT (source_key) DO UPDATE SET calendar_id = EXCLUDED.calendar_id RETURNING id",
        key,
        calendar,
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
        json.dumps(metadata),
    )


async def test_the_audience_reads_the_one_calendar_the_update_names(broker_db_url):
    async with _pool(broker_db_url) as pool:
        ref = f"evt-{uuid4()}"
        mine = {
            "organizer": " Boss@Example.test ",
            "attendees": [{"email": "A@Example.test"}],
            "attendee_status_provenance": [
                {"email": "a@example.test"},
                {"email": "b@example.test"},
            ],
        }
        other = {"attendees": [{"email": "leak@other.test"}]}
        await _event(pool, f"k-{ref}", f"{ref}-mine@example.test", ref, mine)
        await _event(pool, f"o-{ref}", f"{ref}-other@example.test", ref, other)
        await _event(
            pool,
            f"c-{ref}",
            f"{ref}-mine@example.test",
            ref,
            {"attendees": [{"email": "cancelled@example.test"}]},
            status="cancelled",
        )

        named = await goal_event_audience(pool, f"{ref}-mine@example.test", ref)
        assert named == ["a@example.test", "b@example.test", "boss@example.test"]
        # Without a calendar two sources hold this reference: nothing is recorded.
        assert await goal_event_audience(pool, None, ref) == UNREAD
        assert await goal_event_audience(pool, f"{ref}-none@example.test", ref) == UNREAD


async def test_a_cancelled_only_event_and_an_oversized_one_record_no_list(broker_db_url):
    async with _pool(broker_db_url) as pool:
        ref = f"evt-{uuid4()}"
        await _event(
            pool, f"k-{ref}", f"{ref}@example.test", ref, {"attendees": []}, status="cancelled"
        )
        assert await goal_event_audience(pool, f"{ref}@example.test", ref) == UNREAD

        big = f"evt-{uuid4()}"
        crowd = {"attendees": [{"email": f"p{i}@example.test"} for i in range(40)]}
        await _event(pool, f"k-{big}", f"{big}@example.test", big, crowd)
        assert await goal_event_audience(pool, f"{big}@example.test", big) == TOO_MANY


@pytest.mark.parametrize(
    "shape",
    [{"x": 1}, "str", 7, {"unavailable": "unread", "extra": 1}, {"unavailable": "other"}, {}],
)
async def test_the_check_refuses_every_shape_but_an_array_or_one_key_marker(broker_db_url, shape):
    async with _pool(broker_db_url) as pool:
        effect = await _park(pool, None)

        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "UPDATE pending_actions SET goal_audience = $2::text::jsonb WHERE id = $1",
                effect,
                json.dumps(shape),
            )


OWNER_ID = uuid4()
OWNER_EMAIL = "owner-audience@example.test"


async def _seed_owner(pool) -> None:
    await pool.execute(
        "UPDATE public.entities SET roles = array_remove(roles, 'owner') "
        "WHERE 'owner' = ANY(roles) AND id <> $1",
        OWNER_ID,
    )
    await pool.execute(
        "INSERT INTO public.entities (id, canonical_name, roles) VALUES "
        "($1, 'Audience Test Owner', ARRAY['owner']) ON CONFLICT DO NOTHING",
        OWNER_ID,
    )
    await pool.execute(
        "DELETE FROM relationship.entity_facts "
        "WHERE subject = $1 AND predicate = 'has-email' AND object = $2",
        OWNER_ID,
        OWNER_EMAIL,
    )
    await pool.execute(
        "INSERT INTO relationship.entity_facts (subject, predicate, object, object_kind, src,"
        " conf, observed_at, validity, content_authority, verified) VALUES ($1, 'has-email',"
        " $2, 'literal', 'relationship', 1.0, now(), 'active', 'owner', true)",
        OWNER_ID,
        OWNER_EMAIL,
    )


async def _insert_update_rule(pool, event_id: str):
    rule_id = uuid4()
    await pool.execute(
        "INSERT INTO approval_rules (id, tool_name, arg_constraints, description, max_uses) "
        "VALUES ($1, 'calendar_update_event', $2::jsonb, 'update rule', 3)",
        rule_id,
        {"event_id": {"type": "exact", "value": event_id}},
    )
    return rule_id


@pytest.mark.parametrize(
    "audience",
    [
        ["existing@example.test", "guest@example.test"],
        [OWNER_EMAIL, "existing@example.test"],
        UNREAD,
        TOO_MANY,
    ],
)
async def test_standing_rule_skips_and_parks_when_audience_has_unnamed_non_owner_or_marker(
    broker_db_url, audience
):
    async with _pool(broker_db_url) as pool:
        await _seed_owner(pool)
        event_id = f"evt-{uuid4()}"
        rule_id = await _insert_update_rule(pool, event_id)
        effect = uuid4()

        outcome = await park_goal_effect(
            pool,
            lineage=GoalLineage(uuid4(), uuid4(), 0, False, "owner", effect),
            tool_name="calendar_update_event",
            tool_args={"event_id": event_id, "attendees": ["guest@example.test"]},
            allow_standing_rule=True,
            recipient_is_owner=False,
            origin_butler="calendar",
            audience=audience,
        )

        assert outcome.rule_id is None
        row = await _row(pool, effect)
        assert row["status"] == "pending"
        assert row["approval_rule_id"] is None
        assert row["decided_by"] is None
        assert row["goal_audience"] == audience
        assert row["goal_rule_possible"] is False
        use_count = await pool.fetchval(
            "SELECT use_count FROM approval_rules WHERE id = $1", rule_id
        )
        assert use_count == 0


@pytest.mark.parametrize(
    "audience",
    [
        [],
        ["guest@example.test"],
        [OWNER_EMAIL],
        [OWNER_EMAIL, "guest@example.test"],
    ],
)
async def test_standing_rule_auto_approves_when_audience_is_only_owner_or_named_parties(
    broker_db_url, audience
):
    async with _pool(broker_db_url) as pool:
        await _seed_owner(pool)
        event_id = f"evt-{uuid4()}"
        rule_id = await _insert_update_rule(pool, event_id)
        effect = uuid4()

        outcome = await park_goal_effect(
            pool,
            lineage=GoalLineage(uuid4(), uuid4(), 0, False, "owner", effect),
            tool_name="calendar_update_event",
            tool_args={"event_id": event_id, "attendees": [" Guest@Example.test "]},
            allow_standing_rule=True,
            recipient_is_owner=False,
            origin_butler="calendar",
            audience=audience,
        )

        assert outcome.rule_id == rule_id
        row = await _row(pool, effect)
        assert row["status"] == "approved"
        assert row["approval_rule_id"] == rule_id
        assert row["decided_by"] == f"rule:{rule_id}"
        assert row["goal_audience"] == audience
        assert row["goal_rule_possible"] is True
        use_count = await pool.fetchval(
            "SELECT use_count FROM approval_rules WHERE id = $1", rule_id
        )
        assert use_count == 1
