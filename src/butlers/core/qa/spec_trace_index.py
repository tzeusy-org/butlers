"""Deterministic path-to-capability spec-trace index for QA evidence bundles (bu-ejow5p.22).

Maps a validated repository-relative call-site path under ``src/`` or ``roster/`` to the
governing ``openspec/specs/<capability>/spec.md`` requirement blocks, REQ-IDs, and bounded
normative excerpts.

Properties:

* Deterministic: capabilities, requirement blocks, and excerpts are emitted in a total order
  with stable tie-breaks so identical repository state produces identical output.
* Safe: call-site paths are strictly validated against repository-relative ``src/`` and
  ``roster/`` prefixes; path traversal, absolute paths, and symlinks escaping ``repo_root``
  are rejected without reading outside the repository.
* Honest: unmapped or missing call-site files produce no entries (never invented coverage),
  and requirements without an explicit ``ID: REQ-...`` line never receive a fabricated ID.
  Missing or unreadable ``openspec/specs`` raises :class:`SpecIndexUnavailableError`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

MAX_GOVERNING_SPECS: Final[int] = 10
MAX_SPEC_EXCERPT_CHARS: Final[int] = 600

_TRUNCATION_MARKER: Final[str] = " ...[truncated]"
_ALLOWED_ROOTS: Final[frozenset[str]] = frozenset({"src", "roster"})

# Matches repository-relative file paths under src/ or roster/ with an optional
# ``:<line>`` or ``:<function_name>`` suffix (matching fingerprint.py and evidence_bundle.py).
_CALL_SITE_RE = re.compile(
    r"^(?P<path>(?:src|roster)/[A-Za-z0-9_./-]{1,220}\.[A-Za-z0-9]{1,8})"
    r"(?::(?:\d+|[A-Za-z_<>][A-Za-z0-9_.<>-]{0,120}))?$"
)

# OpenSpec requirement parsing patterns (parity with scripts/check_requirement_trace_lines.py).
_SECTION_HEADER = re.compile(r"^##\s+(.+?)\s*$")
_REQUIREMENT_HEADER = re.compile(r"^###\s*Requirement:\s*(.+?)\s*$", re.IGNORECASE)
_SUBHEADING = re.compile(r"^####\s+")
_FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})")
_FENCE_CLOSE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")
_ID_LINE = re.compile(r"^ID:\s*(REQ-[A-Za-z0-9_-]+-\d+)\s*$")
_SOURCE_LINE = re.compile(r"^Source:\s*\S")
_SCOPE_LINE = re.compile(r"^Scope:\s*(v1-mandatory|v1-reserved|post-v1)\s*$")

# Explicit repository-relative file path and dotted Python module mentions inside specs.
_SPEC_FILE_REF_RE = re.compile(
    r"(?:^|[\s`'\"(\[])((?:src|roster)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})"
)
_SPEC_MODULE_REF_RE = re.compile(r"\b(butlers(?:\.[a-z_][a-z0-9_]*){1,8})\b")

# Non-obvious exact-file and directory-prefix mappings where filenames do not mirror the spec slug.
# Every candidate capability is still verified against openspec/specs/<capability>/spec.md.
_EXACT_PATH_CAPABILITIES: Final[dict[str, tuple[str, ...]]] = {
    "src/butlers/connectors/filtered_event_buffer.py": ("connector-filtered-events",),
    "src/butlers/connectors/telegram_voice.py": ("telegram-voice-transcription",),
    "src/butlers/core/healing/anonymizer.py": ("healing-anonymizer",),
    "src/butlers/core/healing/fingerprint.py": ("error-fingerprinting",),
    "src/butlers/core/healing/tracking.py": ("healing-session-tracking",),
    "src/butlers/core/healing/worktree.py": ("healing-worktree",),
    "src/butlers/core/metrics.py": ("core-telemetry",),
    "src/butlers/core/model_routing.py": ("model-catalog", "model-failover"),
    "src/butlers/core/prometheus.py": ("core-telemetry",),
    "src/butlers/core/qa/breaker_state.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/diff.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/dismissals.py": ("qa-triage", "staffer-qa"),
    "src/butlers/core/qa/dispatch.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/egress_gate.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/evidence_bundle.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/executor_profile.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/findings.py": ("qa-triage", "staffer-qa"),
    "src/butlers/core/qa/github_pr.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/investigator_job.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/isolation_probe.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/isolation_verifier.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/job_isolation.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/journal.py": ("staffer-qa",),
    "src/butlers/core/qa/k8s_job_process.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/known_issue_links.py": ("qa-triage", "staffer-qa"),
    "src/butlers/core/qa/models.py": ("staffer-qa",),
    "src/butlers/core/qa/notes.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/patrol_provenance.py": ("staffer-qa",),
    "src/butlers/core/qa/patrol_status.py": ("staffer-qa",),
    "src/butlers/core/qa/prompts.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/publisher_wiring.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/relay.py": ("staffer-qa",),
    "src/butlers/core/qa/remediation_liveness.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/repo_clone.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/repo_whitelist.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/severity.py": ("qa-triage", "staffer-qa"),
    "src/butlers/core/qa/sources/log_scanner.py": ("qa-log-scanner", "staffer-qa"),
    "src/butlers/core/qa/spec_trace_index.py": ("qa-investigation-dispatch", "staffer-qa"),
    "src/butlers/core/qa/triage.py": ("qa-triage", "staffer-qa"),
    "src/butlers/core/runtime_config.py": ("runtime-config-table",),
    "src/butlers/core/runtimes/opencode.py": ("runtime-opencode", "core-spawner"),
    "src/butlers/core/seasonal.py": ("seasonal-awareness",),
    "src/butlers/core/tool_catalog.py": ("core-tool-discovery",),
    "src/butlers/credential_store.py": ("core-credentials",),
    "src/butlers/credentials.py": ("core-credentials",),
    "src/butlers/daemon.py": ("core-daemon",),
    "src/butlers/fleet_events.py": ("core-fleet-events",),
    "src/butlers/modules/base.py": ("core-modules",),
    "src/butlers/modules/registry.py": ("core-modules",),
}
_PREFIX_PATH_CAPABILITIES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("src/butlers/core/qa/publication/", ("qa-investigation-dispatch", "staffer-qa")),
    ("src/butlers/core/qa/sources/", ("staffer-qa",)),
    ("src/butlers/core/runtimes/", ("core-spawner",)),
    ("src/butlers/chronicler/", ("butler-chronicler",)),
)
_API_ROUTER_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "audit.py": ("dashboard-audit-log",),
    "blob_storage.py": ("s3-blob-storage",),
    "calendar_rsvp_docket.py": ("calendar-invitation-docket",),
    "calendar_time_asks.py": ("calendar-needs-you-queue",),
    "dashboard_briefing.py": ("dashboard-briefing",),
    "domain_events.py": ("domain-event-bus",),
    "entities.py": ("entity-identity",),
    "home_person_mappings.py": ("home-assistant-person-mapping",),
    "identity.py": ("entity-identity",),
    "ingestion_events.py": ("ingestion-event-registry",),
    "preferences.py": ("user-preferences",),
    "priority_contacts.py": ("ingestion-priority-contacts",),
    "qa.py": ("qa-dashboard",),
    "runtime_config.py": ("runtime-config-api",),
    "spend.py": ("dashboard-spend-dashboard",),
    "spotify.py": ("dashboard-spotify-setup",),
}


class SpecIndexUnavailableError(OSError):
    """The repository's ``openspec/specs`` tree is missing, escaped, or unreadable."""


