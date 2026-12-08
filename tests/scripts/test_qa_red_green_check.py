"""Fixture-repo tests for ``scripts/qa_red_green_check.py`` (bu-ejow5p.15)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "qa_red_green_check.py"


def _git(repo: Path, *args: str) -> str:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ"}
    }
    env |= {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_fixture_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src" / "samplepkg").mkdir(parents=True)
    (repo / "src" / "samplepkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "samplepkg" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b  # intentional bug\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "test_existing.py").write_text(
        "def test_smoke():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "--no-verify", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_cli(
    repo: Path,
    base_ref: str,
    head_ref: str,
    *,
    output_json: Path | None = None,
) -> tuple[int, dict]:
    cmd = [
        sys.executable,
        str(SCRIPT),
        "--repo-root",
        str(repo),
        "--base-ref",
        base_ref,
        "--head-ref",
        head_ref,
    ]
    if output_json is not None:
        cmd.extend(["--output-json", str(output_json)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    verdict = json.loads(proc.stdout)
    return proc.returncode, verdict


def test_reproducer_fails_at_base_and_passes_at_head_succeeds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from samplepkg.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
            ),
        },
        "fix: add instead of subtract",
    )
    out_file = tmp_path / "verdict.json"

    rc, verdict = _run_cli(repo, base, head, output_json=out_file)

    assert rc == 0
    assert verdict["outcome"] == "red_green_verified"
    assert verdict["qualifies"] is True
    assert verdict["test_files"] == ["tests/test_calc.py"]
    assert verdict["base_exit_code"] == 1
    assert verdict["head_exit_code"] == 0
    assert verdict["base_summary"]["failed"] == 1
    assert verdict["head_summary"]["passed"] == 1
    assert json.loads(out_file.read_text(encoding="utf-8")) == verdict


def test_added_test_that_passes_at_base_fails_as_unproven_fix(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_tautology.py": "def test_always_passes():\n    assert True\n",
        },
        "fix: with non-reproducing test",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "unproven_fix"
    assert verdict["qualifies"] is False
    assert verdict["base_exit_code"] == 0
    assert verdict["head_exit_code"] is None


def test_test_that_fails_at_head_fails_as_head_failed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "tests/test_broken.py": (
                "from samplepkg.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
            ),
        },
        "test: reproducer without fix",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "head_failed"
    assert verdict["qualifies"] is False
    assert verdict["base_exit_code"] == 1
    assert verdict["head_exit_code"] == 1


def test_no_tests_added_returns_neutral_non_qualifying(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {"src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        "fix: code only",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc == 0
    assert verdict["outcome"] == "neutral_no_tests"
    assert verdict["qualifies"] is False
    assert verdict["test_files"] == []


def test_roster_test_path_is_discovered_and_verified(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "roster/finance/tests/test_calc_roster.py": (
                "from samplepkg.calc import add\n\n"
                "def test_roster_add():\n    assert add(4, 6) == 10\n"
            ),
        },
        "fix: with roster test",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc == 0
    assert verdict["outcome"] == "red_green_verified"
    assert verdict["qualifies"] is True
    assert verdict["test_files"] == ["roster/finance/tests/test_calc_roster.py"]


def test_conftest_modification_is_isolated_from_base_red_run(tmp_path: Path) -> None:
    """Base RED phase runs with base's conftest.py, never head's modified conftest.py."""
    repo = tmp_path / "repo"
    _init_fixture_repo(repo)
    base = _commit_files(
        repo,
        {
            "tests/conftest.py": (
                "import pytest\n\n@pytest.fixture\ndef origin_marker():\n    return 'base'\n"
            ),
        },
        "test: add base conftest",
    )
    # Head mutates conftest.py to return 'head'. If conftest.py were mistakenly overlaid onto
    # base, test_sees_base_conftest would FAIL at base (base_exit_code == 1). With proper
    # isolation, base keeps origin_marker == 'base', so the test PASSES at base (unproven_fix).
    head = _commit_files(
        repo,
        {
            "tests/conftest.py": (
                "import pytest\n\n@pytest.fixture\ndef origin_marker():\n    return 'head'\n"
            ),
            "tests/test_conftest_isolation.py": (
                "def test_sees_base_conftest(origin_marker):\n    assert origin_marker == 'base'\n"
            ),
        },
        "test: mutate conftest in head",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "unproven_fix"
    assert verdict["base_exit_code"] == 0
    assert verdict["test_files"] == ["tests/test_conftest_isolation.py"]


def test_symlinked_test_file_in_head_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    symlink = repo / "tests" / "test_link.py"
    symlink.symlink_to("test_existing.py")
    _git(repo, "add", "tests/test_link.py")
    _git(repo, "commit", "-q", "--no-verify", "-m", "test: add symlinked test")
    head = _git(repo, "rev-parse", "HEAD")

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "unsafe_overlay"
    assert verdict["qualifies"] is False


def test_all_skipped_test_fails_and_cannot_qualify(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "tests/test_skipped.py": (
                "import pytest\n\n@pytest.mark.skip(reason='skip')\ndef test_s():\n    assert False\n"
            ),
        },
        "test: skipped test",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "unproven_fix"
    assert verdict["qualifies"] is False
