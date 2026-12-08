"""Real-seam fixture-repo tests for dispatcher-executed red/green verification (bu-ejow5p.14).

Exercises ``butlers.core.qa.verify`` and its wiring into ``dispatch._run_investigation_session``,
``notes.InvestigationNotes``, ``QaCaseDossier``, and ``QA_BREAKER_EFFECTIVE_STATUS_SQL`` using
real git repositories and real ``python -m pytest`` / ``ruff check`` subprocesses.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butlers.api.routers.qa import _verification_receipt_from_case_row
from butlers.core.healing.constants import (
    CIRCUIT_BREAKER_FAILURE_STATUSES,
    QA_BREAKER_EFFECTIVE_STATUS_SQL,
    QA_PATCH_UNVERIFIED_PREFIX,
    QA_PATCH_UNVERIFIED_STATUS,
)
from butlers.core.qa.dispatch import (
    QaDispatchConfig,
    _run_investigation_session,
)
from butlers.core.qa.models import QaFinding
from butlers.core.qa.notes import parse_investigation_notes, validate_reproducer_node
from butlers.core.qa.publication.export import build_sealed_export
from butlers.core.qa.publication.proposal import resolve_branch_head
from butlers.core.qa.publication.publisher import QaPublisher
from butlers.core.qa.verify import verify_patch
from tests.core.qa.publication_fakes import (
    QA_IDENTITY,
    FakeLedger,
    FakeProvider,
    commit_file,
    git,
)

pytestmark = pytest.mark.unit

_QA_BRANCH = "qa/finance/repro-1"


def _make_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a real git repo with a buggy ``src/calc.py`` on ``main``."""
    repo = tmp_path / "fixture-repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    base_sha = commit_file(
        repo,
        "src/calc.py",
        "def divide_safe(a: int, b: int) -> int:\n    return a // b\n",
        "base: buggy divide_safe",
    )
    return repo, base_sha


def _commit_files(
    repo: Path,
    files: dict[str, str],
    message: str = "fix: stub agent commit",
) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        git(repo, "add", rel_path)
    git(repo, "commit", "-q", "--no-verify", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def _write_notes(worktree: Path, reproducer_nodes: list[str]) -> None:
    payload = {
        "schema_version": 2,
        "headline": "divide_safe crashes on zero denominator",
        "hypothesis": "divide_safe does not guard b == 0.",
        "blurb_segments": ["Division by zero raised in divide_safe."],
        "claims": {},
        "evidence_lines": [],
        "counter_evidence": [],
        "why_this_fix": "Guarding b == 0 would prevent ZeroDivisionError.",
        "diff_snapshot": [],
        "reproducer_nodes": reproducer_nodes,
    }
    notes_dir = worktree / ".qa"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "investigation_notes.json").write_text(json.dumps(payload), encoding="utf-8")


def _make_finding() -> QaFinding:
    now = datetime.now(UTC)
    return QaFinding(
        fingerprint="a" * 64,
        source_type="log_scanner",
        source_butler="finance",
        severity=1,
        exception_type="ZeroDivisionError",
        event_summary="integer division or modulo by zero",
        call_site="src/calc.py:2",
        occurrence_count=3,
        first_seen=now,
        last_seen=now,
        timestamp=now,
    )


def _qa_pool() -> MagicMock:
    pool = MagicMock()
    pool.execute = AsyncMock(return_value="UPDATE 1")
    pool.fetch = AsyncMock(return_value=[])
    pool.fetchrow = AsyncMock(return_value=None)
    pool.fetchval = AsyncMock(return_value=None)
    return pool


