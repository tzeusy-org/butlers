"""Unit tests for the QA failure-class key, hard-stop, and blast-radius classifiers (bu-ejow5p.15)."""

from __future__ import annotations

from pathlib import Path

import pytest

from butlers.core.qa.autonomy import (
    LOW_MAX_ADDED_LINES,
    LOW_MAX_FILES,
    MEDIUM_MAX_ADDED_LINES,
    MEDIUM_MAX_FILES,
    AutonomyRung,
    BlastRadius,
    build_failure_class_key,
    classify_export_paths,
)
from butlers.core.qa.publication.export import build_sealed_export
from tests.core.qa.publication_fakes import QA_IDENTITY, commit_file, git, init_repo

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# AutonomyRung ordering and parsing
# ---------------------------------------------------------------------------


def test_autonomy_rung_monotonic_ordering_and_labels() -> None:
    rungs = [
        (AutonomyRung.L0, 0, "observe"),
        (AutonomyRung.L1, 1, "diagnose"),
        (AutonomyRung.L2, 2, "propose"),
        (AutonomyRung.L3, 3, "pr"),
        (AutonomyRung.L4, 4, "steward_merge"),
        (AutonomyRung.L5, 5, "steward_rollback"),
        (AutonomyRung.L6, 6, "steward_deploy"),
    ]
    for rung, value, label in rungs:
        assert int(rung) == value
        assert rung.label == label
        assert rung.code == f"L{value}"
        assert AutonomyRung.from_str(f"l{value}") is rung
        assert AutonomyRung.from_str(label) is rung

    assert min(AutonomyRung.L3, AutonomyRung.L2) is AutonomyRung.L2
    with pytest.raises(ValueError, match="Unknown autonomy rung"):
        AutonomyRung.from_str("L9")


# ---------------------------------------------------------------------------
# FailureClassKey deterministic construction and 'unknown' L2 cap
# ---------------------------------------------------------------------------


def test_failure_class_key_is_deterministic_across_frame_and_module_call_sites() -> None:
    from_frame = build_failure_class_key(
        "log_scanner",
        "ValueError",
        "src/butlers/core/qa/findings.py:extract_finding",
    )
    from_module = build_failure_class_key(
        "  LOG_SCANNER ",
        " ValueError ",
        "butlers.core.qa.findings",
    )
    from_init = build_failure_class_key(
        "log_scanner",
        "ValueError",
        "src/butlers/core/qa/__init__.py:main",
    )

    assert from_frame == from_module == from_init
    assert from_frame.source_type == "log_scanner"
    assert from_frame.exception_type == "ValueError"
    assert from_frame.call_site_package == "butlers.core.qa"
    assert from_frame.canonical_key == "log_scanner:ValueError:butlers.core.qa"
    assert from_frame.max_allowed_rung == AutonomyRung.L6
    assert not from_frame.is_unknown_exception


@pytest.mark.parametrize(
    "bad_exc",
    [
        "unknown",
        "UNKNOWN",
        "  Unknown  ",
        "<unknown>",
        "<UNKNOWN>",
        "",
        "   ",
        None,
        "none",
        "<NONE>",
    ],
)
def test_unknown_exception_class_is_permanently_capped_at_l2(bad_exc: str | None) -> None:
    key = build_failure_class_key("session_records", bad_exc, "src/butlers/jobs/briefing.py:run")

    assert key.exception_type == "unknown"
    assert key.is_unknown_exception
    assert key.max_allowed_rung == AutonomyRung.L2
    assert key.canonical_key == "session_records:unknown:butlers.jobs"


def test_angle_bracket_unknown_call_site_and_source_normalize_cleanly() -> None:
    key = build_failure_class_key("<unknown>", "<unknown>", "<unknown>:<unknown>")

    assert key.source_type == "unknown"
    assert key.exception_type == "unknown"
    assert key.call_site_package == "unknown"
    assert key.is_unknown_exception
    assert key.max_allowed_rung == AutonomyRung.L2
    assert key.canonical_key == "unknown:unknown:unknown"


