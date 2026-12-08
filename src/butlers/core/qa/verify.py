"""Dispatcher-executed red/green verification for QA self-healing patches.

After a QA investigation agent exits with commits, trusted dispatcher code
independently verifies the proposed patch on a clean materialized tree using
the sanitized agent environment (zero ``DB_*``/``BUTLERS_*`` variables):

1. **RED**: materializes ``base_sha`` overlaid with ONLY the test-file hunks
   from ``base_sha..head_sha`` and runs ``python -m pytest <nodes> -p no:cacheprovider``.
   The reproducer nodes must fail on an assertion/runtime failure (not a
   collection/import error and not a skip).
2. **GREEN**: materializes ``head_sha`` and runs the same pytest nodes. Every
   node must pass with zero skips and zero errors.
3. **Lint**: runs ``ruff check`` on changed Python files in ``head_sha``.

Diffs touching ``conftest.py``, ``pyproject.toml``, or other test infrastructure
are flagged ``infra_touched`` and never reach ``patch_ready``. A rerun against
matching ``(base_tree_digest, head_tree_digest, reproducer_nodes)`` reuses the
existing receipt idempotently.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import signal
import sys
import tarfile
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from butlers.core.git_env import isolated_git_env
from butlers.core.qa.notes import is_test_module_path, validate_reproducer_nodes
from butlers.core.qa.publication.diff_snapshot import _Objects, _walk
from butlers.core.qa.publication.export import (
    MAX_EXPORT_WORK_BYTES,
    SealedExport,
    _parse_commit,
)
from butlers.core.qa.publication.object_store import ObjectStore

logger = logging.getLogger(__name__)

#: Default wall-clock cap (5 minutes) per verifier subprocess run.
DEFAULT_VERIFY_TIMEOUT_SECONDS: Final[float] = 300.0
#: Maximum characters retained from subprocess combined stdout/stderr in a receipt.
MAX_OUTPUT_TAIL_CHARS: Final[int] = 4000

#: Blocked env var prefixes stripped in defense-in-depth inside ``build_verifier_env``.
_BLOCKED_VERIFIER_PREFIXES: Final[tuple[str, ...]] = (
    "BUTLERS_",
    "DATABASE_",
    "POSTGRES_",
    "DB_",
    "PG",
    "TELEGRAM_",
    "GOOGLE_",
    "OPENAI_",
    "ANTHROPIC_",
    "CLAUDE_",
)

#: Basenames that always represent build/test infrastructure requiring human review.
_INFRA_BASENAMES: Final[frozenset[str]] = frozenset(
    {
        "conftest.py",
        "sitecustomize.py",
        "usercustomize.py",
        "pyproject.toml",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        "ruff.toml",
        ".ruff.toml",
        ".coveragerc",
        "Makefile",
        "uv.lock",
    }
)

#: Directory prefixes that always represent CI or shared test infrastructure.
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

#: Verdicts that represent transient verifier errors rather than deterministic tree outcomes.
_NON_REUSABLE_REASONS: Final[frozenset[str]] = frozenset({"verify_timeout", "verifier_error"})

_SUMMARY_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)\b")

PytestOutcome = Literal["fail", "pass", "red_uncertain", "not_run", "timeout", "error"]
RuffOutcome = Literal["pass", "fail", "skipped", "timeout", "error"]
DiagnosisOutcome = Literal["patch_ready", "patch_unverified"]


class _ReceiptModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PytestRunReceipt(_ReceiptModel):
    """Execution receipt for a single RED or GREEN pytest invocation."""

    command: list[str]
    exit_code: int | None = None
    duration_ms: int = 0
    outcome: PytestOutcome
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    timed_out: bool = False
    output_tail: str = ""


class RuffRunReceipt(_ReceiptModel):
    """Execution receipt for ``ruff check`` on changed Python files."""

    command: list[str]
    exit_code: int | None = None
    duration_ms: int = 0
    outcome: RuffOutcome
    changed_python_files: list[str] = Field(default_factory=list)
    timed_out: bool = False
    output_tail: str = ""


class VerificationReceipt(_ReceiptModel):
    """Trusted dispatcher-executed verification receipt for one QA patch."""

    schema_version: Literal[1] = 1
    diagnosis_outcome: DiagnosisOutcome
    reason: str
    base_sha: str | None = None
    head_sha: str | None = None
    base_tree_digest: str | None = None
    head_tree_digest: str | None = None
    reproducer_nodes: list[str] = Field(default_factory=list)
    infra_touched: bool = False
    infra_touched_files: list[str] = Field(default_factory=list)
    red: PytestRunReceipt | None = None
    green: PytestRunReceipt | None = None
    ruff: RuffRunReceipt | None = None
    reused: bool = False
    verified_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def summary_dict(self) -> dict[str, Any]:
        """Compact summary safe for QA journal event data."""
        return {
            "diagnosis_outcome": self.diagnosis_outcome,
            "reason": self.reason,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "base_tree_digest": self.base_tree_digest,
            "head_tree_digest": self.head_tree_digest,
            "reproducer_nodes": list(self.reproducer_nodes),
            "infra_touched": self.infra_touched,
            "infra_touched_files": list(self.infra_touched_files),
            "red_exit_code": self.red.exit_code if self.red else None,
            "red_outcome": self.red.outcome if self.red else None,
            "green_exit_code": self.green.exit_code if self.green else None,
            "green_outcome": self.green.outcome if self.green else None,
            "ruff_outcome": self.ruff.outcome if self.ruff else None,
            "reused": self.reused,
        }


def is_test_file(path: str) -> bool:
    """Return True if *path* is a pure Python test file eligible for the RED overlay."""
    return is_test_module_path(path)


def is_infra_file(path: str) -> bool:
    """Return True if *path* touches test, build, or CI infrastructure requiring review."""
    normalized = path.lstrip("./")
    if not normalized:
        return False
    basename = PurePosixPath(normalized).name
    if basename in _INFRA_BASENAMES:
        return True
    if any(normalized.startswith(prefix) for prefix in _INFRA_PREFIXES):
        return True
    parts = normalized.split("/")
    in_tests = parts[0] == "tests" or (
        len(parts) >= 3 and parts[0] == "roster" and parts[2] == "tests"
    )
    # Any non-test file inside tests/ (conftest, fixtures, helpers, __init__.py) is test infra.
    if in_tests and not is_test_module_path(normalized):
        return True
    return False


def build_verifier_env(
    tree_dir: Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build sanitized verifier env from ``build_agent_env`` with ``PYTHONPATH`` pinned."""
    if base_env is None:
        from butlers.core.qa.dispatch import build_agent_env

        env = build_agent_env()
    else:
        env = dict(base_env)

    for key in list(env):
        upper = key.upper()
        if upper == "GH_TOKEN" or upper.startswith(_BLOCKED_VERIFIER_PREFIXES):
            del env[key]

    src_dir = tree_dir / "src"
    pythonpath_parts = [str(src_dir), str(tree_dir)] if src_dir.is_dir() else [str(tree_dir)]
    env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


