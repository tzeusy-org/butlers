"""Unit tests for the QA per-failure-class trust ladder, projection, dispatch wiring, and transport refusal (bu-ejow5p.15)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butlers.core.dashboard_stepup import DashboardStepUpProof, dashboard_stepup_proof
from butlers.core.qa.autonomy import (
    DEFAULT_TARGET_RUNG,
    AutonomyClassRecord,
    AutonomyEventRecord,
    AutonomyRung,
    EffectiveRungDecision,
    StepUpNonceReceipt,
    StepUpVerificationError,
    build_failure_class_key,
    compute_effective_rung,
    compute_track_record,
    demote_class,
    evaluate_promotion_eligibility,
    hash_step_up_nonce,
    make_hmac_step_up_verifier,
    mint_hmac_step_up_nonce,
    promote_class,
)
from butlers.core.qa.dispatch import (
    QaDispatchConfig,
    _run_investigation_session,
    dispatch_novel_findings,
)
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


# ---------------------------------------------------------------------------
# Regression: Live dashboard_stepup.consume contract & replay invariants
# ---------------------------------------------------------------------------


def _stub_tx_conn() -> MagicMock:
    conn = MagicMock(spec=["transaction", "fetchrow", "fetchval", "execute"])

    @asynccontextmanager
    async def _tx():
        yield

    conn.transaction = _tx
    conn.fetchrow = AsyncMock(return_value=None)
    conn.fetchval = AsyncMock(return_value=None)
    conn.execute = AsyncMock(return_value="OK")
    return conn


async def test_live_dashboard_stepup_contract_admit_replay_and_finish_refusal() -> None:
    """Live D13 path uses kind='promotion', exact 4-key finish payload, and fails closed."""
    class_key = "log_scanner:ValueError:butlers.core.qa"
    suggestion_id = uuid.uuid4()
    header_nonce = "header-verified-nonce-0123456789abcdef"
    expected_hash = hash_step_up_nonce(header_nonce)

    # 1. Admit -> execute -> finish with exact 4 keys + actor in receipt; body nonce ignored.
    conn = _stub_tx_conn()
    locked_row = {
        "class_key": class_key,
        "source_type": "log_scanner",
        "exception_type": "ValueError",
        "call_site_package": "butlers.core.qa",
        "current_rung": int(AutonomyRung.L2),
        "max_rung": int(AutonomyRung.L6),
        "version": 1,
        "evidence_digest": "e" * 64,
    }
    updated_row = {**locked_row, "current_rung": int(AutonomyRung.L3), "version": 2}
    conn.fetchrow = AsyncMock(
        side_effect=[
            None,  # _lookup_replayed_suggestion
            locked_row,  # SELECT ... FOR UPDATE
            updated_row,  # UPDATE qa_autonomy_classes RETURNING *
            {"id": suggestion_id},  # UPDATE qa_autonomy_suggestions RETURNING id
        ]
    )

    consume_calls: list[tuple[str, object, dict | None]] = []

    async def _fake_consume(_conn, phase, binding, result=None):
        consume_calls.append((phase, binding, result))
        if phase == "begin":
            return {"state": "admitted"}
        return {"state": "completed"}

    token = dashboard_stepup_proof.set(
        DashboardStepUpProof(session_digest="s" * 64, nonce=header_nonce)
    )
    try:
        with (
            patch("butlers.core.qa.autonomy.step_up.consume_stepup", side_effect=_fake_consume),
            patch(
                "butlers.core.qa.autonomy.step_up.append_autonomy_event",
                new=AsyncMock(return_value=(MagicMock(), True)),
            ),
        ):
            outcome = await promote_class(
                conn,
                class_key=class_key,
                to_rung=AutonomyRung.L3,
                expected_version=1,
                step_up_nonce="forged-body-nonce-must-be-ignored-completely",
                suggestion_id=suggestion_id,
                actor="owner:dashboard",
            )
    finally:
        dashboard_stepup_proof.reset(token)

    assert outcome.replayed is False
    assert outcome.current_rung == AutonomyRung.L3
    assert outcome.step_up_receipt is not None
    assert outcome.step_up_receipt["nonce_hash"] == expected_hash
    assert outcome.step_up_receipt["actor"] == "owner:dashboard"

    assert len(consume_calls) == 2
    begin_phase, begin_binding, _ = consume_calls[0]
    finish_phase, finish_binding, finish_payload = consume_calls[1]
    assert begin_phase == "begin" and finish_phase == "finish"
    assert begin_binding.kind == "promotion"  # type: ignore[union-attr]
    assert begin_binding.target == str(suggestion_id)  # type: ignore[union-attr]
    assert finish_binding == begin_binding
    assert finish_payload is not None
    assert sorted(finish_payload.keys()) == ["id", "kind", "rule_id", "version"]
    assert finish_payload["id"] == str(suggestion_id)
    assert finish_payload["kind"] == "promotion"
    assert finish_payload["version"] == 1
    uuid.UUID(finish_payload["rule_id"])

    # 2. begin -> {"state": "completed", "result": ...} replays WITHOUT mutating or calling finish.
    replay_conn = _stub_tx_conn()
    replay_conn.fetchrow = AsyncMock(
        return_value={
            "class_key": class_key,
            "from_rung": int(AutonomyRung.L2),
            "to_rung": int(AutonomyRung.L3),
            "target_version": 1,
            "decision_outcome": {
                "previous_rung": 2,
                "current_rung": 3,
                "version": 2,
                "evidence_digest": "e" * 64,
                "step_up_receipt": {"nonce_hash": expected_hash, "actor": "owner:dashboard"},
            },
            "evidence_digest": "e" * 64,
        }
    )
    replay_phases: list[str] = []

    async def _fake_consume_replay(_conn, phase, _binding, result=None):
        replay_phases.append(phase)
        return {
            "state": "completed",
            "result": {
                "id": str(suggestion_id),
                "kind": "promotion",
                "rule_id": str(uuid.uuid4()),
                "version": 1,
            },
        }

    token2 = dashboard_stepup_proof.set(
        DashboardStepUpProof(session_digest="s" * 64, nonce=header_nonce)
    )
    try:
        with patch(
            "butlers.core.qa.autonomy.step_up.consume_stepup", side_effect=_fake_consume_replay
        ):
            replayed = await promote_class(
                replay_conn,
                class_key=class_key,
                to_rung=AutonomyRung.L3,
                expected_version=1,
                suggestion_id=suggestion_id,
            )
    finally:
        dashboard_stepup_proof.reset(token2)

    assert replayed.replayed is True
    assert replayed.current_rung == AutonomyRung.L3
    assert replay_phases == ["begin"]
    assert replay_conn.execute.await_count == 0

    # 3. finish -> {"state": "refused"} aborts promotion cleanly.
    refuse_conn = _stub_tx_conn()
    refuse_conn.fetchrow = AsyncMock(
        side_effect=[None, locked_row, updated_row, {"id": suggestion_id}]
    )

    async def _fake_consume_finish_refused(_conn, phase, _binding, result=None):
        return {"state": "admitted"} if phase == "begin" else {"state": "refused"}

    token3 = dashboard_stepup_proof.set(
        DashboardStepUpProof(session_digest="s" * 64, nonce=header_nonce)
    )
    try:
        with (
            patch(
                "butlers.core.qa.autonomy.step_up.consume_stepup",
                side_effect=_fake_consume_finish_refused,
            ),
            patch(
                "butlers.core.qa.autonomy.step_up.append_autonomy_event",
                new=AsyncMock(return_value=(MagicMock(), True)),
            ),
            pytest.raises(StepUpVerificationError) as exc_info,
        ):
            await promote_class(
                refuse_conn,
                class_key=class_key,
                to_rung=AutonomyRung.L3,
                expected_version=1,
                suggestion_id=suggestion_id,
            )
        assert exc_info.value.code == "step_up_finish_refused"

        # 4. Nonexistent "replayed" state from begin is refused (only "admitted"/"completed").
        async def _fake_consume_bad_state(_conn, _phase, _binding, result=None):
            return {"state": "replayed"}

        with (
            patch(
                "butlers.core.qa.autonomy.step_up.consume_stepup",
                side_effect=_fake_consume_bad_state,
            ),
            pytest.raises(StepUpVerificationError) as bad_state_exc,
        ):
            await promote_class(
                _stub_tx_conn(),
                class_key=class_key,
                to_rung=AutonomyRung.L3,
                expected_version=1,
                suggestion_id=suggestion_id,
            )
        assert bad_state_exc.value.code == "step_up_invalid"
    finally:
        dashboard_stepup_proof.reset(token3)


async def test_replay_with_mismatched_expected_version_fails_closed() -> None:
    """Replaying a consumed nonce with a stale expected_version raises step_up_nonce_reused."""
    class_key = "log_scanner:ValueError:butlers.core.qa"
    nonce_hash = hash_step_up_nonce("replay-version-mismatch-nonce-012345")
    conn = _stub_tx_conn()
    conn.fetchrow = AsyncMock(
        return_value={
            "class_key": class_key,
            "from_rung": int(AutonomyRung.L2),
            "to_rung": int(AutonomyRung.L3),
            "target_version": 1,
            "decision_outcome": {"previous_rung": 2, "current_rung": 3, "version": 2},
            "evidence_digest": "e" * 64,
        }
    )

    async def _always_ok_verifier(_nonce, _cls, _rung, _ver):
        return StepUpNonceReceipt(
            nonce_hash=nonce_hash,
            issuer="test",
            action_digest="a" * 64,
            verified_at=_NOW.isoformat(),
        )

    with pytest.raises(StepUpVerificationError, match="step_up_nonce_reused"):
        await promote_class(
            conn,
            class_key=class_key,
            to_rung=AutonomyRung.L3,
            expected_version=2,
            step_up_nonce="replay-version-mismatch-nonce-012345",
            step_up_verifier=_always_ok_verifier,
        )


# ---------------------------------------------------------------------------
# Regression: Demotion resets promotion counters, rollback_recommended, L0 stay L0
# ---------------------------------------------------------------------------


async def test_demotion_resets_counters_allows_fresh_l4_and_keeps_l0_at_l0() -> None:
    """Demotion clears pre-demotion credits, blocks rollback_recommended, never promotes L0->L1."""
    # (a) 5 adoptions before demotion do NOT qualify immediately after revert+demoted.
    events_after_demote = [
        _event("proposal_adopted", f"ad-{i}", occurred_at=_NOW + timedelta(minutes=i))
        for i in range(5)
    ] + [
        _event(
            "commit_reverted",
            "rev-1",
            occurred_at=_NOW + timedelta(minutes=10),
            squash_sha="a" * 40,
        ),
        _event("demoted", "dem-1", occurred_at=_NOW + timedelta(minutes=10)),
    ]
    rec_l2 = _class_rec(current_rung=AutonomyRung.L2)
    track_reset = compute_track_record(rec_l2.class_key, events_after_demote)
    assert track_reset.adopted == 0
    assert track_reset.reverted == 0
    assert evaluate_promotion_eligibility(rec_l2, track_reset) is None

    # (b) After pre-demotion regression+demoted, 10 clean post-demotion L4 units re-earn L4.
    l4_recovery_events = [
        _event(
            "regression_detected",
            "reg-old",
            occurred_at=_NOW + timedelta(minutes=1),
            squash_sha="0" * 40,
        ),
        _event("demoted", "dem-old", occurred_at=_NOW + timedelta(minutes=2)),
    ]
    for i in range(10):
        sha = f"{i + 1:040x}"
        base = 20 + i * 3
        l4_recovery_events.extend(
            [
                _event(
                    "pr_merged",
                    f"m-{i}",
                    occurred_at=_NOW + timedelta(minutes=base),
                    squash_sha=sha,
                    blast_radius="low",
                ),
                _event(
                    "red_green_passed",
                    f"rg-{i}",
                    occurred_at=_NOW + timedelta(minutes=base + 1),
                    squash_sha=sha,
                ),
                _event(
                    "recovery_verified",
                    f"rv-{i}",
                    occurred_at=_NOW + timedelta(minutes=base + 2),
                    squash_sha=sha,
                    deployment_id=uuid.uuid4(),
                ),
            ]
        )
    rec_l3 = _class_rec(current_rung=AutonomyRung.L3)
    track_l4 = compute_track_record(rec_l3.class_key, l4_recovery_events)
    assert track_l4.qualifying_l4_units == 10
    assert track_l4.regressed == 0
    assert evaluate_promotion_eligibility(rec_l3, track_l4) == AutonomyRung.L4

    # (c) rollback_recommended invalidates the unit and blocks promotion eligibility.
    rb_events = list(l4_recovery_events) + [
        _event(
            "rollback_recommended",
            "rb-1",
            occurred_at=_NOW + timedelta(minutes=100),
            squash_sha=f"{1:040x}",
        )
    ]
    track_rb = compute_track_record(rec_l3.class_key, rb_events)
    assert track_rb.regressed == 1
    assert track_rb.recent_rejections_last_10 == 1
    assert evaluate_promotion_eligibility(rec_l3, track_rb) is None

    # (d) Demoting an L0 class keeps it at L0 (never promotes L0 -> L1).
    conn = _stub_tx_conn()
    l0_row = {
        "class_key": "log_scanner:ValueError:butlers.core.qa",
        "source_type": "log_scanner",
        "exception_type": "ValueError",
        "call_site_package": "butlers.core.qa",
        "current_rung": int(AutonomyRung.L0),
        "max_rung": int(AutonomyRung.L6),
        "version": 1,
        "execution_failure_streak": 0,
        "breaker_open": False,
        "breaker_opened_at": None,
        "breaker_cause": None,
        "minted_rule_id": None,
        "minted_rule_version": None,
        "step_up_receipt": None,
        "evidence_digest": None,
        "last_demoted_at": None,
        "last_demotion_cause": None,
        "last_revert_sha": None,
        "created_at": _NOW,
        "updated_at": _NOW,
    }
    captured_rungs: list[int] = []

    async def _capture_fetchrow(sql, *args):
        if "FOR UPDATE" in sql:
            return l0_row
        if "UPDATE public.qa_autonomy_classes" in sql:
            captured_rungs.append(int(args[1]))
            return {**l0_row, "current_rung": int(args[1]), "version": 2}
        return None

    conn.fetchrow = AsyncMock(side_effect=_capture_fetchrow)
    with patch(
        "butlers.core.qa.autonomy.ladder.append_autonomy_event",
        new=AsyncMock(return_value=(MagicMock(), True)),
    ):
        demoted_l0 = await demote_class(
            conn,
            l0_row["class_key"],
            cause="owner_rejected",
            event_type="owner_rejected",
            idempotency_key="dem-l0",
        )
    assert captured_rungs == [int(AutonomyRung.L0)]
    assert demoted_l0.current_rung == AutonomyRung.L0


# ---------------------------------------------------------------------------
# Regression: dispatch.py wires rung ceiling & outcome recording when enabled
# ---------------------------------------------------------------------------


async def test_investigation_session_enforces_l2_ceiling_and_records_outcomes(
    tmp_path: Path,
) -> None:
    """When use_autonomy_ladder=True, L2 suppresses publish and records class outcomes."""
    finding = QaFinding(
        fingerprint="3" * 64,
        source_type="log_scanner",
        source_butler="finance",
        severity=1,
        exception_type="ValueError",
        event_summary="ceiling test",
        call_site="roster/finance/tools.py:run",
        occurrence_count=1,
        first_seen=_NOW,
        last_seen=_NOW,
        timestamp=_NOW,
    )
    spawner = MagicMock()
    spawner.trigger = AsyncMock(return_value=MagicMock(success=True, session_id=None, error=None))
    worktree = tmp_path / "wt"
    worktree.mkdir()
    fake_pool = MagicMock()

    # 1. effective_rung == L2 suppresses publish_investigation even when publisher is configured.
    cfg_with_pub = QaDispatchConfig(use_autonomy_ladder=True, publisher=MagicMock())
    with (
        patch("butlers.core.qa.dispatch._label_containment", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._prepare_agent_workspace", return_value=worktree),
        patch(
            "butlers.core.qa.dispatch._prepare_evidence_bundle", new=AsyncMock(return_value=None)
        ),
        patch("butlers.core.qa.dispatch._detect_no_op_branch", new=AsyncMock(return_value=False)),
        patch(
            "butlers.core.qa.dispatch._capture_commit_diff_snapshot",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "butlers.core.qa.dispatch._diagnosis_unsupported_reason",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "butlers.core.qa.dispatch._verify_investigation_patch",
            new=AsyncMock(return_value=MagicMock(diagnosis_outcome="patch_ready")),
        ),
        patch("butlers.core.qa.dispatch.publish_investigation", new=AsyncMock()) as mock_publish,
        patch(
            "butlers.core.qa.dispatch.retain_unpublished_proposal",
            new=AsyncMock(return_value=None),
        ) as mock_retain,
        patch("butlers.core.qa.dispatch.update_attempt_status", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._persist_notes_and_remove_worktree", new=AsyncMock()),
        patch("butlers.core.qa.dispatch.record_execution_success", new=AsyncMock()) as mock_ok,
        patch("butlers.core.qa.dispatch.record_capability_gap", new=AsyncMock()) as mock_gap,
        patch("butlers.core.qa.dispatch.record_execution_failure", new=AsyncMock()) as mock_fail,
    ):
        await _run_investigation_session(
            pool=fake_pool,
            repo_root=tmp_path,
            attempt_id=uuid.uuid4(),
            finding_id=uuid.uuid4(),
            branch_name="qa/finance/test-1",
            worktree_path=worktree,
            finding=finding,
            config=cfg_with_pub,
            spawner=spawner,
            gh_token=None,
            effective_rung=AutonomyRung.L2,
        )

    assert mock_publish.await_count == 0
    assert mock_retain.await_count == 1
    assert mock_ok.await_count == 1
    assert mock_gap.await_count == 0
    assert mock_fail.await_count == 0

    # 2. publisher=None records capability_gap (not execution_failure).
    cfg_no_pub = QaDispatchConfig(use_autonomy_ladder=True, publisher=None)
    with (
        patch("butlers.core.qa.dispatch._label_containment", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._prepare_agent_workspace", return_value=worktree),
        patch(
            "butlers.core.qa.dispatch._prepare_evidence_bundle", new=AsyncMock(return_value=None)
        ),
        patch("butlers.core.qa.dispatch._detect_no_op_branch", new=AsyncMock(return_value=False)),
        patch(
            "butlers.core.qa.dispatch._capture_commit_diff_snapshot",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "butlers.core.qa.dispatch._diagnosis_unsupported_reason",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "butlers.core.qa.dispatch._verify_investigation_patch",
            new=AsyncMock(return_value=MagicMock(diagnosis_outcome="patch_ready")),
        ),
        patch(
            "butlers.core.qa.dispatch.retain_unpublished_proposal",
            new=AsyncMock(return_value=None),
        ),
        patch("butlers.core.qa.dispatch.update_attempt_status", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._persist_notes_and_remove_worktree", new=AsyncMock()),
        patch("butlers.core.qa.dispatch.record_capability_gap", new=AsyncMock()) as mock_gap2,
        patch("butlers.core.qa.dispatch.record_execution_failure", new=AsyncMock()) as mock_fail2,
    ):
        await _run_investigation_session(
            pool=fake_pool,
            repo_root=tmp_path,
            attempt_id=uuid.uuid4(),
            finding_id=uuid.uuid4(),
            branch_name="qa/finance/test-2",
            worktree_path=worktree,
            finding=finding,
            config=cfg_no_pub,
            spawner=spawner,
            gh_token=None,
            effective_rung=AutonomyRung.L2,
        )

    assert mock_gap2.await_count == 1
    assert mock_fail2.await_count == 0

    # 3. Agent failure records execution_failure on the finding's failure class.
    failing_spawner = MagicMock()
    failing_spawner.trigger = AsyncMock(
        return_value=MagicMock(success=False, session_id=uuid.uuid4(), error="boom")
    )
    with (
        patch("butlers.core.qa.dispatch._label_containment", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._prepare_agent_workspace", return_value=worktree),
        patch(
            "butlers.core.qa.dispatch._prepare_evidence_bundle", new=AsyncMock(return_value=None)
        ),
        patch("butlers.core.qa.dispatch.record_phase_session", new=AsyncMock(return_value=None)),
        patch("butlers.core.qa.dispatch.update_attempt_status", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._record_escalation_for_terminal", new=AsyncMock()),
        patch("butlers.core.qa.dispatch._persist_notes_and_remove_worktree", new=AsyncMock()),
        patch("butlers.core.qa.dispatch.record_execution_failure", new=AsyncMock()) as mock_fail3,
    ):
        await _run_investigation_session(
            pool=fake_pool,
            repo_root=tmp_path,
            attempt_id=uuid.uuid4(),
            finding_id=uuid.uuid4(),
            branch_name="qa/finance/test-3",
            worktree_path=worktree,
            finding=finding,
            config=cfg_with_pub,
            spawner=failing_spawner,
            gh_token=None,
            effective_rung=AutonomyRung.L3,
        )

    assert mock_fail3.await_count == 1