def test_failure_class_key_normalizes_roster_and_unsafe_call_sites() -> None:
    roster_key = build_failure_class_key(
        "butler_reports",
        "KeyError",
        "roster/finance/tools/transactions.py:record_tx",
    )
    assert roster_key.call_site_package == "roster.finance.tools"

    traversal_key = build_failure_class_key("log_scanner", "KeyError", "../../etc/passwd:boom")
    assert traversal_key.call_site_package == "unknown"

    empty_key = build_failure_class_key(None, "KeyError", None)
    assert empty_key.source_type == "unknown"
    assert empty_key.call_site_package == "unknown"


# ---------------------------------------------------------------------------
# Hard-stop path classification and normalization defense
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hard_stop_path",
    [
        ".github/workflows/ci.yml",
        ".github/actions/ci-python-environment/action.yml",
        "alembic/versions/core/core_398_qa_autonomy.py",
        "roster/finance/migrations/001_init.py",
        "src/butlers/modules/memory/migrations/001_init.py",
        "about/heart-and-soul/vision.md",
        "openspec/specs/qa-triage/spec.md",
        "MANIFESTO.md",
        "roster/qa/MANIFESTO.md",
        "roster/finance/MANIFESTO.md",
        "AGENTS.md",
        "roster/qa/AGENTS.md",
        "CLAUDE.md",
        "deploy/helm/butlers/values.yaml",
        "deploy/helm/butlers/templates/deployment.yaml",
        "deploy/prod/config.yaml",
        "deploy/k8s/values.prod.yaml",
        "config/prod/settings.toml",
        "docker-compose.prod.yml",
        "src/butlers/core/qa/publication/export.py",
        "src/butlers/core/qa/dispatch.py",
        "src/butlers/core/qa/autonomy/classifier.py",
        "src/butlers/core/qa/breaker_state.py",
        "src/butlers/core/qa/breaker_cause_labels.json",
        "src/butlers/modules/approvals/tools.py",
        "src/butlers/credential_store.py",
        "src/butlers/credentials.py",
        "src/butlers/api/auth.py",
        "src/butlers/api/owner_auth/routes.py",
        "src/butlers/api/security.py",
        "src/butlers/capability_broker/service.py",
        "src/butlers/db_authority/roles.py",
        "scripts/init-db.sql",
        # CI & governance scripts
        "scripts/qa_red_green_check.py",
        "scripts/setup_main_ruleset.sh",
        "scripts/ci_environment.py",
        "scripts/install_ci_uv.py",
        "scripts/ci-job-timeouts.json",
        "scripts/pytest_gate.py",
        "scripts/pre_push.py",
        "scripts/pre_push_sandbox.py",
        "scripts/session_link_guard.py",
        "scripts/egress-firewall.sh",
        "scripts/oauth_gate.py",
        "scripts/verify_qa_isolation.py",
        "scripts/runtime_cli_sandbox_init.c",
        "scripts/k8s/deploy-dev.sh",
        ".githooks/pre-push",
        # QA self-governance, anonymizer, isolation, verifier, and dashboard QA router
        "src/butlers/core/healing/anonymizer.py",
        "src/butlers/core/qa/publisher_wiring.py",
        "src/butlers/core/qa/repo_whitelist.py",
        "src/butlers/core/qa/egress_gate.py",
        "src/butlers/core/qa/publication_condition.py",
        "src/butlers/core/qa/verify/tree.py",
        "src/butlers/core/qa/job_isolation.py",
        "src/butlers/core/qa/isolation_verifier.py",
        "src/butlers/core/qa/isolation_probe.py",
        "src/butlers/core/qa/investigator_job.py",
        "src/butlers/core/qa/k8s_job_process.py",
        "src/butlers/core/qa/remediation_liveness.py",
        "src/butlers/api/routers/qa.py",
        # Security, sandbox, egress, confirms, approvals, custody, and migrations
        "src/butlers/session_host/launcher.py",
        "src/butlers/egress/policy.py",
        "deploy/egress-profiles.toml",
        "deploy/seccomp/default.json",
        "src/butlers/core/confirm_authority.py",
        "src/butlers/core/confirm_store.py",
        "src/butlers/api/routers/confirms.py",
        "src/butlers/modules/telegram_confirms.py",
        "src/butlers/api/approval_review.py",
        "src/butlers/modules/calendar_approval.py",
        "src/butlers/modules/party_approval.py",
        "src/butlers/api/routers/custody.py",
        "src/butlers/core/custody_store.py",
        "src/butlers/core/git_custody.py",
        "src/butlers/api/oauth_scope_registry.py",
        "src/butlers/core/reach_tokens.py",
        "src/butlers/public_mcp_controls.py",
        "src/butlers/api/owner_control.py",
        "src/butlers/api/projection_grants.py",
        "src/butlers/migrations/runner.py",
        "src/butlers/migration_preflight.py",
        # Nested doctrine files at arbitrary depth
        "docs/sub/AGENTS.md",
        "src/butlers/nested/MANIFESTO.md",
        "frontend/CLAUDE.md",
        # Prod / production token-bounded paths
        "config/production/settings.toml",
        "scripts/k8s/deploy-prod.sh",
        "k8s/values.prod.yaml",
        ".env.prod",
    ],
)
def test_hard_stop_paths_cap_export_at_l2_with_design_required(hard_stop_path: str) -> None:
    result = classify_export_paths(
        ["src/butlers/core/qa/findings.py", hard_stop_path],
        added_lines=10,
        file_count=2,
    )

    assert result.blast_radius == BlastRadius.HARD_STOP
    assert result.is_hard_stop
    assert result.max_rung == AutonomyRung.L2
    assert result.design_required is True
    assert result.hard_stop_reasons, f"expected hard-stop reason for {hard_stop_path}"