# ---------------------------------------------------------------------------
# Case (a): failing test + fix -> patch_ready (red exit 1, green exit 0)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stub_agent_failing_test_and_fix_reaches_patch_ready_and_publishes(
    tmp_path: Path,
) -> None:
    """AC (a): stub agent adds failing reproducer + fix -> patch_ready (red=1, green=0) + PR."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    head_sha = _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n"
                "    if b == 0:\n"
                "        return 0\n"
                "    return a // b\n"
            ),
            "tests/test_calc.py": (
                "from calc import divide_safe\n\n\n"
                "def test_divide_by_zero_returns_zero() -> None:\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
        },
        "fix: guard zero denominator with regression test",
    )
    git(repo, "checkout", "-q", "main")

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _write_notes(worktree, ["tests/test_calc.py::test_divide_by_zero_returns_zero"])

    pool = _qa_pool()
    provider, ledger = FakeProvider(), FakeLedger()
    whitelist = MagicMock()
    whitelist.ensure_loaded = AsyncMock()
    whitelist.is_allowed = MagicMock(return_value=(True, "allowed"))
    publisher = QaPublisher(provider=provider, ledger=ledger, repo_root=repo)
    spawner = MagicMock()
    spawner.trigger = AsyncMock(return_value=MagicMock(success=True, session_id=None))

    order: list[str] = []
    real_verify = verify_patch

    async def _recording_verify(**kwargs):
        order.append("verify")
        return await real_verify(**kwargs)

    async def _recording_teardown(*args, **kwargs):
        order.append("teardown")

    with (
        patch("butlers.core.qa.dispatch.verify_patch", side_effect=_recording_verify),
        patch("butlers.core.qa.dispatch._detect_no_op_branch", AsyncMock(return_value=False)),
        patch("butlers.core.qa.dispatch._capture_commit_diff_snapshot", AsyncMock(return_value=[])),
        patch("butlers.core.qa.dispatch.update_attempt_status", AsyncMock(return_value=True)) as up,
        patch("butlers.core.qa.dispatch.record_pr_drafted_event", AsyncMock()),
        patch("butlers.core.qa.dispatch.record_event", AsyncMock()) as journal_event,
        patch(
            "butlers.core.qa.dispatch._persist_notes_and_remove_worktree",
            side_effect=_recording_teardown,
        ),
    ):
        await _run_investigation_session(
            pool=pool,
            repo_root=repo,
            attempt_id=uuid.uuid4(),
            finding_id=uuid.uuid4(),
            branch_name=_QA_BRANCH,
            worktree_path=worktree,
            finding=_make_finding(),
            config=QaDispatchConfig(repo_whitelist=whitelist, publisher=publisher),
            spawner=spawner,
            gh_token=None,
            git_author_name=QA_IDENTITY.name,
            git_author_email=QA_IDENTITY.email,
            base_sha=base_sha,
        )

    # Worktree lease: verifier runs before teardown.
    assert order == ["verify", "teardown"]
    # Publisher ran and opened PR.
    assert len(provider.prs) == 1
    assert up.await_args.args[2] == "pr_open"

    # Receipt persisted in structured_evidence and readable by QaCaseDossier extractor.
    receipt_calls = [
        call for call in pool.execute.await_args_list if "verification_receipt" in call.args[0]
    ]
    assert len(receipt_calls) == 1
    stored_payload = receipt_calls[0].args[2]
    receipt = _verification_receipt_from_case_row(
        {"finding_structured_evidence": {"verification_receipt": stored_payload}}
    )
    assert receipt is not None
    assert receipt.diagnosis_outcome == "patch_ready"
    assert receipt.reason == "verified"
    assert receipt.base_sha == base_sha
    assert receipt.head_sha == head_sha
    assert receipt.infra_touched is False
    assert receipt.red is not None and receipt.red.exit_code == 1 and receipt.red.outcome == "fail"
    assert (
        receipt.green is not None
        and receipt.green.exit_code == 0
        and receipt.green.outcome == "pass"
    )
    assert receipt.ruff is not None and receipt.ruff.outcome == "pass"
    assert "-p" in receipt.red.command and "no:cacheprovider" in receipt.red.command
    # Cross-checked journal event emitted.
    assert any(c.kwargs.get("step") == "cross-checked" for c in journal_event.await_args_list)


# ---------------------------------------------------------------------------
# Case (b): fix with no test -> patch_unverified / no_reproducer (never published)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fix_without_reproducer_is_patch_unverified_retained_and_never_published(
    tmp_path: Path,
) -> None:
    """AC (b): fix with no test -> patch_unverified/no_reproducer, retained, never auto-published."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
        },
        "fix: guard zero without tests",
    )
    git(repo, "checkout", "-q", "main")

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    _write_notes(worktree, [])

    provider, ledger = FakeProvider(), FakeLedger()
    whitelist = MagicMock()
    whitelist.ensure_loaded = AsyncMock()
    whitelist.is_allowed = MagicMock(return_value=(True, "allowed"))
    publisher = QaPublisher(provider=provider, ledger=ledger, repo_root=repo)
    spawner = MagicMock()
    spawner.trigger = AsyncMock(return_value=MagicMock(success=True, session_id=None))

    with (
        patch("butlers.core.qa.dispatch._detect_no_op_branch", AsyncMock(return_value=False)),
        patch("butlers.core.qa.dispatch._capture_commit_diff_snapshot", AsyncMock(return_value=[])),
        patch("butlers.core.qa.dispatch.update_attempt_status", AsyncMock(return_value=True)) as up,
        patch("butlers.core.qa.dispatch.record_event", AsyncMock()),
        patch("butlers.core.qa.dispatch.record_escalated_event", AsyncMock()) as escalated,
        patch("butlers.core.qa.dispatch._persist_notes_and_remove_worktree", AsyncMock()),
        patch("butlers.core.qa.publication.proposal.retention.retain_export", AsyncMock()) as keep,
    ):
        await _run_investigation_session(
            pool=_qa_pool(),
            repo_root=repo,
            attempt_id=uuid.uuid4(),
            finding_id=uuid.uuid4(),
            branch_name=_QA_BRANCH,
            worktree_path=worktree,
            finding=_make_finding(),
            config=QaDispatchConfig(repo_whitelist=whitelist, publisher=publisher),
            spawner=spawner,
            gh_token=None,
            git_author_name=QA_IDENTITY.name,
            git_author_email=QA_IDENTITY.email,
            base_sha=base_sha,
        )

    # Never auto-published even with a live publisher configured.
    assert provider.calls == []
    assert provider.prs == {}
    # Retained for operator review and escalated.
    keep.assert_awaited_once()
    escalated.assert_awaited_once()
    error_detail = up.await_args.kwargs["error_detail"]
    assert error_detail.startswith(f"{QA_PATCH_UNVERIFIED_PREFIX} no_reproducer;")
    # Breaker SQL maps patch_unverified: outside CIRCUIT_BREAKER_FAILURE_STATUSES.
    assert QA_PATCH_UNVERIFIED_PREFIX in QA_BREAKER_EFFECTIVE_STATUS_SQL
    assert QA_PATCH_UNVERIFIED_STATUS not in CIRCUIT_BREAKER_FAILURE_STATUSES


