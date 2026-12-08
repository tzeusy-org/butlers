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
    extra_env: dict[str, str] | None = None,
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
    env = {**os.environ, **(extra_env or {})}
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, check=False)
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


def test_conftest_forgery_is_rejected_as_infra_touched(tmp_path: Path) -> None:
    """Editing conftest.py to fabricate a base-fail/head-pass diff fails closed as infra_touched."""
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
    # Inverted forgery: asserts origin_marker == 'head', which would FAIL at base and PASS at head
    # with zero production fix unless conftest.py edits are refused as infra_touched.
    head = _commit_files(
        repo,
        {
            "tests/conftest.py": (
                "import pytest\n\n@pytest.fixture\ndef origin_marker():\n    return 'head'\n"
            ),
            "tests/test_conftest_forgery.py": (
                "def test_forged_green(origin_marker):\n    assert origin_marker == 'head'\n"
            ),
        },
        "test: forge red-green via conftest mutation",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "infra_touched"
    assert verdict["qualifies"] is False
    assert "tests/conftest.py" in verdict["infra_files"]


@pytest.mark.parametrize(
    "infra_path",
    [
        "tests/helpers.py",
        "pyproject.toml",
        "scripts/helper.py",
        "src/butlers/testing/fake.py",
        ".github/workflows/ci.yml",
    ],
)
def test_infra_file_edits_fail_closed_as_infra_touched(tmp_path: Path, infra_path: str) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            infra_path: "# modified\n",
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_calc.py": (
                "from samplepkg.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
            ),
        },
        "fix: touches infra file",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "infra_touched"
    assert verdict["qualifies"] is False
    assert infra_path in verdict["infra_files"]


def test_import_error_at_base_fails_as_red_uncertain(tmp_path: Path) -> None:
    """A new module/symbol imported at collection time (rc=2) cannot forge red_green_verified."""
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/brand_new.py": "VALUE = 42\n",
            "tests/test_brand_new.py": (
                "from samplepkg.brand_new import VALUE\n\n"
                "def test_value():\n    assert VALUE == 42\n"
            ),
        },
        "feat: add brand new module and test",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "red_uncertain"
    assert verdict["qualifies"] is False
    assert verdict["base_exit_code"] == 2
    assert verdict["head_exit_code"] is None


def test_runtime_import_error_inside_test_fails_as_red_uncertain(tmp_path: Path) -> None:
    """Even when pytest exits 1, an ImportError/ModuleNotFoundError failure is red_uncertain."""
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/brand_new.py": "VALUE = 42\n",
            "tests/test_lazy_import.py": (
                "def test_lazy_import():\n"
                "    from samplepkg.brand_new import VALUE\n"
                "    assert VALUE == 42\n"
            ),
        },
        "feat: add lazy import test",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "red_uncertain"
    assert verdict["qualifies"] is False
    assert verdict["base_exit_code"] == 1
    assert verdict["head_exit_code"] is None


def test_partial_skip_at_head_fails_as_head_failed(tmp_path: Path) -> None:
    """Skipping the reproducer at head while passing a dummy test cannot pass head phase."""
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/calc.py": (
                "FIXED = True\ndef add(a: int, b: int) -> int:\n    return a - b\n"
            ),
            "tests/test_partial_skip.py": (
                "import pytest\n"
                "from samplepkg import calc\n\n"
                "def test_dummy():\n"
                "    assert True\n\n"
                "@pytest.mark.skipif(getattr(calc, 'FIXED', False), reason='skip on head')\n"
                "def test_repro():\n"
                "    assert calc.add(2, 3) == 5\n"
            ),
        },
        "test: skip reproducer on head",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc != 0
    assert verdict["outcome"] == "head_failed"
    assert verdict["qualifies"] is False
    assert verdict["base_exit_code"] == 1
    assert verdict["head_exit_code"] == 0
    assert verdict["head_summary"]["skipped"] == 1


def test_pytest_env_allowlist_strips_sensitive_ci_and_python_vars(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_env_hygiene.py": (
                "import os\n"
                "from samplepkg.calc import add\n\n"
                "def test_env_sanitized_and_repro():\n"
                "    for forbidden in (\n"
                "        'ACTIONS_RUNTIME_TOKEN',\n"
                "        'BWS_ACCESS_TOKEN',\n"
                "        'PYTHONSTARTUP',\n"
                "        'AWS_SECRET_ACCESS_KEY',\n"
                "    ):\n"
                "        assert forbidden not in os.environ\n"
                "    assert os.environ.get('PYTHONNOUSERSITE') == '1'\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
        "fix: add env hygiene verification",
    )

    rc, verdict = _run_cli(
        repo,
        base,
        head,
        extra_env={
            "ACTIONS_RUNTIME_TOKEN": "tok-should-not-leak",
            "BWS_ACCESS_TOKEN": "bws-should-not-leak",
            "PYTHONSTARTUP": "/tmp/evil_startup.py",
            "AWS_SECRET_ACCESS_KEY": "aws-should-not-leak",
        },
    )

    assert rc == 0
    assert verdict["outcome"] == "red_green_verified"
    assert verdict["qualifies"] is True


def test_archive_extraction_preserves_dotfile_names_without_lstrip_corruption(
    tmp_path: Path,
) -> None:
    """Dotfiles like .gitignore must keep their leading dot when extracted from git archive."""
    repo = tmp_path / "repo"
    base = _init_fixture_repo(repo)
    head = _commit_files(
        repo,
        {
            ".sample_dotfile": "ok\n",
            "src/samplepkg/calc.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
            "tests/test_dotfile.py": (
                "from pathlib import Path\n"
                "from samplepkg.calc import add\n\n"
                "def test_dotfile_and_fix():\n"
                "    assert add(2, 3) == 5\n"
                "    assert Path('.sample_dotfile').is_file()\n"
            ),
        },
        "fix: include dotfile in archive",
    )

    rc, verdict = _run_cli(repo, base, head)

    assert rc == 0
    assert verdict["outcome"] == "red_green_verified"
    assert verdict["qualifies"] is True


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
