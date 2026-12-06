"""An owner-approved goal calendar invite is committed through the broker (bu-m1u7zy.23, AC1).

End to end on the real pieces: the broker parks a non-owner invite, the domain approves it,
``execute_approved`` dispatches it through ``HttpForwarder`` to a verified domain whose tool runs
the real calendar party gate, the forwarder maps the non-error result to ``committed``, the broker
records exactly the attendees the arguments name (``invite_record``) and writes the settled outcome
back so the domain row is ``executed``. The calendar mutation itself is a stub that counts runs.
"""

from __future__ import annotations

import shutil
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp import FastMCP

from butlers.capability_broker.contracts import Catalog
from butlers.capability_broker.domains import ApprovalsParking
from butlers.capability_broker.forwarder import HttpForwarder
from butlers.capability_broker.service import Broker
from butlers.capability_broker.verification import AssertionVerificationMiddleware, DomainVerifier
from butlers.core.invite_ref import InviteKey
from butlers.core.runtime_probe_control.keys import VerifierKey, VerifierKeyring
from butlers.core.tool_catalog import RecipientParameters
from butlers.modules.calendar.party import gate_calendar_party_mutation
from tests.capability_broker.helpers import capability
from tests.capability_broker.test_broker_ledger import StaticCatalog, _grant, world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

KEY = InviteKey(b"synthetic-test-key")
GUEST = "guest@example.test"
CREATE = capability(
    "calendar_create_event",
    "communicate",
    "calendar",
    recipient_params=RecipientParameters(argument_names=("attendees",)),
)
ARGS = {
    "title": "Coffee",
    "start_at": "2026-03-01T09:00:00Z",
    "attendees": [GUEST],
    "calendar_id": "owner@example.test",
}


@asynccontextmanager
async def _calendar_domain(w, runs: list, existing: list[str] | None = None):
    """The calendar domain behind the real forwarder: verified, gated by the real party gate."""
    server = FastMCP("calendar")
    module = SimpleNamespace(
        _db=SimpleNamespace(pool=w.domain),
        _finalize_workspace_mutation=AsyncMock(),
        _approval_enqueuer=AsyncMock(),
    )

    @server.tool()
    async def calendar_create_event(
        title: str, start_at: datetime, attendees: list[str], calendar_id: str
    ) -> dict:
        refusal = await gate_calendar_party_mutation(
            module,
            tool_name="calendar_create_event",
            tool_args={
                "title": title,
                "start_at": start_at,
                "attendees": attendees,
                "calendar_id": calendar_id,
            },
            attendees=attendees,
            calendar_id=calendar_id,
            action_type="create",
            request_id=None,
            idempotency_key="k1",
            action_payload={},
            source_id=None,
            origin_ref=None,
        )
        if refusal is not None:
            return refusal
        runs.append(attendees)
        return {"status": "created", "calendar_id": calendar_id, "event": {"event_id": "evt-1"}}

    @server.tool()
    async def calendar_update_event(event_id: str, attendees: list[str], calendar_id: str) -> dict:
        refusal = await gate_calendar_party_mutation(
            module,
            tool_name="calendar_update_event",
            tool_args={"event_id": event_id, "attendees": attendees, "calendar_id": calendar_id},
            # The parties an update reaches: the event's live attendees plus those it adds.
            attendees=[*(existing or []), *attendees],
            calendar_id=calendar_id,
            action_type="update",
            request_id=None,
            idempotency_key="k2",
            action_payload={},
            source_id=None,
            origin_ref=event_id,
            snapshot_etag="etag",
        )
        if refusal is not None:
            return refusal
        runs.append(attendees)
        return {"status": "updated", "calendar_id": calendar_id, "event": {"event_id": event_id}}

    public = w.signer.ed25519.public_key().public_bytes_raw()
    keyring = VerifierKeyring(VerifierKey(w.signer.kid, public, datetime(2026, 1, 1, tzinfo=UTC)))
    verifier = DomainVerifier("calendar", keyring, started_at=int(time.time()) - 5)
    server.middleware.insert(0, AssertionVerificationMiddleware(verifier))
    app = server.http_app(path="/mcp", stateless_http=True, json_response=True)

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

    async with app.lifespan(app):
        w.forwarder.via = HttpForwarder(
            {"calendar": "http://domain/mcp"}, httpx_client_factory=factory
        )
        yield