@pytest.mark.parametrize(
    "tricky_path",
    [
        "./.github/workflows/ci.yml",
        ".//.github//workflows/ci.yml",
        ".GITHUB/WORKFLOWS/ci.yml",
        "alembic/../alembic/versions/x.py",
        "src/butlers/../../.github/workflows/ci.yml",
        "../outside.py",
        "/etc/passwd",
        "/src/butlers/core/qa/findings.py",
        "C:/Windows/win.ini",
        ".github\\workflows\\ci.yml",
        "src/butlers/core/qa/findings.py\x00.txt",
        "   ",
        "",
        "./roster/qa/MANIFESTO.md",
        "roster/qa/manifesto.md",
        "./AGENTS.md",
        "./CLAUDE.md",
    ],
)
def test_path_normalization_and_traversal_tricks_cannot_bypass_hard_stop(tricky_path: str) -> None:
    result = classify_export_paths([tricky_path], added_lines=1, file_count=1)

    assert result.blast_radius == BlastRadius.HARD_STOP
    assert result.max_rung == AutonomyRung.L2
    assert result.design_required is True
    assert result.hard_stop_reasons


# ---------------------------------------------------------------------------
# Blast-radius tier boundaries (low / medium / high / hard_stop)
# ---------------------------------------------------------------------------


def test_blast_radius_low_boundaries() -> None:
    paths = [f"src/butlers/core/qa/mod_{i}.py" for i in range(LOW_MAX_FILES)]
    result = classify_export_paths(paths, added_lines=LOW_MAX_ADDED_LINES, file_count=LOW_MAX_FILES)

    assert result.blast_radius == BlastRadius.LOW
    assert result.max_rung == AutonomyRung.L6
    assert result.design_required is False
    assert result.hard_stop_reasons == ()
    assert result.file_count == LOW_MAX_FILES
    assert result.added_lines == LOW_MAX_ADDED_LINES


