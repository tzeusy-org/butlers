"""Deterministic path-to-capability spec-trace index for QA evidence bundles (bu-ejow5p.22).

Maps a validated repository-relative call-site path under ``src/`` or ``roster/`` to the
governing ``openspec/specs/<capability>/spec.md`` requirement blocks, REQ-IDs, and bounded
normative excerpts. Rejects path traversal and symlinks escaping ``repo_root`` / ``openspec/specs``,
never invents coverage or REQ-IDs, and raises :class:`SpecIndexUnavailableError` when the
canonical spec tree is missing, escaped, or unreadable.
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

_CALL_SITE_RE = re.compile(
    r"^(?P<path>(?:src|roster)/[A-Za-z0-9_./-]{1,220}\.[A-Za-z0-9]{1,8})"
    r"(?::(?:\d+|[A-Za-z_<>][A-Za-z0-9_.<>-]{0,120}))?$"
)
_SECTION_HEADER = re.compile(r"^##\s+(.+?)\s*$")
_REQUIREMENT_HEADER = re.compile(r"^###\s*Requirement:\s*(.+?)\s*$", re.IGNORECASE)
_SUBHEADING = re.compile(r"^####\s+")
_FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})")
_FENCE_CLOSE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")
_ID_LINE = re.compile(r"^ID:\s*(REQ-[A-Za-z0-9_-]+-\d+)\s*$")
_SOURCE_LINE = re.compile(r"^Source:\s*\S")
_SCOPE_LINE = re.compile(r"^Scope:\s*(v1-mandatory|v1-reserved|post-v1)\s*$")
_SPEC_FILE_REF_RE = re.compile(
    r"(?:^|[\s`'\"(\[])((?:src|roster)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]{1,8})"
)
_SPEC_MODULE_REF_RE = re.compile(r"\b(butlers(?:\.[a-z_][a-z0-9_]*){1,8})\b")

# Non-obvious exact-file and prefix mappings; every candidate is verified against openspec/specs/.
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
    "src/butlers/core/qa/sources/log_scanner.py": ("qa-log-scanner", "staffer-qa"),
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
    **{
        f"src/butlers/core/qa/{name}": ("qa-triage", "staffer-qa")
        for name in (
            "dismissals.py",
            "findings.py",
            "known_issue_links.py",
            "severity.py",
            "triage.py",
        )
    },
    **{
        f"src/butlers/core/qa/{name}": ("staffer-qa",)
        for name in (
            "journal.py",
            "models.py",
            "patrol_provenance.py",
            "patrol_status.py",
            "relay.py",
        )
    },
}
_PREFIX_PATH_CAPABILITIES: Final[tuple[tuple[str, tuple[str, ...]], ...]] = (
    ("src/butlers/core/qa/sources/", ("staffer-qa",)),
    ("src/butlers/core/qa/", ("qa-investigation-dispatch", "staffer-qa")),
    ("src/butlers/core/runtimes/", ("core-spawner",)),
    ("src/butlers/chronicler/", ("butler-chronicler",)),
)
_AREA_PREFIXES: Final[dict[str, tuple[str, bool]]] = {
    "modules": ("module-", True),
    "connectors": ("connector-", False),
    "core": ("core-", False),
}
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
    """Return a validated repo-relative POSIX path under ``src/`` or ``roster/``, or ``None``."""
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
    if parts[0] not in _ALLOWED_ROOTS or len(parts) < 2 or any(p in {"", ".", ".."} for p in parts):
        return None
    return path


def resolve_call_site_file(repo_root: Path, call_site: str) -> str | None:
    """Validate *call_site* and confirm the target is a regular file inside *repo_root*."""
    rel_path = normalize_call_site_path(call_site)
    if rel_path is None:
        return None
    try:
        resolved = (repo_root / rel_path).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(repo_root.resolve()) or not resolved.is_file():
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
    files = {
        norm
        for m in _SPEC_FILE_REF_RE.finditer(text)
        if (norm := normalize_call_site_path(m.group(1))) is not None
    }
    modules = {m.group(1) for m in _SPEC_MODULE_REF_RE.finditer(text)}
    return frozenset(files), frozenset(modules)


def _extract_normative_text(unfenced_lines: list[str]) -> str:
    """Extract collapsed normative prose before the first scenario heading."""
    lead: list[str] = []
    fallback: list[str] = []
    in_lead = True
    for line in unfenced_lines:
        if _ID_LINE.match(line) or _SOURCE_LINE.match(line) or _SCOPE_LINE.match(line):
            continue
        if _SUBHEADING.match(line) or line.strip() == "---":
            in_lead = False
            continue
        if stripped := line.strip():
            (lead if in_lead else fallback).append(stripped)
    return " ".join(" ".join(lead or fallback).split())


def _parse_spec(
    capability: str, spec_rel_path: str, text: str
) -> tuple[tuple[_ParsedBlock, ...], frozenset[str], frozenset[str]]:
    """Parse one canonical ``spec.md`` into requirement blocks plus spec-level path/module refs."""
    lines = text.splitlines()
    mask = _fence_mask(lines)
    blocks: list[_ParsedBlock] = []
    spec_prose_lines: list[str] = []
    current_name: str | None = None
    current_line = 0
    current_unfenced: list[str] = []

    def close() -> None:
        nonlocal current_name, current_line, current_unfenced
        if current_name is None:
            return
        req_id: str | None = None
        scope: str | None = None
        for body_line in current_unfenced:
            if req_id is None and (m := _ID_LINE.match(body_line)):
                req_id = m.group(1)
            if scope is None and (m := _SCOPE_LINE.match(body_line)):
                scope = m.group(1)
        file_refs, module_refs = _extract_refs("\n".join([current_name, *current_unfenced]))
        blocks.append(
            _ParsedBlock(
                capability=capability,
                spec_path=spec_rel_path,
                line=current_line,
                requirement=current_name,
                req_id=req_id,
                scope=scope,
                normative_text=_extract_normative_text(current_unfenced),
                file_refs=file_refs,
                module_refs=module_refs,
            )
        )
        current_name, current_line, current_unfenced = None, 0, []

    for index, line in enumerate(lines):
        if mask[index]:
            continue
        if req_match := _REQUIREMENT_HEADER.match(line):
            close()
            current_name, current_line, current_unfenced = req_match.group(1).strip(), index + 1, []
            continue
        if _SECTION_HEADER.match(line) and not line.startswith("###"):
            close()
            continue
        (current_unfenced if current_name is not None else spec_prose_lines).append(line)
    close()

    spec_files, spec_modules = _extract_refs("\n".join(spec_prose_lines))
    return tuple(blocks), spec_files, spec_modules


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
    parts = rel_path.removeprefix("src/").removesuffix(".py").split("/")
    if not parts:
        return ()
    if parts[-1] == "__init__":
        return () if len(parts) < 2 else (".".join(parts[:-1]), ".".join(parts))
    return (".".join(parts),)


def _longest_prefix_capability(slug: str, prefix: str, capabilities: frozenset[str]) -> str | None:
    matches = [
        cap
        for cap in capabilities
        if cap.startswith(prefix) and slug.startswith(cap.removeprefix(prefix) + "-")
    ]
    return max(matches, key=lambda name: (len(name), name)) if matches else None


def _canonical_capabilities(rel_path: str, capabilities: frozenset[str]) -> tuple[str, ...]:
    """Resolve canonical capability name(s) for a validated ``src/`` or ``roster/`` path."""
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
                if (stem := Path(parts[-1]).stem) != "__init__":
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
    if area in _AREA_PREFIXES and len(parts) >= 4:
        entry = parts[3]
        if entry != "__init__.py":
            prefix, direct_files_only = _AREA_PREFIXES[area]
            slug = (Path(entry).stem if len(parts) == 4 else entry).replace("_", "-")
            before = len(candidates)
            add(f"{prefix}{slug}", f"staffer-{slug}" if area == "modules" else slug)
            if len(candidates) == before and (not direct_files_only or len(parts) == 4):
                if (pref := _longest_prefix_capability(slug, prefix, capabilities)) is not None:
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
        add((Path(area).stem if len(parts) == 3 else area).replace("_", "-"))
    return tuple(candidates)


def _read_contained_spec(cap_dir: Path, specs_resolved: Path) -> str | None:
    """Validate *cap_dir* and its ``spec.md`` stay inside *specs_resolved* and read UTF-8 text."""
    if not cap_dir.is_dir() and not cap_dir.is_symlink():
        return None
    try:
        cap_resolved = cap_dir.resolve(strict=True)
    except OSError as exc:
        raise SpecIndexUnavailableError(f"unreadable spec dir {cap_dir.name}") from exc
    if not cap_resolved.is_relative_to(specs_resolved):
        raise SpecIndexUnavailableError(f"spec dir {cap_dir.name} resolves outside openspec/specs")
    if not cap_resolved.is_dir():
        return None
    spec_file = cap_resolved / "spec.md"
    if not spec_file.exists() and not spec_file.is_symlink():
        return None
    try:
        spec_resolved = spec_file.resolve(strict=True)
    except OSError as exc:
        raise SpecIndexUnavailableError(f"unreadable spec {cap_dir.name}") from exc
    if not spec_resolved.is_relative_to(specs_resolved) or not spec_resolved.is_file():
        raise SpecIndexUnavailableError(f"spec {cap_dir.name} resolves outside openspec/specs")
    try:
        return spec_resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SpecIndexUnavailableError(f"failed to read spec {cap_dir.name}") from exc


@dataclass(frozen=True, slots=True)
class SpecTraceIndex:
    """Immutable deterministic index from repo-relative paths to canonical OpenSpec blocks."""

    _repo_root: Path
    _capabilities: frozenset[str]
    _blocks_by_capability: dict[str, tuple[_ParsedBlock, ...]]
    _blocks_by_file_ref: dict[str, tuple[_ParsedBlock, ...]]
    _blocks_by_module_ref: dict[str, tuple[_ParsedBlock, ...]]
    _caps_by_spec_file_ref: dict[str, tuple[str, ...]]
    _caps_by_spec_module_ref: dict[str, tuple[str, ...]]

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @classmethod
    def from_repo(cls, repo_root: Path) -> SpecTraceIndex:
        """Scan ``<repo_root>/openspec/specs/*/spec.md`` into a deterministic index."""
        root_resolved = repo_root.resolve()
        specs_dir = repo_root / "openspec" / "specs"
        try:
            specs_resolved = specs_dir.resolve(strict=True)
        except OSError as exc:
            raise SpecIndexUnavailableError("openspec/specs directory not found") from exc
        if not specs_resolved.is_relative_to(root_resolved) or not specs_resolved.is_dir():
            raise SpecIndexUnavailableError("openspec/specs is not a directory inside repo_root")
        try:
            cap_dirs = sorted(specs_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise SpecIndexUnavailableError("failed to list openspec/specs") from exc

        blocks_by_cap: dict[str, tuple[_ParsedBlock, ...]] = {}
        file_refs: dict[str, list[_ParsedBlock]] = {}
        module_refs: dict[str, list[_ParsedBlock]] = {}
        spec_file_caps: dict[str, list[str]] = {}
        spec_mod_caps: dict[str, list[str]] = {}

        for cap_dir in cap_dirs:
            text = _read_contained_spec(cap_dir, specs_resolved)
            if text is None:
                continue
            cap = cap_dir.name
            parsed, s_files, s_mods = _parse_spec(cap, f"openspec/specs/{cap}/spec.md", text)
            blocks_by_cap[cap] = parsed
            for block in parsed:
                for ref in block.file_refs:
                    file_refs.setdefault(ref, []).append(block)
                for mod in block.module_refs:
                    module_refs.setdefault(mod, []).append(block)
            for ref in sorted(s_files):
                spec_file_caps.setdefault(ref, []).append(cap)
            for mod in sorted(s_mods):
                spec_mod_caps.setdefault(mod, []).append(cap)

        def _sort(items: list[_ParsedBlock]) -> tuple[_ParsedBlock, ...]:
            return tuple(
                sorted(
                    items, key=lambda b: (b.req_id is None, b.capability, b.req_id or "", b.line)
                )
            )

        return cls(
            _repo_root=repo_root,
            _capabilities=frozenset(blocks_by_cap),
            _blocks_by_capability=blocks_by_cap,
            _blocks_by_file_ref={k: _sort(v) for k, v in file_refs.items()},
            _blocks_by_module_ref={k: _sort(v) for k, v in module_refs.items()},
            _caps_by_spec_file_ref={k: tuple(sorted(set(v))) for k, v in spec_file_caps.items()},
            _caps_by_spec_module_ref={k: tuple(sorted(set(v))) for k, v in spec_mod_caps.items()},
        )

    def _tier3_capabilities(
        self, rel_path: str, modules: tuple[str, ...]
    ) -> tuple[tuple[str, str], ...]:
        ordered: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(cap: str, reason: str) -> None:
            if cap in self._capabilities and cap not in seen:
                seen.add(cap)
                ordered.append((cap, reason))

        for cap in _canonical_capabilities(rel_path, self._capabilities):
            add(cap, "canonical_path")
        for cap in self._caps_by_spec_file_ref.get(rel_path, ()):
            add(cap, "direct_path")
        for mod in modules:
            for cap in self._caps_by_spec_module_ref.get(mod, ()):
                add(cap, "direct_module")
        return tuple(ordered)

    def resolve_capabilities(self, call_site: str) -> tuple[str, ...]:
        """Return ordered governing capability names for *call_site* (empty if unmapped/invalid)."""
        rel_path = resolve_call_site_file(self._repo_root, call_site)
        if rel_path is None:
            return ()
        modules = _module_names_for_path(rel_path)
        ordered: list[str] = []

        def add(cap: str) -> None:
            if cap in self._capabilities and cap not in ordered:
                ordered.append(cap)

        for block in self._blocks_by_file_ref.get(rel_path, ()):
            add(block.capability)
        for mod in modules:
            for block in self._blocks_by_module_ref.get(mod, ()):
                add(block.capability)
        for cap, _reason in self._tier3_capabilities(rel_path, modules):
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
        if (
            max_items <= 0
            or (rel_path := resolve_call_site_file(self._repo_root, call_site)) is None
        ):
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

        for block in self._blocks_by_file_ref.get(rel_path, ()):
            if emit(block, "direct_path"):
                return tuple(results)
        for mod in modules:
            for block in self._blocks_by_module_ref.get(mod, ()):
                if emit(block, "direct_module"):
                    return tuple(results)
        for cap, reason in self._tier3_capabilities(rel_path, modules):
            ordered = sorted(
                self._blocks_by_capability.get(cap, ()),
                key=lambda b: (b.req_id is None, b.req_id or "", b.line),
            )
            for block in ordered:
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
    return f"{' '.join(header_parts)} | Requirement: {entry.requirement} | {entry.excerpt}"


def lookup_governing_specs(
    repo_root: Path,
    call_site: str,
    *,
    max_items: int = MAX_GOVERNING_SPECS,
    max_excerpt_chars: int = MAX_SPEC_EXCERPT_CHARS,
) -> tuple[GoverningSpecExcerpt, ...]:
    """Validate *call_site*, build the repo spec-trace index, and return governing excerpts."""
    if normalize_call_site_path(call_site) is None:
        return ()
    return SpecTraceIndex.from_repo(repo_root).lookup(
        call_site, max_items=max_items, max_excerpt_chars=max_excerpt_chars
    )
