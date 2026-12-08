#!/usr/bin/env python3
"""Coordinator-side intake for QA-to-fleet handoff packets (bu-ejow5p.10 Component [3]).

Reads the structure-only outbox JSON (from ``--outbox-file`` or a Kubernetes ConfigMap),
refuses stale (>2h), incomplete, or schema-invalid documents with exit code 2, re-validates
every packet against Component [1]'s strict allowlist schema, verifies each call site against
the repository, deduplicates against open ``qa-handoff`` beads, and generates dispatch-ready
``bd create`` commands with repo-derived surface map, governing OpenSpec requirements, test
paths, and the ``QA-Handoff: <handoff_id>`` commit trailer requirement.

Dry-run is the default; pass ``--apply`` (with ``--actor``) to invoke ``bd create``.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from butlers.core.qa.handoff_packet import (
    ALLOWED_PACKET_KEYS,
    HANDOFF_PACKET_SCHEMA_VERSION,
    HandoffPacket,
    HandoffPacketValidationError,
    project_handoff_packet,
)
from butlers.core.qa.spec_trace_index import (
    SpecIndexUnavailableError,
    format_governing_spec,
    lookup_governing_specs,
)
from butlers.jobs.qa_handoff_projector import OUTBOX_SCHEMA_VERSION, compute_packets_hash
from butlers.testing.source_test_map import resolve_test_paths

DEFAULT_ACTOR: Final[str] = "coordinator:qa-intake"
DEFAULT_MAX_CREATES: Final[int] = 3
DEFAULT_MAX_AGE_SECONDS: Final[int] = 7200  # 2 hours
MAX_FUTURE_SKEW_SECONDS: Final[int] = 300
EXIT_OUTBOX_INVALID: Final[int] = 2

_HEX64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_BEAD_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PLACEHOLDER_NEW_BEAD_ID: Final[str] = "<new-bead-id>"
_CLOSED_BEAD_STATUSES: Final[frozenset[str]] = frozenset({"closed", "tombstone"})

CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


class OutboxInvalidError(ValueError):
    """Raised when the outbox document is stale, incomplete, or schema-invalid (exit 2)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Outbox refused: {reason}")


@dataclass(frozen=True)
class IntakeDecision:
    """Outcome for one packet in the outbox."""

    action: str  # "plan" | "created" | "skipped" | "refused"
    reason: str | None = None
    handoff_id: str | None = None
    incident_key: str | None = None
    argv: list[str] | None = None
    dep_argv: list[str] | None = None
    human_duplicate_candidates: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class IntakeReport:
    """Summary of one coordinator intake pass."""

    apply: bool
    decisions: list[IntakeDecision]
    created_count: int
    planned_count: int
    skipped_count: int
    refused_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "apply": self.apply,
            "created_count": self.created_count,
            "planned_count": self.planned_count,
            "skipped_count": self.skipped_count,
            "refused_count": self.refused_count,
            "decisions": [
                {
                    "action": d.action,
                    "reason": d.reason,
                    "handoff_id": d.handoff_id,
                    "incident_key": d.incident_key,
                    "argv": d.argv,
                    "dep_argv": d.dep_argv,
                    "human_duplicate_candidates": d.human_duplicate_candidates,
                }
                for d in self.decisions
            ],
        }


def _default_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False, timeout=60)