@dataclass(frozen=True, slots=True)
class GoverningSpecExcerpt:
    """One governing requirement excerpt resolved for a call-site path."""

    capability: str
    spec_path: str
    line: int
    requirement: str
    req_id: str | None
    scope: str | None
    excerpt: str
    match_reason: str


@dataclass(frozen=True, slots=True)
class _ParsedBlock:
    capability: str
    spec_path: str
    line: int
    requirement: str
    req_id: str | None
    scope: str | None
    normative_text: str
    file_refs: frozenset[str]
    module_refs: frozenset[str]


def normalize_call_site_path(call_site: str) -> str | None:
    """Return a validated repo-relative POSIX path under ``src/`` or ``roster/``, or ``None``.

    Rejects empty strings, absolute paths, traversal segments (``..`` or ``.``), backslashes,
    non-file call-site descriptors (e.g. ``connector:spotify``), and paths outside ``src/``
    and ``roster/``.
    """
    if not isinstance(call_site, str):
        return None
    stripped = call_site.strip()
    if not stripped or "\\" in stripped or "\x00" in stripped:
        return None
    match = _CALL_SITE_RE.fullmatch(stripped)
    if match is None:
        return None
    path = match.group("path")
    parts = path.split("/")
    if parts[0] not in _ALLOWED_ROOTS or len(parts) < 2:
        return None
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return path