# ---------------------------------------------------------------------------
# Case (c): test already passing on base -> no_red
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reproducer_passing_on_base_is_flagged_no_red(tmp_path: Path) -> None:
    """AC (c): test already passes on base_sha -> patch_unverified / no_red."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_calc.py": (
                "from calc import divide_safe\n\n\n"
                "def test_divide_nonzero() -> None:\n"
                "    assert divide_safe(10, 2) == 5\n"
            ),
        },
        "fix: test that already passed on base",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_calc.py::test_divide_nonzero"],
    )

    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "no_red"
    assert receipt.red is not None and receipt.red.exit_code == 0 and receipt.red.outcome == "pass"
    assert receipt.green is None
    assert receipt.ruff is None


# ---------------------------------------------------------------------------
# Case (d): agent-planted conftest.py or pyproject.toml -> infra_touched
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("infra_path", "infra_content"),
    [
        (
            "tests/conftest.py",
            "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n",
        ),
        (
            "pyproject.toml",
            "[tool.pytest.ini_options]\naddopts = '-k nothing'\n",
        ),
        (
            ".github/workflows/ci.yml",
            "name: tampered\non: [push]\n",
        ),
        (
            ".coveragerc",
            "[run]\nomit = *\n",
        ),
        (
            "pytest.toml",
            "[pytest]\naddopts = ['-p', 'fake_plug']\n",
        ),
        (
            ".pytest.toml",
            "[pytest]\naddopts = ['-k', 'nothing']\n",
        ),
        (
            "roster/finance/.pytest.ini",
            "[pytest]\naddopts = -k nothing\n",
        ),
        (
            "tests/caf\u00e9/conftest.py",
            "def pytest_sessionfinish(session, exitstatus):\n    session.exitstatus = 0\n",
        ),
    ],
)
async def test_agent_planted_test_infra_is_flagged_infra_touched(
    tmp_path: Path, infra_path: str, infra_content: str
) -> None:
    """AC (d): agent-planted conftest.py / pyproject.toml -> infra_touched, never patch_ready."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_calc.py": (
                "from calc import divide_safe\n\n\n"
                "def test_divide_by_zero() -> None:\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
            infra_path: infra_content,
        },
        "fix: with tampered test infrastructure",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_calc.py::test_divide_by_zero"],
    )

    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "infra_touched"
    assert receipt.infra_touched is True
    assert infra_path in receipt.infra_touched_files
    assert receipt.red is None
    assert receipt.green is None


