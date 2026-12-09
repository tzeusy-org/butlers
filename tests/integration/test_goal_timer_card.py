"""Real-PostgreSQL proof of a timer wait's card (bu-dhloi1.305.2).

A registered timer wait replaces the effect's pre-wait card: the old tokens go stale, the new
dashboard presentation records the digest of the envelope it shows, and redeeming its token hands
that digest to the owner decision. Nothing here flips a rollout flag the product keeps dark; the
owner-decision path is a recording double (``tests/goal_runner/test_goal_wait_until.py`` proves the
real one against the wait gate).
"""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from butlers.api.routers import approvals as routes
from butlers.core import owner_delivery as od
from butlers.core.approval_delivery_worker import ApprovalDeliveryWorker, HandoffResult
from butlers.core.wait_approval import envelope_digest, envelope_fact
from butlers.modules.approvals.delivery_recovery import (
    ApprovalDeliveryRenderer,
    ApprovalDeliveryRepository,
)
from butlers.modules.approvals.goal_park import supersede_goal_card
from butlers.modules.approvals.owner_delivery_bridge import (
    dashboard_envelope_fact,
    present_on_dashboard,
)
from tests.integration.test_owner_delivery_ledger import (  # noqa: F401
    _RECIPIENT,
    _card_tokens,
    _enable,
    _park,
    _Runtime,
    ledger_pool,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

GOAL = uuid.UUID(int=0)
DEADLINE = datetime(2026, 12, 20, 14, 30, tzinfo=UTC)


def _fact(seed: str = "a") -> dict[str, Any]:
    digest = envelope_digest(seed * 64, "b" * 64, DEADLINE, 2, {"at"})
    return envelope_fact(digest, DEADLINE, 2, {"at"})


class _Decisions:
    live = True

    def __init__(self) -> None:
        self.shown: list[str | None] = []

    async def effect_for_approval(self, goal_id: Any, approval_ref: str) -> uuid.UUID:
        return uuid.uuid4()

    async def record(self, goal_id, effect_id, owner, decision, shown_envelope=None):
        self.shown.append(shown_envelope)
        return SimpleNamespace(effect_id=effect_id, outcome="approved")

    async def drive(self, decided: Any) -> None:
        return None


async def _card(pool: Any, action_id: uuid.UUID) -> od.Presentation:
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT * FROM pending_actions WHERE id = $1 FOR UPDATE", action_id
        )
        presentation = await present_on_dashboard(conn, row)
    assert presentation is not None
    return presentation


