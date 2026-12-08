"""Read-only git trailer scan, revert detection, and ancestry checks for QA handoff closure.

Split from ``butlers.core.qa.handoff_closure`` to keep every ``src/butlers/core/`` module
strictly under the 600-line budget (``tests/contracts/test_core_module_sizes.py``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

from butlers.core.git_env import isolated_git_env

logger = logging.getLogger(__name__)

GIT_SUBPROCESS_TIMEOUT_S: Final[float] = 30.0

TRAILER_RE = re.compile(r"^\s*QA-Handoff(?:-Id)?:\s*(\S+)\s*$", re.MULTILINE | re.IGNORECASE)
_REVERT_SUBJECT_RE = re.compile(r"^\s*revert\b", re.IGNORECASE)
_REVERTS_COMMIT_RE = re.compile(r"This reverts commit ([0-9a-f]{40})\b", re.IGNORECASE)
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


@dataclass(frozen=True)
class GitCommitRecord:
    """One commit read from local git history."""

    sha: str
    subject: str
    body: str


@dataclass(frozen=True)
class GitHandoffEvent:
    """Net effective git action for one handoff ID after chronological replay."""

    action: Literal["merged", "reverted"]
    commit_sha: str
    reverted_sha: str | None = None


async def _run_git(
    repo_root: Path, *args: str, timeout_s: float = GIT_SUBPROCESS_TIMEOUT_S
) -> tuple[int, str, str]:
    """Run a local read-only git command with isolated environment and bounded timeout."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(repo_root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=isolated_git_env(),
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        logger.warning(
            "QA handoff closure: git %s timed out after %.1fs",
            args[0] if args else "<empty>",
            timeout_s,
        )
        return 124, "", "git command timed out"
    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def read_git_commits(
    repo_root: Path,
    *,
    git_ref: str = "origin/main",
    since: datetime | None = None,
) -> list[GitCommitRecord] | None:
    """Return commits reachable from *git_ref* in chronological order, or ``None`` on git error."""
    args = ["log", git_ref, "--reverse", "--format=%x1e%H%x1f%s%x1f%b"]
    if since is not None:
        buffered = (since - timedelta(hours=1)).astimezone(UTC).isoformat()
        args.append(f"--since={buffered}")
    rc, stdout, stderr = await _run_git(repo_root, *args)
    if rc != 0:
        logger.warning(
            "QA handoff closure: git log %s failed (rc=%d): %s", git_ref, rc, stderr.strip()
        )
        return None
    commits: list[GitCommitRecord] = []
    for chunk in stdout.split("\x1e"):
        if not chunk.strip():
            continue
        parts = chunk.split("\x1f", 2)
        if len(parts) < 2:
            continue
        sha = parts[0].strip().lower()
        if not HEX40_RE.fullmatch(sha):
            continue
        subject = parts[1].strip()
        body = parts[2] if len(parts) == 3 else ""
        commits.append(GitCommitRecord(sha=sha, subject=subject, body=body))
    return commits


async def is_commit_ancestor(repo_root: Path, ancestor_sha: str, descendant_sha: str) -> int:
    """Return ``git merge-base --is-ancestor`` exit code (0=yes, 1=no, >1=error)."""
    rc, _out, _err = await _run_git(
        repo_root, "merge-base", "--is-ancestor", ancestor_sha, descendant_sha
    )
    return rc


def resolve_git_handoff_events(
    commits: Sequence[GitCommitRecord],
    *,
    known_handoff_ids: set[uuid.UUID],
    existing_fix_shas: Mapping[str, set[uuid.UUID]],
) -> tuple[dict[uuid.UUID, GitHandoffEvent], list[str]]:
    """Replay *commits* chronologically to derive each handoff's net git event and forged IDs."""
    sha_to_ids: dict[str, set[uuid.UUID]] = {
        sha.lower(): set(ids) for sha, ids in existing_fix_shas.items()
    }
    latest: dict[uuid.UUID, GitHandoffEvent] = {}
    ignored_forged: list[str] = []

    for commit in commits:
        reverted_shas = [m.lower() for m in _REVERTS_COMMIT_RE.findall(commit.body)]
        trailer_tokens = TRAILER_RE.findall(commit.body)
        is_revert = bool(_REVERT_SUBJECT_RE.match(commit.subject)) or bool(reverted_shas)

        for rev_sha in reverted_shas:
            for hid in sha_to_ids.get(rev_sha, ()):
                latest[hid] = GitHandoffEvent(
                    action="reverted", commit_sha=commit.sha, reverted_sha=rev_sha
                )

        for raw_token in trailer_tokens:
            try:
                hid = uuid.UUID(raw_token)
            except ValueError:
                ignored_forged.append(raw_token)
                logger.warning(
                    "QA handoff closure: ignoring malformed trailer id=%r in commit=%s",
                    raw_token,
                    commit.sha,
                )
                continue
            if hid not in known_handoff_ids:
                ignored_forged.append(str(hid))
                logger.warning(
                    "QA handoff closure: ignoring unknown/forged handoff id=%s in commit=%s",
                    hid,
                    commit.sha,
                )
                continue
            if is_revert:
                latest[hid] = GitHandoffEvent(
                    action="reverted",
                    commit_sha=commit.sha,
                    reverted_sha=reverted_shas[0] if reverted_shas else None,
                )
            else:
                sha_to_ids.setdefault(commit.sha, set()).add(hid)
                latest[hid] = GitHandoffEvent(action="merged", commit_sha=commit.sha)

    return latest, ignored_forged