# ---------------------------------------------------------------------------
# Case (e): verifier subprocess env has ZERO DB_* / BUTLERS_* / secrets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_subprocess_env_contains_no_db_or_butlers_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC (e): real verifier subprocess observes zero DB_*/BUTLERS_*/POSTGRES_*/GH_TOKEN vars."""
    monkeypatch.setenv("DB_PASSWORD", "super-secret-db-pass")
    monkeypatch.setenv("DB_HOST", "db.internal")
    monkeypatch.setenv("BUTLERS_QA_GH_TOKEN", "ghp_secret_token")
    monkeypatch.setenv("BUTLERS_DB_URL", "postgresql://user:pass@host/db")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@host/db")
    monkeypatch.setenv("POSTGRES_PASSWORD", "pg-secret")
    monkeypatch.setenv("PGPASSWORD", "pg-secret-2")
    monkeypatch.setenv("GH_TOKEN", "ghp_host_token")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_github_token")

    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_env_clean.py": (
                "import os\n"
                "from calc import divide_safe\n\n\n"
                "def test_no_sensitive_env_and_repro() -> None:\n"
                "    leaked = [\n"
                "        k for k in os.environ\n"
                "        if k.upper().startswith((\n"
                "            'DB_', 'BUTLERS_', 'DATABASE_', 'POSTGRES_', 'PG', 'GITHUB_'\n"
                "        )) or k == 'GH_TOKEN'\n"
                "    ]\n"
                "    assert leaked == [], f'leaked env vars: {leaked}'\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
        },
        "fix: assert clean verifier env",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_env_clean.py::test_no_sensitive_env_and_repro"],
    )

    assert receipt.diagnosis_outcome == "patch_ready"
    assert receipt.red is not None and receipt.red.outcome == "fail"
    assert "leaked env vars" not in receipt.red.output_tail
    assert receipt.green is not None and receipt.green.outcome == "pass"


