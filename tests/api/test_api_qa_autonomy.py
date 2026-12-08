"""Contract tests for QA trust-ladder dashboard API routes (/api/qa/summary, /api/qa/autonomy/*)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import httpx
import pytest

from butlers.api.db import DatabaseManager
from butlers.api.deps import get_db
from butlers.api.routers.qa import (
    QaPublicationStatus,
    _get_autonomy_step_up_verifier,
    _get_staffer_info_fn,
)
from butlers.core.qa.autonomy import (
    AutonomyClassRecord,
    AutonomyRung,
    AutonomySuggestionRecord,
    PromotionOutcome,
    StepUpVerificationError,
    make_hmac_step_up_verifier,
    mint_hmac_step_up_nonce,
)
from tests.api.auth_helpers import create_authenticated_domain_app as create_app

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 12, 8, 6, 30, 0, tzinfo=UTC)
_SECRET = "api-test-d13-step-up-secret-key-32b!!"


def _class_rec(
    *,
    class_key: str = "log_scanner:ValueError:butlers.core.qa",
    exception_type: str = "ValueError",
    current_rung: AutonomyRung = AutonomyRung.L2,
    max_rung: AutonomyRung = AutonomyRung.L6,
    version: int = 1,
    breaker_open: bool = False,
    last_demotion_cause: str | None = None,
) -> AutonomyClassRecord:
    return AutonomyClassRecord(
        class_key=class_key,
        source_type="log_scanner",
        exception_type=exception_type,
        call_site_package="butlers.core.qa",
        current_rung=current_rung,
        max_rung=max_rung,
        version=version,
        execution_failure_streak=3 if breaker_open else 0,
        breaker_open=breaker_open,
        breaker_opened_at=_NOW if breaker_open else None,
        breaker_cause="timeout" if breaker_open else None,
        minted_rule_id=None,
        minted_rule_version=None,
        step_up_receipt=None,
        evidence_digest="d" * 64,
        last_demoted_at=_NOW if last_demotion_cause else None,
        last_demotion_cause=last_demotion_cause,
        last_revert_sha=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _mock_db_app(*, verifier: Any = None) -> tuple[Any, MagicMock]:
    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value=None)
    pool.fetchval = AsyncMock(return_value=0)
    pool.fetch = AsyncMock(return_value=[])

    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.credential_shared_pool.return_value = pool

    app = create_app()
    app.dependency_overrides[get_db] = lambda: mock_db

    async def _empty_info() -> dict[str, Any]:
        return {}

    app.dependency_overrides[_get_staffer_info_fn] = lambda: _empty_info
    if verifier is not None:
        app.dependency_overrides[_get_autonomy_step_up_verifier] = lambda: verifier
    return app, pool


async def _call(app: Any, method: str, path: str, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await getattr(client, method)(path, **kwargs)


async def test_summary_never_reports_healthy_while_effective_rung_is_below_target() -> None:
    """bu-ejow5p.15 AC [1]: summary shows class rung + cause, never 'healthy' below target."""
    from tests.api.test_api_qa import _build_summary_app, _make_patrol_row

    app, _ = _build_summary_app(
        last_patrol=_make_patrol_row(status="clean"),
    )
    rec = _class_rec(current_rung=AutonomyRung.L2, last_demotion_cause="pr_closed_without_merge")
    suggestion = AutonomySuggestionRecord(
        id=uuid.uuid4(),
        class_key=rec.class_key,
        from_rung=AutonomyRung.L2,
        to_rung=AutonomyRung.L3,
        status="pending",
        target_version=1,
        evidence_digest="e" * 64,
        step_up_nonce_hash=None,
        decision_outcome=None,
        created_at=_NOW,
        resolved_at=None,
    )

    with (
        patch("butlers.api.routers.qa.active_loop_conditions", new=AsyncMock(return_value=[])),
        patch("butlers.api.routers.qa.list_autonomy_classes", new=AsyncMock(return_value=[rec])),
        patch("butlers.api.routers.qa.count_recent_demoted_classes", new=AsyncMock(return_value=0)),
        patch(
            "butlers.api.routers.qa.list_pending_suggestions",
            new=AsyncMock(return_value=[suggestion]),
        ),
    ):
        resp = await _call(app, "get", "/api/qa/summary")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["staffer_status"] != "healthy"
    assert data["staffer_status"] == "degraded"
    assert data["autonomy"]["status"] in {"capped", "degraded"}
    assert data["autonomy"]["cause"] is not None
    assert len(data["autonomy"]["classes"]) == 1
    cls_entry = data["autonomy"]["classes"][0]
    assert cls_entry["class_key"] == rec.class_key
    assert cls_entry["current_rung"] == int(AutonomyRung.L2)
    assert cls_entry["effective_rung"] == int(AutonomyRung.L2)
    assert cls_entry["cause"] is not None
    assert cls_entry["pending_suggestion_to_rung"] == int(AutonomyRung.L3)

    # Empty autonomy table without loop conditions keeps staffer_status healthy while
    # surfacing autonomy.status='capped' and capability_rung=2 honestly.
    app_empty, _ = _build_summary_app(last_patrol=_make_patrol_row(status="clean"))
    with (
        patch("butlers.api.routers.qa.active_loop_conditions", new=AsyncMock(return_value=[])),
        patch("butlers.api.routers.qa.list_autonomy_classes", new=AsyncMock(return_value=[])),
        patch("butlers.api.routers.qa.count_recent_demoted_classes", new=AsyncMock(return_value=0)),
        patch("butlers.api.routers.qa.list_pending_suggestions", new=AsyncMock(return_value=[])),
    ):
        resp_empty = await _call(app_empty, "get", "/api/qa/summary")
    assert resp_empty.status_code == 200
    empty_data = resp_empty.json()["data"]
    assert empty_data["staffer_status"] == "healthy"
    assert empty_data["autonomy"]["status"] == "capped"
    assert empty_data["autonomy"]["capability_rung"] == int(AutonomyRung.L2)


async def test_autonomy_classes_endpoint_reports_class_rungs_and_causes() -> None:
    app, _ = _mock_db_app()
    rec = _class_rec(current_rung=AutonomyRung.L3, breaker_open=True)

    with (
        patch(
            "butlers.api.routers.qa._build_publication_status",
            new=AsyncMock(return_value=MagicMock(state="active")),
        ),
        patch("butlers.api.routers.qa.list_autonomy_classes", new=AsyncMock(return_value=[rec])),
        patch("butlers.api.routers.qa.count_recent_demoted_classes", new=AsyncMock(return_value=0)),
        patch("butlers.api.routers.qa.list_pending_suggestions", new=AsyncMock(return_value=[])),
    ):
        resp = await _call(app, "get", "/api/qa/autonomy/classes")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["capability_rung"] == 3
    assert body["status"] == "degraded"
    assert body["cause"] == "class_breaker_open:timeout"
    assert body["classes"][0]["breaker_open"] is True
    assert body["classes"][0]["cause"] == "class_breaker_open:timeout"


async def test_summary_db_failure_fails_closed_instead_of_impersonating_healthy() -> None:
    """Non-UndefinedTableError DB failures in autonomy summary never report healthy."""
    from tests.api.test_api_qa import _build_summary_app, _make_patrol_row

    app, _ = _build_summary_app(last_patrol=_make_patrol_row(status="clean"))
    with (
        patch("butlers.api.routers.qa.active_loop_conditions", new=AsyncMock(return_value=[])),
        patch(
            "butlers.api.routers.qa._build_publication_status",
            new=AsyncMock(return_value=QaPublicationStatus(enabled=True, state="active")),
        ),
        patch(
            "butlers.api.routers.qa.list_autonomy_classes",
            new=AsyncMock(side_effect=asyncpg.PostgresError("connection reset")),
        ),
    ):
        resp = await _call(app, "get", "/api/qa/summary")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["staffer_status"] != "healthy"
    assert data["staffer_status"] == "degraded"
    assert data["autonomy"]["status"] == "unknown"
    assert data["autonomy"]["cause"] == "autonomy_store_unavailable"


async def test_promote_endpoint_enforces_step_up_conflicts_and_replay() -> None:
    verifier = make_hmac_step_up_verifier(_SECRET)
    app, _ = _mock_db_app(verifier=verifier)

    # 1. Missing step-up nonce -> HTTP 403.
    resp_missing = await _call(
        app,
        "post",
        "/api/qa/autonomy/promote",
        json={
            "class_key": "log_scanner:ValueError:butlers.core.qa",
            "to_rung": 3,
            "expected_version": 1,
        },
    )
    assert resp_missing.status_code == 403
    assert resp_missing.json()["detail"]["error"] == "step_up_required"

    # 2. Stale version conflict -> HTTP 409.
    with patch(
        "butlers.api.routers.qa.promote_class",
        new=AsyncMock(side_effect=StepUpVerificationError("version_conflict")),
    ):
        resp_conflict = await _call(
            app,
            "post",
            "/api/qa/autonomy/promote",
            json={
                "class_key": "log_scanner:ValueError:butlers.core.qa",
                "to_rung": 3,
                "expected_version": 1,
                "step_up_nonce": "d13.fake.9999999999.0000000000000000",
            },
        )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["detail"]["error"] == "version_conflict"

    # 3. Unknown exception max_rung exceeded -> HTTP 400.
    with patch(
        "butlers.api.routers.qa.promote_class",
        new=AsyncMock(side_effect=StepUpVerificationError("max_rung_exceeded")),
    ):
        resp_cap = await _call(
            app,
            "post",
            "/api/qa/autonomy/promote",
            json={
                "class_key": "log_scanner:unknown:butlers.core.qa",
                "to_rung": 3,
                "expected_version": 1,
                "step_up_nonce": "d13.fake.9999999999.0000000000000000",
            },
        )
    assert resp_cap.status_code == 400
    assert resp_cap.json()["detail"]["error"] == "max_rung_exceeded"

    # 4. Valid promotion & replay -> HTTP 200.
    nonce = mint_hmac_step_up_nonce(
        _SECRET,
        class_key="log_scanner:ValueError:butlers.core.qa",
        to_rung=AutonomyRung.L3,
        expected_version=1,
    )
    with patch(
        "butlers.api.routers.qa.promote_class",
        new=AsyncMock(
            return_value=PromotionOutcome(
                class_key="log_scanner:ValueError:butlers.core.qa",
                previous_rung=AutonomyRung.L2,
                current_rung=AutonomyRung.L3,
                version=2,
                replayed=True,
                evidence_digest="f" * 64,
                step_up_receipt={"issuer": "owner_step_up", "actor": "owner:test"},
            )
        ),
    ) as mock_promote:
        resp_ok = await _call(
            app,
            "post",
            "/api/qa/autonomy/promote",
            json={
                "class_key": "log_scanner:ValueError:butlers.core.qa",
                "to_rung": 3,
                "expected_version": 1,
                "step_up_nonce": nonce,
            },
        )
    assert resp_ok.status_code == 200
    assert mock_promote.await_args is not None
    assert mock_promote.await_args.kwargs["actor"]
    assert resp_ok.json()["data"] == {
        "class_key": "log_scanner:ValueError:butlers.core.qa",
        "previous_rung": 2,
        "current_rung": 3,
        "version": 2,
        "replayed": True,
        "evidence_digest": "f" * 64,
    }


async def test_promote_endpoint_requires_owner_auth_and_live_dashboard_session() -> None:
    """Unauthenticated callers and missing live dashboard sessions are rejected with 403."""
    app, _ = _mock_db_app()

    # 1. Missing authenticated principal -> 403.
    with patch(
        "butlers.api.routers.qa.authenticated_principal",
        side_effect=PermissionError("unauthenticated"),
    ):
        resp_unauth = await _call(
            app,
            "post",
            "/api/qa/autonomy/promote",
            json={
                "class_key": "log_scanner:ValueError:butlers.core.qa",
                "to_rung": 3,
                "expected_version": 1,
            },
        )
    assert resp_unauth.status_code == 403

    # 2. Live path (no injected verifier) without verified_dashboard_session -> 403.
    resp_no_session = await _call(
        app,
        "post",
        "/api/qa/autonomy/promote",
        json={
            "class_key": "log_scanner:ValueError:butlers.core.qa",
            "to_rung": 3,
            "expected_version": 1,
            "step_up_nonce": "body-supplied-nonce-should-never-bypass-live-auth",
        },
    )
    assert resp_no_session.status_code == 403
    assert resp_no_session.json()["detail"]["error"] == "owner_dashboard_session_required"

    # 3. Live path with verified dashboard session ignores body.step_up_nonce and passes actor.
    with (
        patch(
            "butlers.api.routers.qa.verified_dashboard_session",
            MagicMock(get=MagicMock(return_value="a" * 64)),
        ),
        patch(
            "butlers.api.routers.qa.promote_class",
            new=AsyncMock(
                return_value=PromotionOutcome(
                    class_key="log_scanner:ValueError:butlers.core.qa",
                    previous_rung=AutonomyRung.L2,
                    current_rung=AutonomyRung.L3,
                    version=2,
                    replayed=False,
                    evidence_digest="f" * 64,
                    step_up_receipt={"issuer": "dashboard_stepup", "actor": "owner"},
                )
            ),
        ) as mock_live_promote,
    ):
        resp_live = await _call(
            app,
            "post",
            "/api/qa/autonomy/promote",
            json={
                "class_key": "log_scanner:ValueError:butlers.core.qa",
                "to_rung": 3,
                "expected_version": 1,
                "step_up_nonce": "attacker-body-nonce-ignored-on-live-path",
            },
        )

    assert resp_live.status_code == 200
    assert mock_live_promote.await_args is not None
    assert mock_live_promote.await_args.kwargs["step_up_nonce"] is None
    assert mock_live_promote.await_args.kwargs["actor"]