@dataclass(frozen=True)
class _RepoRevisionInfo:
    base_sha: str
    head_sha: str
    base_tree_digest: str
    head_tree_digest: str
    changed_files: tuple[str, ...]


async def _run_git(
    repo_root: Path,
    *args: str,
    timeout_seconds: float = 60.0,
) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(repo_root),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=isolated_git_env(),
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        await _kill_process_group(proc)
        raise
    return proc.returncode or 0, stdout, stderr


async def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await proc.wait()
    except Exception:  # noqa: BLE001
        pass


def _resolve_from_sealed_export(
    repo_root: Path,
    sealed_export: SealedExport,
) -> _RepoRevisionInfo:
    sealed_export.verify()
    base_objects_dir = repo_root / ".git" / "objects"
    with ObjectStore(base_objects_dir, work_budget=MAX_EXPORT_WORK_BYTES) as store:
        objects = _Objects(sealed_export, store)
        base_tree = _parse_commit(objects.read(sealed_export.base_sha, "commit")).tree
        head_tree = _parse_commit(objects.read(sealed_export.head_sha, "commit")).tree
        changes = _walk(objects, base_tree, head_tree)
    return _RepoRevisionInfo(
        base_sha=sealed_export.base_sha,
        head_sha=sealed_export.head_sha,
        base_tree_digest=base_tree,
        head_tree_digest=head_tree,
        changed_files=tuple(change.path for change in changes),
    )