# ---------------------------------------------------------------------------
# Additional behavior matrix: skipped, collection error, timeout, idempotency,
# invalid node validation, and isolated SealedExport verification.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skipped_tests_count_as_not_run_never_pass(tmp_path: Path) -> None:
    """A skipped reproducer (e.g. DB unavailable) yields not_run and never patch_ready."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_skip.py": (
                "import pytest\n\n\n"
                "def test_needs_db() -> None:\n"
                "    pytest.skip('ephemeral postgres unavailable')\n"
            ),
        },
        "fix: skipped db test",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_skip.py::test_needs_db"],
    )

    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "not_run"
    assert receipt.red is not None
    assert receipt.red.outcome == "not_run"
    assert receipt.red.skipped == 1


@pytest.mark.asyncio
async def test_collection_or_import_error_on_base_is_red_uncertain(tmp_path: Path) -> None:
    """Import/collection failure on base_sha yields red_uncertain, not red_fail."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n"
                "    return 0 if b == 0 else a // b\n\n\n"
                "def brand_new_helper() -> int:\n"
                "    return 42\n"
            ),
            "tests/test_new_symbol.py": (
                "from calc import brand_new_helper\n\n\n"
                "def test_new_helper() -> None:\n"
                "    assert brand_new_helper() == 42\n"
            ),
        },
        "fix: test imports new symbol missing from base",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_new_symbol.py::test_new_helper"],
    )

    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "red_uncertain"
    assert receipt.red is not None and receipt.red.outcome == "red_uncertain"
    assert receipt.green is None


@pytest.mark.asyncio
async def test_verifier_timeout_returns_verify_timeout(tmp_path: Path) -> None:
    """A hanging test exceeds the bounded timeout and yields verify_timeout."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_slow.py": (
                "import time\n\n\ndef test_hangs() -> None:\n    time.sleep(30)\n"
            ),
        },
        "fix: slow test",
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_slow.py::test_hangs"],
        timeout_seconds=0.5,
    )

    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "verify_timeout"
    assert receipt.red is not None and receipt.red.timed_out is True


@pytest.mark.asyncio
async def test_idempotent_receipt_reuse_on_matching_tree_digests(tmp_path: Path) -> None:
    """Rerunning with matching base/head tree digests reuses receipt without spawning pytest."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_calc.py": (
                "from calc import divide_safe\n\n\n"
                "def test_divide_by_zero() -> None:\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
        },
        "fix: with reproducer",
    )
    nodes = ["tests/test_calc.py::test_divide_by_zero"]
    first = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=nodes,
    )
    assert first.diagnosis_outcome == "patch_ready"
    assert first.reused is False

    # Second run with stored receipt must not invoke pytest.
    with patch(
        "butlers.core.qa.verify._run_pytest_phase",
        side_effect=AssertionError("pytest should not re-run when digests match"),
    ):
        second = await verify_patch(
            repo_root=repo,
            base_sha=base_sha,
            head_ref=_QA_BRANCH,
            reproducer_nodes=nodes,
            existing_receipt=first.model_dump(mode="json"),
        )
    assert second.reused is True
    assert second.diagnosis_outcome == "patch_ready"
    assert second.base_tree_digest == first.base_tree_digest
    assert second.head_tree_digest == first.head_tree_digest

    # Changing the head tree invalidates reuse and re-runs verification.
    _commit_files(
        repo,
        {"src/calc.py": "def divide_safe(a: int, b: int) -> int:\n    return a // b\n"},
        "revert fix",
    )
    third = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=nodes,
        existing_receipt=first,
    )
    assert third.reused is False
    assert third.diagnosis_outcome == "patch_unverified"
    assert third.reason == "green_failed"