def _parse_iso_utc(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise OutboxInvalidError("invalid_generated_at")
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise OutboxInvalidError("invalid_generated_at") from exc
    if parsed.tzinfo is None:
        raise OutboxInvalidError("invalid_generated_at")
    return parsed.astimezone(UTC)


def parse_and_validate_outbox(
    raw_text: str,
    *,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
) -> list[Any]:
    """Validate outbox envelope, completeness, freshness, and content hash; return raw packets."""
    try:
        doc = json.loads(raw_text)
    except (ValueError, TypeError) as exc:
        raise OutboxInvalidError("invalid_json") from exc
    if not isinstance(doc, dict):
        raise OutboxInvalidError("invalid_schema")

    schema = doc.get("schema")
    if isinstance(schema, bool) or schema != OUTBOX_SCHEMA_VERSION:
        raise OutboxInvalidError("unsupported_schema")

    if doc.get("complete") is not True:
        cause = doc.get("cause")
        suffix = f":{cause}" if isinstance(cause, str) and cause.isidentifier() else ""
        raise OutboxInvalidError(f"outbox_incomplete{suffix}")

    generated_at = _parse_iso_utc(doc.get("generated_at"))
    current = (now or datetime.now(UTC)).astimezone(UTC)
    age_s = (current - generated_at).total_seconds()
    if age_s > max_age_seconds:
        raise OutboxInvalidError("outbox_stale")
    if age_s < -MAX_FUTURE_SKEW_SECONDS:
        raise OutboxInvalidError("outbox_future_timestamp")

    packets = doc.get("packets")
    if not isinstance(packets, list):
        raise OutboxInvalidError("invalid_packets_list")

    content_hash = doc.get("content_hash")
    if not isinstance(content_hash, str) or not _HEX64_RE.fullmatch(content_hash):
        raise OutboxInvalidError("invalid_content_hash")
    if compute_packets_hash(packets) != content_hash:
        raise OutboxInvalidError("content_hash_mismatch")

    return packets


def validate_intake_packet(raw: Any) -> HandoffPacket:
    """Strictly validate one outbox packet against the Component [1] allowlist schema."""
    if not isinstance(raw, Mapping):
        raise HandoffPacketValidationError("packet_not_object")
    if not set(raw.keys()) <= ALLOWED_PACKET_KEYS:
        raise HandoffPacketValidationError("unexpected_packet_keys")
    if "schema_version" in raw:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or sv != HANDOFF_PACKET_SCHEMA_VERSION:
            raise HandoffPacketValidationError("invalid_schema_version")
    return project_handoff_packet(raw)


def _python_defined_symbols(source: str) -> tuple[set[str], set[str]]:
    """Return ``(qualified_names, bare_names)`` defined in a Python module."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(), set()
    qualnames: set[str] = set()
    bare_names: set[str] = set()

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = f"{prefix}.{node.name}" if prefix else node.name
                bare_names.add(node.name)
                qualnames.add(qual)
                walk(node.body, qual)

    walk(tree.body, "")
    return qualnames, bare_names


def verify_call_site_in_repo(
    repo_root: Path,
    call_site: str,
    *,
    git_ref: str | None = None,
    runner: CommandRunner = _default_runner,
) -> tuple[bool, str | None]:
    """Return ``(True, source_text)`` if call_site's file and symbol exist in the repository."""
    rel_path, symbol = call_site.split(":", 1)
    source: str | None = None
    if git_ref:
        result = runner(["git", "-C", str(repo_root), "show", f"{git_ref}:{rel_path}"])
        if result.returncode != 0:
            return False, None
        source = result.stdout
    else:
        root_resolved = repo_root.resolve()
        candidate = (repo_root / rel_path).resolve()
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            return False, None
        if not candidate.is_file():
            return False, None
        try:
            source = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False, None

    qualnames, bare_names = _python_defined_symbols(source)
    if "." in symbol:
        if symbol in qualnames:
            return True, source
    elif symbol in bare_names:
        return True, source
    return False, None


def find_callers_in_repo(
    repo_root: Path,
    rel_path: str,
    symbol: str,
    *,
    limit: int = 10,
) -> list[str]:
    """Find repository modules under ``src/`` and ``roster/`` referencing *symbol*."""
    leaf = symbol.rsplit(".", 1)[-1]
    pattern = re.compile(rf"\b{re.escape(leaf)}\b")
    callers: list[str] = []
    for root_name in ("src", "roster"):
        base = repo_root / root_name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(repo_root).as_posix()
            if rel == rel_path or "/tests/" in f"/{rel}/":
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if pattern.search(text):
                callers.append(rel)
                if len(callers) >= limit:
                    return callers
    return callers


def _lookup_spec_lines(repo_root: Path, call_site: str) -> list[str]:
    try:
        matches = lookup_governing_specs(repo_root, call_site)
    except SpecIndexUnavailableError:
        return []
    return [format_governing_spec(match) for match in matches]


def _extract_qa_metadata(bead: Mapping[str, Any]) -> Mapping[str, Any]:
    meta = bead.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return {}
    if not isinstance(meta, Mapping):
        return {}
    qa = meta.get("qa")
    return qa if isinstance(qa, Mapping) else {}


def _bead_labels(bead: Mapping[str, Any]) -> set[str]:
    labels = bead.get("labels")
    if isinstance(labels, list):
        return {str(x) for x in labels}
    return set()


def _index_handoff_beads(
    beads: Sequence[Mapping[str, Any]],
) -> tuple[set[str], dict[str, str]]:
    """Return ``(open_incident_keys, handoff_id_to_bead_id)`` from ``qa-handoff`` beads."""
    open_keys: set[str] = set()
    by_handoff_id: dict[str, str] = {}
    for bead in beads:
        qa_meta = _extract_qa_metadata(bead)
        incident_key = qa_meta.get("incident_key")
        handoff_id = qa_meta.get("handoff_id")
        bead_id = bead.get("id")
        status = str(bead.get("status") or "").lower()
        if isinstance(incident_key, str) and status not in _CLOSED_BEAD_STATUSES:
            open_keys.add(incident_key)
        if isinstance(handoff_id, str) and isinstance(bead_id, str):
            by_handoff_id[handoff_id] = bead_id
    return open_keys, by_handoff_id


def validate_bead_id(value: str) -> str:
    """Validate a Beads issue ID so leading dashes or control tokens cannot inject CLI flags."""
    cleaned = value.strip()
    if not _BEAD_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid bead ID: {value!r}")
    return cleaned


def build_bd_dep_add_argv(
    new_bead_id: str,
    parent_bead_id: str,
    *,
    actor: str,
    allow_placeholder: bool = False,
) -> list[str]:
    """Render the follow-up ``bd dep add`` argv linking a regression bead to its prior bead."""
    validated_parent = validate_bead_id(parent_bead_id)
    if allow_placeholder and new_bead_id == _PLACEHOLDER_NEW_BEAD_ID:
        validated_new = new_bead_id
    else:
        validated_new = validate_bead_id(new_bead_id)
    return [
        "bd",
        "dep",
        "add",
        validated_new,
        validated_parent,
        "--type",
        "discovered-from",
        "--actor",
        actor,
    ]


def build_bd_create_argv(
    packet: HandoffPacket,
    *,
    actor: str,
    callers: Sequence[str],
    test_paths: Sequence[str],
    governing_specs: Sequence[str],
) -> list[str]:
    """Render the exact, structure-only ``bd create`` argv for one validated handoff packet."""
    file_path, symbol = packet.call_site.split(":", 1)
    title = f"[qa-handoff] {packet.source_butler}: {packet.exception_type} at {packet.call_site}"
    metadata = json.dumps(
        {
            "qa": {
                "handoff_id": str(packet.handoff_id),
                "incident_key": packet.incident_key,
                "generation": packet.generation,
                "fingerprints": list(packet.fingerprints),
            }
        },
        sort_keys=True,
        separators=(",", ":"),
    )

    dossier_line = (
        f"- Dossier case: `/qa/cases/{packet.dossier_case_id}`"
        if packet.dossier_case_id is not None
        else "- Dossier case: none linked"
    )
    description = "\n".join(
        [
            "Structure-only QA handoff filed from the verified outbox projection.",
            "",
            "## Steps to Reproduce",
            f"- Source butler: `{packet.source_butler}`",
            f"- Exception class: `{packet.exception_type}`",
            f"- Call site: `{packet.call_site}`",
            f"- Severity min: `{packet.severity_min}`",
            f"- Occurrences: `{packet.occurrence_total}` across `{packet.patrols_seen}` patrols",
            (
                f"- Observation window: `{packet.first_seen.isoformat()}` to "
                f"`{packet.last_seen.isoformat()}`"
            ),
            f"- Discovery sources: {', '.join(packet.source_types)}",
            f"- Handoff ID: `{packet.handoff_id}` (generation `{packet.generation}`)",
            f"- Incident key: `{packet.incident_key}`",
            f"- Fingerprints: {', '.join(packet.fingerprints)}",
            dossier_line,
        ]
    )

    spec_section = (
        "\n".join(f"- {line}" for line in governing_specs)
        if governing_specs
        else f"- None indexed in openspec/specs/ for `{file_path}`"
    )
    caller_section = ", ".join(f"`{c}`" for c in callers) if callers else "none found"
    tests_section = ", ".join(f"`{p}`" for p in test_paths) if test_paths else "`tests/`"
    design = "\n".join(
        [
            "Outcome:",
            (
                f"Resolve `{packet.exception_type}` at `{packet.call_site}` "
                f"in `{packet.source_butler}`."
            ),
            "",
            "Non-goals:",
            "- No unrelated refactors outside the call site and its callers.",
            "- No runtime free-text assumptions; reproduce and verify from repository code.",
            "",
            "Governing intent:",
            spec_section,
            "",
            "Surface map:",
            f"- Call-site module: `{file_path}` (symbol `{symbol}`)",
            f"- Callers: {caller_section}",
            f"- Verification test paths: {tests_section}",
            "",
            "Behavior matrix:",
            f"- Before fix: reproducer triggers `{packet.exception_type}` at `{packet.call_site}`.",
            f"- After fix: reproducer passes and {tests_section} remain green.",
        ]
    )

    acceptance = "\n".join(
        [
            "## Acceptance Criteria",
            (
                f"1. Add a failing reproducer test first under {tests_section} reproducing "
                f"`{packet.exception_type}` at `{packet.call_site}`."
            ),
            (
                f"2. Implement the minimal fix resolving `{packet.exception_type}` "
                f"at `{packet.call_site}`."
            ),
            f"3. Named test paths ({tests_section}) and `make lint` pass.",
            f"4. Squash commit message carries exact trailer: `QA-Handoff: {packet.handoff_id}`.",
        ]
    )

    argv = [
        "bd",
        "create",
        title,
        "--type",
        "bug",
        "--priority",
        str(packet.severity_min),
        "--label",
        "qa-handoff",
        "--actor",
        actor,
        "--metadata",
        metadata,
        "--description",
        description,
        "--design",
        design,
        "--acceptance",
        acceptance,
        "--silent",
    ]
    return argv


def _load_json_list(raw: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict) and isinstance(parsed.get("issues"), list):
        return [item for item in parsed["issues"] if isinstance(item, dict)]
    return []


def run_intake(
    raw_outbox: str,
    *,
    repo_root: Path,
    now: datetime | None = None,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    max_creates: int = DEFAULT_MAX_CREATES,
    actor: str = DEFAULT_ACTOR,
    apply: bool = False,
    git_ref: str | None = None,
    handoff_beads: Sequence[Mapping[str, Any]] | None = None,
    search_results_by_path: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    runner: CommandRunner = _default_runner,
) -> IntakeReport:
    """Execute one deterministic QA intake pass (dry-run by default)."""
    raw_packets = parse_and_validate_outbox(raw_outbox, now=now, max_age_seconds=max_age_seconds)

    if handoff_beads is None:
        listed = runner(["bd", "list", "--label", "qa-handoff", "--all", "--json"])
        if listed.returncode != 0:
            raise RuntimeError(f"bd list failed (exit {listed.returncode})")
        live_beads: Sequence[Mapping[str, Any]] = _load_json_list(listed.stdout)
    else:
        live_beads = handoff_beads

    open_keys, by_handoff_id = _index_handoff_beads(live_beads)
    decisions: list[IntakeDecision] = []
    created_or_planned = 0

    for raw in raw_packets:
        try:
            packet = validate_intake_packet(raw)
        except HandoffPacketValidationError as exc:
            decisions.append(IntakeDecision(action="refused", reason=exc.reason))
            continue

        hid = str(packet.handoff_id)
        if packet.state != "offered":
            decisions.append(
                IntakeDecision(
                    action="skipped",
                    reason="state_not_offered",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                )
            )
            continue

        if packet.incident_key in open_keys:
            decisions.append(
                IntakeDecision(
                    action="skipped",
                    reason="duplicate_open_handoff",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                )
            )
            continue

        exists, _ = verify_call_site_in_repo(
            repo_root, packet.call_site, git_ref=git_ref, runner=runner
        )
        if not exists:
            decisions.append(
                IntakeDecision(
                    action="skipped",
                    reason="stale-call-site",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                )
            )
            continue

        if created_or_planned >= max_creates:
            decisions.append(
                IntakeDecision(
                    action="skipped",
                    reason="max_creates_reached",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                )
            )
            continue

        file_path, symbol = packet.call_site.split(":", 1)
        if search_results_by_path is not None:
            search_beads = search_results_by_path.get(file_path, ())
        else:
            searched = runner(
                ["bd", "search", file_path, "--status", "open,in_progress,blocked", "--json"]
            )
            search_beads = _load_json_list(searched.stdout) if searched.returncode == 0 else ()
        human_dups = [
            str(b["id"])
            for b in search_beads
            if isinstance(b.get("id"), str)
            and "qa-handoff" not in _bead_labels(b)
            and str(b.get("status") or "").lower() not in _CLOSED_BEAD_STATUSES
        ]

        callers = find_callers_in_repo(repo_root, file_path, symbol)
        test_paths = resolve_test_paths([file_path])
        governing_specs = _lookup_spec_lines(repo_root, packet.call_site)
        regression_parent = (
            by_handoff_id.get(str(packet.regression_of))
            if packet.regression_of is not None
            else None
        )
        argv = build_bd_create_argv(
            packet,
            actor=actor,
            callers=callers,
            test_paths=test_paths,
            governing_specs=governing_specs,
        )

        if apply:
            if handoff_beads is None:
                # Re-query all qa-handoff beads right before create to narrow concurrent races
                # across open, in_progress, blocked, and deferred states.
                recheck = runner(["bd", "list", "--label", "qa-handoff", "--all", "--json"])
                if recheck.returncode == 0:
                    fresh_open, _ = _index_handoff_beads(_load_json_list(recheck.stdout))
                    if packet.incident_key in fresh_open:
                        open_keys.add(packet.incident_key)
                        decisions.append(
                            IntakeDecision(
                                action="skipped",
                                reason="duplicate_open_handoff",
                                handoff_id=hid,
                                incident_key=packet.incident_key,
                            )
                        )
                        continue
            validated_parent = (
                validate_bead_id(regression_parent) if regression_parent is not None else None
            )
            proc = runner(argv)
            if proc.returncode != 0:
                raise RuntimeError(f"bd create failed (exit {proc.returncode}): {proc.stderr}")
            dep_argv: list[str] | None = None
            if validated_parent is not None:
                new_bead_id = validate_bead_id(proc.stdout)
                dep_argv = build_bd_dep_add_argv(new_bead_id, validated_parent, actor=actor)
                dep_proc = runner(dep_argv)
                if dep_proc.returncode != 0:
                    raise RuntimeError(
                        f"bd dep add failed (exit {dep_proc.returncode}): {dep_proc.stderr}"
                    )
            open_keys.add(packet.incident_key)
            created_or_planned += 1
            decisions.append(
                IntakeDecision(
                    action="created",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                    argv=argv,
                    dep_argv=dep_argv,
                    human_duplicate_candidates=human_dups,
                )
            )
        else:
            dep_argv = (
                build_bd_dep_add_argv(
                    _PLACEHOLDER_NEW_BEAD_ID,
                    regression_parent,
                    actor=actor,
                    allow_placeholder=True,
                )
                if regression_parent is not None
                else None
            )
            open_keys.add(packet.incident_key)
            created_or_planned += 1
            decisions.append(
                IntakeDecision(
                    action="plan",
                    handoff_id=hid,
                    incident_key=packet.incident_key,
                    argv=argv,
                    dep_argv=dep_argv,
                    human_duplicate_candidates=human_dups,
                )
            )

    return IntakeReport(
        apply=apply,
        decisions=decisions,
        created_count=sum(1 for d in decisions if d.action == "created"),
        planned_count=sum(1 for d in decisions if d.action == "plan"),
        skipped_count=sum(1 for d in decisions if d.action == "skipped"),
        refused_count=sum(1 for d in decisions if d.action == "refused"),
    )


def _read_outbox_input(args: argparse.Namespace, runner: CommandRunner) -> str:
    if args.outbox_file == "-":
        return sys.stdin.read()
    if args.outbox_file:
        return Path(args.outbox_file).read_text(encoding="utf-8")
    proc = runner(
        [
            "kubectl",
            "-n",
            args.namespace,
            "get",
            "configmap",
            args.configmap,
            "-o",
            "jsonpath={.data.outbox\\.json}",
        ]
    )
    if proc.returncode != 0:
        raise OutboxInvalidError("kubectl_read_failed")
    return proc.stdout


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Coordinator-side QA handoff intake.")
    parser.add_argument(
        "--outbox-file",
        default="",
        help=(
            "Path to outbox JSON file (or '-' for stdin). "
            "Defaults to reading ConfigMap via kubectl."
        ),
    )
    parser.add_argument("--namespace", default="butlers-dev", help="Kubernetes namespace.")
    parser.add_argument(
        "--configmap",
        default="butlers-qa-handoff-outbox",
        help="Kubernetes ConfigMap name holding outbox.json.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root used for call-site verification, callers, and spec lookup.",
    )
    parser.add_argument(
        "--git-ref",
        default=None,
        help="Optional git ref (e.g. origin/main) to verify call-site files against.",
    )
    parser.add_argument(
        "--beads-json",
        type=Path,
        default=None,
        help="Offline bd list --label qa-handoff --json fixture for deduplication.",
    )
    parser.add_argument(
        "--max-creates",
        type=int,
        default=DEFAULT_MAX_CREATES,
        help="Maximum number of beads to create per run.",
    )
    parser.add_argument(
        "--max-age-seconds",
        type=int,
        default=DEFAULT_MAX_AGE_SECONDS,
        help="Maximum allowed age of generated_at in seconds before failing with exit 2.",
    )
    parser.add_argument("--actor", default=DEFAULT_ACTOR, help="Beads --actor identity.")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Invoke bd create for eligible packets (default is dry-run).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        raw_outbox = _read_outbox_input(args, _default_runner)
        offline_beads = (
            _load_json_list(args.beads_json.read_text(encoding="utf-8"))
            if args.beads_json is not None
            else None
        )
        report = run_intake(
            raw_outbox,
            repo_root=args.repo_root,
            max_age_seconds=args.max_age_seconds,
            max_creates=args.max_creates,
            actor=args.actor,
            apply=args.apply,
            git_ref=args.git_ref,
            handoff_beads=offline_beads,
        )
    except OutboxInvalidError as exc:
        print(f"qa_intake: {exc.reason}", file=sys.stderr)
        return EXIT_OUTBOX_INVALID
    except Exception as exc:
        print(f"qa_intake: error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"qa_intake: apply={report.apply} created={report.created_count} "
            f"planned={report.planned_count} skipped={report.skipped_count} "
            f"refused={report.refused_count}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
