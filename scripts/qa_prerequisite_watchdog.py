#!/usr/bin/env python3
"""Engineering-side stall watchdog for QA's prerequisite work items (bu-ejow5p.8, bu-ejow5p.19).

QA cannot read Beads (RFC 0025 runtime-to-tracker deny) and cannot investigate itself (RFC 0015
D3), so a prerequisite that is blocked or unowned for too long has to be noticed where ``bd``
access already exists. This script reads a ``bd export`` JSONL file (or invokes ``bd export`` into
a private temporary directory when ``--export-from-bd`` is passed), never the runtime and never
the database, and reports each watched item as ``ok``, ``stalled`` or ``unknown``:

* ``ok``       closed, or live (assigned and not blocked) for the whole window;
* ``stalled``  not closed and either ``blocked`` or without an assignee, with no update for
               more than ``--days`` days (default 7);
* ``unknown``  the export is unreadable, or an item or ``<prefix>.*`` family has no row. The
               watchdog claims nothing in that case (RFC 0029: never absence without an
               instrument).

Dry run is the default: it prints a report and the ``bd note`` commands a coordinator lane may run
to file or refresh the stall note, and never writes to the tracker. Passing ``--apply`` enables
the sanctioned ``bd note --actor <actor>`` write path for ``stalled`` items only, deduplicated
against both the exported and live issue notes so re-runs do not spam duplicate stall notes.
Nothing is written for ``ok`` or ``unknown`` items, or when the export is unreadable.

Exit status: 0 all ok, 1 any stalled, 2 any unknown with nothing stalled, 3 an ``--apply`` write
or live verification check failed.

    bd export -o /tmp/issues.export.jsonl
    scripts/qa_prerequisite_watchdog.py /tmp/issues.export.jsonl --days 7
    scripts/qa_prerequisite_watchdog.py --export-from-bd --apply --actor qa-prerequisite-watchdog
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: The QA prerequisites named by the run 25 owner gate. ``<prefix>.*`` watches a child family.
WATCHED: tuple[str, ...] = (
    "bu-ejow5p.11",
    "bu-6a9xxw.*",
    "bu-gjmx8w",
    "bu-ratgnb",
)
DEFAULT_DAYS = 7
DEFAULT_ACTOR = "qa-prerequisite-watchdog"
DEFAULT_BD_BIN = "bd"
_BD_TIMEOUT_S = 60

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Finding:
    item: str
    state: str  # ok | stalled | unknown
    detail: str
    stall_key: str | None = None


@dataclass(frozen=True)
class ApplyResult:
    item: str
    action: str  # filed | skipped_existing | skipped_closed | skipped_not_stalled | failed
    detail: str


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_issues(path: Path) -> dict[str, dict[str, Any]] | None:
    """Parse a ``bd export`` JSONL; ``None`` when it cannot be read as one."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    issues: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            return None
        if isinstance(row, dict) and row.get("_type", "issue") == "issue" and row.get("id"):
            issues[str(row["id"])] = row
    return issues or None


def _bd_base_cmd(bd_bin: str, repo_root: Path | None) -> list[str]:
    cmd = [bd_bin]
    if repo_root is not None:
        cmd.extend(["-C", str(repo_root)])
    return cmd


def export_issues_via_bd(
    *,
    bd_bin: str = DEFAULT_BD_BIN,
    repo_root: Path | None = None,
    runner: CommandRunner = subprocess.run,
) -> dict[str, dict[str, Any]] | None:
    """Run ``bd export`` into a private temporary directory and parse it; ``None`` on failure."""
    with tempfile.TemporaryDirectory(prefix="qa-prereq-watchdog-") as tmp_dir:
        export_path = Path(tmp_dir) / "issues.export.jsonl"
        cmd = [*_bd_base_cmd(bd_bin, repo_root), "export", "-o", str(export_path)]
        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=_BD_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return load_issues(export_path)