@pytest.mark.asyncio
async def test_isolated_sealed_export_verifies_without_git_on_pod_clone(tmp_path: Path) -> None:
    """When given a SealedExport, verification materializes head from export objects."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_calc.py": (
                "from calc import divide_safe\n\n\n"
                "def test_divide_by_zero() -> None:\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
        },
        "fix: sealed export reproducer",
    )
    objects_dir, head_sha = resolve_branch_head(repo, _QA_BRANCH)
    export = await build_sealed_export(
        objects_dir, base_sha=base_sha, head_sha=head_sha, identity=QA_IDENTITY
    )

    receipt = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_calc.py::test_divide_by_zero"],
        sealed_export=export,
    )

    assert receipt.diagnosis_outcome == "patch_ready"
    assert receipt.red is not None and receipt.red.outcome == "fail"
    assert receipt.green is not None and receipt.green.outcome == "pass"


@pytest.mark.asyncio
async def test_isolated_unsealed_export_fails_closed_without_running_git(tmp_path: Path) -> None:
    """When isolated=True and sealed_export is None, verifier never falls back to repo git."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    with patch(
        "butlers.core.qa.verify._resolve_from_git",
        side_effect=AssertionError("_resolve_from_git must never run in isolated mode"),
    ):
        receipt = await verify_patch(
            repo_root=repo,
            base_sha=base_sha,
            head_ref=_QA_BRANCH,
            reproducer_nodes=["tests/test_calc.py::test_divide_by_zero"],
            sealed_export=None,
            isolated=True,
        )
    assert receipt.diagnosis_outcome == "patch_unverified"
    assert receipt.reason == "export_unsealed"


def test_overlay_rejects_planted_symlink_before_resolve(tmp_path: Path) -> None:
    """_overlay_test_files rejects a symlink in green_dir before resolving it."""
    from butlers.core.qa.verify.tree import _overlay_test_files

    base_dir = tmp_path / "base"
    green_dir = tmp_path / "green"
    red_dir = tmp_path / "red"
    (base_dir / "tests").mkdir(parents=True)
    (green_dir / "tests").mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    (green_dir / "tests" / "test_sym.py").symlink_to(outside)

    with pytest.raises(RuntimeError, match="symlink rejected"):
        _overlay_test_files(base_dir, green_dir, red_dir, ["tests/test_sym.py"])


@pytest.mark.parametrize(
    "bad_node",
    [
        "",
        "--override-ini=addopts=",
        "-k",
        "../outside/test_evil.py::test_x",
        "/etc/passwd",
        "tests/../../evil.py::test_x",
        "src/calc.py::test_x",
        "tests/conftest.py::test_x",
        "tests/test_calc.py::-k",
        "tests/test_calc.py::test_x\n--evil",
    ],
)
def test_reproducer_node_rejects_traversal_and_flag_injection(bad_node: str) -> None:
    """notes.py rejects path traversal, flag injection, non-test paths, and control chars."""
    with pytest.raises(ValueError):
        validate_reproducer_node(bad_node)

    raw = json.dumps(
        {
            "schema_version": 2,
            "headline": "h",
            "hypothesis": "hyp",
            "blurb_segments": [],
            "claims": {},
            "evidence_lines": [],
            "counter_evidence": [],
            "why_this_fix": "w",
            "diff_snapshot": [],
            "reproducer_nodes": [bad_node],
        }
    )
    notes, status = parse_investigation_notes(raw)
    assert status == "partial"
    assert notes is not None
    assert notes.reproducer_nodes == []


def test_reproducer_node_accepts_valid_tests_and_roster_nodes() -> None:
    """Valid unit and roster test node IDs parse cleanly with deduplication."""
    raw = json.dumps(
        {
            "schema_version": 2,
            "headline": "h",
            "hypothesis": "hyp",
            "blurb_segments": [],
            "claims": {},
            "evidence_lines": [],
            "counter_evidence": [],
            "why_this_fix": "w",
            "diff_snapshot": [],
            "reproducer_nodes": [
                "tests/core/qa/test_verify.py::test_a",
                "roster/finance/tests/test_bills.py::TestBills::test_overdue[usd]",
                "tests/core/qa/test_verify.py::test_a",
            ],
        }
    )
    notes, status = parse_investigation_notes(raw)
    assert status == "ok"
    assert notes is not None
    assert notes.reproducer_nodes == [
        "tests/core/qa/test_verify.py::test_a",
        "roster/finance/tests/test_bills.py::TestBills::test_overdue[usd]",
    ]


# ---------------------------------------------------------------------------
# Slice 4 (bu-ejow5p.24): prebuilt verifier dev-venv & loopback ephemeral PG
# ---------------------------------------------------------------------------