def resolve_call_site_file(repo_root: Path, call_site: str) -> str | None:
    """Validate *call_site* and confirm the target is a regular file inside *repo_root*."""
    rel_path = normalize_call_site_path(call_site)
    if rel_path is None:
        return None
    root_resolved = repo_root.resolve()
    candidate = repo_root / rel_path
    try:
        candidate_resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not candidate_resolved.is_relative_to(root_resolved):
        return None
    if not candidate_resolved.is_file():
        return None
    return rel_path


def _fence_mask(lines: list[str]) -> list[bool]:
    """True for lines inside or delimiting a fenced code block."""
    mask = [False] * len(lines)
    active: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        if active is None:
            opener = _FENCE_OPEN.match(line)
            if opener:
                active = (opener.group(1)[0], len(opener.group(1)))
                mask[index] = True
            continue
        mask[index] = True
        closer = _FENCE_CLOSE.match(line)
        if closer and closer.group(1)[0] == active[0] and len(closer.group(1)) >= active[1]:
            active = None
    return mask


def _extract_refs(text: str) -> tuple[frozenset[str], frozenset[str]]:
    files: set[str] = set()
    for match in _SPEC_FILE_REF_RE.finditer(text):
        normalized = normalize_call_site_path(match.group(1))
        if normalized is not None:
            files.add(normalized)
    modules = {match.group(1) for match in _SPEC_MODULE_REF_RE.finditer(text)}
    return frozenset(files), frozenset(modules)


def _extract_normative_text(body: list[str]) -> str:
    """Extract collapsed normative prose before the first scenario heading."""
    mask = _fence_mask(body)
    lead: list[str] = []
    fallback: list[str] = []
    in_lead = True
    for index, line in enumerate(body):
        if mask[index]:
            continue
        if _ID_LINE.match(line) or _SOURCE_LINE.match(line) or _SCOPE_LINE.match(line):
            continue
        if _SUBHEADING.match(line) or line.strip() == "---":
            in_lead = False
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if in_lead:
            lead.append(stripped)
        else:
            fallback.append(stripped)
    chosen = lead or fallback
    return " ".join(" ".join(chosen).split())