def test_blast_radius_medium_when_exceeding_low_caps_or_touching_test_harness() -> None:
    # Exceeding LOW_MAX_ADDED_LINES promotes to MEDIUM.
    over_lines = classify_export_paths(
        ["src/butlers/core/qa/findings.py", "tests/core/qa/test_findings.py"],
        added_lines=LOW_MAX_ADDED_LINES + 1,
        file_count=2,
    )
    assert over_lines.blast_radius == BlastRadius.MEDIUM
    assert over_lines.max_rung == AutonomyRung.L3
    assert over_lines.design_required is False

    # Exceeding LOW_MAX_FILES promotes to MEDIUM.
    many_files = [f"src/butlers/core/qa/mod_{i}.py" for i in range(LOW_MAX_FILES + 1)]
    over_files = classify_export_paths(many_files, added_lines=20, file_count=LOW_MAX_FILES + 1)
    assert over_files.blast_radius == BlastRadius.MEDIUM
    assert over_files.max_rung == AutonomyRung.L3

    # Touching shared test harness (conftest.py or src/butlers/testing/**) is not LOW.
    conftest_res = classify_export_paths(["tests/conftest.py"], added_lines=5, file_count=1)
    assert conftest_res.blast_radius == BlastRadius.MEDIUM
    testing_kit_res = classify_export_paths(
        ["src/butlers/testing/fake_pool.py"], added_lines=5, file_count=1
    )
    assert testing_kit_res.blast_radius == BlastRadius.MEDIUM

    # Exact MEDIUM upper boundary remains MEDIUM.
    medium_max_paths = [f"src/butlers/core/qa/m_{i}.py" for i in range(MEDIUM_MAX_FILES)]
    at_medium_cap = classify_export_paths(
        medium_max_paths,
        added_lines=MEDIUM_MAX_ADDED_LINES,
        file_count=MEDIUM_MAX_FILES,
    )
    assert at_medium_cap.blast_radius == BlastRadius.MEDIUM


def test_blast_radius_high_when_exceeding_medium_caps_or_outside_allowlist() -> None:
    over_medium_lines = classify_export_paths(
        ["src/butlers/core/qa/findings.py"],
        added_lines=MEDIUM_MAX_ADDED_LINES + 1,
        file_count=1,
    )
    assert over_medium_lines.blast_radius == BlastRadius.HIGH
    assert over_medium_lines.max_rung == AutonomyRung.L3
    assert over_medium_lines.design_required is False

    over_medium_files = classify_export_paths(
        [f"src/butlers/core/qa/f_{i}.py" for i in range(MEDIUM_MAX_FILES + 1)],
        added_lines=20,
        file_count=MEDIUM_MAX_FILES + 1,
    )
    assert over_medium_files.blast_radius == BlastRadius.HIGH

    # Non-allowlisted top-level config file (not hard-stop, but high blast radius).
    pyproject_res = classify_export_paths(["pyproject.toml"], added_lines=2, file_count=1)
    assert pyproject_res.blast_radius == BlastRadius.HIGH
    assert pyproject_res.hard_stop_reasons == ()

    # Empty path list fails closed out of LOW.
    empty_res = classify_export_paths([], added_lines=0, file_count=0)
    assert empty_res.blast_radius == BlastRadius.HIGH


def test_classify_export_paths_rejects_negative_counts_and_respects_actual_path_count() -> None:
    with pytest.raises(ValueError, match="added_lines"):
        classify_export_paths(["src/a.py"], added_lines=-1, file_count=1)
    with pytest.raises(ValueError, match="file_count"):
        classify_export_paths(["src/a.py"], added_lines=1, file_count=-1)

    # Caller cannot spoof file_count below len(changed_paths).
    paths = [f"src/butlers/core/qa/x_{i}.py" for i in range(LOW_MAX_FILES + 1)]
    res = classify_export_paths(paths, added_lines=10, file_count=1)
    assert res.file_count == LOW_MAX_FILES + 1
    assert res.blast_radius == BlastRadius.MEDIUM


# ---------------------------------------------------------------------------
# Integration with build_sealed_export
# ---------------------------------------------------------------------------