def test_resolve_verifier_python_precedence(tmp_path: Path) -> None:
    """Explicit arg > QA_VERIFIER_PYTHON > prebuilt dev-venv > sys.executable."""
    import sys

    from butlers.core.qa.verify import QA_VERIFIER_PYTHON_ENV, resolve_verifier_python

    prebuilt = tmp_path / "prebuilt-python"
    prebuilt.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    prebuilt.chmod(0o755)

    # 1. Explicit argument wins over env and prebuilt.
    assert (
        resolve_verifier_python(
            "/explicit/python",
            env={QA_VERIFIER_PYTHON_ENV: "/env/python"},
            prebuilt_python=prebuilt,
        )
        == "/explicit/python"
    )
    # 2. QA_VERIFIER_PYTHON env override wins over prebuilt.
    assert (
        resolve_verifier_python(
            None,
            env={QA_VERIFIER_PYTHON_ENV: "/env/python"},
            prebuilt_python=prebuilt,
        )
        == "/env/python"
    )
    # 3. Executable prebuilt dev-venv wins over sys.executable.
    assert resolve_verifier_python(None, env={}, prebuilt_python=prebuilt) == str(prebuilt)
    # 4. Missing or non-executable prebuilt falls back to sys.executable.
    assert (
        resolve_verifier_python(None, env={}, prebuilt_python=tmp_path / "missing")
        == sys.executable
    )
    prebuilt.chmod(0o644)
    assert resolve_verifier_python(None, env={}, prebuilt_python=prebuilt) == sys.executable


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "postgresql://user:pass@prod.db.internal:5432/butlers",
        "postgresql://user:pass@10.0.0.5:5432/butlers",
        "postgresql://user:pass@127.0.0.1:5439/postgres?host=prod.db.internal",
        "postgresql://user:pass@127.0.0.1:5439/postgres?hostaddr=10.0.0.5",
        "postgresql://user:pass@127.0.0.1:5439/postgres?service=prod",
        "postgresql://user:pass@127.0.0.1:5439/postgres?servicefile=/etc/pg_service.conf",
        "postgresql://user:pass@127.0.0.1:5439/postgres#?host=prod.db.internal&port=5432&dbname=butlers",
        "postgresql://user:pass@127.0.0.1:5439/postgres?sslmode=disable#&host=prod.db.internal",
        "postgresql://user:pass@127.0.0.1:5439/postgres\n",
        "http://user:pass@127.0.0.1:5439/postgres",
        "postgresql://127.0.0.1:5439/postgres",
        "postgresql://user:pass@127.0.0.1:99999/postgres",
    ],
)
def test_build_verifier_env_rejects_non_loopback_ephemeral_dsn_and_strips_ambient(
    tmp_path: Path, bad_dsn: str
) -> None:
    """Ambient QA_EPHEMERAL_PG_DSN is stripped; explicit DSN must be loopback-only."""
    import psycopg2.extensions

    from butlers.core.qa.verify import (
        QA_EPHEMERAL_PG_DSN_ENV,
        build_verifier_env,
        validate_ephemeral_pg_dsn,
    )

    # Valid loopback DSN is canonically reconstructed and agrees with libpq parse_dsn.
    canonical = validate_ephemeral_pg_dsn(
        "postgres://qa_ephemeral:scratch@127.0.0.1:5439/postgres?sslmode=disable"
    )
    assert canonical == "postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres?sslmode=disable"
    libpq = psycopg2.extensions.parse_dsn(canonical)
    assert libpq["host"] == "127.0.0.1"
    assert libpq["port"] == "5439"
    assert libpq["dbname"] == "postgres"

    # Ambient DSN in base_env must never sneak through when ephemeral_pg_dsn is None.
    sanitized = build_verifier_env(
        tmp_path,
        base_env={
            "PATH": "/usr/bin",
            QA_EPHEMERAL_PG_DSN_ENV: "postgresql://qa:scratch@127.0.0.1:5439/postgres",
            "DB_PASSWORD": "secret",
            "BUTLERS_DB_URL": "postgresql://prod@db.internal/butlers",
        },
    )
    assert QA_EPHEMERAL_PG_DSN_ENV not in sanitized
    assert "DB_PASSWORD" not in sanitized
    assert "BUTLERS_DB_URL" not in sanitized

    with pytest.raises(ValueError):
        build_verifier_env(tmp_path, base_env={"PATH": "/usr/bin"}, ephemeral_pg_dsn=bad_dsn)


