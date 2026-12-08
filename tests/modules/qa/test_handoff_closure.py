"""Tests for QA-to-fleet handoff loop closure (bu-ejow5p.10 AC [4]).

Covers:
1. Temporary git repo fixture with real commits (bare ``origin`` + clone):
   - ``QA-Handoff: <uuid>`` trailer commit transitions ``offered`` -> ``merged_seen``.
   - Forged / unknown / malformed trailer IDs are ignored without state change or error.
   - ``public.deployments`` ``git_sha='unknown'`` keeps ``merged_seen`` with
     ``closure_cause='deploy_sha_unknown'``; descendant SHA transitions to ``deployed``.
   - ``git revert`` of fix SHA transitions ``merged_seen``/``deployed`` back to ``offered``
     without flip-flopping on subsequent patrols; re-landing advances again to ``merged_seen``.
   - ``clone_refresh_failed=True`` leaves ``offered``/``merged_seen`` frozen with cause.
2. Recovery verdict & regression generation:
   - ``deployed`` + empty idle patrol (0 observed opportunities) stays unverified
     (``closure_cause='no_opportunity'``).
   - ``deployed`` + incomplete patrol coverage stays unverified
     (``closure_cause='incomplete_coverage'``).
   - ``deployed`` + complete patrol with observed opportunity and no recurrence -> ``verified``
     and promotes queued ``pending`` handoffs.
   - Post-deploy recurrence -> ``regressed`` + opens generation ``N + 1`` with ``regression_of``.
3. API ``/api/qa/summary`` handoff funnel:
   - Counts match fixture ``public.qa_handoffs`` states and expose ``"unknown"`` for
     tracker-held stages (``tracker_state``, ``in_progress``, ``pr_open``).
4. Real-Postgres integration tests:
   - Concurrent patrol and ``force_patrol`` produce strictly one transition.
   - End-to-end Postgres lifecycle (admission -> git trailer -> deployment -> recovery -> promotion).
   - ``core_398`` multi-schema upgrade and downgrade safety.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, text

from alembic import command
from butlers.api.db import DatabaseManager
from butlers.api.deps import get_db
from butlers.api.routers.qa import _get_staffer_info_fn
from butlers.api.routers.qa import router as qa_router
from butlers.core.git_env import isolated_git_env
from butlers.core.qa.handoff import HandoffAdmissionConfig, admit_finding, compute_incident_key
from butlers.core.qa.handoff_closure import PatrolObservation, run_handoff_closure
from butlers.core.qa.models import QaFinding
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migration_db, migration_db_name

_NOW = datetime(2026, 12, 8, 5, 0, 0, tzinfo=UTC)


def _fp(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _finding(
    *,
    fp: str | None = None,
    source_butler: str = "chronicler",
    exception_type: str = "ValueError",
    call_site: str = "roster/chronicler/tools/sync.py:sync_batch",
    source_type: str = "log_scanner",
    severity: int = 1,
    occurrence_count: int = 3,
    first_seen: datetime | None = None,
    last_seen: datetime | None = None,
) -> QaFinding:
    fs = first_seen or (_NOW - timedelta(minutes=10))
    ls = last_seen or _NOW
    return QaFinding(
        fingerprint=fp or _fp(f"{source_butler}:{exception_type}:{call_site}"),
        source_type=source_type,
        source_butler=source_butler,
        severity=severity,
        exception_type=exception_type,
        event_summary="Synthetic defect summary",
        call_site=call_site,
        occurrence_count=occurrence_count,
        first_seen=fs,
        last_seen=ls,
        timestamp=ls,
    )


class _GitRepoFixture:
    """Real temporary git repository with bare ``origin`` remote and local clone."""

    def __init__(self, tmp_path: Path) -> None:
        self.origin = tmp_path / "origin.git"
        self.work = tmp_path / "work"
        self.clone = tmp_path / "qa-clone"
        self._git(tmp_path, "init", "--bare", "--initial-branch=main", str(self.origin))
        self._git(tmp_path, "clone", str(self.origin), str(self.work))
        self._git(self.work, "config", "user.name", "QA Test")
        self._git(self.work, "config", "user.email", "qa-test@example.invalid")
        self._git(self.work, "checkout", "-B", "main")
        self.base_sha = self.commit("seed.txt", "seed\n", "chore: seed repo")
        self.push()
        self._git(tmp_path, "clone", "--branch", "main", str(self.origin), str(self.clone))

    @staticmethod
    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
            env=isolated_git_env(),
        )
        return proc.stdout.strip()

    def commit(self, filename: str, content: str, message: str) -> str:
        (self.work / filename).write_text(content, encoding="utf-8")
        self._git(self.work, "add", filename)
        self._git(self.work, "commit", "-m", message)
        return self._git(self.work, "rev-parse", "HEAD")

    def revert(self, sha: str, *, extra_body: str = "") -> str:
        self._git(self.work, "revert", "--no-edit", sha)
        if extra_body:
            msg = self._git(self.work, "log", "-1", "--format=%B")
            self._git(self.work, "commit", "--amend", "-m", f"{msg}\n\n{extra_body}")
        return self._git(self.work, "rev-parse", "HEAD")

    def push(self) -> None:
        self._git(self.work, "push", "-u", "origin", "main")

    def sync_clone(self) -> None:
        self._git(self.clone, "fetch", "origin", "main")
        self._git(self.clone, "reset", "--hard", "origin/main")


class _InMemoryClosureDB:
    """Minimal in-memory SQL double implementing ``handoff_closure.py`` queries for unit tests."""

    def __init__(self) -> None:
        self.handoffs: dict[uuid.UUID, dict[str, Any]] = {}
        self.deployments: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    def seed_handoff(
        self,
        *,
        handoff_id: uuid.UUID | None = None,
        state: str = "offered",
        source_butler: str = "chronicler",
        exception_type: str = "ValueError",
        call_site: str = "roster/chronicler/tools/sync.py:sync_batch",
        source_types: list[str] | None = None,
        generation: int = 1,
        created_at: datetime | None = None,
        deployed_at: datetime | None = None,
    ) -> dict[str, Any]:
        hid = handoff_id or uuid.uuid4()
        ts = created_at or (_NOW - timedelta(hours=1))
        row: dict[str, Any] = {
            "id": hid,
            "incident_key": compute_incident_key(source_butler, exception_type, call_site),
            "source_butler": source_butler,
            "exception_type": exception_type,
            "call_site": call_site,
            "fingerprints": [_fp(str(hid))],
            "source_types": list(source_types or ["log_scanner"]),
            "severity_min": 1,
            "occurrence_total": 5,
            "patrols_seen": 2,
            "first_seen": ts,
            "last_seen": ts,
            "state": state,
            "generation": generation,
            "regression_of": None,
            "dossier_case_id": None,
            "healing_attempt_id": None,
            "dismissed_until": None,
            "offered_at": ts if state != "pending" else None,
            "fix_commit_sha": None,
            "merged_seen_at": None,
            "deployment_id": None,
            "deployed_sha": None,
            "deployed_at": deployed_at,
            "verified_at": None,
            "closure_cause": None,
            "created_at": ts,
            "updated_at": ts,
        }
        self.handoffs[hid] = row
        return row

    def record_deploy(
        self, git_sha: str, *, result: str = "success", started_at: datetime | None = None
    ) -> dict[str, Any]:
        ts = started_at or _NOW
        row = {
            "id": uuid.uuid4(),
            "git_sha": git_sha,
            "started_at": ts,
            "finished_at": ts,
            "result": result,
        }
        self.deployments.append(row)
        return row

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        async with self._lock:
            yield self

    async def execute(self, sql: str, *args: Any) -> str:
        norm = " ".join(sql.split())
        if "pg_advisory_xact_lock" in norm:
            return "SELECT 1"
        if "SET closure_cause = $4" in norm:
            hid, state, gen, cause = args
            row = self.handoffs.get(hid)
            if row and row["state"] == state and row["generation"] == gen:
                row["closure_cause"] = cause
                row["updated_at"] = datetime.now(UTC)
            return "UPDATE 1"
        if "SET closure_cause = NULL" in norm and "closure_cause = ANY($4::text[])" in norm:
            hid, state, gen, causes = args
            row = self.handoffs.get(hid)
            if (
                row
                and row["state"] == state
                and row["generation"] == gen
                and row["closure_cause"] in set(causes)
            ):
                row["closure_cause"] = None
                row["updated_at"] = datetime.now(UTC)
            return "UPDATE 1"
        raise AssertionError(f"Unhandled execute SQL: {norm}")

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        norm = " ".join(sql.split())
        if "WHERE state IN ('offered', 'merged_seen', 'deployed')" in norm:
            return [
                dict(r)
                for r in sorted(
                    self.handoffs.values(), key=lambda x: (x["created_at"], str(x["id"]))
                )
                if r["state"] in {"offered", "merged_seen", "deployed"}
            ]
        if "SELECT id FROM public.qa_handoffs WHERE id = ANY($1::uuid[])" in norm:
            wanted = set(args[0])
            return [{"id": hid} for hid in self.handoffs if hid in wanted]
        if "WHERE state = 'pending'" in norm:
            return [
                dict(r)
                for r in sorted(
                    self.handoffs.values(),
                    key=lambda x: (x["severity_min"], -x["occurrence_total"], x["first_seen"]),
                )
                if r["state"] == "pending"
            ]
        raise AssertionError(f"Unhandled fetch SQL: {norm}")

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        norm = " ".join(sql.split())
        if "FROM public.deployments" in norm:
            ok = [d for d in self.deployments if d["result"] == "success"]
            if not ok:
                return None
            return dict(sorted(ok, key=lambda d: (d["started_at"], str(d["id"])), reverse=True)[0])
        if "SET state = 'merged_seen'" in norm:
            hid, gen, sha = args
            row = self.handoffs.get(hid)
            if row and row["state"] == "offered" and row["generation"] == gen:
                row.update(
                    state="merged_seen",
                    fix_commit_sha=sha,
                    merged_seen_at=datetime.now(UTC),
                    closure_cause=None,
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        if "closure_cause = 'reverted'" in norm:
            hid, state, gen = args
            row = self.handoffs.get(hid)
            if row and row["state"] == state and row["generation"] == gen:
                row.update(
                    state="offered",
                    fix_commit_sha=None,
                    merged_seen_at=None,
                    deployment_id=None,
                    deployed_sha=None,
                    deployed_at=None,
                    closure_cause="reverted",
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        if "SET state = 'deployed'" in norm:
            hid, gen, deploy_id, deploy_sha, deploy_ts, fix_sha = args
            row = self.handoffs.get(hid)
            if (
                row
                and row["state"] == "merged_seen"
                and row["generation"] == gen
                and row["fix_commit_sha"] == fix_sha
            ):
                row.update(
                    state="deployed",
                    deployment_id=deploy_id,
                    deployed_sha=deploy_sha,
                    deployed_at=deploy_ts,
                    closure_cause=None,
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        if "SET state = 'verified'" in norm:
            hid, gen = args
            row = self.handoffs.get(hid)
            if row and row["state"] == "deployed" and row["generation"] == gen:
                row.update(
                    state="verified",
                    verified_at=datetime.now(UTC),
                    closure_cause=None,
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        if "SET state = 'regressed'" in norm:
            hid, gen = args
            row = self.handoffs.get(hid)
            if row and row["state"] == "deployed" and row["generation"] == gen:
                row.update(
                    state="regressed",
                    closure_cause="recurred_after_deploy",
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        if "AS open_count" in norm:
            butler = args[0]
            open_states = {"offered", "merged_seen", "deployed"}
            return {
                "open_count": sum(1 for r in self.handoffs.values() if r["state"] in open_states),
                "new_today_count": sum(
                    1
                    for r in self.handoffs.values()
                    if r["state"] in open_states | {"verified", "regressed"}
                    and r["offered_at"] is not None
                ),
                "butler_open_count": sum(
                    1
                    for r in self.handoffs.values()
                    if r["source_butler"] == butler and r["state"] in open_states
                ),
            }
        if "INSERT INTO public.qa_handoffs" in norm:
            (
                ikey,
                butler,
                exc_type,
                call_site,
                fps,
                srcs,
                sev,
                occ,
                first_s,
                last_s,
                state,
                gen,
                reg_of,
                dossier_id,
                attempt_id,
            ) = args
            if any(
                r["incident_key"] == ikey
                and r["state"] in {"pending", "offered", "merged_seen", "deployed"}
                for r in self.handoffs.values()
            ):
                return None
            new_id = uuid.uuid4()
            now = datetime.now(UTC)
            new_row = {
                "id": new_id,
                "incident_key": ikey,
                "source_butler": butler,
                "exception_type": exc_type,
                "call_site": call_site,
                "fingerprints": list(fps),
                "source_types": list(srcs),
                "severity_min": sev,
                "occurrence_total": occ,
                "patrols_seen": 1,
                "first_seen": first_s,
                "last_seen": last_s,
                "state": state,
                "generation": gen,
                "regression_of": reg_of,
                "dossier_case_id": dossier_id,
                "healing_attempt_id": attempt_id,
                "dismissed_until": None,
                "offered_at": now if state == "offered" else None,
                "fix_commit_sha": None,
                "merged_seen_at": None,
                "deployment_id": None,
                "deployed_sha": None,
                "deployed_at": None,
                "verified_at": None,
                "closure_cause": None,
                "created_at": now,
                "updated_at": now,
            }
            self.handoffs[new_id] = new_row
            return dict(new_row)
        if "SET state = 'offered', offered_at = COALESCE(offered_at, now())" in norm:
            hid = args[0]
            row = self.handoffs.get(hid)
            if row and row["state"] == "pending":
                row.update(
                    state="offered",
                    offered_at=row["offered_at"] or datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
                return dict(row)
            return None
        raise AssertionError(f"Unhandled fetchrow SQL: {norm}")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_git_trailer_land_deploy_ancestry_revert_and_forged_id_ignored(
    tmp_path: Path,
) -> None:
    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    handoff = db.seed_handoff(state="offered")
    hid: uuid.UUID = handoff["id"]
    forged_uuid = uuid.uuid4()

    # 1. Forged unknown UUID and malformed trailer are ignored with zero state change.
    repo.commit(
        "forged.py",
        "x = 1\n",
        f"chore: forged trailers\n\nQA-Handoff: {forged_uuid}\nQA-Handoff: not-a-uuid\n",
    )
    repo.push()
    repo.sync_clone()

    res0 = await run_handoff_closure(db, repo_root=repo.clone)
    assert res0.transition_count == 0
    assert str(forged_uuid) in res0.ignored_forged_ids
    assert "not-a-uuid" in res0.ignored_forged_ids
    assert db.handoffs[hid]["state"] == "offered"

    # 2. Clone refresh failure leaves offered handoff untouched with cause recorded,
    #    and a subsequent clean git scan clears the stale transient cause.
    res_fail = await run_handoff_closure(db, repo_root=repo.clone, clone_refresh_failed=True)
    assert res_fail.skipped_reason == "clone_refresh_failed"
    assert db.handoffs[hid]["state"] == "offered"
    assert db.handoffs[hid]["closure_cause"] == "clone_refresh_failed"

    res_recover_git = await run_handoff_closure(db, repo_root=repo.clone)
    assert res_recover_git.transition_count == 0
    assert db.handoffs[hid]["state"] == "offered"
    assert db.handoffs[hid]["closure_cause"] is None

    # 3. Real trailer commit advances offered -> merged_seen with fix_commit_sha.
    fix_sha = repo.commit(
        "fix.py",
        "def sync_batch(): return True\n",
        f"fix(chronicler): guard empty batch\n\nQA-Handoff: {hid}\n",
    )
    repo.push()
    repo.sync_clone()

    res1 = await run_handoff_closure(db, repo_root=repo.clone)
    assert len(res1.merged_seen) == 1
    assert db.handoffs[hid]["state"] == "merged_seen"
    assert db.handoffs[hid]["fix_commit_sha"] == fix_sha
    assert db.handoffs[hid]["closure_cause"] is None

    # 4. Deployment with git_sha='unknown' holds merged_seen with cause='deploy_sha_unknown',
    #    and a valid pre-fix deployment SHA clears the stale transient cause while staying merged_seen.
    db.record_deploy("unknown", started_at=_NOW + timedelta(minutes=1))
    res_unk = await run_handoff_closure(db, repo_root=repo.clone)
    assert res_unk.deployed == []
    assert db.handoffs[hid]["state"] == "merged_seen"
    assert db.handoffs[hid]["closure_cause"] == "deploy_sha_unknown"

    db.record_deploy(repo.base_sha, started_at=_NOW + timedelta(minutes=2))
    res_pre = await run_handoff_closure(db, repo_root=repo.clone)
    assert res_pre.deployed == []
    assert db.handoffs[hid]["state"] == "merged_seen"
    assert db.handoffs[hid]["closure_cause"] is None

    # 5. Deployment of a descendant SHA advances merged_seen -> deployed with deployment_id.
    deploy_sha = repo.commit("bump.txt", "release 2\n", "chore: release bump")
    repo.push()
    repo.sync_clone()
    dep = db.record_deploy(deploy_sha, started_at=_NOW + timedelta(minutes=5))

    res2 = await run_handoff_closure(db, repo_root=repo.clone)
    assert len(res2.deployed) == 1
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["deployment_id"] == dep["id"]
    assert db.handoffs[hid]["deployed_sha"] == deploy_sha
    assert db.handoffs[hid]["closure_cause"] is None

    # 6. Real git revert returns deployed -> offered and does not flip-flop on re-scan.
    repo.revert(fix_sha)
    repo.push()
    repo.sync_clone()

    res3 = await run_handoff_closure(db, repo_root=repo.clone)
    assert len(res3.reverted) == 1
    assert db.handoffs[hid]["state"] == "offered"
    assert db.handoffs[hid]["fix_commit_sha"] is None
    assert db.handoffs[hid]["deployment_id"] is None
    assert db.handoffs[hid]["closure_cause"] == "reverted"

    res3_repeat = await run_handoff_closure(db, repo_root=repo.clone)
    assert res3_repeat.transition_count == 0
    assert db.handoffs[hid]["state"] == "offered"

    # 7. Re-landing the fix advances offered -> merged_seen with the new fix SHA.
    reland_sha = repo.commit(
        "fix.py",
        "def sync_batch(): return 'fixed'\n",
        f"fix(chronicler): re-land batch guard\n\nQA-Handoff-Id: {hid}\n",
    )
    repo.push()
    repo.sync_clone()

    res4 = await run_handoff_closure(db, repo_root=repo.clone)
    assert len(res4.merged_seen) == 1
    assert db.handoffs[hid]["state"] == "merged_seen"
    assert db.handoffs[hid]["fix_commit_sha"] == reland_sha


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recovery_verdict_requires_complete_patrol_with_observed_opportunity(
    tmp_path: Path,
) -> None:
    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    deployed_at = _NOW - timedelta(minutes=20)
    handoff = db.seed_handoff(
        state="deployed",
        source_butler="chronicler",
        source_types=["log_scanner"],
        deployed_at=deployed_at,
    )
    pending = db.seed_handoff(
        state="pending",
        source_butler="finance",
        call_site="roster/finance/tools/sync.py:sync_bills",
    )
    hid = handoff["id"]

    # 1. Empty idle patrol (0 observed opportunities) leaves deployed unverified.
    idle_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner", "session_records"}),
        observed_findings=(),
        observed_opportunities_by_butler={},
    )
    res_idle = await run_handoff_closure(db, repo_root=repo.clone, observation=idle_obs)
    assert res_idle.verified == []
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["closure_cause"] == "no_opportunity"

    # 2. Incomplete patrol (missing required source or error) leaves deployed unverified.
    incomplete_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=False,
        sources_polled=frozenset({"session_records"}),
        observed_findings=(),
        observed_opportunities_by_butler={"chronicler": 5},
    )
    res_inc = await run_handoff_closure(db, repo_root=repo.clone, observation=incomplete_obs)
    assert res_inc.verified == []
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["closure_cause"] == "incomplete_coverage"

    # 3. Complete patrol with observed opportunity and no match -> verified + promotes pending.
    complete_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner", "session_records"}),
        observed_findings=(),
        observed_opportunities_by_butler={"chronicler": 4},
    )
    res_ok = await run_handoff_closure(db, repo_root=repo.clone, observation=complete_obs)
    assert len(res_ok.verified) == 1
    assert db.handoffs[hid]["state"] == "verified"
    assert db.handoffs[hid]["verified_at"] is not None
    assert db.handoffs[hid]["closure_cause"] is None
    assert len(res_ok.promoted_pending) == 1
    assert db.handoffs[pending["id"]]["state"] == "offered"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_post_deploy_recurrence_marks_regressed_and_opens_next_generation(
    tmp_path: Path,
) -> None:
    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    deployed_at = _NOW - timedelta(minutes=15)
    handoff = db.seed_handoff(state="deployed", generation=1, deployed_at=deployed_at)
    hid = handoff["id"]

    # Stale finding predating deployed_at must NOT trigger regression.
    stale_finding = _finding(
        first_seen=deployed_at - timedelta(minutes=5),
        last_seen=deployed_at - timedelta(minutes=1),
    )
    stale_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=[stale_finding],
        observed_opportunities_by_butler={},
    )
    res_stale = await run_handoff_closure(db, repo_root=repo.clone, observation=stale_obs)
    assert res_stale.regressed == []
    assert db.handoffs[hid]["state"] == "deployed"

    # Post-deploy finding matching incident_key transitions gen 1 -> regressed and opens gen 2.
    post_deploy_finding = _finding(
        fp=_fp("post-deploy-fp"),
        first_seen=deployed_at + timedelta(minutes=2),
        last_seen=deployed_at + timedelta(minutes=5),
    )
    reg_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=[post_deploy_finding],
        observed_opportunities_by_butler={"chronicler": 2},
    )
    res_reg = await run_handoff_closure(db, repo_root=repo.clone, observation=reg_obs)
    assert len(res_reg.regressed) == 1
    assert db.handoffs[hid]["state"] == "regressed"
    assert db.handoffs[hid]["closure_cause"] == "recurred_after_deploy"
    assert len(res_reg.regression_handoffs) == 1
    gen2 = res_reg.regression_handoffs[0]
    assert gen2["state"] == "offered"
    assert gen2["generation"] == 2
    assert gen2["regression_of"] == hid
    assert gen2["incident_key"] == handoff["incident_key"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_api_qa_summary_handoff_funnel_matches_fixture_and_exposes_unknown() -> None:
    from unittest.mock import AsyncMock, MagicMock

    class _Row(dict):
        pass

    fixture_counts = {
        "admitted": 12,
        "pending": 2,
        "offered": 3,
        "merged_seen": 1,
        "deployed": 2,
        "verified": 3,
        "regressed": 1,
        "dismissed": 0,
        "expired": 0,
    }
    mock_pool = AsyncMock()
    mock_pool.fetchrow = AsyncMock(
        side_effect=[
            None,  # last_patrol
            _Row(
                patrols_completed=1,
                total_findings=0,
                novel_findings=0,
                dispatched_investigations=0,
            ),
            _Row(
                prs_landed_24h=0,
                mttr_24h_seconds=None,
                self_resolved_7d_pct=None,
                active_cases_now=0,
                failed_24h=0,
                failed_gated_24h=0,
                failed_crashed_24h=0,
                prs_landed_prior_24h=0,
                mttr_prior_24h_seconds=None,
                self_resolved_prior_7d_pct=None,
                failed_prior_24h=0,
            ),
            _Row(awaiting_ci=0, escalated_open_cases=0),
            _Row(
                total_patrols=1,
                total_findings=0,
                novel_findings=0,
                dispatched_investigations=0,
            ),
            _Row(
                prs_merged=0,
                prs_failed=0,
                total_dispatched=0,
                last_pr_opened_at=None,
                last_pr_merged_at=None,
                last_pr_merged_number=None,
                held_proposals=0,
                held_oldest_at=None,
            ),
            _Row(resets_today=0, last_reset_at=None, last_reset_by=None, last_reset_reason=None),
            None,  # publication_condition
            _Row(findings=0, novel=0, dispatched=0, fix_committed=0, published=0, merged=0),
            _Row(fixture_counts),  # handoff_funnel
        ]
    )
    mock_pool.fetchval = AsyncMock(return_value=0)
    mock_pool.fetch = AsyncMock(side_effect=[[], [], []])

    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.credential_shared_pool.return_value = mock_pool

    app = FastAPI()
    app.include_router(qa_router)
    app.dependency_overrides[get_db] = lambda: mock_db

    async def _empty_staffer_info() -> dict[str, Any]:
        return {}

    app.dependency_overrides[_get_staffer_info_fn] = lambda: _empty_staffer_info

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/qa/summary")
        assert resp.status_code == 200
        hf = resp.json()["data"]["handoff_funnel"]
        assert hf == {
            "admitted": 12,
            "pending": 2,
            "offered": 3,
            "tracker_state": "unknown",
            "in_progress": "unknown",
            "pr_open": "unknown",
            "merged_seen": 1,
            "deployed": 2,
            "verified": 3,
            "regressed": 1,
            "dismissed": 0,
            "expired": 0,
        }

    # Missing table / Postgres error must return None (never mask as all-zero) and log PostgresError.
    from butlers.api.routers.qa import _fetch_handoff_funnel

    undef_pool = AsyncMock()
    undef_pool.fetchrow = AsyncMock(
        side_effect=asyncpg.UndefinedTableError('relation "public.qa_handoffs" does not exist')
    )
    assert await _fetch_handoff_funnel(undef_pool) is None

    err_pool = AsyncMock()
    err_pool.fetchrow = AsyncMock(side_effect=asyncpg.PostgresConnectionError("db down"))
    assert await _fetch_handoff_funnel(err_pool) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_pre_deploy_log_activity_does_not_verify_deployed_handoff(tmp_path: Path) -> None:
    import json

    from butlers.core.qa.sources.log_scanner import LogScannerSource

    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    now = datetime.now(UTC)
    deployed_at = now - timedelta(minutes=2)
    handoff = db.seed_handoff(
        state="deployed",
        source_butler="chronicler",
        source_types=["log_scanner"],
        deployed_at=deployed_at,
    )
    hid = handoff["id"]

    # Log file name differs from JSON entry's `butler` field; timestamp is BEFORE deployed_at.
    log_root = tmp_path / "logs"
    butlers_dir = log_root / "butlers"
    butlers_dir.mkdir(parents=True)
    log_file = butlers_dir / "shared.log"
    pre_deploy_ts = (deployed_at - timedelta(minutes=3)).isoformat()
    log_file.write_text(
        json.dumps(
            {
                "timestamp": pre_deploy_ts,
                "level": "info",
                "butler": "chronicler",
                "event": "pre-deploy heartbeat",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    scanner = LogScannerSource(log_root=log_root, repo_root=repo.clone)
    findings = await scanner.discover(lookback_minutes=15)
    assert findings == []
    # Keyed by entry.butler_name ("chronicler"), NOT filename stem ("shared").
    assert scanner.last_observed_activity_by_butler == {"chronicler": 1}
    assert "shared" not in scanner.last_observed_activity_by_butler
    assert scanner.last_observed_latest_ts_by_butler["chronicler"] < deployed_at

    pre_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=now,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=findings,
        observed_opportunities_by_butler=scanner.last_observed_activity_by_butler,
        observed_latest_activity_at_by_butler=scanner.last_observed_latest_ts_by_butler,
        patrol_window_start=now - timedelta(minutes=15),
    )
    res_pre = await run_handoff_closure(db, repo_root=repo.clone, observation=pre_obs)
    assert res_pre.verified == []
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["closure_cause"] == "no_opportunity"

    # Append a post-deploy log line (>= deployed_at) -> now verifies cleanly.
    post_deploy_ts = (deployed_at + timedelta(minutes=1)).isoformat()
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "timestamp": post_deploy_ts,
                    "level": "info",
                    "butler": "chronicler",
                    "event": "post-deploy heartbeat",
                }
            )
            + "\n"
        )
    findings2 = await scanner.discover(lookback_minutes=15)
    post_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=now,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=findings2,
        observed_opportunities_by_butler=scanner.last_observed_activity_by_butler,
        observed_latest_activity_at_by_butler=scanner.last_observed_latest_ts_by_butler,
        patrol_window_start=now - timedelta(minutes=15),
    )
    res_post = await run_handoff_closure(db, repo_root=repo.clone, observation=post_obs)
    assert len(res_post.verified) == 1
    assert db.handoffs[hid]["state"] == "verified"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shallow_clone_refresh_unshallows_for_trailer_and_ancestry(tmp_path: Path) -> None:
    from butlers.core.qa.repo_clone import ManagedRepoClone

    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    handoff = db.seed_handoff(state="offered")
    hid = handoff["id"]

    # Land fix commit, then push 2 more commits on top so fix_sha is 2 commits behind origin/main.
    fix_sha = repo.commit(
        "fix.py",
        "def sync_batch(): return True\n",
        f"fix(chronicler): shallow history test\n\nQA-Handoff: {hid}\n",
    )
    repo.commit("follow1.txt", "1\n", "chore: follow up 1")
    deploy_sha = repo.commit("follow2.txt", "2\n", "chore: follow up 2")
    repo.push()

    # Create a real --depth 1 shallow clone (file:// forces git's upload-pack shallow protocol,
    # matching ManagedRepoClone's HTTPS clone behavior).
    origin_url = f"file://{repo.origin}"
    shallow_dir = tmp_path / "shallow-qa-clone"
    _GitRepoFixture._git(
        tmp_path,
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--branch",
        "main",
        origin_url,
        str(shallow_dir),
    )
    assert (shallow_dir / ".git" / "shallow").is_file()

    # Refresh via ManagedRepoClone -> must unshallow so trailer + merge-base ancestry both succeed.
    from unittest.mock import AsyncMock, MagicMock

    pool = MagicMock()
    pool.fetchrow = AsyncMock(return_value={"repo_url": origin_url})
    pool.execute = AsyncMock(return_value=None)
    managed = ManagedRepoClone(pool=pool, clone_dir=shallow_dir)
    await managed.refresh()
    assert managed.last_refresh_failed is False
    assert not (shallow_dir / ".git" / "shallow").exists()

    db.record_deploy(deploy_sha, started_at=_NOW + timedelta(minutes=5))
    res = await run_handoff_closure(db, repo_root=shallow_dir)
    assert len(res.merged_seen) == 1
    assert len(res.deployed) == 1
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["fix_commit_sha"] == fix_sha
    assert db.handoffs[hid]["deployed_sha"] == deploy_sha


@pytest.mark.unit
@pytest.mark.asyncio
async def test_truncated_log_scanner_prevents_verification(tmp_path: Path) -> None:
    import json

    from butlers.core.qa.sources.log_scanner import LogScannerSource
    from butlers.modules.qa import QaConfig, QaModule

    repo = _GitRepoFixture(tmp_path)
    db = _InMemoryClosureDB()
    now = datetime.now(UTC)
    deployed_at = now - timedelta(minutes=5)
    handoff = db.seed_handoff(
        state="deployed",
        source_butler="chronicler",
        source_types=["log_scanner"],
        deployed_at=deployed_at,
    )
    hid = handoff["id"]

    log_root = tmp_path / "logs"
    butlers_dir = log_root / "butlers"
    butlers_dir.mkdir(parents=True)
    log_file = butlers_dir / "chronicler.log"
    ts = (deployed_at + timedelta(minutes=1)).isoformat()
    lines = [
        json.dumps({"timestamp": ts, "level": "info", "butler": "chronicler", "event": f"line {i}"})
        for i in range(3)
    ]
    log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Cap at 1 line so the scan truncates before reading all entries.
    scanner = LogScannerSource(log_root=log_root, repo_root=repo.clone, max_total_lines=1)
    findings = await scanner.discover(lookback_minutes=15)
    assert scanner.last_scan_truncated is True

    mod = QaModule()
    mod._config = QaConfig(log_lookback_minutes=15)
    mod._repo_root = repo.clone
    mod._sources = [scanner]
    res = await mod._run_handoff_closure_phase(
        db,
        patrol_id=uuid.uuid4(),
        patrol_started_at=now,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=findings,
        clone_refresh_failed=False,
    )
    assert res is not None
    assert res.verified == []
    assert db.handoffs[hid]["state"] == "deployed"
    assert db.handoffs[hid]["closure_cause"] == "incomplete_coverage"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_git_subprocess_timeout_returns_124_and_kills_proc(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, patch

    from butlers.core.qa import handoff_git

    killed = False

    class _HangingProc:
        returncode = None

        async def communicate(self):
            if not killed:
                await asyncio.sleep(5.0)
            return b"", b""

        def kill(self):
            nonlocal killed
            killed = True

    with patch(
        "butlers.core.qa.handoff_git.asyncio.create_subprocess_exec",
        new=AsyncMock(return_value=_HangingProc()),
    ):
        rc, stdout, stderr = await handoff_git._run_git(tmp_path, "status", timeout_s=0.05)

    assert killed is True
    assert rc == 124
    assert stdout == ""
    assert "timed out" in stderr


# ---------------------------------------------------------------------------
# Real-Postgres integration tests (AC [4])
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_patrol_and_force_patrol_produce_exactly_one_transition(
    db_pool: asyncpg.Pool,
    tmp_path: Path,
) -> None:
    repo = _GitRepoFixture(tmp_path)
    admitted = await admit_finding(db_pool, _finding(fp=_fp("conc-pg-1")), patrols_seen=2)
    assert admitted.outcome == "offered" and admitted.handoff is not None
    hid = admitted.handoff["id"]

    fix_sha = repo.commit(
        "fix.py",
        "def sync_batch(): return 'ok'\n",
        f"fix(chronicler): fix concurrent handoff\n\nQA-Handoff: {hid}\n",
    )
    repo.push()
    repo.sync_clone()

    # Concurrent patrol + force_patrol racing on offered -> merged_seen produce 1 transition total.
    patrol_res, force_res = await asyncio.gather(
        run_handoff_closure(db_pool, repo_root=repo.clone),
        run_handoff_closure(db_pool, repo_root=repo.clone),
    )
    assert len(patrol_res.merged_seen) + len(force_res.merged_seen) == 1
    assert patrol_res.transition_count + force_res.transition_count == 1
    row = await db_pool.fetchrow(
        "SELECT state, fix_commit_sha FROM public.qa_handoffs WHERE id = $1", hid
    )
    assert row is not None
    assert row["state"] == "merged_seen"
    assert row["fix_commit_sha"] == fix_sha

    # Advance to deployed, then race patrol + force_patrol on post-deploy recurrence.
    deploy_sha = repo.commit("deploy.txt", "v2\n", "chore: deploy marker")
    repo.push()
    repo.sync_clone()
    await db_pool.execute(
        "INSERT INTO public.deployments (git_sha, result, started_at, finished_at) "
        "VALUES ($1, 'success', $2, $2)",
        deploy_sha,
        _NOW - timedelta(minutes=10),
    )
    dep_res = await run_handoff_closure(db_pool, repo_root=repo.clone)
    assert len(dep_res.deployed) == 1

    reg_obs = PatrolObservation(
        patrol_id=uuid.uuid4(),
        patrol_started_at=_NOW,
        discovery_complete=True,
        sources_polled=frozenset({"log_scanner"}),
        observed_findings=[_finding(fp=_fp("conc-pg-recur"), first_seen=_NOW, last_seen=_NOW)],
        observed_opportunities_by_butler={"chronicler": 2},
    )
    r1, r2 = await asyncio.gather(
        run_handoff_closure(db_pool, repo_root=repo.clone, observation=reg_obs),
        run_handoff_closure(db_pool, repo_root=repo.clone, observation=reg_obs),
    )
    assert len(r1.regressed) + len(r2.regressed) == 1
    assert len(r1.regression_handoffs) + len(r2.regression_handoffs) == 1
    all_rows = await db_pool.fetch(
        "SELECT id, state, generation, regression_of FROM public.qa_handoffs "
        "WHERE incident_key = $1 ORDER BY generation ASC",
        admitted.handoff["incident_key"],
    )
    assert len(all_rows) == 2
    assert all_rows[0]["state"] == "regressed" and all_rows[0]["generation"] == 1
    assert all_rows[1]["state"] == "offered" and all_rows[1]["generation"] == 2
    assert all_rows[1]["regression_of"] == hid


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_end_to_end_real_postgres_handoff_closure_lifecycle(
    db_pool: asyncpg.Pool,
    tmp_path: Path,
) -> None:
    repo = _GitRepoFixture(tmp_path)
    cfg = HandoffAdmissionConfig(max_open=1, max_new_per_day=5, max_per_butler=2)
    h1 = await admit_finding(db_pool, _finding(fp=_fp("e2e-1")), patrols_seen=2, config=cfg)
    h2 = await admit_finding(
        db_pool,
        _finding(
            fp=_fp("e2e-2"),
            source_butler="finance",
            call_site="roster/finance/tools/sync.py:sync_bills",
        ),
        patrols_seen=2,
        config=cfg,
    )
    assert h1.outcome == "offered" and h1.handoff is not None
    assert h2.outcome == "pending" and h2.handoff is not None
    hid1 = h1.handoff["id"]
    hid2 = h2.handoff["id"]

    # Land fix commit + unknown deploy -> stays merged_seen with deploy_sha_unknown.
    fix_sha = repo.commit(
        "sync.py",
        "def sync_batch(): return 42\n",
        f"fix(chronicler): handle edge case\n\nQA-Handoff: {hid1}\n",
    )
    repo.push()
    repo.sync_clone()
    await db_pool.execute(
        "INSERT INTO public.deployments (git_sha, result, started_at, finished_at) "
        "VALUES ('unknown', 'success', $1, $1)",
        _NOW - timedelta(minutes=20),
    )
    r_merge = await run_handoff_closure(db_pool, repo_root=repo.clone, admission_config=cfg)
    assert len(r_merge.merged_seen) == 1
    row1 = await db_pool.fetchrow("SELECT * FROM public.qa_handoffs WHERE id = $1", hid1)
    assert row1 is not None
    assert row1["state"] == "merged_seen"
    assert row1["fix_commit_sha"] == fix_sha
    assert row1["closure_cause"] == "deploy_sha_unknown"

    # Real deploy -> deployed; idle patrol stays deployed; complete patrol with opportunity -> verified.
    deploy_sha = repo.commit("rel.txt", "ok\n", "chore: deploy")
    repo.push()
    repo.sync_clone()
    dep_id = await db_pool.fetchval(
        "INSERT INTO public.deployments (git_sha, result, started_at, finished_at) "
        "VALUES ($1, 'success', $2, $2) RETURNING id",
        deploy_sha,
        _NOW - timedelta(minutes=10),
    )
    r_idle = await run_handoff_closure(
        db_pool,
        repo_root=repo.clone,
        observation=PatrolObservation(
            patrol_id=uuid.uuid4(),
            patrol_started_at=_NOW,
            discovery_complete=True,
            sources_polled=frozenset({"log_scanner"}),
            observed_findings=(),
            observed_opportunities_by_butler={},
        ),
        admission_config=cfg,
    )
    assert len(r_idle.deployed) == 1
    assert r_idle.verified == []
    row_dep = await db_pool.fetchrow("SELECT * FROM public.qa_handoffs WHERE id = $1", hid1)
    assert row_dep is not None
    assert row_dep["state"] == "deployed"
    assert row_dep["deployment_id"] == dep_id
    assert row_dep["closure_cause"] == "no_opportunity"

    r_ver = await run_handoff_closure(
        db_pool,
        repo_root=repo.clone,
        observation=PatrolObservation(
            patrol_id=uuid.uuid4(),
            patrol_started_at=_NOW + timedelta(minutes=5),
            discovery_complete=True,
            sources_polled=frozenset({"log_scanner"}),
            observed_findings=(),
            observed_opportunities_by_butler={"chronicler": 3},
        ),
        admission_config=cfg,
    )
    assert len(r_ver.verified) == 1
    assert len(r_ver.promoted_pending) == 1
    assert (
        await db_pool.fetchval("SELECT state FROM public.qa_handoffs WHERE id = $1", hid1)
        == "verified"
    )
    assert (
        await db_pool.fetchval("SELECT state FROM public.qa_handoffs WHERE id = $1", hid2)
        == "offered"
    )


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available")
def test_core_398_multi_schema_downgrade_keeps_columns_until_last_schema(
    postgres_container: Any,
) -> None:
    db_url = create_migration_db(postgres_container, migration_db_name())
    first = _build_alembic_config(db_url, chains=["core"], target_schema="general")
    second = _build_alembic_config(db_url, chains=["core"], target_schema="health")
    command.upgrade(first, "core_398")
    command.upgrade(second, "core_398")

    def _has_fix_sha_col() -> bool:
        engine = create_engine(db_url)
        try:
            with engine.connect() as conn:
                return bool(
                    conn.execute(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                            "WHERE table_schema = 'public' AND table_name = 'qa_handoffs' "
                            "AND column_name = 'fix_commit_sha')"
                        )
                    ).scalar()
                )
        finally:
            engine.dispose()

    assert _has_fix_sha_col() is True
    command.downgrade(first, "core_397")
    assert _has_fix_sha_col() is True
    command.downgrade(second, "core_397")
    assert _has_fix_sha_col() is False