def _parse_spec(
    capability: str, spec_rel_path: str, text: str
) -> tuple[tuple[_ParsedBlock, ...], frozenset[str], frozenset[str]]:
    """Parse one canonical ``spec.md`` into requirement blocks plus spec-level path/module refs."""
    lines = text.splitlines()
    mask = _fence_mask(lines)
    blocks: list[_ParsedBlock] = []
    spec_prose_lines: list[str] = []

    current_name: str | None = None
    current_line: int = 0
    current_body: list[str] = []

    def close() -> None:
        nonlocal current_name, current_line, current_body
        if current_name is None:
            return
        body_mask = _fence_mask(current_body)
        req_id: str | None = None
        scope: str | None = None
        for idx, body_line in enumerate(current_body):
            if body_mask[idx]:
                continue
            if req_id is None:
                id_match = _ID_LINE.match(body_line)
                if id_match:
                    req_id = id_match.group(1)
            if scope is None:
                scope_match = _SCOPE_LINE.match(body_line)
                if scope_match:
                    scope = scope_match.group(1)
        unfenced_body = [line for idx, line in enumerate(current_body) if not body_mask[idx]]
        block_text = "\n".join([current_name, *unfenced_body])
        file_refs, module_refs = _extract_refs(block_text)
        blocks.append(
            _ParsedBlock(
                capability=capability,
                spec_path=spec_rel_path,
                line=current_line,
                requirement=current_name,
                req_id=req_id,
                scope=scope,
                normative_text=_extract_normative_text(current_body),
                file_refs=file_refs,
                module_refs=module_refs,
            )
        )
        current_name = None
        current_line = 0
        current_body = []

    for index, line in enumerate(lines):
        if not mask[index]:
            req_match = _REQUIREMENT_HEADER.match(line)
            if req_match:
                close()
                current_name = req_match.group(1).strip()
                current_line = index + 1
                current_body = []
                continue
            section_match = _SECTION_HEADER.match(line)
            if section_match and not line.startswith("###"):
                close()
                continue
        if current_name is not None:
            current_body.append(line)
        elif not mask[index]:
            spec_prose_lines.append(line)
    close()

    spec_file_refs, spec_module_refs = _extract_refs("\n".join(spec_prose_lines))
    return tuple(blocks), spec_file_refs, spec_module_refs


def _bound_excerpt(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_MARKER):
        return text[:max_chars]
    return text[: max_chars - len(_TRUNCATION_MARKER)].rstrip() + _TRUNCATION_MARKER


def _module_names_for_path(rel_path: str) -> tuple[str, ...]:
    """Return canonical ``butlers.*`` dotted module name(s) for a Python file under ``src/``."""
    if not rel_path.startswith("src/butlers/") or not rel_path.endswith(".py"):
        return ()
    without_prefix = rel_path.removeprefix("src/")
    without_ext = without_prefix.removesuffix(".py")
    parts = without_ext.split("/")
    if not parts:
        return ()
    if parts[-1] == "__init__":
        if len(parts) < 2:
            return ()
        return (".".join(parts[:-1]), ".".join(parts))
    return (".".join(parts),)


def _longest_prefix_capability(slug: str, prefix: str, capabilities: frozenset[str]) -> str | None:
    """Match ``<prefix><cap-stem>`` where ``slug`` starts with ``<cap-stem>-``."""
    matches = [
        cap
        for cap in capabilities
        if cap.startswith(prefix) and slug.startswith(cap.removeprefix(prefix) + "-")
    ]
    if not matches:
        return None
    return max(matches, key=lambda name: (len(name), name))