async def test_an_owner_approved_non_owner_invite_commits_once_and_settles(
    broker_db_url, monkeypatch
):
    monkeypatch.setattr(
        "butlers.modules.calendar.party.parties_are_owner", AsyncMock(return_value=False)
    )
    async with world(broker_db_url, catalog=StaticCatalog(Catalog("catalog-v1", (CREATE,)))) as w:
        broker = Broker(
            w.broker.pool,
            StaticCatalog(Catalog("catalog-v1", (CREATE,))),
            ApprovalsParking({"calendar": w.domain}, w.forwarder),
            w.signer,
            invite_key=KEY,
        )
        runs: list = []
        goal = await w.goal(_grant(CREATE))
        _, token = await w.invocation(goal, _grant(CREATE))

        parked = await broker.call(goal, token, CREATE.identity, ARGS)
        assert parked.status == "parked"
        await w.domain.execute(
            "UPDATE pending_actions SET status = 'approved' WHERE id = $1", parked.effect_id
        )
        stored = (await w.action(parked.effect_id))["tool_args"]

        async with _calendar_domain(w, runs):
            result = await broker.execute_approved(
                goal, parked.effect_id, parked.approval_ref, stored
            )

        assert result.status == "committed", result
        assert runs == [[GUEST]]  # The mutation ran exactly once, with the approved attendee.
        rows = await w.owner.fetch(
            "SELECT attendee_index, attendee_ref, event_ref FROM switchboard.effect_attendees"
            " WHERE effect_id = $1",
            parked.effect_id,
        )
        assert [(r["attendee_index"], r["attendee_ref"], r["event_ref"]) for r in rows] == [
            (0, KEY.ref(GUEST), "evt-1")
        ]
        action = await w.action(parked.effect_id)
        assert action["status"] == "executed"  # Settled by the broker's own write-back.
        assert action["execution_result"]["status"] == "committed"


EXISTING = "existing@example.test"
UPDATE = capability(
    "calendar_update_event",
    "communicate",
    "calendar",
    recipient_params=RecipientParameters(argument_names=("attendees",)),
)
UPDATE_ARGS = {"event_id": "evt-1", "attendees": [GUEST], "calendar_id": "owner@example.test"}


async def _approved_update(w, monkeypatch, live: list[str], runs: list):
    """Park the update (audience read from the event as it stood), approve it, and dispatch."""
    monkeypatch.setattr(
        "butlers.modules.calendar.goal_audience.goal_event_audience",
        AsyncMock(return_value=[EXISTING, GUEST]),
    )
    broker = Broker(
        w.broker.pool,
        StaticCatalog(Catalog("catalog-v1", (UPDATE,))),
        ApprovalsParking({"calendar": w.domain}, w.forwarder),
        w.signer,
        invite_key=KEY,
    )
    goal = await w.goal(_grant(UPDATE))
    _, token = await w.invocation(goal, _grant(UPDATE))
    parked = await broker.call(goal, token, UPDATE.identity, UPDATE_ARGS)
    assert parked.status == "parked"
    row = await w.action(parked.effect_id)
    assert row["goal_audience"] == [EXISTING, GUEST]  # Stamped at park, never in the arguments.
    assert row["tool_args"] == UPDATE_ARGS
    await w.domain.execute(
        "UPDATE pending_actions SET status = 'approved' WHERE id = $1", parked.effect_id
    )
    async with _calendar_domain(w, runs, existing=live):
        result = await broker.execute_approved(
            goal, parked.effect_id, parked.approval_ref, row["tool_args"]
        )
    return result, parked


async def test_an_approved_update_notifies_the_recorded_existing_attendee_once(
    broker_db_url, monkeypatch
):
    monkeypatch.setattr(
        "butlers.modules.calendar.party.parties_are_owner", AsyncMock(return_value=False)
    )
    async with world(broker_db_url, catalog=StaticCatalog(Catalog("catalog-v1", (UPDATE,)))) as w:
        runs: list = []

        result, parked = await _approved_update(w, monkeypatch, [EXISTING], runs)

        assert result.status == "committed", result
        assert runs == [[GUEST]]
        assert (await w.action(parked.effect_id))["status"] == "executed"


async def test_a_party_added_to_the_event_since_park_fails_the_effect_unrun(
    broker_db_url, monkeypatch
):
    monkeypatch.setattr(
        "butlers.modules.calendar.party.parties_are_owner", AsyncMock(return_value=False)
    )
    async with world(broker_db_url, catalog=StaticCatalog(Catalog("catalog-v1", (UPDATE,)))) as w:
        runs: list = []

        result, parked = await _approved_update(
            w, monkeypatch, [EXISTING, "added-later@example.test"], runs
        )

        assert result.status == "failed", result
        assert runs == []
        action = await w.action(parked.effect_id)
        assert action["status"] == "approved"  # Never executed, never parked again.
