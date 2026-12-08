"""Real-PostgreSQL integration tests for the QA per-failure-class trust ladder (bu-ejow5p.15).

Covers every real-PostgreSQL acceptance criterion in ``bu-ejow5p.15``:
1. Five capability-gap outcomes leave execution breaker closed and capability rung at L2.
2. Three consecutive execution failures open ONLY that class's breaker; other classes continue.
3. One owner rejection demotes ONLY its class; two classes demoting within the window impose a
   fleet-wide L2 cap.
4. Concurrent ``promote_class`` and ``demote_class`` on two DB connections ends demoted.
5. Promotion without a valid D13 step-up nonce is refused; valid step-up promotes and nonce
   replay returns the stored outcome idempotently.
6. Backup-restore reset caps classes above L2 back to L2 until owner re-confirms.
7. ``SET LOCAL ROLE "butler_general_rw"`` cannot write ``qa_autonomy_*`` (both fresh and after
   simulating blanket DML replay), while ``butler_qa_rw`` holds exact least-privilege access.
8. Projection idempotence from immutable events (excluding ``legacy_unverified``) and permanent
   L2 cap on ``unknown`` exception classes.
9. Revert of a QA squash SHA demotes the owning class and persists ``last_revert_sha``.
10. A ``public.deployments`` row containing the QA squash SHA plus recovery receipt yields one
    ``verified_recovery`` unit; without a deployment row it stays ``merged_not_deployed``.
11. ``core_399`` multi-schema downgrade keeps the shared tables until the last schema leaves.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import create_engine, text

from alembic import command
from butlers.core.qa.autonomy import (
    AutonomyRung,
    StepUpVerificationError,
    append_autonomy_event,
    build_failure_class_key,
    compute_effective_rung,
    count_recent_demoted_classes,
    demote_class,
    ensure_autonomy_class,
    get_autonomy_class,
    make_hmac_step_up_verifier,
    mint_hmac_step_up_nonce,
    mint_promotion_suggestion,
    promote_class,
    recompute_class_projection,
    record_capability_gap,
    record_deployed_recovery,
    record_execution_failure,
    record_execution_success,
    record_revert_for_squash_sha,
    reset_classes_after_backup_restore,
)
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migration_db, migration_db_name

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available"),
]

_SECRET = "integration-test-d13-step-up-secret-key!!"


@pytest.mark.asyncio(loop_scope="session")
async def test_five_capability_gaps_leave_breaker_closed_and_capability_rung_at_l2(
    db_pool: asyncpg.Pool,
) -> None:
    key = build_failure_class_key("log_scanner", "ValueError", "src/butlers/jobs/cap_gap.py:run")
    await ensure_autonomy_class(db_pool, key, initial_rung=AutonomyRung.L2)

    decision = None
    for idx in range(5):
        decision = await record_capability_gap(
            db_pool,
            key,
            cause="publisher_unavailable",
            idempotency_key=f"capgap-{idx}",
        )

    assert decision is not None
    assert decision.capability_rung == AutonomyRung.L2
    assert decision.effective_rung == AutonomyRung.L2
    assert decision.breaker_open is False

    stored = await get_autonomy_class(db_pool, key.canonical_key)
    assert stored is not None
    assert stored.breaker_open is False
    assert stored.execution_failure_streak == 0
    assert stored.current_rung == AutonomyRung.L2


@pytest.mark.asyncio(loop_scope="session")
async def test_per_class_execution_breaker_isolates_failing_class(db_pool: asyncpg.Pool) -> None:
    key_a = build_failure_class_key("log_scanner", "RuntimeError", "src/butlers/jobs/br_a.py:run")
    key_b = build_failure_class_key("log_scanner", "KeyError", "src/butlers/jobs/br_b.py:run")
    await ensure_autonomy_class(db_pool, key_a, initial_rung=AutonomyRung.L2)
    await ensure_autonomy_class(db_pool, key_b, initial_rung=AutonomyRung.L2)

    for idx in range(3):
        rec_a = await record_execution_failure(
            db_pool, key_a, cause="timeout", idempotency_key=f"exec-a-{idx}"
        )

    assert rec_a.breaker_open is True
    assert rec_a.execution_failure_streak == 3

    rec_b = await get_autonomy_class(db_pool, key_b.canonical_key)
    assert rec_b is not None
    assert rec_b.breaker_open is False
    assert rec_b.execution_failure_streak == 0

    reset_a = await record_execution_success(db_pool, key_a)
    assert reset_a.breaker_open is False
    assert reset_a.execution_failure_streak == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_owner_rejection_demotes_only_its_class_and_two_demotions_cap_fleet(
    db_pool: asyncpg.Pool,
) -> None:
    verifier = make_hmac_step_up_verifier(_SECRET)
    key_a = build_failure_class_key("log_scanner", "ValueError", "src/butlers/jobs/rej_a.py:run")
    key_b = build_failure_class_key("log_scanner", "TypeError", "src/butlers/jobs/rej_b.py:run")
    rec_a = await ensure_autonomy_class(db_pool, key_a, initial_rung=AutonomyRung.L2)
    rec_b = await ensure_autonomy_class(db_pool, key_b, initial_rung=AutonomyRung.L2)

    for rec in (rec_a, rec_b):
        nonce = mint_hmac_step_up_nonce(
            _SECRET,
            class_key=rec.class_key,
            to_rung=AutonomyRung.L3,
            expected_version=rec.version,
        )
        await promote_class(
            db_pool,
            class_key=rec.class_key,
            to_rung=AutonomyRung.L3,
            expected_version=rec.version,
            step_up_nonce=nonce,
            step_up_verifier=verifier,
        )

    demoted_a = await demote_class(
        db_pool,
        key_a.canonical_key,
        cause="pr_closed_without_merge",
        event_type="owner_rejected",
        idempotency_key="rej-only-a",
        pr_number=701,
    )
    after_b = await get_autonomy_class(db_pool, key_b.canonical_key)
    assert demoted_a.current_rung == AutonomyRung.L2
    assert demoted_a.last_demotion_cause == "pr_closed_without_merge"
    assert after_b is not None and after_b.current_rung == AutonomyRung.L3

    # Second distinct class demoting within 7 days imposes fleet-wide L2 cap.
    await demote_class(
        db_pool,
        key_b.canonical_key,
        cause="pr_closed_without_merge",
        event_type="owner_rejected",
        idempotency_key="rej-second-b",
        pr_number=702,
    )
    recent = await count_recent_demoted_classes(db_pool, window_days=7)
    assert recent >= 2
    fleet_decision = compute_effective_rung(
        demoted_a, capability_rung=AutonomyRung.L3, fleet_demoted_classes=recent
    )
    assert fleet_decision.fleet_cap_rung == AutonomyRung.L2
    assert fleet_decision.cause == "fleet_demotion_cap"


@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_promote_and_demote_always_ends_demoted(db_pool: asyncpg.Pool) -> None:
    verifier = make_hmac_step_up_verifier(_SECRET)
    key = build_failure_class_key("log_scanner", "ValueError", "src/butlers/jobs/race.py:run")
    rec = await ensure_autonomy_class(db_pool, key, initial_rung=AutonomyRung.L2)
    nonce = mint_hmac_step_up_nonce(
        _SECRET,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=rec.version,
    )

    async def _run_promote():
        try:
            return await promote_class(
                db_pool,
                class_key=rec.class_key,
                to_rung=AutonomyRung.L3,
                expected_version=rec.version,
                step_up_nonce=nonce,
                step_up_verifier=verifier,
            )
        except StepUpVerificationError as exc:
            return exc.code

    async def _run_demote():
        return await demote_class(
            db_pool,
            rec.class_key,
            cause="concurrent_owner_rejection",
            event_type="owner_rejected",
            idempotency_key="race-demote-1",
        )

    await asyncio.gather(_run_promote(), _run_demote())

    final = await get_autonomy_class(db_pool, rec.class_key)
    assert final is not None
    assert final.current_rung <= AutonomyRung.L2
    assert final.last_demoted_at is not None
    assert final.last_demotion_cause == "concurrent_owner_rejection"


@pytest.mark.asyncio(loop_scope="session")
async def test_promotion_requires_valid_step_up_nonce_and_replays_idempotently(
    db_pool: asyncpg.Pool,
) -> None:
    verifier = make_hmac_step_up_verifier(_SECRET)
    key = build_failure_class_key("log_scanner", "KeyError", "src/butlers/jobs/stepup.py:run")
    rec = await ensure_autonomy_class(db_pool, key, initial_rung=AutonomyRung.L2)

    # Missing, short, or unverified nonces are refused.
    for bad_nonce in (None, "", "short", "forged-nonce-without-valid-hmac-signature"):
        with pytest.raises(StepUpVerificationError):
            await promote_class(
                db_pool,
                class_key=rec.class_key,
                to_rung=AutonomyRung.L3,
                expected_version=rec.version,
                step_up_nonce=bad_nonce,
                step_up_verifier=verifier,
            )

    still_l2 = await get_autonomy_class(db_pool, rec.class_key)
    assert still_l2 is not None and still_l2.current_rung == AutonomyRung.L2

    # Valid D13 step-up nonce promotes to L3 and records receipt.
    valid_nonce = mint_hmac_step_up_nonce(
        _SECRET,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=rec.version,
    )
    first = await promote_class(
        db_pool,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=rec.version,
        step_up_nonce=valid_nonce,
        step_up_verifier=verifier,
    )
    assert first.replayed is False
    assert first.current_rung == AutonomyRung.L3
    assert first.version == rec.version + 1

    # Replaying the exact same nonce returns the stored outcome idempotently (D13).
    replay = await promote_class(
        db_pool,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=rec.version,
        step_up_nonce=valid_nonce,
        step_up_verifier=verifier,
    )
    assert replay.replayed is True
    assert replay.current_rung == first.current_rung
    assert replay.version == first.version

    # Backup-restore reset caps the L3 class back down to L2 until owner re-confirms.
    reset_count = await reset_classes_after_backup_restore(db_pool, restore_id="restore-test-1")
    assert reset_count >= 1
    after_restore = await get_autonomy_class(db_pool, rec.class_key)
    assert after_restore is not None and after_restore.current_rung == AutonomyRung.L2


@pytest.mark.asyncio(loop_scope="session")
async def test_non_qa_runtime_role_cannot_write_qa_autonomy_tables(db_pool: asyncpg.Pool) -> None:
    key = build_failure_class_key("log_scanner", "ValueError", "src/butlers/jobs/rls.py:run")

    async with db_pool.acquire() as conn:
        # Fresh ACLs: non-QA role cannot write any qa_autonomy_* table.
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "butler_general_rw"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO public.qa_autonomy_classes (
                            class_key, source_type, exception_type, call_site_package
                        )
                        VALUES ($1, 'log_scanner', 'ValueError', 'butlers.jobs')
                        """,
                        key.canonical_key,
                    )

        # QA role can write classes, suggestions, and append events (never DELETE or UPDATE events).
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "butler_qa_rw"')
            created = await ensure_autonomy_class(conn, key, initial_rung=AutonomyRung.L2)
            assert created.class_key == key.canonical_key
            ev, inserted = await append_autonomy_event(
                conn,
                class_key=key.canonical_key,
                event_type="proposal_adopted",
                idempotency_key="rls-qa-event-1",
            )
            assert inserted is True
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE public.qa_autonomy_events SET event_type = 'demoted' WHERE id = $1",
                        ev.id,
                    )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM public.qa_autonomy_classes WHERE class_key = $1",
                        key.canonical_key,
                    )

        # Even if blanket DML were replayed, RLS alone still blocks butler_general_rw writes.
        await conn.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
            "public.qa_autonomy_classes, public.qa_autonomy_suggestions, public.qa_autonomy_events "
            "TO butler_general_rw"
        )
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "butler_general_rw"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO public.qa_autonomy_classes (
                            class_key, source_type, exception_type, call_site_package
                        )
                        VALUES ('rls:blocked:replay', 'log_scanner', 'ValueError', 'butlers.jobs')
                        """
                    )
            assert await conn.fetchval("SELECT COUNT(*) FROM public.qa_autonomy_classes") == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_projection_idempotence_revert_demotion_and_deployed_recovery(
    db_pool: asyncpg.Pool,
) -> None:
    verifier = make_hmac_step_up_verifier(_SECRET)
    key = build_failure_class_key("log_scanner", "ValueError", "src/butlers/jobs/proj.py:run")
    rec = await ensure_autonomy_class(db_pool, key, initial_rung=AutonomyRung.L2)

    # 5 adopted proposals mint an L2 -> L3 suggestion without auto-promoting.
    for i in range(5):
        await append_autonomy_event(
            db_pool,
            class_key=rec.class_key,
            event_type="proposal_adopted",
            idempotency_key=f"proj-adopted-{i}",
            occurred_at=datetime.now(UTC) - timedelta(hours=10 - i),
        )
    # Legacy unverified historical rows are excluded from promotion credit.
    await append_autonomy_event(
        db_pool,
        class_key=rec.class_key,
        event_type="legacy_unverified",
        idempotency_key="legacy-pr-1",
    )

    p1 = await recompute_class_projection(db_pool, rec.class_key)
    p2 = await recompute_class_projection(db_pool, rec.class_key)
    assert p1 == p2
    assert p1.adopted == 5 and p1.legacy_unverified == 1

    suggestion = await mint_promotion_suggestion(db_pool, rec.class_key)
    assert suggestion is not None and suggestion.to_rung == AutonomyRung.L3
    # Class was NOT auto-promoted; still L2 until owner step-up.
    before_stepup = await get_autonomy_class(db_pool, rec.class_key)
    assert before_stepup is not None and before_stepup.current_rung == AutonomyRung.L2

    # Promote via valid step-up to L3.
    nonce = mint_hmac_step_up_nonce(
        _SECRET,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=before_stepup.version,
    )
    await promote_class(
        db_pool,
        class_key=rec.class_key,
        to_rung=AutonomyRung.L3,
        expected_version=before_stepup.version,
        step_up_nonce=nonce,
        step_up_verifier=verifier,
    )

    # Merge a QA squash SHA; before any public.deployments row, recovery is NOT credited.
    squash_sha = "1" * 40
    await append_autonomy_event(
        db_pool,
        class_key=rec.class_key,
        event_type="pr_merged",
        idempotency_key=f"merge:{squash_sha}",
        squash_sha=squash_sha,
        blast_radius="low",
        pr_number=801,
    )
    credited_before, track_before = await record_deployed_recovery(
        db_pool,
        class_key=rec.class_key,
        squash_sha=squash_sha,
        recovery_receipt={"recovered": True, "patrol_id": str(uuid.uuid4())},
        pr_number=801,
        blast_radius="low",
    )
    assert credited_before is False
    assert track_before.verified_recovery == 0
    assert track_before.merged_not_deployed == 1

    # Insert a valid public.deployments row containing squash_sha (obeying provenance CHECKs).
    await db_pool.execute(
        """
        INSERT INTO public.deployments (
            git_sha, result, source, serving_mode, serving_worktree, started_at, finished_at
        )
        VALUES ($1, 'success', 'deploy', 'image', NULL, now(), now())
        """,
        squash_sha,
    )
    credited_after, track_after = await record_deployed_recovery(
        db_pool,
        class_key=rec.class_key,
        squash_sha=squash_sha,
        recovery_receipt={"recovered": True, "patrol_id": str(uuid.uuid4())},
        pr_number=801,
        blast_radius="low",
    )
    assert credited_after is True
    assert track_after.verified_recovery == 1
    assert track_after.merged_not_deployed == 0

    # Revert of the QA squash SHA demotes the class and records last_revert_sha.
    revert_sha = "9" * 40
    demoted = await record_revert_for_squash_sha(
        db_pool, squash_sha=squash_sha, revert_sha=revert_sha
    )
    assert demoted is not None
    assert demoted.current_rung == AutonomyRung.L2
    assert demoted.last_revert_sha == revert_sha

    # Unknown exception class cannot be suggested above L2.
    unk_key = build_failure_class_key("log_scanner", "<unknown>", "src/butlers/jobs/unk.py:run")
    await ensure_autonomy_class(db_pool, unk_key, initial_rung=AutonomyRung.L2)
    for i in range(6):
        await append_autonomy_event(
            db_pool,
            class_key=unk_key.canonical_key,
            event_type="proposal_adopted",
            idempotency_key=f"unk-ad-{i}",
        )
    assert await mint_promotion_suggestion(db_pool, unk_key.canonical_key) is None


def test_core_399_multi_schema_downgrade_keeps_tables_until_last_schema(
    postgres_container: Any,
) -> None:
    db_url = create_migration_db(postgres_container, migration_db_name())
    first = _build_alembic_config(db_url, chains=["core"], target_schema="general")
    second = _build_alembic_config(db_url, chains=["core"], target_schema="health")
    command.upgrade(first, "core_399")
    command.upgrade(second, "core_399")

    def _query(sql: str):
        engine = create_engine(db_url)
        try:
            with engine.connect() as conn:
                return conn.execute(text(sql)).scalar()
        finally:
            engine.dispose()

    for tbl in ("qa_autonomy_classes", "qa_autonomy_suggestions", "qa_autonomy_events"):
        assert _query(f"SELECT to_regclass('public.{tbl}') IS NOT NULL") is True

    # First schema leaving core_399 must preserve the shared tables.
    command.downgrade(first, "core_398")
    for tbl in ("qa_autonomy_classes", "qa_autonomy_suggestions", "qa_autonomy_events"):
        assert _query(f"SELECT to_regclass('public.{tbl}') IS NOT NULL") is True

    # Last schema leaving core_399 tears all three down cleanly.
    command.downgrade(second, "core_398")
    for tbl in ("qa_autonomy_classes", "qa_autonomy_suggestions", "qa_autonomy_events"):
        assert _query(f"SELECT to_regclass('public.{tbl}')") is None
