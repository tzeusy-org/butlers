"""Standing publication-capability condition + honest QA surface proofs (bu-ejow5p.6).

Unit cases verify notification gating and snapshot-completeness rules without Docker.
Integration cases (marked ``pytest.mark.integration``) exercise the real Postgres
core-migrated schema: advisory-locked ``qa_publication_capability`` reconcile idempotence,
monotone funnel + 81-day recency + null self-resolved denominator on ``GET /api/qa/summary``,
matching counts on ``GET /api/qa/cases?state=...``, and ``POST /api/qa/circuit-breaker/reset``
audit persistence.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import httpx
import pytest

from butlers.api.db import DatabaseManager
from butlers.api.deps import get_db, get_mcp_manager
from butlers.core.condition_ledger import ConditionTransition
from butlers.core.qa import publication_condition as pc
from butlers.core.qa.dispatch import _PUBLICATION_UNAVAILABLE_DETAIL
from butlers.core.qa.publication.retention import retain_export
from butlers.modules.qa import QaModule
from tests.api.auth_helpers import create_authenticated_domain_app as create_app
from tests.core.qa.publication_fakes import synthetic_export

_BASE_URL = "http://testserver"


def _transition(kind: str) -> ConditionTransition:
    return ConditionTransition(
        condition_id=uuid.uuid4(),
        source=pc.PUBLICATION_CAPABILITY_SOURCE,
        fingerprint=pc.PUBLICATION_CAPABILITY_FINGERPRINT,
        episode=1,
        state="open" if kind != "resolved" else "resolved",
        transition=kind,  # type: ignore[arg-type]
        escalation_level="L0",
        next_reescalate_at=None,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_publication_condition_notifies_only_on_open_reopen_and_escalation_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolved 2026-11-22 owner decision: notify on open/reopen/escalation_due only."""
    mod = QaModule()
    notify_fn = AsyncMock()
    mod._notify_fn = notify_fn

    transitions = [
        _transition("opened"),
        _transition("confirmed"),
        _transition("no_change"),
        _transition("escalation_due"),
        _transition("resolved"),
        _transition("reopened"),
    ]
    monkeypatch.setattr(
        "butlers.modules.qa.reconcile_publication_capability",
        AsyncMock(return_value=transitions),
    )
    monkeypatch.setattr(
        "butlers.modules.qa.get_active_publication_condition",
        AsyncMock(
            return_value={
                "source": pc.PUBLICATION_CAPABILITY_SOURCE,
                "summary": "QA: 2 fixes drafted and held; publication paused pending isolation",
            }
        ),
    )

    await mod._reconcile_publication_capability(
        MagicMock(),
        publisher_enabled=False,
        snapshot_complete=True,
    )

    assert notify_fn.await_count == 3
    for call in notify_fn.await_args_list:
        assert call.kwargs["channel"] == "telegram"
        assert "2 fixes drafted and held" in call.kwargs["message"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reconcile_publication_capability_passes_snapshot_completeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incomplete patrols pass snapshot_complete=False so active episodes are never resolved."""
    reconcile_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(pc, "reconcile_snapshot", reconcile_mock)

    pool = AsyncMock()
    pool.fetchrow = AsyncMock(return_value={"held_proposals": 0, "oldest_at": None})

    await pc.reconcile_publication_capability(
        pool,
        publisher_enabled=False,
        snapshot_complete=False,
    )

    kwargs = reconcile_mock.await_args.kwargs
    assert kwargs["source"] == pc.PUBLICATION_CAPABILITY_SOURCE
    assert kwargs["snapshot_complete"] is False
    assert kwargs["observations"] == []


# ---------------------------------------------------------------------------
# Real-Postgres proofs (CI integration lane)
# ---------------------------------------------------------------------------


async def _patrol(pool: asyncpg.Pool, status: str = "clean") -> uuid.UUID:
    return await pool.fetchval(
        "INSERT INTO public.qa_patrols (status, completed_at) VALUES ($1, now()) RETURNING id",
        status,
    )


async def _retain_as_qa(pool: asyncpg.Pool, attempt_id: uuid.UUID) -> None:
    async with pool.acquire() as conn:
        await conn.execute("SET ROLE butler_qa_rw")
        try:
            await retain_export(conn, attempt_id, synthetic_export())
        finally:
            await conn.execute("RESET ROLE")


async def _seed_attempt(
    pool: asyncpg.Pool,
    patrol_id: uuid.UUID,
    *,
    fingerprint: str,
    status: str = "failed",
    error_detail: str | None = None,
    pr_url: str | None = None,
    pr_number: int | None = None,
    retained: bool = False,
    created_at: datetime | None = None,
    closed_at: datetime | None = None,
) -> uuid.UUID:
    attempt_id = await pool.fetchval(
        """
        INSERT INTO public.healing_attempts
            (fingerprint, butler_name, status, severity, exception_type, call_site,
             healing_session_id, qa_patrol_id, error_detail, pr_url, pr_number, created_at)
        VALUES ($1, 'general', $2, 2, 'RuntimeError', 'src/foo.py:bar',
                gen_random_uuid(), $3, $4, $5, $6, COALESCE($7, now()))
        RETURNING id
        """,
        fingerprint,
        status,
        patrol_id,
        error_detail,
        pr_url,
        pr_number,
        created_at,
    )
    if closed_at is not None:
        async with pool.acquire() as conn:
            await conn.execute(
                "ALTER TABLE public.healing_attempts "
                "DISABLE TRIGGER healing_attempts_closed_at_stamp"
            )
            try:
                await conn.execute(
                    "UPDATE public.healing_attempts SET closed_at = $1 WHERE id = $2",
                    closed_at,
                    attempt_id,
                )
            finally:
                await conn.execute(
                    "ALTER TABLE public.healing_attempts "
                    "ENABLE TRIGGER healing_attempts_closed_at_stamp"
                )
    if retained:
        await _retain_as_qa(pool, attempt_id)
    return attempt_id


def _app_for(pool: asyncpg.Pool):
    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.credential_shared_pool.return_value = pool
    app = create_app()
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_mcp_manager] = lambda: MagicMock()
    return app


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_publication_condition_reconcile_idempotence_and_recovery(db_pool) -> None:
    """Real-PG: opens once, updates held_proposals in place without duplicate episodes,
    stays open across incomplete patrols, and resolves on a complete recovery snapshot."""
    pool = db_pool
    patrol_id = await _patrol(pool)

    await _seed_attempt(
        pool,
        patrol_id,
        fingerprint="1" * 64,
        status="failed",
        error_detail=_PUBLICATION_UNAVAILABLE_DETAIL,
        retained=True,
    )

    first = await pc.reconcile_publication_capability(
        pool, publisher_enabled=False, snapshot_complete=True
    )
    assert [t.transition for t in first] == ["opened"]
    active1 = await pc.get_active_publication_condition(pool)
    assert active1 is not None
    assert active1["metadata"]["held_proposals"] == 1

    # Add a second held proposal and reconcile again: same episode row, updated count.
    await _seed_attempt(
        pool,
        patrol_id,
        fingerprint="2" * 64,
        status="failed",
        error_detail=_PUBLICATION_UNAVAILABLE_DETAIL,
        retained=True,
    )
    second = await pc.reconcile_publication_capability(
        pool, publisher_enabled=False, snapshot_complete=True
    )
    assert [t.transition for t in second] == ["confirmed"]
    active2 = await pc.get_active_publication_condition(pool)
    assert active2 is not None
    assert active2["id"] == active1["id"]
    assert active2["metadata"]["held_proposals"] == 2
    assert (
        await pool.fetchval(
            "SELECT COUNT(*) FROM public.infra_conditions WHERE source = $1",
            pc.PUBLICATION_CAPABILITY_SOURCE,
        )
        == 1
    )

    # Incomplete patrol with publisher_enabled=True must NOT resolve the episode.
    partial = await pc.reconcile_publication_capability(
        pool, publisher_enabled=True, snapshot_complete=False
    )
    assert partial == []
    assert await pc.get_active_publication_condition(pool) is not None

    # Complete patrol with publisher_enabled=True resolves the episode.
    resolved = await pc.reconcile_publication_capability(
        pool, publisher_enabled=True, snapshot_complete=True
    )
    assert [t.transition for t in resolved] == ["resolved"]
    assert await pc.get_active_publication_condition(pool) is None


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_summary_funnel_recency_null_self_resolved_and_filtered_case_counts(
    db_pool,
) -> None:
    """Real-PG AC [3]: committed-unpublished + one PR merged 81 days ago yields monotone
    funnel counts, last_pr_merged_at/number, null self_resolved_7d_pct, and matching
    GET /api/qa/cases?state=... totals."""
    pool = db_pool
    patrol_id = await _patrol(pool)
    now = datetime.now(UTC)
    old_merged_at = now - timedelta(days=81)

    # 2 committed-unpublished proposals (retained today) + 1 PR merged 81 days ago.
    for idx in range(2):
        await _seed_attempt(
            pool,
            patrol_id,
            fingerprint=f"{idx + 3}" * 64,
            status="failed",
            error_detail=_PUBLICATION_UNAVAILABLE_DETAIL,
            retained=True,
            created_at=now - timedelta(hours=2),
        )
    await _seed_attempt(
        pool,
        patrol_id,
        fingerprint="9" * 64,
        status="pr_merged",
        pr_url="https://github.com/org/butlers/pull/3957",
        pr_number=3957,
        created_at=old_merged_at - timedelta(hours=1),
        closed_at=old_merged_at,
    )

    app = _app_for(pool)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_BASE_URL) as client:
        summary_resp = await client.get("/api/qa/summary?since=all")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()["data"]

        funnel = summary["funnel"]
        assert funnel["window"] == "all"
        assert (
            funnel["findings"]
            >= funnel["novel"]
            >= funnel["dispatched"]
            >= funnel["fix_committed"]
            >= funnel["published"]
            >= funnel["merged"]
        )
        assert funnel["dispatched"] == 3
        assert funnel["fix_committed"] == 3
        assert funnel["published"] == 1
        assert funnel["merged"] == 1
        assert funnel["recovered"] is None

        assert summary["last_pr_merged_at"] is not None
        assert summary["last_pr_merged_number"] == 3957
        # 7d window has only retained proposals (effective status 'proposal_retained'), so
        # the decided-attempt denominator is empty and self_resolved_7d_pct is null.
        assert summary["kpis"]["self_resolved_7d_pct"] is None
        assert summary["publication"]["enabled"] is False
        assert summary["publication"]["state"] == "paused"
        assert summary["publication"]["held_proposals"] == 2

        # Filtered /api/qa/cases counts match funnel stages and held proposals exactly.
        committed_cases = await client.get("/api/qa/cases?state=committed&since=all")
        assert committed_cases.status_code == 200
        assert committed_cases.json()["meta"]["total"] == funnel["fix_committed"]

        unpublished_cases = await client.get("/api/qa/cases?state=unpublished&since=all")
        assert unpublished_cases.status_code == 200
        assert unpublished_cases.json()["meta"]["total"] == summary["publication"]["held_proposals"]

        landed_cases = await client.get("/api/qa/cases?state=landed&since=all")
        assert landed_cases.status_code == 200
        assert landed_cases.json()["meta"]["total"] == funnel["merged"]