def _judge(row: dict[str, Any], now: datetime, limit: timedelta) -> Finding:
    ident = str(row["id"])
    status = row.get("status")
    if status == "closed":
        return Finding(ident, "ok", "closed")
    updated = _parse_time(row.get("updated_at"))
    if updated is None:
        return Finding(ident, "unknown", "no readable updated_at")
    unowned = not (row.get("assignee") or "").strip()
    reason = "blocked" if status == "blocked" else "unowned" if unowned else None
    if reason is None:
        return Finding(ident, "ok", f"{status}, owned")
    age = now - updated
    if age > limit:
        stall_key = f"{reason}@{_utc_iso(updated)}"
        return Finding(
            ident,
            "stalled",
            f"{reason} for {age.days}d (limit {limit.days}d)",
            stall_key=stall_key,
        )
    return Finding(ident, "ok", f"{reason} for {age.days}d, within {limit.days}d")


def evaluate(
    issues: dict[str, dict[str, Any]] | None,
    now: datetime,
    days: int = DEFAULT_DAYS,
    watched: tuple[str, ...] = WATCHED,
) -> list[Finding]:
    """Judge every watched item; an unreadable export or missing row is ``unknown``."""
    if issues is None:
        return [Finding(item, "unknown", "export unreadable") for item in watched]
    limit = timedelta(days=days)
    findings: list[Finding] = []
    for item in watched:
        if item.endswith(".*"):
            prefix = item[:-1]
            rows = [row for ident, row in sorted(issues.items()) if ident.startswith(prefix)]
            if not rows:
                findings.append(Finding(item, "unknown", "no rows in export"))
            findings.extend(_judge(row, now, limit) for row in rows)
        elif item in issues:
            findings.append(_judge(issues[item], now, limit))
        else:
            findings.append(Finding(item, "unknown", "not in export"))
    return findings


def stall_note_text(finding: Finding) -> str:
    """Build the canonical stall note for one stalled finding."""
    base = f"QA prerequisite stalled: {finding.detail}"
    if finding.stall_key:
        return f"{base} [stall_key={finding.stall_key}]"
    return base


def note_already_present(notes: Any, finding: Finding) -> bool:
    """Return whether ``notes`` already records this stall episode."""
    if not isinstance(notes, str) or not notes:
        return False
    if finding.stall_key and f"[stall_key={finding.stall_key}]" in notes:
        return True
    return stall_note_text(finding) in notes


def _fetch_live_issue(
    item: str,
    *,
    bd_bin: str,
    repo_root: Path | None,
    runner: CommandRunner,
) -> dict[str, Any] | None:
    """Read one issue via ``bd show <id> --json``; ``None`` when unreadable."""
    cmd = [*_bd_base_cmd(bd_bin, repo_root), "show", item, "--json"]
    try:
        proc = runner(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=_BD_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, dict) and str(entry.get("id", "")) == item:
                return entry
        return None
    if isinstance(payload, dict) and str(payload.get("id", "")) == item:
        return payload
    return None


def apply_stall_notes(
    findings: list[Finding],
    issues: dict[str, dict[str, Any]] | None,
    *,
    now: datetime | None = None,
    days: int = DEFAULT_DAYS,
    actor: str = DEFAULT_ACTOR,
    bd_bin: str = DEFAULT_BD_BIN,
    repo_root: Path | None = None,
    runner: CommandRunner = subprocess.run,
) -> list[ApplyResult]:
    """File or refresh idempotent stall notes via ``bd note --actor``.

    Never writes when ``issues`` is ``None`` (unreadable export) or for ``ok`` / ``unknown``
    findings. Re-evaluates each stalled item against live ``bd show`` state so issues closed,
    unblocked, claimed, or freshly updated since export are skipped, and deduplicates against both
    exported and live notes so re-runs do not spam duplicate stall notes.
    """
    clean_actor = actor.strip()
    if not clean_actor:
        raise ValueError("actor must be non-empty")
    if issues is None:
        return []
    eval_now = now if now is not None else datetime.now(UTC)
    limit = timedelta(days=days)
    results: list[ApplyResult] = []
    for finding in findings:
        if finding.state != "stalled":
            continue
        exported = issues.get(finding.item)
        if exported is None:
            results.append(ApplyResult(finding.item, "failed", "missing from export"))
            continue
        if note_already_present(exported.get("notes"), finding):
            results.append(ApplyResult(finding.item, "skipped_existing", "already noted in export"))
            continue
        live = _fetch_live_issue(finding.item, bd_bin=bd_bin, repo_root=repo_root, runner=runner)
        if live is None:
            results.append(ApplyResult(finding.item, "failed", "live issue unreadable"))
            continue
        if live.get("status") == "closed":
            results.append(ApplyResult(finding.item, "skipped_closed", "closed since export"))
            continue
        live_finding = _judge(live, eval_now, limit)
        if live_finding.state == "unknown":
            results.append(
                ApplyResult(
                    finding.item, "failed", f"live issue unreadable ({live_finding.detail})"
                )
            )
            continue
        if live_finding.state == "ok":
            results.append(
                ApplyResult(
                    finding.item,
                    "skipped_not_stalled",
                    f"no longer stalled ({live_finding.detail})",
                )
            )
            continue
        if note_already_present(live.get("notes"), live_finding) or note_already_present(
            live.get("notes"), finding
        ):
            results.append(
                ApplyResult(finding.item, "skipped_existing", "already noted in tracker")
            )
            continue
        note = stall_note_text(live_finding)
        cmd = [*_bd_base_cmd(bd_bin, repo_root), "note", "--actor", clean_actor, finding.item, note]
        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=_BD_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append(ApplyResult(finding.item, "failed", f"bd note failed: {exc}"))
            continue
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            results.append(ApplyResult(finding.item, "failed", f"bd note failed: {err}"))
            continue
        results.append(ApplyResult(finding.item, "filed", note))
    return results