async def _resolve_from_git(
    repo_root: Path,
    base_sha: str | None,
    head_ref: str,
) -> _RepoRevisionInfo:
    rc_head, out_head, _ = await _run_git(
        repo_root, "rev-parse", "--verify", f"{head_ref}^{{commit}}"
    )
    if rc_head != 0:
        raise RuntimeError(f"unable to resolve head revision {head_ref!r}")
    resolved_head = out_head.decode("utf-8", errors="replace").strip()

    if base_sha:
        rc_base, out_base, _ = await _run_git(
            repo_root, "rev-parse", "--verify", f"{base_sha}^{{commit}}"
        )
        if rc_base != 0:
            raise RuntimeError(f"unable to resolve base revision {base_sha!r}")
        resolved_base = out_base.decode("utf-8", errors="replace").strip()
    else:
        rc_mb, out_mb, _ = await _run_git(repo_root, "merge-base", "main", resolved_head)
        if rc_mb != 0:
            raise RuntimeError("unable to resolve base revision without base_sha")
        resolved_base = out_mb.decode("utf-8", errors="replace").strip()

    rc_bt, out_bt, _ = await _run_git(
        repo_root, "rev-parse", "--verify", f"{resolved_base}^{{tree}}"
    )
    rc_ht, out_ht, _ = await _run_git(
        repo_root, "rev-parse", "--verify", f"{resolved_head}^{{tree}}"
    )
    if rc_bt != 0 or rc_ht != 0:
        raise RuntimeError("unable to resolve git tree digests")

    rc_diff, out_diff, _ = await _run_git(
        repo_root,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--name-only",
        resolved_base,
        resolved_head,
    )
    if rc_diff != 0:
        raise RuntimeError("unable to enumerate changed files")
    changed = tuple(
        line.strip()
        for line in out_diff.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    )
    return _RepoRevisionInfo(
        base_sha=resolved_base,
        head_sha=resolved_head,
        base_tree_digest=out_bt.decode("utf-8", errors="replace").strip(),
        head_tree_digest=out_ht.decode("utf-8", errors="replace").strip(),
        changed_files=changed,
    )


def _extract_tar_bytes(tar_bytes: bytes, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        archive.extractall(dest, filter="data")


async def _materialize_git_tree(repo_root: Path, sha: str, dest: Path) -> None:
    rc, tar_bytes, stderr = await _run_git(repo_root, "archive", "--format=tar", sha)
    if rc != 0:
        msg = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git archive failed for {sha[:12]}: {msg}")
    await asyncio.to_thread(_extract_tar_bytes, tar_bytes, dest)


def _apply_sealed_export_onto_tree(
    repo_root: Path,
    sealed_export: SealedExport,
    base_dir: Path,
    green_dir: Path,
) -> None:
    shutil.copytree(base_dir, green_dir, symlinks=True)
    base_objects_dir = repo_root / ".git" / "objects"
    green_resolved = green_dir.resolve()
    with ObjectStore(base_objects_dir, work_budget=MAX_EXPORT_WORK_BYTES) as store:
        objects = _Objects(sealed_export, store)
        base_tree = _parse_commit(objects.read(sealed_export.base_sha, "commit")).tree
        head_tree = _parse_commit(objects.read(sealed_export.head_sha, "commit")).tree
        changes = _walk(objects, base_tree, head_tree)
        for change in changes:
            target = (green_dir / change.path).resolve()
            if green_resolved not in target.parents:
                raise RuntimeError(f"unsafe export path: {change.path!r}")
            if change.new is None:
                if target.exists() or target.is_symlink():
                    target.unlink()
            else:
                data = objects.read(change.new, "blob")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)