async def test_build_sealed_export_classifies_low_radius_fix(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = init_repo(repo)
    commit_file(repo, "src/butlers/core/qa/findings.py", "def fix():\n    return 1\n", "fix: ok")
    head = commit_file(
        repo,
        "tests/core/qa/test_findings.py",
        "def test_fix():\n    assert True\n",
        "test: add reproducer",
    )

    export = await build_sealed_export(
        repo / ".git" / "objects", base_sha=base, head_sha=head, identity=QA_IDENTITY
    )
    export.verify()

    assert export.classification is not None
    assert export.classification.blast_radius == BlastRadius.LOW
    assert export.classification.max_rung == AutonomyRung.L6
    assert export.classification.design_required is False
    assert export.classification.hard_stop_reasons == ()
    assert export.classification.file_count == 2
    assert export.classification.added_lines == 4
    assert export.classification.changed_paths == (
        "src/butlers/core/qa/findings.py",
        "tests/core/qa/test_findings.py",
    )


@pytest.mark.parametrize(
    ("path", "expected_prefix"),
    [
        (".github/workflows/ci.yml", "ci_workflow:"),
        ("alembic/versions/core/core_999.py", "migrations:"),
        ("roster/qa/MANIFESTO.md", "doctrine:"),
    ],
)
async def test_build_sealed_export_flags_hard_stop_paths(
    tmp_path: Path, path: str, expected_prefix: str
) -> None:
    repo = tmp_path / "repo"
    base = init_repo(repo)
    head = commit_file(repo, path, "content = 1\n", "chore: touch restricted path")

    export = await build_sealed_export(
        repo / ".git" / "objects", base_sha=base, head_sha=head, identity=QA_IDENTITY
    )
    export.verify()

    assert export.classification is not None
    assert export.classification.blast_radius == BlastRadius.HARD_STOP
    assert export.classification.max_rung == AutonomyRung.L2
    assert export.classification.design_required is True
    assert any(r.startswith(expected_prefix) for r in export.classification.hard_stop_reasons)


def test_producer_filename_is_not_falsely_classified_as_prod_hard_stop() -> None:
    result = classify_export_paths(
        ["src/butlers/core/producer.py", "src/butlers/jobs/context_producers.py"],
        added_lines=10,
        file_count=2,
    )

    assert result.blast_radius == BlastRadius.LOW
    assert result.max_rung == AutonomyRung.L6
    assert result.design_required is False
    assert result.hard_stop_reasons == ()


async def test_build_sealed_export_catches_deletion_of_hard_stop_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)
    base = commit_file(repo, ".github/workflows/ci.yml", "name: CI\n", "ci: seed workflow")
    git(repo, "rm", "-q", ".github/workflows/ci.yml")
    git(repo, "commit", "-q", "--no-verify", "-m", "chore: remove workflow")
    head = git(repo, "rev-parse", "HEAD")

    export = await build_sealed_export(
        repo / ".git" / "objects", base_sha=base, head_sha=head, identity=QA_IDENTITY
    )
    export.verify()

    assert export.classification is not None
    assert export.classification.blast_radius == BlastRadius.HARD_STOP
    assert export.classification.max_rung == AutonomyRung.L2
    assert export.classification.design_required is True
    assert "ci_workflow:.github/workflows/ci.yml" in export.classification.hard_stop_reasons


async def test_build_sealed_export_escalates_symlink_under_allowlisted_root_to_hard_stop(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base = init_repo(repo)
    link_path = repo / "src" / "butlers" / "core" / "qa" / "link.py"
    link_path.parent.mkdir(parents=True, exist_ok=True)
    link_path.symlink_to("findings.py")
    git(repo, "add", "src/butlers/core/qa/link.py")
    git(repo, "commit", "-q", "--no-verify", "-m", "chore: add symlink")
    head = git(repo, "rev-parse", "HEAD")

    export = await build_sealed_export(
        repo / ".git" / "objects", base_sha=base, head_sha=head, identity=QA_IDENTITY
    )
    export.verify()

    assert export.classification is not None
    assert export.classification.blast_radius == BlastRadius.HARD_STOP
    assert export.classification.max_rung == AutonomyRung.L2
    assert export.classification.design_required is True
    assert "symlink:src/butlers/core/qa/link.py" in export.classification.hard_stop_reasons
