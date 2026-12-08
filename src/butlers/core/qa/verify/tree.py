"""Sanitized verifier environment, infra-file policy, and git/export tree materialization."""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import signal
import tarfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from butlers.core.git_env import isolated_git_env
from butlers.core.qa.notes import is_test_module_path
from butlers.core.qa.publication.diff_snapshot import _Objects, _walk
from butlers.core.qa.publication.export import (
    MAX_EXPORT_WORK_BYTES,
    SealedExport,
    _parse_commit,
)
from butlers.core.qa.publication.object_store import ObjectStore

#: Blocked env var prefixes stripped in defense-in-depth inside ``build_verifier_env``.
_BLOCKED_VERIFIER_PREFIXES: Final[tuple[str, ...]] = (
    "BUTLERS_",
    "DATABASE_",
    "POSTGRES_",
    "DB_",
    "PG",
    "GITHUB_",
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
        "pytest.toml",
        ".pytest.toml",
        "pytest.ini",
        ".pytest.ini",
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


def is_test_file(path: str) -> bool:
    """Return True if *path* is a pure Python test file eligible for the RED overlay."""
    return is_test_module_path(path)


def is_infra_file(path: str) -> bool:
    """Return True if *path* touches test, build, or CI infrastructure requiring review."""
    normalized = path
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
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
    if in_tests and not is_test_module_path(normalized):
        return True
    return False


#: Env var carrying an explicit loopback-only ephemeral scratch Postgres DSN for
#: the QA verifier and isolated investigator pods (bu-ejow5p.24). Kept outside
#: ``_BLOCKED_VERIFIER_PREFIXES`` so sanitized verifier env assertions hold.
QA_EPHEMERAL_PG_DSN_ENV: Final[str] = "QA_EPHEMERAL_PG_DSN"

_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_DEFAULT_POSTGRES_PORT: Final[int] = 5432


def validate_ephemeral_pg_dsn(raw: str) -> str:
    """Validate and canonically reconstruct a loopback-only PostgreSQL DSN.

    Rejects control characters (before stripping), URI fragments (``#``, which
    libpq parses differently from RFC 3986 ``urlsplit``), non-loopback hosts,
    invalid ports, missing usernames, and any query parameter other than
    ``sslmode=disable``. Returns a canonical URL rebuilt strictly from the
    validated components so no unparsed suffix can reach libpq.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("ephemeral Postgres DSN must not contain control characters")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("ephemeral Postgres DSN must be non-empty printable text")
    if "#" in cleaned:
        raise ValueError("ephemeral Postgres DSN must not contain a URI fragment")
    parsed = urlsplit(cleaned)
    if parsed.fragment:
        raise ValueError("ephemeral Postgres DSN must not contain a URI fragment")
    if parsed.scheme.lower() not in {"postgresql", "postgres"}:
        raise ValueError("ephemeral Postgres DSN must use postgresql:// or postgres://")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(
            "ephemeral Postgres DSN must target a loopback host (127.0.0.1, localhost, or ::1)"
        )
    try:
        port = parsed.port if parsed.port is not None else _DEFAULT_POSTGRES_PORT
    except ValueError as exc:
        raise ValueError("ephemeral Postgres DSN has an invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("ephemeral Postgres DSN port must be between 1 and 65535")
    if not parsed.username:
        raise ValueError("ephemeral Postgres DSN must include a username")

    sslmode_disable = False
    if "?" in cleaned or parsed.query:
        params = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=False)
        if not params:
            raise ValueError("ephemeral Postgres DSN has an empty or malformed query string")
        for key, value in params:
            if key.lower() != "sslmode" or value.lower() != "disable":
                raise ValueError(
                    f"ephemeral Postgres DSN forbids query parameter {key!r} "
                    "(only sslmode=disable is permitted)"
                )
        sslmode_disable = True

    raw_db = parsed.path.lstrip("/")
    if "/" in raw_db:
        raise ValueError("ephemeral Postgres DSN database path must be a single segment")
    dbname = unquote(raw_db) or "postgres"

    formatted_host = f"[{host}]" if ":" in host else host
    user_enc = quote(unquote(parsed.username), safe="")
    pw_enc = quote(unquote(parsed.password), safe="") if parsed.password is not None else ""
    db_enc = quote(dbname, safe="")
    canonical = f"postgresql://{user_enc}:{pw_enc}@{formatted_host}:{port}/{db_enc}"
    return f"{canonical}?sslmode=disable" if sslmode_disable else canonical


def build_verifier_env(
    tree_dir: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    ephemeral_pg_dsn: str | None = None,
) -> dict[str, str]:
    """Build sanitized verifier env from ``build_agent_env`` with ``PYTHONPATH`` pinned.

    Ambient ``QA_EPHEMERAL_PG_DSN`` values in *base_env* are stripped along with
    every blocked prefix. The ephemeral scratch DSN is injected ONLY when
    explicitly passed via *ephemeral_pg_dsn* and validated as loopback-only.
    """
    if base_env is None:
        from butlers.core.qa.dispatch import build_agent_env

        env = build_agent_env()
    else:
        env = dict(base_env)

    for key in list(env):
        upper = key.upper()
        if upper in {"GH_TOKEN", QA_EPHEMERAL_PG_DSN_ENV} or upper.startswith(
            _BLOCKED_VERIFIER_PREFIXES
        ):
            del env[key]

    if ephemeral_pg_dsn is not None and ephemeral_pg_dsn.strip():
        env[QA_EPHEMERAL_PG_DSN_ENV] = validate_ephemeral_pg_dsn(ephemeral_pg_dsn)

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
        "-z",
        resolved_base,
        resolved_head,
    )
    if rc_diff != 0:
        raise RuntimeError("unable to enumerate changed files")
    changed = tuple(
        entry.decode("utf-8", errors="replace") for entry in out_diff.split(b"\0") if entry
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


def _safe_tree_path(root: Path, rel_path: str) -> Path:
    """Validate *rel_path* inside *root*, rejecting symlinks at any component before resolving."""
    root_resolved = root.resolve()
    parts = PurePosixPath(rel_path).parts
    if not parts:
        raise RuntimeError(f"unsafe tree path: {rel_path!r}")
    current = root
    for part in parts:
        if part in ("", ".", "..", "/"):
            raise RuntimeError(f"unsafe tree path: {rel_path!r}")
        current = current / part
        if current.is_symlink():
            raise RuntimeError(f"symlink rejected in tree path: {rel_path!r}")
    resolved = current.resolve()
    if root_resolved not in resolved.parents:
        raise RuntimeError(f"path escapes tree root: {rel_path!r}")
    return current


def _apply_sealed_export_onto_tree(
    repo_root: Path,
    sealed_export: SealedExport,
    base_dir: Path,
    green_dir: Path,
) -> None:
    shutil.copytree(base_dir, green_dir, symlinks=True)
    base_objects_dir = repo_root / ".git" / "objects"
    with ObjectStore(base_objects_dir, work_budget=MAX_EXPORT_WORK_BYTES) as store:
        objects = _Objects(sealed_export, store)
        base_tree = _parse_commit(objects.read(sealed_export.base_sha, "commit")).tree
        head_tree = _parse_commit(objects.read(sealed_export.head_sha, "commit")).tree
        changes = _walk(objects, base_tree, head_tree)
        for change in changes:
            target = _safe_tree_path(green_dir, change.path)
            if change.new is None:
                if target.exists():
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
    for rel_path in changed_files:
        if not is_test_file(rel_path):
            continue
        src = _safe_tree_path(green_dir, rel_path)
        dst = _safe_tree_path(red_dir, rel_path)
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        elif dst.exists():
            dst.unlink()