def _overlay_test_files(
    base_dir: Path,
    green_dir: Path,
    red_dir: Path,
    changed_files: Sequence[str],
) -> None:
    shutil.copytree(base_dir, red_dir, symlinks=True)
    red_resolved = red_dir.resolve()
    green_resolved = green_dir.resolve()
    for rel_path in changed_files:
        if not is_test_file(rel_path):
            continue
        src = (green_dir / rel_path).resolve()
        dst = (red_dir / rel_path).resolve()
        if green_resolved not in src.parents or red_resolved not in dst.parents:
            raise RuntimeError(f"unsafe test overlay path: {rel_path!r}")
        if src.exists() and not src.is_symlink():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        elif dst.exists() or dst.is_symlink():
            dst.unlink()


def _sanitize_output(raw: str, strip_paths: Sequence[Path]) -> str:
    cleaned = raw
    for path in strip_paths:
        cleaned = cleaned.replace(str(path), "<worktree>")
        cleaned = cleaned.replace(str(path.resolve()), "<worktree>")
    cleaned = cleaned.strip()
    if len(cleaned) > MAX_OUTPUT_TAIL_CHARS:
        return cleaned[-MAX_OUTPUT_TAIL_CHARS:]
    return cleaned


@dataclass(frozen=True)
class _ParsedJunit:
    tests: int
    passed: int
    failed: int
    errors: int
    skipped: int
    failure_messages: tuple[str, ...]
    from_xml: bool


def _parse_junit_xml(junit_path: Path, combined_output: str) -> _ParsedJunit:
    if junit_path.is_file():
        try:
            root = ET.fromstring(junit_path.read_text(encoding="utf-8", errors="replace"))
            suites = root.findall("testsuite") if root.tag == "testsuites" else [root]
            tests = 0
            failures = 0
            errors = 0
            skipped = 0
            failure_messages: list[str] = []
            for suite in suites:
                tests += int(suite.attrib.get("tests", "0"))
                failures += int(suite.attrib.get("failures", "0"))
                errors += int(suite.attrib.get("errors", "0"))
                skipped += int(suite.attrib.get("skipped", "0"))
                for tc in suite.findall("testcase"):
                    for fail_el in tc.findall("failure"):
                        failure_messages.append(fail_el.attrib.get("message", ""))
            passed = max(0, tests - failures - errors - skipped)
            return _ParsedJunit(
                tests=tests,
                passed=passed,
                failed=failures,
                errors=errors,
                skipped=skipped,
                failure_messages=tuple(failure_messages),
                from_xml=True,
            )
        except (ET.ParseError, ValueError, OSError):
            pass

    # Fallback: parse pytest summary line when junitxml was not produced (e.g. rc=4 usage error).
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for line in reversed(combined_output.splitlines()):
        matches = _SUMMARY_COUNT_RE.findall(line)
        if matches:
            for num_str, label in matches:
                num = int(num_str)
                if label in ("error", "errors"):
                    counts["errors"] += num
                elif label in ("skipped", "xfailed"):
                    counts["skipped"] += num
                elif label == "xpassed":
                    counts["passed"] += num
                elif label in counts:
                    counts[label] += num
            break
    total = counts["passed"] + counts["failed"] + counts["errors"] + counts["skipped"]
    return _ParsedJunit(
        tests=total,
        passed=counts["passed"],
        failed=counts["failed"],
        errors=counts["errors"],
        skipped=counts["skipped"],
        failure_messages=(),
        from_xml=False,
    )


def _all_failures_uncertain(parsed: _ParsedJunit) -> bool:
    if not parsed.failure_messages:
        return False
    return all(
        msg.lstrip().startswith(_UNCERTAIN_FAILURE_PREFIXES) for msg in parsed.failure_messages
    )