def _canonical_capabilities(rel_path: str, capabilities: frozenset[str]) -> tuple[str, ...]:
    """Resolve canonical capability name(s) for a validated ``src/`` or ``roster/`` path.

    Every returned capability is guaranteed to exist in *capabilities* (never invented).
    """
    parts = rel_path.split("/")
    candidates: list[str] = []

    def add(*names: str) -> None:
        for name in names:
            if name in capabilities and name not in candidates:
                candidates.append(name)

    if parts[0] == "roster" and len(parts) >= 3:
        butler = parts[1]
        if butler != "shared":
            if parts[2] == "api":
                add(f"{butler}-api", f"dashboard-{butler}-api", f"dashboard-{butler}")
            if len(parts) >= 4 and parts[2] in {"tools", "jobs"}:
                stem = Path(parts[-1]).stem
                if stem != "__init__":
                    add(f"{butler}-{stem.replace('_', '-')}")
            add(f"butler-{butler}", f"staffer-{butler}")
        return tuple(candidates)

    if parts[:2] != ["src", "butlers"] or len(parts) < 3:
        return ()

    if rel_path in _EXACT_PATH_CAPABILITIES:
        add(*_EXACT_PATH_CAPABILITIES[rel_path])
        return tuple(candidates)

    if parts[-1] != "__init__.py":
        for prefix, caps in _PREFIX_PATH_CAPABILITIES:
            if rel_path.startswith(prefix):
                add(*caps)
                return tuple(candidates)

    area = parts[2]

    if area == "modules" and len(parts) >= 4:
        entry = parts[3]
        if entry != "__init__.py":
            stem = Path(entry).stem if len(parts) == 4 else entry
            slug = stem.replace("_", "-")
            before = len(candidates)
            add(f"module-{slug}", f"staffer-{slug}")
            if len(candidates) == before and len(parts) == 4:
                pref = _longest_prefix_capability(slug, "module-", capabilities)
                if pref is not None:
                    add(pref)
        return tuple(candidates)

    if area == "connectors" and len(parts) >= 4:
        entry = parts[3]
        if entry != "__init__.py":
            stem = Path(entry).stem if len(parts) == 4 else entry
            slug = stem.replace("_", "-")
            before = len(candidates)
            add(f"connector-{slug}", slug)
            if len(candidates) == before:
                pref = _longest_prefix_capability(slug, "connector-", capabilities)
                if pref is not None:
                    add(pref)
        return tuple(candidates)

    if area == "core" and len(parts) >= 4:
        sub = parts[3]
        if sub != "__init__.py":
            stem = Path(sub).stem if len(parts) == 4 else sub
            slug = stem.replace("_", "-")
            before = len(candidates)
            add(f"core-{slug}", slug)
            if len(candidates) == before:
                pref = _longest_prefix_capability(slug, "core-", capabilities)
                if pref is not None:
                    add(pref)
        return tuple(candidates)

    if area == "api" and len(parts) >= 5 and parts[3] == "routers":
        router_file = parts[4]
        if router_file != "__init__.py":
            add(*_API_ROUTER_ALIASES.get(router_file, ()))
            slug = Path(router_file).stem.replace("_", "-")
            add(f"dashboard-{slug}", slug)
        return tuple(candidates)

    if area != "__init__.py":
        stem = Path(area).stem if len(parts) == 3 else area
        add(stem.replace("_", "-"))
    return tuple(candidates)


