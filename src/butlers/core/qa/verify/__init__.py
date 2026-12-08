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
3. **Lint**: runs ``ruff check`` on changed Python files in ``head_sha`` once
   RED passes its reproducer check.

Diffs touching ``conftest.py``, ``pyproject.toml``, pytest configs, or other
test infrastructure are flagged ``infra_touched`` and never reach
``patch_ready``. A rerun against matching
``(base_tree_digest, head_tree_digest, reproducer_nodes)`` reuses the existing
receipt idempotently.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final, Literal

from butlers.core.qa.notes import validate_reproducer_nodes
from butlers.core.qa.publication.export import SealedExport
from butlers.core.qa.verify.models import (
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    MAX_OUTPUT_TAIL_CHARS,
    DiagnosisOutcome,
    PytestOutcome,
    PytestRunReceipt,
    RuffOutcome,
    RuffRunReceipt,
    VerificationReceipt,
    _classify_pytest_run,
    _parse_junit_xml,
    _try_reuse_receipt,
    persist_verification_receipt,
)
from butlers.core.qa.verify.tree import (
    QA_EPHEMERAL_PG_DSN_ENV,
    _apply_sealed_export_onto_tree,
    _kill_process_group,
    _materialize_git_tree,
    _overlay_test_files,
    _resolve_from_git,
    _resolve_from_sealed_export,
    build_verifier_env,
    is_infra_file,
    is_test_file,
    validate_ephemeral_pg_dsn,
)

logger = logging.getLogger(__name__)

#: Prebuilt dev-dependency venv baked into the container image (Dockerfile ``qa-verifier-venv``).
PREBUILT_VERIFIER_VENV: Final[Path] = Path("/opt/butlers-verifier/.venv")
PREBUILT_VERIFIER_PYTHON: Final[Path] = PREBUILT_VERIFIER_VENV / "bin" / "python"
#: Optional env var override naming the verifier Python interpreter.
QA_VERIFIER_PYTHON_ENV: Final[str] = "QA_VERIFIER_PYTHON"

__all__ = [
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "MAX_OUTPUT_TAIL_CHARS",
    "PREBUILT_VERIFIER_PYTHON",
    "PREBUILT_VERIFIER_VENV",
    "QA_EPHEMERAL_PG_DSN_ENV",
    "QA_VERIFIER_PYTHON_ENV",
    "DiagnosisOutcome",
    "PytestOutcome",
    "PytestRunReceipt",
    "RuffOutcome",
    "RuffRunReceipt",
    "VerificationReceipt",
    "build_verifier_env",
    "is_infra_file",
    "is_test_file",
    "persist_verification_receipt",
    "resolve_ephemeral_pg_dsn",
    "resolve_verifier_python",
    "validate_ephemeral_pg_dsn",
    "verify_patch",
]


def resolve_verifier_python(
    verifier_python: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    prebuilt_python: Path = PREBUILT_VERIFIER_PYTHON,
) -> str:
    """Resolve the Python interpreter for verifier subprocesses.

    Precedence:
    1. Explicit *verifier_python* argument (e.g. ``QaDispatchConfig.verify_python``).
    2. ``QA_VERIFIER_PYTHON`` env var override when non-empty.
    3. Prebuilt container dev-venv interpreter (``/opt/butlers-verifier/.venv/bin/python``)
       when present and executable.
    4. Current interpreter (``sys.executable``) for local dev/CI runs.
    """
    if verifier_python is not None and verifier_python.strip():
        return verifier_python.strip()
    source_env = os.environ if env is None else env
    override = source_env.get(QA_VERIFIER_PYTHON_ENV, "").strip()
    if override:
        return override
    if prebuilt_python.is_file() and os.access(prebuilt_python, os.X_OK):
        return str(prebuilt_python)
    return sys.executable


def resolve_ephemeral_pg_dsn(
    ephemeral_pg_dsn: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve and loopback-validate the optional ephemeral scratch Postgres DSN."""
    if ephemeral_pg_dsn is not None and ephemeral_pg_dsn.strip():
        return validate_ephemeral_pg_dsn(ephemeral_pg_dsn)
    source_env = os.environ if env is None else env
    configured = source_env.get(QA_EPHEMERAL_PG_DSN_ENV, "").strip()
    if not configured:
        return None
    return validate_ephemeral_pg_dsn(configured)


def _sanitize_output(raw: str, strip_paths: Sequence[Path]) -> str:
    cleaned = raw
    for path in strip_paths:
        cleaned = cleaned.replace(str(path), "<worktree>")
        cleaned = cleaned.replace(str(path.resolve()), "<worktree>")
    cleaned = cleaned.strip()
    if len(cleaned) > MAX_OUTPUT_TAIL_CHARS:
        return cleaned[-MAX_OUTPUT_TAIL_CHARS:]
    return cleaned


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
    pyproject_path = tree_dir / "pyproject.toml"
    config_args = ["-c", str(pyproject_path)] if pyproject_path.is_file() else []
    exec_cmd = [
        python_exe,
        "-m",
        "pytest",
        *config_args,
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


async def verify_patch(
    *,
    repo_root: Path,
    base_sha: str | None,
    head_ref: str,
    reproducer_nodes: Sequence[str],
    sealed_export: SealedExport | None = None,
    isolated: bool = False,
    existing_receipt: VerificationReceipt | Mapping[str, Any] | None = None,
    verifier_python: str | None = None,
    ephemeral_pg_dsn: str | None = None,
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
    base_env: Mapping[str, str] | None = None,
) -> VerificationReceipt:
    """Run dispatcher-owned RED/GREEN pytest + ruff verification and return a receipt.

    Never raises on verification or subprocess failures; fails closed to
    ``diagnosis_outcome="patch_unverified"`` with a machine-readable ``reason``.
    When ``isolated=True`` and ``sealed_export is None``, fails closed without
    invoking git against ``repo_root``.
    """
    if isolated and sealed_export is None:
        return VerificationReceipt(
            diagnosis_outcome="patch_unverified",
            reason="export_unsealed",
            base_sha=base_sha,
            head_sha=None,
        )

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

    python_exe = resolve_verifier_python(verifier_python)

    try:
        resolved_ephemeral_dsn = resolve_ephemeral_pg_dsn(ephemeral_pg_dsn)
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

            red_env = build_verifier_env(
                red_dir, base_env=base_env, ephemeral_pg_dsn=resolved_ephemeral_dsn
            )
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
            if red_receipt.outcome == "pass":
                return _make_receipt("patch_unverified", "no_red", red=red_receipt)
            if red_receipt.outcome == "not_run":
                return _make_receipt("patch_unverified", "not_run", red=red_receipt)
            if red_receipt.outcome != "fail":
                return _make_receipt("patch_unverified", "red_uncertain", red=red_receipt)

            green_env = build_verifier_env(
                green_dir, base_env=base_env, ephemeral_pg_dsn=resolved_ephemeral_dsn
            )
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

            if green_receipt.outcome == "not_run":
                outcome: DiagnosisOutcome = "patch_unverified"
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