def _classify_pytest_run(
    *,
    phase: Literal["red", "green"],
    exit_code: int,
    parsed: _ParsedJunit,
) -> PytestOutcome:
    # Collection / usage / internal errors are never a valid assertion failure or pass.
    if exit_code in (2, 3, 4):
        return "red_uncertain" if phase == "red" else "error"
    if parsed.errors > 0:
        return "red_uncertain" if phase == "red" else "fail"
    # Skipped tests or zero executed tests count as not_run, never pass (or red).
    if exit_code == 5 or parsed.skipped > 0 or parsed.tests == 0 or not parsed.from_xml:
        return "not_run"
    if exit_code == 0:
        if parsed.passed >= 1 and parsed.failed == 0:
            return "pass"
        return "not_run"
    if exit_code == 1:
        if parsed.failed >= 1:
            if phase == "red" and _all_failures_uncertain(parsed):
                return "red_uncertain"
            return "fail"
        return "red_uncertain" if phase == "red" else "fail"
    return "error"


async def _run_pytest_phase(
    *,
    phase: Literal["red", "green"],
    tree_dir: Path,
    junit_path: Path,
    nodes: Sequence[str],
    python_exe: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    strip_paths: Sequence[Path],
) -> PytestRunReceipt:
    operator_cmd = ["python", "-m", "pytest", *nodes, "-p", "no:cacheprovider", "-n", "0"]
    exec_cmd = [
        python_exe,
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-n",
        "0",
        "--tb=short",
        f"--junitxml={junit_path}",
        "--",
        *nodes,
    ]
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *exec_cmd,
        cwd=str(tree_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=dict(env),
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        await _kill_process_group(proc)
        duration_ms = int((time.monotonic() - start) * 1000)
        return PytestRunReceipt(
            command=operator_cmd,
            exit_code=None,
            duration_ms=duration_ms,
            outcome="timeout",
            timed_out=True,
            output_tail=f"pytest timed out after {timeout_seconds:.1f}s",
        )

    duration_ms = int((time.monotonic() - start) * 1000)
    exit_code = proc.returncode if proc.returncode is not None else -1
    raw_output = stdout.decode("utf-8", errors="replace")
    parsed = _parse_junit_xml(junit_path, raw_output)
    outcome = _classify_pytest_run(phase=phase, exit_code=exit_code, parsed=parsed)
    return PytestRunReceipt(
        command=operator_cmd,
        exit_code=exit_code,
        duration_ms=duration_ms,
        outcome=outcome,
        passed=parsed.passed,
        failed=parsed.failed,
        errors=parsed.errors,
        skipped=parsed.skipped,
        timed_out=False,
        output_tail=_sanitize_output(raw_output, strip_paths),
    )


def _resolve_ruff_binary(python_exe: str) -> str | None:
    sibling = Path(python_exe).with_name("ruff")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return shutil.which("ruff")


async def _run_ruff_check(
    *,
    green_dir: Path,
    changed_files: Sequence[str],
    python_exe: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    strip_paths: Sequence[Path],
) -> RuffRunReceipt:
    py_files = [
        p
        for p in changed_files
        if p.endswith(".py") and (green_dir / p).is_file() and not (green_dir / p).is_symlink()
    ]
    if not py_files:
        return RuffRunReceipt(
            command=[],
            exit_code=0,
            duration_ms=0,
            outcome="skipped",
            changed_python_files=[],
        )

    ruff_bin = _resolve_ruff_binary(python_exe)
    operator_cmd = ["ruff", "check", *py_files]
    if ruff_bin is None:
        return RuffRunReceipt(
            command=operator_cmd,
            exit_code=None,
            duration_ms=0,
            outcome="skipped",
            changed_python_files=py_files,
            output_tail="ruff executable not found in verifier environment",
        )

    exec_cmd = [ruff_bin, "check", "--", *py_files]
    start = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *exec_cmd,
        cwd=str(green_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=dict(env),
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        await _kill_process_group(proc)
        duration_ms = int((time.monotonic() - start) * 1000)
        return RuffRunReceipt(
            command=operator_cmd,
            exit_code=None,
            duration_ms=duration_ms,
            outcome="timeout",
            changed_python_files=py_files,
            timed_out=True,
            output_tail=f"ruff timed out after {timeout_seconds:.1f}s",
        )

    duration_ms = int((time.monotonic() - start) * 1000)
    exit_code = proc.returncode if proc.returncode is not None else -1
    raw_output = stdout.decode("utf-8", errors="replace")
    return RuffRunReceipt(
        command=operator_cmd,
        exit_code=exit_code,
        duration_ms=duration_ms,
        outcome="pass" if exit_code == 0 else "fail",
        changed_python_files=py_files,
        timed_out=False,
        output_tail=_sanitize_output(raw_output, strip_paths),
    )


def _try_reuse_receipt(
    existing_receipt: VerificationReceipt | Mapping[str, Any] | None,
    *,
    base_tree_digest: str,
    head_tree_digest: str,
    reproducer_nodes: list[str],
) -> VerificationReceipt | None:
    if existing_receipt is None:
        return None
    if isinstance(existing_receipt, VerificationReceipt):
        candidate = existing_receipt
    elif isinstance(existing_receipt, Mapping):
        try:
            candidate = VerificationReceipt.model_validate(existing_receipt)
        except ValidationError:
            return None
    else:
        return None

    if candidate.reason in _NON_REUSABLE_REASONS:
        return None
    if (
        candidate.base_tree_digest == base_tree_digest
        and candidate.head_tree_digest == head_tree_digest
        and candidate.reproducer_nodes == reproducer_nodes
    ):
        return candidate.model_copy(update={"reused": True})
    return None


async def verify_patch(
    *,
    repo_root: Path,
    base_sha: str | None,
    head_ref: str,
    reproducer_nodes: Sequence[str],
    sealed_export: SealedExport | None = None,
    existing_receipt: VerificationReceipt | Mapping[str, Any] | None = None,
    verifier_python: str | None = None,
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
    base_env: Mapping[str, str] | None = None,
) -> VerificationReceipt:
    """Run dispatcher-owned RED/GREEN pytest + ruff verification and return a receipt.

    Never raises on verification or subprocess failures; fails closed to
    ``diagnosis_outcome="patch_unverified"`` with a machine-readable ``reason``.
    """
    try:
        rev = (
            await asyncio.to_thread(_resolve_from_sealed_export, repo_root, sealed_export)
            if sealed_export is not None
            else await _resolve_from_git(repo_root, base_sha, head_ref)
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on unreadable git state
        logger.warning("QA verifier could not resolve revisions: %s", type(exc).__name__)
        return VerificationReceipt(
            diagnosis_outcome="patch_unverified",
            reason="verifier_error",
            base_sha=base_sha,
            head_sha=None,
        )

    infra_touched_files = sorted(p for p in rev.changed_files if is_infra_file(p))
    infra_touched = bool(infra_touched_files)

    invalid_nodes = False
    validated_nodes: list[str] = []
    try:
        validated_nodes = validate_reproducer_nodes(list(reproducer_nodes))
    except ValueError:
        invalid_nodes = True

    def _make_receipt(
        outcome: DiagnosisOutcome,
        reason: str,
        *,
        nodes: list[str] | None = None,
        infra: bool = False,
        infra_files: list[str] | None = None,
        red: PytestRunReceipt | None = None,
        green: PytestRunReceipt | None = None,
        ruff: RuffRunReceipt | None = None,
    ) -> VerificationReceipt:
        return VerificationReceipt(
            diagnosis_outcome=outcome,
            reason=reason,
            base_sha=rev.base_sha,
            head_sha=rev.head_sha,
            base_tree_digest=rev.base_tree_digest,
            head_tree_digest=rev.head_tree_digest,
            reproducer_nodes=validated_nodes if nodes is None else nodes,
            infra_touched=infra,
            infra_touched_files=infra_files or [],
            red=red,
            green=green,
            ruff=ruff,
        )

    if not invalid_nodes:
        reused = _try_reuse_receipt(
            existing_receipt,
            base_tree_digest=rev.base_tree_digest,
            head_tree_digest=rev.head_tree_digest,
            reproducer_nodes=validated_nodes,
        )
        if reused is not None:
            return reused

    if infra_touched:
        return _make_receipt(
            "patch_unverified", "infra_touched", infra=True, infra_files=infra_touched_files
        )
    if invalid_nodes:
        return _make_receipt("patch_unverified", "invalid_reproducer_nodes", nodes=[])
    if not validated_nodes:
        return _make_receipt("patch_unverified", "no_reproducer", nodes=[])

    python_exe = verifier_python or sys.executable

    try:
        with tempfile.TemporaryDirectory(prefix="qa-verify-") as tmp_str:
            tmp_dir = Path(tmp_str)
            base_dir = tmp_dir / "base"
            green_dir = tmp_dir / "green"
            red_dir = tmp_dir / "red"
            strip_paths = (red_dir, green_dir, base_dir, tmp_dir)

            await _materialize_git_tree(repo_root, rev.base_sha, base_dir)
            if sealed_export is not None:
                await asyncio.to_thread(
                    _apply_sealed_export_onto_tree, repo_root, sealed_export, base_dir, green_dir
                )
            else:
                await _materialize_git_tree(repo_root, rev.head_sha, green_dir)
            await asyncio.to_thread(
                _overlay_test_files, base_dir, green_dir, red_dir, rev.changed_files
            )

            red_env = build_verifier_env(red_dir, base_env=base_env)
            red_receipt = await _run_pytest_phase(
                phase="red",
                tree_dir=red_dir,
                junit_path=tmp_dir / "red.xml",
                nodes=validated_nodes,
                python_exe=python_exe,
                env=red_env,
                timeout_seconds=timeout_seconds,
                strip_paths=strip_paths,
            )
            if red_receipt.outcome == "timeout":
                return _make_receipt("patch_unverified", "verify_timeout", red=red_receipt)

            green_env = build_verifier_env(green_dir, base_env=base_env)
            green_receipt: PytestRunReceipt | None = None
            if red_receipt.outcome == "fail":
                green_receipt = await _run_pytest_phase(
                    phase="green",
                    tree_dir=green_dir,
                    junit_path=tmp_dir / "green.xml",
                    nodes=validated_nodes,
                    python_exe=python_exe,
                    env=green_env,
                    timeout_seconds=timeout_seconds,
                    strip_paths=strip_paths,
                )
                if green_receipt.outcome == "timeout":
                    return _make_receipt(
                        "patch_unverified", "verify_timeout", red=red_receipt, green=green_receipt
                    )

            ruff_receipt = await _run_ruff_check(
                green_dir=green_dir,
                changed_files=rev.changed_files,
                python_exe=python_exe,
                env=green_env,
                timeout_seconds=timeout_seconds,
                strip_paths=strip_paths,
            )
            if ruff_receipt.timed_out:
                return _make_receipt(
                    "patch_unverified",
                    "verify_timeout",
                    red=red_receipt,
                    green=green_receipt,
                    ruff=ruff_receipt,
                )

            if red_receipt.outcome == "pass":
                outcome: DiagnosisOutcome = "patch_unverified"
                reason = "no_red"
            elif red_receipt.outcome == "not_run":
                outcome = "patch_unverified"
                reason = "not_run"
            elif red_receipt.outcome != "fail":
                outcome = "patch_unverified"
                reason = "red_uncertain"
            elif green_receipt is None or green_receipt.outcome == "not_run":
                outcome = "patch_unverified"
                reason = "not_run"
            elif green_receipt.outcome == "pass":
                outcome = "patch_ready"
                reason = "verified"
            else:
                outcome = "patch_unverified"
                reason = "green_failed"

            return _make_receipt(
                outcome, reason, red=red_receipt, green=green_receipt, ruff=ruff_receipt
            )
    except Exception as exc:  # noqa: BLE001 - fail closed on unexpected verifier error
        logger.warning("QA verifier failed unexpectedly: %s", type(exc).__name__)
        return _make_receipt("patch_unverified", "verifier_error")


async def persist_verification_receipt(
    pool: Any,
    attempt_id: uuid.UUID,
    receipt: VerificationReceipt,
) -> None:
    """Persist a verification receipt on the attempt's finding(s) in ``structured_evidence``."""
    await pool.execute(
        """
        UPDATE public.qa_findings
        SET structured_evidence = jsonb_set(
                COALESCE(structured_evidence, '{}'::jsonb),
                '{verification_receipt}',
                $2,
                true
            )
        WHERE healing_attempt_id = $1
        """,
        attempt_id,
        receipt.model_dump(mode="json"),
    )