class SpecTraceIndex:
    """Immutable deterministic index from repo-relative paths to canonical OpenSpec blocks."""

    def __init__(
        self,
        repo_root: Path,
        blocks_by_capability: dict[str, tuple[_ParsedBlock, ...]],
        blocks_by_file_ref: dict[str, tuple[_ParsedBlock, ...]],
        blocks_by_module_ref: dict[str, tuple[_ParsedBlock, ...]],
        caps_by_spec_file_ref: dict[str, tuple[str, ...]],
        caps_by_spec_module_ref: dict[str, tuple[str, ...]],
    ) -> None:
        self._repo_root = repo_root
        self._capabilities = frozenset(blocks_by_capability)
        self._blocks_by_capability = blocks_by_capability
        self._blocks_by_file_ref = blocks_by_file_ref
        self._blocks_by_module_ref = blocks_by_module_ref
        self._caps_by_spec_file_ref = caps_by_spec_file_ref
        self._caps_by_spec_module_ref = caps_by_spec_module_ref

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @classmethod
    def from_repo(cls, repo_root: Path) -> SpecTraceIndex:
        """Build the spec-trace index by scanning ``<repo_root>/openspec/specs/*/spec.md``.

        Raises :class:`SpecIndexUnavailableError` if ``openspec/specs`` does not exist,
        escapes *repo_root* via symlink, or any canonical ``spec.md`` cannot be read.
        """
        root_resolved = repo_root.resolve()
        specs_dir = repo_root / "openspec" / "specs"
        try:
            specs_resolved = specs_dir.resolve(strict=True)
        except OSError as exc:
            raise SpecIndexUnavailableError("openspec/specs directory not found") from exc
        if not specs_resolved.is_relative_to(root_resolved) or not specs_resolved.is_dir():
            raise SpecIndexUnavailableError("openspec/specs is not a directory inside repo_root")

        blocks_by_capability: dict[str, tuple[_ParsedBlock, ...]] = {}
        file_ref_acc: dict[str, list[_ParsedBlock]] = {}
        module_ref_acc: dict[str, list[_ParsedBlock]] = {}
        spec_file_acc: dict[str, list[str]] = {}
        spec_module_acc: dict[str, list[str]] = {}

        try:
            cap_dirs = sorted(specs_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise SpecIndexUnavailableError("failed to list openspec/specs") from exc

        for cap_dir in cap_dirs:
            spec_file = cap_dir / "spec.md"
            if not cap_dir.is_dir() or not spec_file.exists():
                continue
            try:
                spec_resolved = spec_file.resolve(strict=True)
            except OSError as exc:
                raise SpecIndexUnavailableError(f"unreadable spec {cap_dir.name}") from exc
            if not spec_resolved.is_relative_to(root_resolved) or not spec_resolved.is_file():
                raise SpecIndexUnavailableError(
                    f"spec {cap_dir.name} resolves outside repository root"
                )
            try:
                text = spec_resolved.read_text(encoding="utf-8")
            except OSError as exc:
                raise SpecIndexUnavailableError(f"failed to read spec {cap_dir.name}") from exc

            capability = cap_dir.name
            spec_rel = f"openspec/specs/{capability}/spec.md"
            parsed_blocks, spec_files, spec_modules = _parse_spec(capability, spec_rel, text)
            blocks_by_capability[capability] = parsed_blocks

            for block in parsed_blocks:
                for ref in block.file_refs:
                    file_ref_acc.setdefault(ref, []).append(block)
                for mod in block.module_refs:
                    module_ref_acc.setdefault(mod, []).append(block)
            for ref in sorted(spec_files):
                spec_file_acc.setdefault(ref, []).append(capability)
            for mod in sorted(spec_modules):
                spec_module_acc.setdefault(mod, []).append(capability)

        def _sort_blocks(items: list[_ParsedBlock]) -> tuple[_ParsedBlock, ...]:
            return tuple(
                sorted(
                    items,
                    key=lambda b: (b.req_id is None, b.capability, b.req_id or "", b.line),
                )
            )

        return cls(
            repo_root=repo_root,
            blocks_by_capability=blocks_by_capability,
            blocks_by_file_ref={k: _sort_blocks(v) for k, v in file_ref_acc.items()},
            blocks_by_module_ref={k: _sort_blocks(v) for k, v in module_ref_acc.items()},
            caps_by_spec_file_ref={k: tuple(sorted(set(v))) for k, v in spec_file_acc.items()},
            caps_by_spec_module_ref={k: tuple(sorted(set(v))) for k, v in spec_module_acc.items()},
        )

    def resolve_capabilities(self, call_site: str) -> tuple[str, ...]:
        """Return ordered governing capability names for *call_site* (empty if unmapped/invalid)."""
        rel_path = resolve_call_site_file(self._repo_root, call_site)
        if rel_path is None:
            return ()
        ordered: list[str] = []

        def add(cap: str) -> None:
            if cap in self._capabilities and cap not in ordered:
                ordered.append(cap)

        for block in self._blocks_by_file_ref.get(rel_path, ()):
            add(block.capability)
        for mod in _module_names_for_path(rel_path):
            for block in self._blocks_by_module_ref.get(mod, ()):
                add(block.capability)
        for cap in _canonical_capabilities(rel_path, self._capabilities):
            add(cap)
        for cap in self._caps_by_spec_file_ref.get(rel_path, ()):
            add(cap)
        for mod in _module_names_for_path(rel_path):
            for cap in self._caps_by_spec_module_ref.get(mod, ()):
                add(cap)
        return tuple(ordered)

    def lookup(
        self,
        call_site: str,
        *,
        max_items: int = MAX_GOVERNING_SPECS,
        max_excerpt_chars: int = MAX_SPEC_EXCERPT_CHARS,
    ) -> tuple[GoverningSpecExcerpt, ...]:
        """Return deterministic, bounded governing spec excerpts for *call_site*."""
        if max_items <= 0:
            return ()
        rel_path = resolve_call_site_file(self._repo_root, call_site)
        if rel_path is None:
            return ()

        modules = _module_names_for_path(rel_path)
        results: list[GoverningSpecExcerpt] = []
        seen: set[tuple[str, int]] = set()

        def emit(block: _ParsedBlock, match_reason: str) -> bool:
            key = (block.capability, block.line)
            if key in seen or not block.normative_text:
                return False
            seen.add(key)
            results.append(
                GoverningSpecExcerpt(
                    capability=block.capability,
                    spec_path=block.spec_path,
                    line=block.line,
                    requirement=block.requirement,
                    req_id=block.req_id,
                    scope=block.scope,
                    excerpt=_bound_excerpt(block.normative_text, max_excerpt_chars),
                    match_reason=match_reason,
                )
            )
            return len(results) >= max_items

        # Tier 1: Requirement blocks directly referencing this exact file path.
        for block in self._blocks_by_file_ref.get(rel_path, ()):
            if emit(block, "direct_path"):
                return tuple(results)

        # Tier 2: Requirement blocks directly referencing this file's Python module name.
        for mod in modules:
            for block in self._blocks_by_module_ref.get(mod, ()):
                if emit(block, "direct_module"):
                    return tuple(results)

        # Tier 3: Canonical path-to-capability specs + spec-level direct refs.
        # Within each capability, explicit REQ-ID blocks come before untagged blocks.
        tier3_caps: list[tuple[str, str]] = []
        seen_caps: set[str] = set()
        for cap in _canonical_capabilities(rel_path, self._capabilities):
            if cap not in seen_caps:
                seen_caps.add(cap)
                tier3_caps.append((cap, "canonical_path"))
        for cap in self._caps_by_spec_file_ref.get(rel_path, ()):
            if cap not in seen_caps:
                seen_caps.add(cap)
                tier3_caps.append((cap, "direct_path"))
        for mod in modules:
            for cap in self._caps_by_spec_module_ref.get(mod, ()):
                if cap not in seen_caps:
                    seen_caps.add(cap)
                    tier3_caps.append((cap, "direct_module"))

        for cap, reason in tier3_caps:
            ordered_blocks = sorted(
                self._blocks_by_capability.get(cap, ()),
                key=lambda b: (b.req_id is None, b.req_id or "", b.line),
            )
            for block in ordered_blocks:
                if emit(block, reason):
                    return tuple(results)

        return tuple(results)


def format_governing_spec(entry: GoverningSpecExcerpt) -> str:
    """Format one :class:`GoverningSpecExcerpt` as a deterministic evidence bundle item body."""
    header_parts = [f"spec={entry.capability}", f"path={entry.spec_path}:{entry.line}"]
    if entry.req_id:
        header_parts.insert(0, entry.req_id)
    if entry.scope:
        header_parts.append(f"scope={entry.scope}")
    header = " ".join(header_parts)
    return f"{header} | Requirement: {entry.requirement} | {entry.excerpt}"


def lookup_governing_specs(
    repo_root: Path,
    call_site: str,
    *,
    max_items: int = MAX_GOVERNING_SPECS,
    max_excerpt_chars: int = MAX_SPEC_EXCERPT_CHARS,
) -> tuple[GoverningSpecExcerpt, ...]:
    """Validate *call_site*, build the repo spec-trace index, and return governing excerpts.

    Invalid or outside-``src/``/``roster/`` call-sites return ``()`` immediately without touching
    ``openspec/specs``. Valid call-sites against a missing or unreadable ``openspec/specs``
    raise :class:`SpecIndexUnavailableError`.
    """
    if normalize_call_site_path(call_site) is None:
        return ()
    index = SpecTraceIndex.from_repo(repo_root)
    return index.lookup(
        call_site,
        max_items=max_items,
        max_excerpt_chars=max_excerpt_chars,
    )
