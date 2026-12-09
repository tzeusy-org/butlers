"""A goal effect's card token decides through the owner-decision path once it is live.

bu-dhloi1.305.3. Software controls with a fake pool and a fake owner-decision path: the
redemption is replaced by a spy that runs the ``decide`` callback it is handed, so what is under
test is the choice of path, the ordering (record inside the redeem, drive after it) and the
refusal mapping. The real rollback of the subject CAS is proven in
``tests/integration/test_goal_effect_card_tokens.py``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from butlers.api.routers import approvals as routes
from butlers.capability_broker.owner_decisions import OwnerDecisionRefused

pytestmark = pytest.mark.unit

GOAL = uuid4()
EFFECT = uuid4()
ACTION = uuid4()


def _row(goal_id: Any) -> dict[str, Any]:
    return {
        "tool_name": "telegram_send_message",
        "tool_args": {"chat_id": "synthetic", "text": "Synthetic"},
        "goal_id": goal_id,
        "deduplication_key": None,
        "evidence": None,
    }


class _Conn:
    _audit_depth = 0

    def __init__(self, goal_id: Any) -> None:
        self.row = _row(goal_id)
        self.goal_id = goal_id

    def is_in_transaction(self) -> bool:
        return self._audit_depth > 0

    @asynccontextmanager
    async def transaction(self):
        self._audit_depth += 1
        try:
            yield
        finally:
            self._audit_depth -= 1

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
        return self.row

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return self.goal_id


class _Pool:
    def __init__(self, goal_id: Any) -> None:
        self.conn = _Conn(goal_id)

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


class _Decisions:
    """The owner-decision path: records what it is asked, in order."""

    def __init__(self, *, live: bool = True, refuse: str | None = None) -> None:
        self.live = live
        self.refuse = refuse
        self.events: list[tuple[str, Any]] = []

    async def effect_for_approval(self, goal_id: Any, approval_ref: str) -> Any:
        self.events.append(("effect", (goal_id, approval_ref)))
        return EFFECT

    async def record(self, goal_id, effect_id, owner, decision, shown_envelope=None):
        self.events.append(("record", (goal_id, effect_id, owner.via, decision, shown_envelope)))
        if self.refuse is not None:
            raise OwnerDecisionRefused(self.refuse)
        return SimpleNamespace(
            effect_id=effect_id, outcome="approved" if decision == "approve" else "rejected"
        )

    async def drive(self, decided: Any) -> None:
        self.events.append(("drive", decided.outcome))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    """Stub the redemption and the legacy decision; report the order things happen in."""
    log: list[str] = []

    async def redeem(conn, parsed_id, stored, *, decide, expected_action, finalize=None, **_kw):
        log.append("redeem:start")
        result = await decide(conn, expected_action)
        if finalize is not None:
            log.append("redeem:decided")
            result = await finalize()  # after the consume, receipt and audit: the last write
        log.append("redeem:end")
        return {**result, "_owner_delivery": "won"}

    legacy_ok = {
        "id": str(ACTION),
        "butler": "general",
        "tool_name": "telegram_send_message",
        "tool_args": {"chat_id": "synthetic", "text": "Synthetic"},
        "status": "approved",
        "requested_at": datetime(2026, 12, 9, tzinfo=UTC),
    }
    approve = AsyncMock(side_effect=lambda *a, **k: log.append("legacy:approve") or dict(legacy_ok))
    reject = AsyncMock(
        side_effect=lambda *a, **k: (
            log.append("legacy:reject") or {**legacy_ok, "status": "rejected"}
        )
    )
    monkeypatch.setattr(routes, "_redeem_owner_delivery", redeem)
    monkeypatch.setattr(routes.approvals_ops, "approve_action", approve)
    monkeypatch.setattr(routes.approvals_ops, "reject_action", reject)
    monkeypatch.setattr(routes, "_decision_memory_writer_for", lambda *a: None)
    monkeypatch.setattr(routes, "emit_approvals_event", lambda *a, **k: None)

    class _PA:
        @staticmethod
        def from_row(row: Any) -> Any:
            return SimpleNamespace(to_dict=lambda: {**legacy_ok, "status": "after-drive"})

    monkeypatch.setattr(routes, "PendingAction", _PA)
    return SimpleNamespace(log=log, approve=approve, reject=reject)


async def _approve(pool: _Pool, decisions: Any, echoed_envelope: str | None = None) -> Any:
    return await routes.approve_owning_action(
        parsed_id=ACTION,
        actor_id="owner:synthetic",
        edits=None,
        action_butler="general",
        target_pool=pool,
        db_mgr=object(),
        mcp_mgr=object(),
        owner_delivery_token="od1:synthetic",
        owner_delivery_surface="telegram",
        owner_decisions=decisions,
        echoed_envelope=echoed_envelope,
    )


async def _deny(pool: _Pool, decisions: Any) -> Any:
    return await routes.deny_owning_action(
        parsed_id=ACTION,
        actor_id="owner:synthetic",
        reason=None,
        action_butler="general",
        target_pool=pool,
        db_mgr=object(),
        owner_delivery_token="od1:synthetic",
        owner_delivery_surface="telegram",
        owner_decisions=decisions,
    )


@pytest.mark.parametrize("decisions", [None, _Decisions(live=False)], ids=["unwired", "dark"])
async def test_a_dark_path_leaves_the_legacy_approve_untouched(wired, decisions) -> None:
    response = await _approve(_Pool(GOAL), decisions)

    assert wired.log == ["redeem:start", "legacy:approve", "redeem:end"]
    assert response.data.status == "approved"
    if decisions is not None:
        assert decisions.events == []


@pytest.mark.parametrize("decisions", [None, _Decisions(live=False)], ids=["unwired", "dark"])
async def test_a_dark_path_leaves_the_legacy_reject_untouched(wired, decisions) -> None:
    await _deny(_Pool(GOAL), decisions)

    assert wired.log == ["redeem:start", "legacy:reject", "redeem:end"]
    if decisions is not None:
        assert decisions.events == []


async def test_a_live_path_never_touches_an_action_with_no_goal(wired) -> None:
    decisions = _Decisions()

    await _approve(_Pool(None), decisions)
    await _deny(_Pool(None), decisions)

    assert wired.log == [
        "redeem:start",
        "legacy:approve",
        "redeem:end",
        "redeem:start",
        "legacy:reject",
        "redeem:end",
    ]
    assert decisions.events == []


async def test_a_live_goal_effect_approve_records_inside_the_redeem_and_drives_after_it(
    wired,
) -> None:
    decisions = _Decisions()

    response = await _approve(_Pool(GOAL), decisions)

    assert wired.approve.await_count == 0, "the legacy flip never runs for a goal effect"
    assert decisions.events == [
        ("effect", (GOAL, str(ACTION))),
        ("record", (GOAL, EFFECT, "telegram", "approve", None)),
        ("drive", "approved"),
    ]
    assert wired.log == ["redeem:start", "redeem:decided", "redeem:end"]
    assert response.data.status == "after-drive", "the answer is the action as it now stands"


async def test_a_live_goal_effect_reject_records_inside_the_redeem_and_drives_after_it(
    wired,
) -> None:
    decisions = _Decisions()

    await _deny(_Pool(GOAL), decisions)

    assert wired.reject.await_count == 0
    assert decisions.events == [
        ("effect", (GOAL, str(ACTION))),
        ("record", (GOAL, EFFECT, "telegram", "reject", None)),
        ("drive", "rejected"),
    ]


@pytest.mark.parametrize("reason", ["stale", "goal", "resource"])
async def test_a_refused_decision_decides_and_drives_nothing(wired, reason: str) -> None:
    from fastapi import HTTPException

    decisions = _Decisions(refuse=reason)

    with pytest.raises(HTTPException) as refused:
        await _approve(_Pool(GOAL), decisions)

    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "error": "owner_delivery_refused",
        "reason": f"decision_{reason}",
    }
    assert [kind for kind, _ in decisions.events] == ["effect", "record"], "nothing was driven"


RECORDED = "c" * 64


@pytest.mark.parametrize(
    ("echoed", "passed"),
    [
        (RECORDED, RECORDED),  # the client rendered exactly what the card recorded
        (None, None),  # an old client that echoes nothing
        ("d" * 64, None),  # an echo of other terms
    ],
)
async def test_the_shown_envelope_counts_only_when_the_client_echoed_it(
    wired, monkeypatch: pytest.MonkeyPatch, echoed: str | None, passed: str | None
) -> None:
    async def recorded(conn: Any, token: Any) -> tuple[str, str]:
        return "dashboard", RECORDED

    monkeypatch.setattr(routes.owner_delivery, "shown_envelope_of", recorded)
    decisions = _Decisions()

    await _approve(_Pool(GOAL), decisions, echoed)

    assert decisions.events[1] == ("record", (GOAL, EFFECT, "telegram", "approve", passed))


async def test_an_echo_without_a_recorded_digest_passes_none(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(conn: Any, token: Any) -> None:
        return None

    monkeypatch.setattr(routes.owner_delivery, "shown_envelope_of", none)
    decisions = _Decisions()

    await _approve(_Pool(GOAL), decisions, RECORDED)

    assert decisions.events[1][1][-1] is None


async def test_a_push_card_needs_no_echo_because_the_card_is_the_render(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def recorded(conn: Any, token: Any) -> tuple[str, str]:
        return "telegram", RECORDED

    monkeypatch.setattr(routes.owner_delivery, "shown_envelope_of", recorded)
    decisions = _Decisions()

    await _approve(_Pool(GOAL), decisions, None)

    assert decisions.events[1][1][-1] == RECORDED


@pytest.mark.parametrize("echoed", [None, "d" * 64])
async def test_a_dashboard_request_with_no_or_wrong_echo_never_takes_the_push_branch(
    wired, monkeypatch: pytest.MonkeyPatch, echoed: str | None
) -> None:
    async def recorded(conn: Any, token: Any) -> tuple[str, str]:
        return "dashboard", RECORDED

    monkeypatch.setattr(routes.owner_delivery, "shown_envelope_of", recorded)
    decisions = _Decisions()

    await _approve(_Pool(GOAL), decisions, echoed)

    assert decisions.events[1][1][-1] is None


async def test_the_branch_follows_the_presentation_not_the_requests_surface(
    wired, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_approve`` claims surface telegram; the dashboard presentation still needs an echo."""

    async def recorded(conn: Any, token: Any) -> tuple[str, str]:
        return "dashboard", RECORDED

    monkeypatch.setattr(routes.owner_delivery, "shown_envelope_of", recorded)
    decisions = _Decisions()

    await _approve(_Pool(GOAL), decisions, None)  # surface="telegram" in the request

    assert decisions.events[1][1][-1] is None
