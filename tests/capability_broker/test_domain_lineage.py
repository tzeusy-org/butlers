"""Domain verification at the switch: service plane, fact authority, stateful transport.

Every test runs with enforcement on, through the daemon's own guarded MCP app
(stateful streamable HTTP, the transport the daemon serves), not a stateless stand-in.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastmcp import FastMCP

from butlers.capability_broker.assertions import LIFETIME_SECONDS, AssertionSigner
from butlers.capability_broker.contracts import Decision, Reservation
from butlers.capability_broker.forwarder import HttpForwarder
from butlers.capability_broker.verification import (
    AssertionVerificationMiddleware,
    DomainVerifier,
    service_plane_tool_names,
)
from butlers.core import fact_authority, goal_lineage
from butlers.core.capability_json import arguments_digest
from butlers.core.runtime_probe_control.keys import VerifierKey, VerifierKeyring
from butlers.core.tool_call_capture import (
    consume_runtime_session_tool_calls,
    peek_runtime_session_tool_calls,
)
from butlers.daemon import ButlerDaemon
from butlers.mcp_wrappers import _SpanWrappingMCP
from tests.capability_broker.helpers import capability, principal

pytestmark = pytest.mark.unit

_ARGS = {"text": "note this"}
_SERVICE_TOOL = "service_only_probe"
_SESSION = "runtime-session-domain-lineage"


@pytest.fixture(autouse=True)
def _reset():
    yield
    goal_lineage.set_enforcement(False)
    consume_runtime_session_tool_calls(_SESSION)


def _reservation(*, exposed: bool, origin: str, name: str = "relationship_note") -> Reservation:
    return Reservation(
        principal(exposed=exposed, origin=origin),
        capability(name, "write", "relationship"),
        Decision("forward"),
        uuid4(),
        uuid4(),
        arguments_digest(_ARGS),
    )


def _assertion(signer: AssertionSigner, reserved: Reservation) -> str:
    p = reserved.principal
    return signer.sign(
        {
            "aud": reserved.capability.domain,
            "principal": "goal",
            "goal_id": str(p.goal_id),
            "invocation_id": str(p.invocation_id),
            "depth": p.depth,
            "origin": p.origin,
            "exposed": p.exposed,
            "capability": reserved.capability.name,
            "args_digest": reserved.args_digest,
            "call_id": str(reserved.call_id),
            "effect_id": str(reserved.effect_id),
            "approval_ref": None,
            "exp": int(time.time()) + LIFETIME_SECONDS,
        }
    )


@asynccontextmanager
async def _daemon_domain(signer: AssertionSigner, *, service_tools=(_SERVICE_TOOL,)):
    """A domain behind the daemon's guarded, stateful streamable-HTTP app."""
    server = FastMCP("relationship")
    proxy = _SpanWrappingMCP(server, "relationship", module_name="relationship")

    @proxy.tool()
    async def relationship_note(text: str) -> dict[str, Any]:
        return {"authority": fact_authority.current_fact_write_context().authority}

    @proxy.tool(name=_SERVICE_TOOL)
    async def service_only_probe(text: str) -> dict[str, Any]:
        return {"lineage": goal_lineage.current_lineage() is None}

    keyring = VerifierKeyring(
        VerifierKey(
            signer.kid,
            signer.ed25519.public_key().public_bytes_raw(),
            datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    verifier = DomainVerifier("relationship", keyring, started_at=int(time.time()) - 5)
    server.middleware.insert(
        0, AssertionVerificationMiddleware(verifier, service_tools=service_tools)
    )
    goal_lineage.set_enforcement(True)

    app = ButlerDaemon._build_mcp_http_app(server, butler_name="relationship")
    streamable = app._app._app  # SSE guard -> runtime-session guard -> streamable app.

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

    async with streamable.lifespan(streamable):
        yield HttpForwarder(
            {"relationship": f"http://domain/mcp?runtime_session_id={_SESSION}"},
            httpx_client_factory=factory,
        )


async def _call(forwarder, signer, reserved, args=_ARGS):
    return await forwarder.dispatch(
        reserved, args, _assertion(signer, reserved), idempotency_key=None
    )


# --- bu-m1u7zy.15: service-plane marker --------------------------------------------------


async def test_service_tools_run_and_model_reachable_tools_without_assertion_are_refused():
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    async with _daemon_domain(signer) as forwarder:
        service = _reservation(exposed=False, origin="owner", name=_SERVICE_TOOL)
        # A service-plane call carries no assertion at all.
        receipt = await forwarder.dispatch(service, _ARGS, "", idempotency_key=None)
        assert receipt.status == "committed" and receipt.value == {"lineage": True}

        # A model-reachable tool with no assertion is refused.
        reachable = _reservation(exposed=False, origin="owner")
        refused = await forwarder.dispatch(reachable, _ARGS, "", idempotency_key=None)
        assert refused.status == "failed" and refused.value is None


async def test_the_marker_is_scoped_to_the_service_call():
    with goal_lineage.service_plane_scope():
        assert goal_lineage.unverified_call_refusal("anything") is None
    goal_lineage.set_enforcement(True)
    assert goal_lineage.unverified_call_refusal("anything") is not None


def test_the_service_tool_list_is_the_declared_service_only_inventory():
    from butlers.core.tool_presentation_inventory import TOOL_PRESENTATION_BY_NAME

    names = service_plane_tool_names()
    assert names and all(not TOOL_PRESENTATION_BY_NAME[n].llm_presentable for n in names)
    assert "notify" not in names  # presentable tools stay model-reachable.


async def test_lifecycle_wires_the_real_service_tool_list():
    from butlers.lifecycle import _startup_core_tools

    daemon = MagicMock()
    daemon.config.name = "relationship"
    daemon._register_core_tools = MagicMock()
    with patch("butlers.capability_broker.verification.attach_domain_verification") as attach:
        await _startup_core_tools(daemon, SimpleNamespace())
    assert attach.call_args.kwargs["service_tools"] == service_plane_tool_names()
    assert attach.call_args.kwargs["audience"] == "relationship"


# --- bu-m1u7zy.17: verified lineage over the HTTP guard's report --------------------------


async def test_an_unexposed_owner_goal_writes_as_owner_device_through_the_guarded_app():
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    async with _daemon_domain(signer) as forwarder:
        owner = _reservation(exposed=False, origin="owner")
        receipt = await _call(forwarder, signer, owner)
        assert receipt.status == "committed"
        # The guard bound a third_party report; the verified lineage still decides.
        assert receipt.value == {"authority": "owner_device"}

        third = _reservation(exposed=True, origin="third_party")
        receipt = await _call(forwarder, signer, third)
        assert receipt.value == {"authority": "third_party"}


async def test_an_owner_report_under_exposure_is_refused_through_the_guarded_app():
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    binding = SimpleNamespace(runtime_session=_SESSION, attention_origin=None, source_request=None)
    owner_report = fact_authority.FactWriteContext("owner")
    with (
        patch.object(fact_authority, "resolve_invocation", return_value=binding),
        patch.object(
            fact_authority, "current_invocation_report", AsyncMock(return_value=owner_report)
        ),
    ):
        async with _daemon_domain(signer) as forwarder:
            exposed = _reservation(exposed=True, origin="third_party")
            refused = await _call(forwarder, signer, exposed)
            assert refused.status == "failed" and refused.value is None


# --- bu-m1u7zy.19: stateful transport and capture ----------------------------------------


async def test_acceptance_and_refusal_over_the_stateful_transport():
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    async with _daemon_domain(signer) as forwarder:
        accepted = _reservation(exposed=False, origin="owner")
        assert (await _call(forwarder, signer, accepted)).status == "committed"

        replay = await forwarder.dispatch(
            accepted, _ARGS, _assertion(signer, accepted), idempotency_key=None
        )
        assert replay.status == "failed"  # Same call_id.

        forged = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
        other = _reservation(exposed=False, origin="owner")
        assert (await _call(forwarder, forged, other)).status == "failed"


async def test_refused_calls_appear_in_the_tool_call_capture():
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    async with _daemon_domain(signer) as forwarder:
        # Wrapper refusal: verification middleware is bypassed by a tool it does not cover.
        goal_lineage.set_enforcement(True)
        reachable = _reservation(exposed=False, origin="owner")
        await forwarder.dispatch(reachable, _ARGS, "", idempotency_key=None)
        # Verifier refusal: a forged assertion.
        forged = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
        other = _reservation(exposed=False, origin="owner")
        await _call(forwarder, forged, other)
    captured = peek_runtime_session_tool_calls(_SESSION)
    refused = [c for c in captured if c.get("outcome") == "refused"]
    assert [c["name"] for c in refused] == ["relationship_note", "relationship_note"]
    assert not any(c.get("outcome") == "success" for c in captured)


async def test_the_wrapper_captures_its_own_refusal():
    from fastmcp.exceptions import ToolError

    from butlers.core.tool_call_capture import set_current_runtime_session_id
    from butlers.mcp_wrappers import _refuse_unverified

    goal_lineage.set_enforcement(True)
    token = set_current_runtime_session_id(_SESSION)
    try:
        with pytest.raises(ToolError):
            _refuse_unverified("relationship_note", module_name="relationship")
    finally:
        from butlers.core.tool_call_capture import reset_current_runtime_session_id

        reset_current_runtime_session_id(token)
    (record,) = peek_runtime_session_tool_calls(_SESSION)
    assert (record["name"], record["module"], record["outcome"]) == (
        "relationship_note",
        "relationship",
        "refused",
    )


async def test_the_verifier_captures_a_failed_assertion_refusal_on_its_own():
    """A forged assertion is refused by the middleware before any wrapper runs."""
    signer = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    forged = AssertionSigner("broker-1", Ed25519PrivateKey.generate())
    async with _daemon_domain(signer) as forwarder:
        reserved = _reservation(exposed=False, origin="owner")
        receipt = await _call(forwarder, forged, reserved)
        assert receipt.status == "failed"
    (record,) = peek_runtime_session_tool_calls(_SESSION)
    assert (record["name"], record["outcome"], record["error"]) == (
        "relationship_note",
        "refused",
        "assertion_refused",
    )