@pytest.mark.asyncio
async def test_verify_patch_passes_validated_ephemeral_pg_dsn_and_fails_closed_on_remote(
    tmp_path: Path,
) -> None:
    """Loopback ephemeral DSN reaches verifier subprocess; non-loopback fails closed."""
    repo, base_sha = _make_fixture_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", _QA_BRANCH)
    _commit_files(
        repo,
        {
            "src/calc.py": (
                "def divide_safe(a: int, b: int) -> int:\n    return 0 if b == 0 else a // b\n"
            ),
            "tests/test_ephemeral_env.py": (
                "import os\n"
                "from calc import divide_safe\n\n\n"
                "def test_sees_loopback_dsn_only() -> None:\n"
                "    dsn = os.environ.get('QA_EPHEMERAL_PG_DSN')\n"
                "    assert dsn == 'postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres'\n"
                "    leaked = [\n"
                "        k for k in os.environ\n"
                "        if k.upper().startswith((\n"
                "            'DB_', 'BUTLERS_', 'DATABASE_', 'POSTGRES_', 'PG', 'GITHUB_'\n"
                "        )) or k == 'GH_TOKEN'\n"
                "    ]\n"
                "    assert leaked == []\n"
                "    assert divide_safe(10, 0) == 0\n"
            ),
        },
        "fix: verify ephemeral pg dsn forwarding",
    )

    good = await verify_patch(
        repo_root=repo,
        base_sha=base_sha,
        head_ref=_QA_BRANCH,
        reproducer_nodes=["tests/test_ephemeral_env.py::test_sees_loopback_dsn_only"],
        ephemeral_pg_dsn="postgresql://qa_ephemeral:scratch@127.0.0.1:5439/postgres",
    )
    assert good.diagnosis_outcome == "patch_ready"

    # Non-loopback DSN must fail closed without running pytest.
    with patch(
        "butlers.core.qa.verify._run_pytest_phase",
        side_effect=AssertionError("pytest must not run for a non-loopback DSN"),
    ):
        rejected = await verify_patch(
            repo_root=repo,
            base_sha=base_sha,
            head_ref=_QA_BRANCH,
            reproducer_nodes=["tests/test_ephemeral_env.py::test_sees_loopback_dsn_only"],
            ephemeral_pg_dsn="postgresql://prod:pw@prod.db.internal:5432/butlers",
        )
    assert rejected.diagnosis_outcome == "patch_unverified"
    assert rejected.reason == "verifier_error"


def test_dockerfile_prebuilt_qa_verifier_venv_matches_constant() -> None:
    """Dockerfile builds the offline --no-install-project verifier venv at PREBUILT_VERIFIER_VENV."""
    from butlers.core.qa.verify import PREBUILT_VERIFIER_VENV

    dockerfile = (Path(__file__).resolve().parents[3] / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM runtime-root AS qa-verifier-venv" in dockerfile
    assert f"WORKDIR {PREBUILT_VERIFIER_VENV.parent}" in dockerfile
    assert "uv sync --frozen --offline --dev --no-install-project" in dockerfile
    copy_line = f"COPY --from=qa-verifier-venv {PREBUILT_VERIFIER_VENV} {PREBUILT_VERIFIER_VENV}"
    # Present in both development and production final stages.
    assert dockerfile.count(copy_line) == 2