def exit_code(findings: list[Finding], apply_results: list[ApplyResult] | None = None) -> int:
    if apply_results and any(r.action == "failed" for r in apply_results):
        return 3
    if any(f.state == "stalled" for f in findings):
        return 1
    return 2 if any(f.state == "unknown" for f in findings) else 0


def render(
    findings: list[Finding],
    *,
    actor: str = DEFAULT_ACTOR,
    apply_results: list[ApplyResult] | None = None,
) -> str:
    lines = [f"{f.state:8} {f.item}: {f.detail}" for f in findings]
    if apply_results is not None:
        for res in apply_results:
            lines.append(f"apply    {res.item}: {res.action} ({res.detail})")
    else:
        for f in findings:
            if f.state == "stalled":
                note = shlex.quote(stall_note_text(f))
                lines.append(
                    f"# bd note --actor {shlex.quote(actor)} {shlex.quote(f.item)} {note} "
                    "(pass --apply to file or refresh the stall note)"
                )
    return "\n".join(lines)


def main(
    argv: list[str] | None = None,
    *,
    runner: CommandRunner = subprocess.run,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "export",
        nargs="?",
        type=Path,
        help="bd export JSONL file (omit only with --export-from-bd)",
    )
    parser.add_argument(
        "--export-from-bd",
        action="store_true",
        help="run `bd export` into a private temp directory instead of reading a file path",
    )
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--now", help="ISO timestamp override for deterministic runs")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="file or refresh idempotent stall notes via `bd note --actor` (default: dry-run)",
    )
    parser.add_argument(
        "--actor",
        default=DEFAULT_ACTOR,
        help=f"actor passed to `bd note --actor` when --apply is set (default: {DEFAULT_ACTOR})",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="optional repository directory passed to `bd -C`",
    )
    parser.add_argument(
        "--bd-bin",
        default=DEFAULT_BD_BIN,
        help=f"bd executable to invoke (default: {DEFAULT_BD_BIN})",
    )
    args = parser.parse_args(argv)
    if bool(args.export) == bool(args.export_from_bd):
        parser.error("provide either an export path or --export-from-bd (not both)")
    if not args.actor.strip():
        parser.error("--actor must be non-empty")
    now = _parse_time(args.now) if args.now else datetime.now(UTC)
    if now is None:
        parser.error("--now must be an ISO timestamp")
    issues = (
        export_issues_via_bd(bd_bin=args.bd_bin, repo_root=args.repo_root, runner=runner)
        if args.export_from_bd
        else load_issues(args.export)
    )
    findings = evaluate(issues, now, args.days)
    apply_results = (
        apply_stall_notes(
            findings,
            issues,
            now=now,
            days=args.days,
            actor=args.actor.strip(),
            bd_bin=args.bd_bin,
            repo_root=args.repo_root,
            runner=runner,
        )
        if args.apply
        else None
    )
    print(render(findings, actor=args.actor.strip(), apply_results=apply_results))
    return exit_code(findings, apply_results)


if __name__ == "__main__":
    sys.exit(main())
