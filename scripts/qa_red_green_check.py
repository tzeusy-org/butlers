#!/usr/bin/env python3
"""Human-authored red-then-green reproducer check for ``self-healing`` PRs (bu-ejow5p.15).

For pull requests carrying the ``self-healing`` label, independently verifies
that added or modified Python tests under ``tests/`` or ``roster/<butler>/tests/``
fail with a real runtime/assertion failure against the merge base (with ONLY
those test files overlaid, isolating all test infrastructure) and pass with
zero skips against the PR head.

Exit codes:
- 0: ``red_green_verified`` (``qualifies: true``) or ``neutral_no_tests``
     (``qualifies: false`` — no eligible test files were added or modified).
- 1: ``infra_touched`` (PR modifies test/CI/build infrastructure),
     ``unproven_fix`` (tests passed or collected zero failures at base),
     ``red_uncertain`` (base failed only via collection/import/syntax error or
     missing/error JUnit evidence),
     ``head_failed`` (tests failed, errored, skipped, or passed zero cases at head),
     ``unsafe_overlay`` (symlink/path-traversal/non-regular overlay),
     ``base_timeout`` / ``head_timeout``, or ``error``.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import posixpath
import signal
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

SCHEMA_VERSION: Final[int] = 1
DEFAULT_TIMEOUT_SECONDS: Final[int] = 240
_MAX_OUTPUT_TAIL_CHARS: Final[int] = 4000

_REGULAR_GIT_MODES: Final[frozenset[str]] = frozenset({"100644", "100755"})

#: Explicit allowlist of safe environment variables passed to untrusted PR pytest runs.
_ALLOWED_PYTEST_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "VIRTUAL_ENV",
        "UV_PYTHON",
        "TERM",
        "NO_COLOR",
        "CI",
    }
)

#: Basenames representing test, build, or CI infrastructure (aligned with qa/verify/tree.py).
_INFRA_BASENAMES: Final[frozenset[str]] = frozenset(
    {
        "conftest.py",
        "sitecustomize.py",
        "usercustomize.py",
        "pyproject.toml",
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
        "setup.cfg",
        "tox.ini",
        "ruff.toml",
        ".ruff.toml",
        ".coveragerc",
        "makefile",
        "uv.lock",
    }
)

#: Directory prefixes representing CI or shared test infrastructure.
_INFRA_PREFIXES: Final[tuple[str, ...]] = (
    ".github/",
    "src/butlers/testing/",
    "scripts/",
)

#: Failure message prefixes indicating import/syntax collection issues rather than a reproducer.
_UNCERTAIN_FAILURE_PREFIXES: Final[tuple[str, ...]] = (
    "ImportError:",
    "ModuleNotFoundError:",
    "SyntaxError:",
    "IndentationError:",
)


@dataclass(frozen=True)
class PytestSummary:
    tests: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    from_xml: bool = False
    failure_messages: tuple[str, ...] = ()

    def to_counts_dict(self) -> dict[str, int]:
        return {
            "tests": self.tests,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
        }


@dataclass(frozen=True)
class RedGreenVerdict:
    schema_version: int
    outcome: str
    qualifies: bool
    base_sha: str | None
    head_sha: str | None
    test_files: list[str]
    base_exit_code: int | None
    head_exit_code: int | None
    base_summary: dict[str, int] | None
    head_summary: dict[str, int] | None
    reason: str
    infra_files: list[str] = field(default_factory=list)
    base_output_tail: str = ""
    head_output_tail: str = ""


class UnsafePathError(RuntimeError):
    """Raised when a git path, archive member, or overlay target is unsafe."""


def _isolated_git_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ"}
    }
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    repo_root: Path,
    *args: str,
    timeout_seconds: int = 60,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        env=_isolated_git_env(),
        capture_output=True,
        timeout=timeout_seconds,
        check=False,
    )


def _is_safe_rel_posix(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return False
    parts = path.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def is_eligible_test_file(path: str) -> bool:
    """Return True if *path* is a repo-relative Python test module eligible for red/green."""
    if not _is_safe_rel_posix(path):
        return False
    parts = path.split("/")
    in_root_tests = len(parts) >= 2 and parts[0] == "tests"
    in_roster_tests = len(parts) >= 4 and parts[0] == "roster" and parts[2] == "tests"
    if not (in_root_tests or in_roster_tests):
        return False
    basename = PurePosixPath(path).name
    if not basename.endswith(".py") or basename == "conftest.py":
        return False
    return basename.startswith("test_") or basename.endswith("_test.py")


def is_infra_file(path: str) -> bool:
    """Return True if *path* touches test, build, or CI infrastructure."""
    normalized = path
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized:
        return False
    lower = normalized.lower()
    basename = PurePosixPath(lower).name
    if basename in _INFRA_BASENAMES:
        return True
    if any(lower.startswith(prefix) for prefix in _INFRA_PREFIXES):
        return True
    parts = normalized.split("/")
    in_tests = parts[0] == "tests" or (
        len(parts) >= 3 and parts[0] == "roster" and parts[2] == "tests"
    )
    if in_tests and not is_eligible_test_file(normalized):
        return True
    return False


def _parse_name_status_z(raw: bytes) -> list[tuple[str, str]]:
    if not raw:
        return []
    tokens = raw.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if len(tokens) % 2 != 0:
        raise RuntimeError("malformed git diff --name-status -z output")
    pairs: list[tuple[str, str]] = []
    for index in range(0, len(tokens), 2):
        status = tokens[index].decode("utf-8", errors="strict")
        path = tokens[index + 1].decode("utf-8", errors="strict")
        pairs.append((status, path))
    return pairs


def _extract_archive_safely(tar_bytes: bytes, dest_dir: Path) -> None:
    """Extract a git archive tarball into *dest_dir*, rejecting any escape or unsafe member."""
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        for member in archive.getmembers():
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            if not name or name == "pax_global_header":
                continue
            if not _is_safe_rel_posix(name):
                raise UnsafePathError(f"unsafe archive member path: {member.name!r}")
            target = dest_dir / name
            resolved_parent = target.parent.resolve()
            if resolved_parent != dest_resolved and dest_resolved not in resolved_parent.parents:
                raise UnsafePathError(f"archive member escapes destination: {name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if member.isreg():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = archive.extractfile(member)
                if extracted is None:
                    raise UnsafePathError(f"unreadable archive member: {name!r}")
                with extracted:
                    target.write_bytes(extracted.read())
                if member.mode & 0o111:
                    target.chmod(0o755)
                continue
            if member.issym():
                link_target = member.linkname
                if not link_target or link_target.startswith("/") or "\\" in link_target:
                    raise UnsafePathError(f"unsafe symlink target in archive: {name!r}")
                joined = posixpath.normpath(posixpath.join(posixpath.dirname(name), link_target))
                if joined == ".." or joined.startswith("../") or joined.startswith("/"):
                    raise UnsafePathError(f"symlink escapes archive root: {name!r}")
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(link_target, target)
                continue
            raise UnsafePathError(f"unsupported archive member type for {name!r}")


def _materialize_commit(repo_root: Path, commit_sha: str, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = _run_git(repo_root, "archive", "--format=tar", commit_sha)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive failed for {commit_sha}: {detail}")
    _extract_archive_safely(proc.stdout, dest_dir)


def _git_tree_blob_entry(repo_root: Path, commit_sha: str, path: str) -> tuple[str, str]:
    """Return ``(mode, oid)`` for *path* at *commit_sha*, failing closed if absent or non-blob."""
    proc = _run_git(repo_root, "ls-tree", "-z", commit_sha, "--", path)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise UnsafePathError(f"git ls-tree failed for {path!r}: {detail}")
    entries = [entry for entry in proc.stdout.split(b"\0") if entry]
    if len(entries) != 1:
        raise UnsafePathError(f"expected single tree entry for {path!r}, found {len(entries)}")
    meta, _, entry_path_bytes = entries[0].partition(b"\t")
    entry_path = entry_path_bytes.decode("utf-8", errors="strict")
    if entry_path != path:
        raise UnsafePathError(f"tree entry mismatch: expected {path!r}, got {entry_path!r}")
    parts = meta.decode("ascii", errors="strict").split(" ")
    if len(parts) != 3:
        raise UnsafePathError(f"malformed ls-tree metadata for {path!r}")
    mode, obj_type, oid = parts
    if obj_type != "blob" or mode not in _REGULAR_GIT_MODES:
        raise UnsafePathError(
            f"refusing non-regular overlay {path!r} (type={obj_type}, mode={mode})"
        )
    return mode, oid


def _overlay_test_files(
    repo_root: Path,
    head_sha: str,
    base_dir: Path,
    test_files: Sequence[str],
) -> None:
    """Copy ONLY validated regular-file test blobs from *head_sha* onto *base_dir*."""
    base_resolved = base_dir.resolve()
    for rel_path in test_files:
        if not is_eligible_test_file(rel_path):
            raise UnsafePathError(f"non-eligible overlay path: {rel_path!r}")
        mode, oid = _git_tree_blob_entry(repo_root, head_sha, rel_path)
        blob_proc = _run_git(repo_root, "cat-file", "blob", oid)
        if blob_proc.returncode != 0:
            raise UnsafePathError(f"failed to read blob {oid} for {rel_path!r}")

        current = base_dir
        parts = rel_path.split("/")
        for directory in parts[:-1]:
            current = current / directory
            if current.is_symlink():
                raise UnsafePathError(f"symlink component in overlay path: {rel_path!r}")
            current.mkdir(exist_ok=True)
        target = current / parts[-1]
        if target.is_symlink():
            raise UnsafePathError(f"symlink target in overlay path: {rel_path!r}")
        if target.is_dir():
            raise UnsafePathError(f"directory collision for overlay path: {rel_path!r}")
        resolved_target = target.resolve()
        if base_resolved not in resolved_target.parents:
            raise UnsafePathError(f"overlay target escapes base snapshot: {rel_path!r}")
        target.write_bytes(blob_proc.stdout)
        if mode == "100755":
            target.chmod(0o755)


def _build_pytest_env(tree_dir: Path) -> dict[str, str]:
    """Construct a minimal allowlisted environment for executing PR tests."""
    env = {key: value for key, value in os.environ.items() if key in _ALLOWED_PYTEST_ENV_KEYS}
    src_dir = tree_dir / "src"
    pythonpath_entries = [str(src_dir), str(tree_dir)] if src_dir.is_dir() else [str(tree_dir)]
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _should_disable_xdist(tree_dir: Path, pytest_bin: str | None) -> bool:
    pyproject = tree_dir / "pyproject.toml"
    if pyproject.is_file():
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        if "-n " in text or "pytest-xdist" in text:
            return True
    if pytest_bin is None:
        return importlib.util.find_spec("xdist") is not None
    return False


def _parse_junit_summary(junit_path: Path) -> PytestSummary:
    if not junit_path.is_file():
        return PytestSummary(from_xml=False)
    try:
        root = ET.parse(junit_path).getroot()
    except (ET.ParseError, OSError):
        return PytestSummary(from_xml=False)

    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    tests = 0
    failed = 0
    errors = 0
    skipped = 0
    failure_messages: list[str] = []
    for suite in suites:
        tests += int(suite.attrib.get("tests", 0))
        failed += int(suite.attrib.get("failures", 0))
        errors += int(suite.attrib.get("errors", 0))
        skipped += int(suite.attrib.get("skipped", 0))
        for tc in suite.findall("testcase"):
            for fail_el in tc.findall("failure"):
                msg = fail_el.attrib.get("message", "")
                if not msg and fail_el.text:
                    msg = fail_el.text.strip().splitlines()[0]
                failure_messages.append(msg)
    passed = max(0, tests - failed - errors - skipped)
    return PytestSummary(
        tests=tests,
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
        from_xml=True,
        failure_messages=tuple(failure_messages),
    )


def _all_failures_uncertain(summary: PytestSummary) -> bool:
    if not summary.failure_messages:
        return False
    return all(
        msg.lstrip().startswith(_UNCERTAIN_FAILURE_PREFIXES) for msg in summary.failure_messages
    )


def _tail(raw: str, strip_dirs: Sequence[Path]) -> str:
    cleaned = raw
    for path in strip_dirs:
        cleaned = cleaned.replace(str(path), "<snapshot>")
        cleaned = cleaned.replace(str(path.resolve()), "<snapshot>")
    cleaned = cleaned.strip()
    if len(cleaned) > _MAX_OUTPUT_TAIL_CHARS:
        return cleaned[-_MAX_OUTPUT_TAIL_CHARS:]
    return cleaned


def _run_pytest(
    *,
    tree_dir: Path,
    test_files: Sequence[str],
    junit_path: Path,
    pytest_bin: str | None,
    timeout_seconds: int,
) -> tuple[int | None, PytestSummary, str, bool]:
    cmd = [pytest_bin] if pytest_bin else [sys.executable, "-m", "pytest"]
    pyproject = tree_dir / "pyproject.toml"
    if pyproject.is_file():
        cmd.extend(["-c", str(pyproject)])
    cmd.extend(["-p", "no:cacheprovider"])
    if _should_disable_xdist(tree_dir, pytest_bin):
        cmd.extend(["-n", "0"])
    cmd.extend(["-q", "--tb=short", f"--junitxml={junit_path}", "--", *test_files])

    proc = subprocess.Popen(
        cmd,
        cwd=str(tree_dir),
        env=_build_pytest_env(tree_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        stdout_bytes, _ = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return None, PytestSummary(), f"pytest timed out after {timeout_seconds}s", True

    output = stdout_bytes.decode("utf-8", errors="replace")
    summary = _parse_junit_summary(junit_path)
    return proc.returncode, summary, _tail(output, (tree_dir,)), False


def run_red_green_check(
    *,
    repo_root: Path,
    base_ref: str,
    head_ref: str,
    pytest_bin: str | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[RedGreenVerdict, int]:
    """Execute the red-then-green check and return ``(verdict, exit_code)``."""
    head_proc = _run_git(repo_root, "rev-parse", "--verify", f"{head_ref}^{{commit}}")
    if head_proc.returncode != 0:
        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="error",
                qualifies=False,
                base_sha=None,
                head_sha=None,
                test_files=[],
                base_exit_code=None,
                head_exit_code=None,
                base_summary=None,
                head_summary=None,
                reason=f"cannot resolve head ref {head_ref!r}",
            ),
            1,
        )
    head_sha = head_proc.stdout.decode("ascii").strip()

    base_proc = _run_git(repo_root, "merge-base", base_ref, head_sha)
    if base_proc.returncode != 0:
        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="error",
                qualifies=False,
                base_sha=None,
                head_sha=head_sha,
                test_files=[],
                base_exit_code=None,
                head_exit_code=None,
                base_summary=None,
                head_summary=None,
                reason=f"cannot compute merge-base for {base_ref!r} and {head_sha}",
            ),
            1,
        )
    base_sha = base_proc.stdout.decode("ascii").strip()

    diff_proc = _run_git(
        repo_root, "diff", "--no-renames", "--name-status", "-z", base_sha, head_sha
    )
    if diff_proc.returncode != 0:
        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="error",
                qualifies=False,
                base_sha=base_sha,
                head_sha=head_sha,
                test_files=[],
                base_exit_code=None,
                head_exit_code=None,
                base_summary=None,
                head_summary=None,
                reason="git diff failed",
            ),
            1,
        )

    changed = _parse_name_status_z(diff_proc.stdout)

    # Reject any PR that modifies test, build, or CI infrastructure (fail closed).
    infra_files = sorted({path for _status, path in changed if is_infra_file(path)})
    if infra_files:
        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="infra_touched",
                qualifies=False,
                base_sha=base_sha,
                head_sha=head_sha,
                test_files=[],
                base_exit_code=None,
                head_exit_code=None,
                base_summary=None,
                head_summary=None,
                infra_files=infra_files,
                reason=(
                    "PR touches test, build, or CI infrastructure files; "
                    "red-green verification refused"
                ),
            ),
            1,
        )

    test_files: list[str] = []
    for status, path in changed:
        if not is_eligible_test_file(path):
            continue
        if status == "T":
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="unsafe_overlay",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=[path],
                    base_exit_code=None,
                    head_exit_code=None,
                    base_summary=None,
                    head_summary=None,
                    reason=f"type-changed test file refused: {path}",
                ),
                1,
            )
        if status in {"A", "M"}:
            test_files.append(path)

    test_files.sort()
    if not test_files:
        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="neutral_no_tests",
                qualifies=False,
                base_sha=base_sha,
                head_sha=head_sha,
                test_files=[],
                base_exit_code=None,
                head_exit_code=None,
                base_summary=None,
                head_summary=None,
                reason="no eligible test files added or modified; neutral non-qualifying check",
            ),
            0,
        )

    with tempfile.TemporaryDirectory(prefix="qa-red-green-") as tmp_root:
        tmp = Path(tmp_root)
        base_dir = tmp / "base"
        head_dir = tmp / "head"
        base_junit = tmp / "base-junit.xml"
        head_junit = tmp / "head-junit.xml"

        try:
            _materialize_commit(repo_root, base_sha, base_dir)
            _overlay_test_files(repo_root, head_sha, base_dir, test_files)
            _materialize_commit(repo_root, head_sha, head_dir)
        except UnsafePathError as exc:
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="unsafe_overlay",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=None,
                    head_exit_code=None,
                    base_summary=None,
                    head_summary=None,
                    reason=str(exc),
                ),
                1,
            )

        base_rc, base_summary, base_tail, base_timed_out = _run_pytest(
            tree_dir=base_dir,
            test_files=test_files,
            junit_path=base_junit,
            pytest_bin=pytest_bin,
            timeout_seconds=timeout_seconds,
        )
        if base_timed_out:
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="base_timeout",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=None,
                    head_exit_code=None,
                    base_summary=base_summary.to_counts_dict(),
                    head_summary=None,
                    reason="pytest timed out during base (red) phase",
                    base_output_tail=base_tail,
                ),
                1,
            )

        if base_rc in {0, 5}:
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="unproven_fix",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=base_rc,
                    head_exit_code=None,
                    base_summary=base_summary.to_counts_dict(),
                    head_summary=None,
                    reason="reproducer tests did not fail against merge base",
                    base_output_tail=base_tail,
                ),
                1,
            )

        if (
            base_rc != 1
            or not base_summary.from_xml
            or base_summary.errors > 0
            or base_summary.failed < 1
            or _all_failures_uncertain(base_summary)
        ):
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="red_uncertain",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=base_rc,
                    head_exit_code=None,
                    base_summary=base_summary.to_counts_dict(),
                    head_summary=None,
                    reason=(
                        "base (red) phase did not produce a verified non-import/non-syntax "
                        "test failure"
                    ),
                    base_output_tail=base_tail,
                ),
                1,
            )

        head_rc, head_summary, head_tail, head_timed_out = _run_pytest(
            tree_dir=head_dir,
            test_files=test_files,
            junit_path=head_junit,
            pytest_bin=pytest_bin,
            timeout_seconds=timeout_seconds,
        )
        if head_timed_out:
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="head_timeout",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=base_rc,
                    head_exit_code=None,
                    base_summary=base_summary.to_counts_dict(),
                    head_summary=head_summary.to_counts_dict(),
                    reason="pytest timed out during head (green) phase",
                    base_output_tail=base_tail,
                    head_output_tail=head_tail,
                ),
                1,
            )

        if (
            head_rc != 0
            or not head_summary.from_xml
            or head_summary.passed < 1
            or head_summary.failed > 0
            or head_summary.errors > 0
            or head_summary.skipped > 0
        ):
            return (
                RedGreenVerdict(
                    schema_version=SCHEMA_VERSION,
                    outcome="head_failed",
                    qualifies=False,
                    base_sha=base_sha,
                    head_sha=head_sha,
                    test_files=test_files,
                    base_exit_code=base_rc,
                    head_exit_code=head_rc,
                    base_summary=base_summary.to_counts_dict(),
                    head_summary=head_summary.to_counts_dict(),
                    reason=(
                        "reproducer tests failed, skipped, errored, or passed zero tests "
                        "against PR head"
                    ),
                    base_output_tail=base_tail,
                    head_output_tail=head_tail,
                ),
                1,
            )

        return (
            RedGreenVerdict(
                schema_version=SCHEMA_VERSION,
                outcome="red_green_verified",
                qualifies=True,
                base_sha=base_sha,
                head_sha=head_sha,
                test_files=test_files,
                base_exit_code=base_rc,
                head_exit_code=head_rc,
                base_summary=base_summary.to_counts_dict(),
                head_summary=head_summary.to_counts_dict(),
                reason="reproducer tests failed at merge base and passed at PR head",
                base_output_tail=base_tail,
                head_output_tail=head_tail,
            ),
            0,
        )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify added/modified tests fail at base and pass at head."
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd(), help="Git repository root.")
    parser.add_argument("--base-ref", required=True, help="Base git ref or commit SHA.")
    parser.add_argument("--head-ref", required=True, help="Head git ref or commit SHA.")
    parser.add_argument(
        "--pytest-bin",
        default=None,
        help="Optional pytest executable; defaults to '<sys.executable> -m pytest'.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON verdict.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Per-phase pytest timeout in seconds.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    verdict, exit_code = run_red_green_check(
        repo_root=args.repo_root.resolve(),
        base_ref=args.base_ref,
        head_ref=args.head_ref,
        pytest_bin=args.pytest_bin,
        timeout_seconds=args.timeout_seconds,
    )
    payload = json.dumps(asdict(verdict), indent=2, sort_keys=True) + "\n"
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(payload, encoding="utf-8")
    sys.stdout.write(payload)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
