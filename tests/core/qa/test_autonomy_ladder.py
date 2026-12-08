"""Unit tests for the QA per-failure-class trust ladder, projection, dispatch wiring, and transport refusal (bu-ejow5p.15)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butlers.core.qa.autonomy import (
    DEFAULT_TARGET_RUNG,
    AutonomyClassRecord,
    AutonomyEventRecord,
    AutonomyRung,
    EffectiveRungDecision,
    build_failure_class_key,
    compute_effective_rung,
    compute_track_record,
    evaluate_promotion_eligibility,
    make_hmac_step_up_verifier,
    mint_hmac_step_up_nonce,
)
from butlers.core.qa.dispatch import QaDispatchConfig, dispatch_novel_findings
from butlers.core.qa.models import QaFinding
from butlers.core.qa.publication.transport import (
    ClosedTransport,
    GenericOperation,
    PublicationProvider,
    TransportRefused,
)
from butlers.core.qa.triage import TriagedFinding
from tests.core.qa.publication_fakes import (
    FakeProvider,
    binding_for,
    synthetic_export,
)

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 8, 6, 0, 0, tzinfo=UTC)


def _class_rec(
    *,
    class_key: str = "log_scanner:ValueError:butlers.core.qa",
    source_type: str = "log_scanner",
    exception_type: str = "ValueError",
    call_site_package: str = "butlers.core.qa",
    current_rung: AutonomyRung = AutonomyRung.L2,
    max_rung: AutonomyRung = AutonomyRung.L6,
    version: int = 1,
    breaker_open: bool = False,
    breaker_cause: str | None = None,
    last_demotion_cause: str | None = None,
) -> AutonomyClassRecord:
    return AutonomyClassRecord(
        class_key=class_key,
        source_type=source_type,
        exception_type=exception_type,
        call_site_package=call_site_package,
        current_rung=current_rung,
        max_rung=max_rung,
        version=version,
        execution_failure_streak=3 if breaker_open else 0,
        breaker_open=breaker_open,
        breaker_opened_at=_NOW if breaker_open else None,
        breaker_cause=breaker_cause,
        minted_rule_id=None,
        minted_rule_version=None,
        step_up_receipt=None,
        evidence_digest=None,
        last_demoted_at=_NOW if last_demotion_cause else None,
        last_demotion_cause=last_demotion_cause,
        last_revert_sha=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _event(
    event_type: str,
    idem: str,
    *,
    class_key: str = "log_scanner:ValueError:butlers.core.qa",
    squash_sha: str | None = None,
    revert_sha: str | None = None,
    blast_radius: str | None = None,
    pr_number: int | None = None,
    deployment_id: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
) -> AutonomyEventRecord:
    ts = occurred_at or _NOW
    return AutonomyEventRecord(
        id=uuid.uuid4(),
        class_key=class_key,
        event_type=event_type,
        idempotency_key=idem,
        attempt_id=None,
        pr_number=pr_number,
        squash_sha=squash_sha,
        deployment_id=deployment_id,
        revert_sha=revert_sha,
        blast_radius=blast_radius,
        metadata={},
        occurred_at=ts,
        created_at=ts,
    )


# ---------------------------------------------------------------------------
# Effective rung & fleet cap computation
# ---------------------------------------------------------------------------


def test_effective_rung_respects_capability_fleet_and_unknown_caps() -> None:
    rec = _class_rec(current_rung=AutonomyRung.L3, max_rung=AutonomyRung.L6)

    # Missing publisher caps effective rung at L2 without opening breaker.
    no_pub = compute_effective_rung(rec, capability_rung=AutonomyRung.L2, fleet_demoted_classes=0)
    assert no_pub.effective_rung == AutonomyRung.L2
    assert no_pub.cause == "publisher_unavailable"
    assert no_pub.breaker_open is False

    # Two demoted classes impose fleet-wide L2 cap even with publisher active.
    fleet_cap = compute_effective_rung(
        rec, capability_rung=AutonomyRung.L3, fleet_demoted_classes=2
    )
    assert fleet_cap.fleet_cap_rung == AutonomyRung.L2
    assert fleet_cap.effective_rung == AutonomyRung.L2
    assert fleet_cap.cause == "fleet_demotion_cap"

    # Healthy when class is L3, publisher is L3, and <2 classes demoted.
    healthy = compute_effective_rung(rec, capability_rung=AutonomyRung.L3, fleet_demoted_classes=1)
    assert healthy.effective_rung == DEFAULT_TARGET_RUNG
    assert healthy.cause is None

    # Open class breaker surfaces explicit breaker cause.
    broken = compute_effective_rung(
        _class_rec(current_rung=AutonomyRung.L3, breaker_open=True, breaker_cause="timeout"),
        capability_rung=AutonomyRung.L3,
    )
    assert broken.breaker_open is True
    assert broken.cause == "class_breaker_open:timeout"


# ---------------------------------------------------------------------------
# Track-record projection idempotence, legacy_unverified exclusion, thresholds
# ---------------------------------------------------------------------------


def test_track_record_projection_is_idempotent_and_excludes_legacy_unverified() -> None:
    sha1 = "a" * 40
    sha2 = "b" * 40
    dep1 = uuid.uuid4()
    events = [
        _event("proposal_adopted", "ad-1", occurred_at=_NOW - timedelta(days=5)),
        _event(
            "pr_merged",
            "m-1",
            squash_sha=sha1,
            blast_radius="low",
            pr_number=101,
            occurred_at=_NOW - timedelta(days=4),
        ),
        _event(
            "red_green_passed",
            "rg-1",
            squash_sha=sha1,
            blast_radius="low",
            pr_number=101,
            occurred_at=_NOW - timedelta(days=4),
        ),
        _event(
            "recovery_verified",
            "rv-1",
            squash_sha=sha1,
            blast_radius="low",
            pr_number=101,
            deployment_id=dep1,
            occurred_at=_NOW - timedelta(days=3),
        ),
        _event(
            "pr_merged",
            "m-2",
            squash_sha=sha2,
            blast_radius="low",
            pr_number=102,
            occurred_at=_NOW - timedelta(days=2),
        ),
        _event("legacy_unverified", "leg-1", pr_number=1, occurred_at=_NOW - timedelta(days=60)),
        _event("legacy_unverified", "leg-2", pr_number=2, occurred_at=_NOW - timedelta(days=59)),
    ]

    first = compute_track_record("log_scanner:ValueError:butlers.core.qa", events)
    second = compute_track_record("log_scanner:ValueError:butlers.core.qa", list(reversed(events)))

    assert first == second
    assert first.adopted == 1
    assert first.merged == 2
    assert first.red_green == 1
    assert first.verified_recovery == 1
    assert first.merged_not_deployed == 1
    assert first.qualifying_l4_units == 1
    assert first.legacy_unverified == 2

    # Adding more legacy_unverified rows does not alter evidence_digest or promotion counts.
    with_more_legacy = compute_track_record(
        "log_scanner:ValueError:butlers.core.qa",
        [*events, _event("legacy_unverified", "leg-3", pr_number=3)],
    )
    assert with_more_legacy.legacy_unverified == 3
    assert with_more_legacy.evidence_digest == first.evidence_digest
    assert with_more_legacy.qualifying_l4_units == first.qualifying_l4_units


def test_promotion_eligibility_thresholds_and_unknown_exception_l2_cap() -> None:
    # 5 adopted + 0 rejections in last 10 -> eligible for L3.
    adopted_5 = [
        _event("proposal_adopted", f"a-{i}", occurred_at=_NOW + timedelta(minutes=i))
        for i in range(5)
    ]
    track_5 = compute_track_record("log_scanner:ValueError:butlers.core.qa", adopted_5)
    assert (
        evaluate_promotion_eligibility(_class_rec(current_rung=AutonomyRung.L2), track_5)
        is AutonomyRung.L3
    )

    # 1 rejection inside last 10 blocks L2 -> L3.
    with_rej = compute_track_record(
        "log_scanner:ValueError:butlers.core.qa",
        [*adopted_5, _event("owner_rejected", "rej-1", occurred_at=_NOW + timedelta(minutes=10))],
    )
    assert (
        evaluate_promotion_eligibility(_class_rec(current_rung=AutonomyRung.L2), with_rej) is None
    )

    # 'unknown' exception class is NEVER suggested above L2 regardless of adopted count.
    unknown_key = build_failure_class_key("log_scanner", "<unknown>", "src/butlers/jobs/x.py:run")
    unknown_rec = _class_rec(
        class_key=unknown_key.canonical_key,
        exception_type=unknown_key.exception_type,
        current_rung=AutonomyRung.L2,
        max_rung=unknown_key.max_allowed_rung,
    )
    assert evaluate_promotion_eligibility(unknown_rec, track_5) is None

    # 10 qualifying L4 units -> eligible for L4.
    l4_events: list[AutonomyEventRecord] = []
    for i in range(10):
        sha = f"{i:040x}"
        ts = _NOW + timedelta(hours=i)
        l4_events.extend(
            [
                _event("pr_merged", f"m-{i}", squash_sha=sha, blast_radius="low", occurred_at=ts),
                _event(
                    "red_green_passed",
                    f"rg-{i}",
                    squash_sha=sha,
                    blast_radius="low",
                    occurred_at=ts,
                ),
                _event(
                    "recovery_verified",
                    f"rv-{i}",
                    squash_sha=sha,
                    blast_radius="low",
                    deployment_id=uuid.uuid4(),
                    occurred_at=ts,
                ),
            ]
        )
    track_l4 = compute_track_record("log_scanner:ValueError:butlers.core.qa", l4_events)
    assert track_l4.qualifying_l4_units == 10
    assert (
        evaluate_promotion_eligibility(_class_rec(current_rung=AutonomyRung.L3), track_l4)
        is AutonomyRung.L4
    )


# ---------------------------------------------------------------------------
# D13 HMAC step-up verifier binding
# ---------------------------------------------------------------------------


async def test_hmac_step_up_verifier_binds_class_rung_version_and_expiry() -> None:
    secret = "test-step-up-secret-key-32-bytes!!"
    verifier = make_hmac_step_up_verifier(secret, now_fn=lambda: _NOW)
    nonce = mint_hmac_step_up_nonce(
        secret,
        class_key="log_scanner:ValueError:butlers.core.qa",
        to_rung=AutonomyRung.L3,
        expected_version=2,
        expires_at=_NOW + timedelta(minutes=5),
    )

    ok = await verifier(nonce, "log_scanner:ValueError:butlers.core.qa", AutonomyRung.L3, 2)
    assert ok is not None and ok.issuer == "owner_step_up"
    # Wrong version, wrong rung, wrong class, tampered sig, or expired all fail closed.
    assert (
        await verifier(nonce, "log_scanner:ValueError:butlers.core.qa", AutonomyRung.L3, 3) is None
    )
    assert (
        await verifier(nonce, "log_scanner:ValueError:butlers.core.qa", AutonomyRung.L4, 2) is None
    )
    assert await verifier(nonce, "log_scanner:KeyError:butlers.core.qa", AutonomyRung.L3, 2) is None
    assert (
        await verifier(nonce + "0", "log_scanner:ValueError:butlers.core.qa", AutonomyRung.L3, 2)
        is None
    )

    expired = mint_hmac_step_up_nonce(
        secret,
        class_key="log_scanner:ValueError:butlers.core.qa",
        to_rung=AutonomyRung.L3,
        expected_version=2,
        expires_at=_NOW - timedelta(seconds=1),
    )
    assert (
        await verifier(expired, "log_scanner:ValueError:butlers.core.qa", AutonomyRung.L3, 2)
        is None
    )


# ---------------------------------------------------------------------------
# Dispatch per-class breaker isolation vs legacy rollback flag
# ---------------------------------------------------------------------------


async def test_dispatch_novel_findings_isolates_open_class_breaker_when_ladder_enabled(
    tmp_path: Path,
) -> None:
    finding_a = QaFinding(
        fingerprint="1" * 64,
        source_type="log_scanner",
        source_butler="finance",
        severity=1,
        exception_type="ValueError",
        event_summary="broken class",
        call_site="roster/finance/tools.py:broken",
        occurrence_count=1,
        first_seen=_NOW,
        last_seen=_NOW,
        timestamp=_NOW,
    )
    finding_b = QaFinding(
        fingerprint="2" * 64,
        source_type="log_scanner",
        source_butler="health",
        severity=1,
        exception_type="KeyError",
        event_summary="healthy class",
        call_site="roster/health/tools.py:ok",
        occurrence_count=1,
        first_seen=_NOW,
        last_seen=_NOW,
        timestamp=_NOW,
    )
    triaged = [
        TriagedFinding(finding=finding_a, dedup_reason=None, finding_id=uuid.uuid4()),
        TriagedFinding(finding=finding_b, dedup_reason=None, finding_id=uuid.uuid4()),
    ]

    async def _eval(_pool, key, *, publisher_available: bool):
        is_a = key.exception_type == "ValueError"
        return EffectiveRungDecision(
            class_key=key.canonical_key,
            class_rung=AutonomyRung.L2,
            capability_rung=AutonomyRung.L2,
            max_rung=AutonomyRung.L6,
            fleet_cap_rung=AutonomyRung.L6,
            effective_rung=AutonomyRung.L2,
            target_rung=AutonomyRung.L3,
            breaker_open=is_a,
            cause="class_breaker_open:timeout" if is_a else None,
        )

    fake_pool = MagicMock()
    cfg = QaDispatchConfig(use_autonomy_ladder=True, max_concurrent=5)
    with (
        patch("butlers.core.qa.dispatch.evaluate_class_admission", side_effect=_eval),
        patch("butlers.core.qa.dispatch.count_active_attempts", new=AsyncMock(return_value=0)),
        patch(
            "butlers.core.qa.dispatch.dispatch_qa_investigation",
            new=AsyncMock(
                return_value=MagicMock(
                    accepted=True, fingerprint=finding_b.fingerprint, reason="dispatched"
                )
            ),
        ) as mock_dispatch,
    ):
        results = await dispatch_novel_findings(
            fake_pool,
            triaged,
            uuid.uuid4(),
            cfg,
            tmp_path,
            spawner=MagicMock(),
        )

    assert len(results) == 2
    assert results[0].accepted is False
    assert results[0].reason == "class_circuit_breaker_tripped"
    assert results[1].accepted is True
    assert mock_dispatch.await_count == 1


# ---------------------------------------------------------------------------
# Contract: QA publisher transport permanently refuses merge and merge-queue
# ---------------------------------------------------------------------------


async def test_qa_publisher_transport_permanently_refuses_merge_and_queue() -> None:
    """bu-ejow5p.15 AC [3]: QA's publisher transport never exposes or authorizes merge/queue."""
    provider_methods = {
        name
        for name in dir(PublicationProvider)
        if not name.startswith("_") and name != "repository"
    }
    assert provider_methods == {
        "update_ref",
        "create_pull_request",
        "update_pull_request",
        "set_labels",
    }
    for forbidden in ("merge", "enqueue", "merge_queue", "approve", "review"):
        assert not any(forbidden in m for m in provider_methods)

    export = synthetic_export()
    binding = binding_for(export)
    provider = FakeProvider()
    transport = ClosedTransport(
        provider,
        binding=binding,
        labels=("self-healing",),
        export=export,
    )

    for op_name in ("merge", "enqueue_merge_queue", "approve", "review"):
        req = GenericOperation(repository=binding.repository, name=op_name)
        with pytest.raises(TransportRefused, match="unsupported_operation"):
            await transport.execute(req)
    assert provider.calls == []
