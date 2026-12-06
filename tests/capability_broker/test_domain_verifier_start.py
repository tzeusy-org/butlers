"""The domain verifier's process-start fence and the wire-verified lineage it binds (bu-m1u7zy.18)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from butlers.capability_broker.assertions import LIFETIME_SECONDS, AssertionSigner
from butlers.capability_broker.contracts import BrokerRefused
from butlers.capability_broker.verification import DomainVerifier
from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import approving_lineage, lineage_scope
from butlers.core.runtime_probe_control.keys import VerifierKey, VerifierKeyring

pytestmark = pytest.mark.unit

ARGS = {"event_id": "e1", "start": "2026-03-01T09:00:00Z"}


def _assertion(signer, exp, approval_ref=None):
    return signer.sign(
        {
            "aud": "calendar",
            "principal": "goal",
            "goal_id": str(uuid4()),
            "invocation_id": str(uuid4()),
            "depth": 0,
            "origin": "owner",
            "exposed": False,
            "capability": "calendar_move_event",
            "args_digest": arguments_digest(ARGS),
            "call_id": str(uuid4()),
            "effect_id": str(uuid4()),
            "approval_ref": approval_ref,
            "exp": exp,
        }
    )


def _verifier(signer, clock):
    key = VerifierKey(
        signer.kid,
        signer.ed25519.public_key().public_bytes_raw(),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    return DomainVerifier("calendar", VerifierKeyring(key), clock=clock)


def test_process_start_is_ceiled_so_an_assertion_from_the_start_second_is_refused():
    signer = AssertionSigner("k1", Ed25519PrivateKey.generate())
    now = [1_800_000_000.7]  # The process starts 0.7 s into the second.
    verifier = _verifier(signer, lambda: now[0])
    assert verifier.started_at == 1_800_000_001
    issued_before_start = _assertion(signer, 1_800_000_000 + LIFETIME_SECONDS)  # iat = ...000
    with pytest.raises(BrokerRefused):
        verifier.verify(issued_before_start, "calendar_move_event", ARGS)
    now[0] = 1_800_000_001.2
    issued_after_start = _assertion(signer, 1_800_000_001 + LIFETIME_SECONDS)
    assert verifier.verify(issued_after_start, "calendar_move_event", ARGS).wire_verified


async def test_only_a_verified_call_carries_the_wire_match():
    signer = AssertionSigner("k1", Ed25519PrivateKey.generate())
    verifier = _verifier(signer, lambda: 1_800_000_010.0)
    approval = str(uuid4())
    lineage = verifier.verify(
        _assertion(signer, 1_800_000_010 + LIFETIME_SECONDS, approval), "calendar_move_event", ARGS
    )
    assert lineage.wire_verified
    assert lineage.approves("calendar_move_event", {"coerced": 1})
    assert not lineage.approves("another_tool", ARGS)
    with lineage_scope(lineage):
        assert approving_lineage("calendar_move_event", {"coerced": 1}) is lineage
        assert approving_lineage("another_tool", ARGS) is None
    assert approving_lineage("calendar_move_event", ARGS) is None
    unverified = type(lineage)(**{**vars_of(lineage), "wire_verified": False})
    assert not unverified.approves("calendar_move_event", {"coerced": 1})
    assert unverified.approves("calendar_move_event", ARGS)  # Judged by its own digest.


def vars_of(lineage):
    return {name: getattr(lineage, name) for name in lineage.__dataclass_fields__}