async def _goal_card(pool: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """A goal effect with a pre-wait dashboard card; returns the action and the goal."""
    await _enable(pool)
    action_id = await _park(pool, card=True)
    goal = uuid.uuid4()
    await pool.execute(
        "UPDATE pending_actions SET goal_id = $2, goal_invocation_id = $3, goal_depth = 0, "
        "goal_exposed = false, goal_origin = 'owner' WHERE id = $1",
        action_id,
        goal,
        uuid.uuid4(),
    )
    return action_id, goal


async def _approve(
    pool: Any, action_id: uuid.UUID, token: str, decisions: Any, echoed: str | None = None
) -> Any:
    return await routes.approve_owning_action(
        parsed_id=action_id,
        actor_id="owner:synthetic",
        edits=None,
        action_butler="relationship",
        target_pool=pool,
        db_mgr=object(),
        mcp_mgr=object(),
        owner_delivery_token=token,
        owner_delivery_surface="dashboard",
        owner_decisions=decisions,
        echoed_envelope=echoed,
    )


async def test_the_pre_wait_card_goes_stale_and_the_new_card_records_what_it_shows(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    old = await _card(pool, action_id)
    assert (
        await pool.fetchval(
            "SELECT shown_envelope_digest FROM public.owner_delivery_presentations WHERE id = $1",
            old.id,
        )
    ) is None
    fact = _fact()

    assert await supersede_goal_card(pool, goal, action_id, fact) is True

    # The pre-wait token refuses; nothing is decided by it.
    decisions = _Decisions()
    with pytest.raises(HTTPException) as refused:
        await _approve(pool, action_id, old.tokens["approve"], decisions)
    assert refused.value.detail["reason"] == "stale_generation"
    assert decisions.shown == []

    new = await _card(pool, action_id)
    assert new.generation == old.generation + 1 and new.id != old.id
    assert (
        await pool.fetchval(
            "SELECT shown_envelope_digest FROM public.owner_delivery_presentations WHERE id = $1",
            new.id,
        )
        == fact["approval_digest"]
    )

    await _approve(
        pool, action_id, new.tokens["approve"], decisions, echoed=fact["approval_digest"]
    )
    assert decisions.shown == [fact["approval_digest"]]


@pytest.mark.parametrize("echo", ["missing", "other"])
async def test_a_card_whose_terms_the_client_did_not_echo_passes_no_digest(
    ledger_pool,  # noqa: F811
    echo: str,
) -> None:
    """An old client, or one that rendered other terms, approves the call and taps nothing."""
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await supersede_goal_card(pool, goal, action_id, _fact())
    card = await _card(pool, action_id)
    decisions = _Decisions()

    await _approve(
        pool,
        action_id,
        card.tokens["approve"],
        decisions,
        echoed=None if echo == "missing" else "0" * 64,
    )

    assert decisions.shown == [None]


async def test_the_card_renders_the_server_built_fact(ledger_pool) -> None:  # noqa: F811
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await supersede_goal_card(pool, goal, action_id, _fact())
    row = await pool.fetchrow("SELECT * FROM pending_actions WHERE id = $1", action_id)
    assert dashboard_envelope_fact(row) == _fact()
    card = await routes._dashboard_owner_delivery_card(pool, action_id)
    assert card is not None and card.envelope == [
        "Wakes this goal on its own, no later than 2026-12-20 14:30 UTC",
        "At most 2 wakes",
        "Wakes on: at",
    ]


async def test_superseding_twice_with_the_same_envelope_changes_nothing(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await _card(pool, action_id)
    assert await supersede_goal_card(pool, goal, action_id, _fact()) is True
    generation = await pool.fetchval(
        "SELECT generation FROM public.owner_delivery_subjects WHERE source_ref = $1",
        str(action_id),
    )
    assert await supersede_goal_card(pool, goal, action_id, _fact()) is True
    assert generation == await pool.fetchval(
        "SELECT generation FROM public.owner_delivery_subjects WHERE source_ref = $1",
        str(action_id),
    )
    # A different envelope supersedes again.
    assert await supersede_goal_card(pool, goal, action_id, _fact("c")) is True
    assert (
        await pool.fetchval(
            "SELECT generation FROM public.owner_delivery_subjects WHERE source_ref = $1",
            str(action_id),
        )
        == generation + 1
    )


async def test_supersede_refuses_a_foreign_goal_a_decided_action_and_a_malformed_fact(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    assert await supersede_goal_card(pool, uuid.uuid4(), action_id, _fact()) is False
    assert await supersede_goal_card(pool, goal, action_id, {**_fact(), "kinds": ["x y"]}) is False
    await pool.execute("UPDATE pending_actions SET status = 'approved' WHERE id = $1", action_id)
    assert await supersede_goal_card(pool, goal, action_id, _fact()) is False
    assert (
        await pool.fetchval("SELECT goal_envelope FROM pending_actions WHERE id = $1", action_id)
        is None
    )


async def test_a_stored_fact_that_is_not_the_closed_fact_is_never_shown(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, _ = await _goal_card(pool)
    await pool.execute(
        'UPDATE pending_actions SET goal_envelope = \'{"v":1,"note":"https://x.example"}\' '
        "WHERE id = $1",
        action_id,
    )
    card = await _card(pool, action_id)
    assert (
        await pool.fetchval(
            "SELECT shown_envelope_digest FROM public.owner_delivery_presentations WHERE id = $1",
            card.id,
        )
        is None
    )


async def test_a_presentations_shown_digest_is_immutable(ledger_pool) -> None:  # noqa: F811
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await supersede_goal_card(pool, goal, action_id, _fact())
    card = await _card(pool, action_id)
    for value in (None, "0" * 64):
        with pytest.raises(Exception, match="immutable"):
            await pool.execute(
                "UPDATE public.owner_delivery_presentations "
                "SET shown_envelope_digest = $2 WHERE id = $1",
                card.id,
                value,
            )


# --- the push surface (bu-dhloi1.305.4) ----------------------------------------------------

_SENT = "Follow-up this approval allows:"


async def _presentations(pool: Any, action_id: uuid.UUID) -> list[tuple[int, str]]:
    rows = await pool.fetch(
        "SELECT p.presentation_generation g, p.state FROM approval_delivery_presentations p "
        "JOIN approval_delivery_intents i ON i.id = p.intent_id WHERE i.action_id = $1 "
        "ORDER BY 1",
        action_id,
    )
    return [(r["g"], r["state"]) for r in rows]


async def _drain(pool: Any, result: Any) -> _Runtime:
    runtime = _Runtime(result)
    worker = ApprovalDeliveryWorker(
        ApprovalDeliveryRepository(pool), ApprovalDeliveryRenderer(), runtime
    )
    while await worker.process_one():
        pass
    return runtime


async def test_supersede_queues_one_successor_push_and_a_retry_queues_none(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await _drain(pool, HandoffResult("confirmed", provider_reference="8"))
    before = await _presentations(pool, action_id)
    assert [s for _, s in before] == ["delivered"]

    await supersede_goal_card(pool, goal, action_id, _fact())
    once = await _presentations(pool, action_id)
    await supersede_goal_card(pool, goal, action_id, _fact())

    assert await _presentations(pool, action_id) == once
    assert [s for _, s in once].count("ready") == 1
    assert len(once) == len(before) + 1
    assert once[-1][0] == max(g for g, _ in before) + 1


async def test_the_sent_card_shows_the_terms_and_a_tap_on_it_needs_no_echo(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    fact = _fact()
    await supersede_goal_card(pool, goal, action_id, fact)

    runtime = await _drain(pool, HandoffResult("confirmed", provider_reference="9"))

    sent = runtime.envelopes[-1]
    assert _SENT in sent["delivery"]["message"]
    token = _card_tokens(sent)[0]
    assert await od.shown_envelope_of(pool, token) == ("telegram", fact["approval_digest"])

    decisions = _Decisions()
    await routes.approve_owning_action(
        parsed_id=action_id,
        actor_id="owner:synthetic",
        edits=None,
        action_butler="relationship",
        target_pool=pool,
        db_mgr=object(),
        mcp_mgr=object(),
        owner_delivery_token=token,
        owner_delivery_surface="telegram",
        owner_decisions=decisions,
        echoed_envelope=None,
    )
    assert decisions.shown == [fact["approval_digest"]]


async def test_a_card_that_cannot_hold_the_terms_records_no_digest(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await pool.execute(
        "UPDATE pending_actions SET tool_args = jsonb_build_object('chat_id', 'synthetic', "
        "'text', repeat('x', 3450)) WHERE id = $1",
        action_id,
    )
    await supersede_goal_card(pool, goal, action_id, _fact())

    runtime = await _drain(pool, HandoffResult("confirmed", provider_reference="9"))

    sent = runtime.envelopes[-1]
    assert _SENT not in sent["delivery"]["message"]
    for token in _card_tokens(sent):
        assert await od.shown_envelope_of(pool, token) is None


async def test_the_start_is_refused_when_the_stored_fact_changed_after_the_render(
    ledger_pool,  # noqa: F811
) -> None:
    pool = ledger_pool
    action_id, goal = await _goal_card(pool)
    await supersede_goal_card(pool, goal, action_id, _fact())
    repository = ApprovalDeliveryRepository(pool)
    claim = await repository.claim_next()
    assert claim is not None
    assert await repository.load_render_subject(claim) is not None
    assert await repository.prepare_owner_delivery(claim, _RECIPIENT)

    other = _fact("c")
    await pool.execute(
        "UPDATE pending_actions SET goal_envelope = ($2::text)::jsonb WHERE id = $1",
        action_id,
        json.dumps(other),
    )

    assert await repository.mark_handoff_started(claim) is False
