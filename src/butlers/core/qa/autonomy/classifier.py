"""Deterministic failure-class key, hard-stop, and blast-radius classifiers.

Pure functions with zero I/O or external dependencies.  All path matching fails
closed: traversal segments (``..``), absolute paths, backslashes, NUL bytes,
control characters, symlinks, and hard-stop doctrine/CI/migration/security/prod
paths always classify as :attr:`BlastRadius.HARD_STOP`, capping the export at
:attr:`AutonomyRung.L2` with ``design_required=True``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from butlers.core.qa.autonomy.hard_stops import hard_stop_reason_for_path
from butlers.core.qa.autonomy.models import (
    AutonomyRung,
    BlastRadius,
    ExportClassification,
    FailureClassKey,
)

#: Blast-radius size caps for non-hard-stop exports.
LOW_MAX_ADDED_LINES: Final[int] = 150
LOW_MAX_FILES: Final[int] = 5
MEDIUM_MAX_ADDED_LINES: Final[int] = 400
MEDIUM_MAX_FILES: Final[int] = 15

#: Allowlisted top-level prefixes for low-radius application/test/docs patches.
_LOW_ALLOWLIST_PREFIXES: Final[tuple[str, ...]] = (
    "src/",
    "roster/",
    "tests/",
    "frontend/src/",
    "docs/",
)

#: Additional non-hard-stop prefixes permitted up to medium blast radius.
_MEDIUM_EXTRA_PREFIXES: Final[tuple[str, ...]] = ("scripts/",)

#: Test-harness files excluded from low blast radius even under allowlisted roots.
_LOW_EXCLUDED_EXACT_NAMES: Final[frozenset[str]] = frozenset({"conftest.py"})
_LOW_EXCLUDED_PREFIXES: Final[tuple[str, ...]] = ("src/butlers/testing/",)

#: Sentinel spellings emitted by discovery/fingerprinting for missing identity fields.
_UNKNOWN_SENTINELS: Final[frozenset[str]] = frozenset({"unknown", "<unknown>", "none", "<none>"})

_WINDOWS_DRIVE_RE = re.compile(r"^[a-zA-Z]:")
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_source_type(source_type: str | None) -> str:
    if not source_type:
        return "unknown"
    cleaned = _WHITESPACE_RE.sub("_", source_type.strip().lower()).replace(":", "_")
    if not cleaned or cleaned in _UNKNOWN_SENTINELS:
        return "unknown"
    return cleaned


def _normalize_exception_type(exception_type: str | None) -> str:
    if not exception_type:
        return "unknown"
    cleaned = _WHITESPACE_RE.sub("", exception_type.strip()).replace(":", ".")
    if not cleaned or cleaned.lower() in _UNKNOWN_SENTINELS:
        return "unknown"
    return cleaned


def _extract_call_site_package(call_site: str | None) -> str:
    """Derive a deterministic dotted package name from a finding's call site.

    Handles both ``<path>:<function>`` frames (e.g.
    ``src/butlers/core/qa/dispatch.py:dispatch_qa_investigation`` ->
    ``butlers.core.qa``) and dotted logger/module paths (e.g.
    ``butlers.core.qa.dispatch`` -> ``butlers.core.qa``).  Sentinel spellings
    such as ``"<unknown>:<unknown>"`` and invalid or traversal inputs normalize
    to ``"unknown"``.
    """
    if not call_site:
        return "unknown"
    raw = call_site.strip()
    if not raw or raw.lower() in _UNKNOWN_SENTINELS:
        return "unknown"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return "unknown"

    head = raw.split(":", 1)[0].strip()
    if not head or head.lower() in _UNKNOWN_SENTINELS:
        return "unknown"

    normalized = head.replace("\\", "/")
    if "/" in normalized or normalized.lower().endswith(".py"):
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
        if normalized.lower().startswith("src/"):
            normalized = normalized[4:]
        raw_parts = [part for part in normalized.split("/") if part and part != "."]
        if not raw_parts or any(part == ".." for part in raw_parts):
            return "unknown"
        parts = [part.lower() for part in raw_parts]
        leaf = parts[-1]
        if leaf.endswith(".py"):
            stem = leaf[:-3]
            if stem == "__init__":
                parts = parts[:-1]
            else:
                parts[-1] = stem
                if len(parts) > 1:
                    parts = parts[:-1]
        elif len(parts) > 1:
            parts = parts[:-1]
        result = ".".join(parts) if parts else "unknown"
        return "unknown" if result in _UNKNOWN_SENTINELS else result

    dotted_parts = [part.strip().lower() for part in normalized.split(".") if part.strip()]
    if not dotted_parts or any(part in {".", ".."} for part in dotted_parts):
        return "unknown"
    if len(dotted_parts) > 1:
        dotted_parts = dotted_parts[:-1]
    result = ".".join(dotted_parts)
    return "unknown" if result in _UNKNOWN_SENTINELS else result


def build_failure_class_key(
    source_type: str | None,
    exception_type: str | None,
    call_site: str | None,
) -> FailureClassKey:
    """Build a deterministic :class:`FailureClassKey` from finding coordinates.

    Any missing, empty, ``"unknown"``, or ``"<unknown>"`` ``exception_type``
    permanently caps ``max_allowed_rung`` at :attr:`AutonomyRung.L2`.
    """
    norm_source = _normalize_source_type(source_type)
    norm_exc = _normalize_exception_type(exception_type)
    norm_pkg = _extract_call_site_package(call_site)
    max_allowed = AutonomyRung.L2 if norm_exc == "unknown" else AutonomyRung.L6
    canonical_key = f"{norm_source}:{norm_exc}:{norm_pkg}"
    return FailureClassKey(
        source_type=norm_source,
        exception_type=norm_exc,
        call_site_package=norm_pkg,
        canonical_key=canonical_key,
        max_allowed_rung=max_allowed,
    )


def _normalize_repo_path(raw_path: str) -> tuple[str | None, str | None]:
    """Validate and normalize a repo-relative POSIX path.

    Returns ``(normalized_path, None)`` on success, or ``(None, reason)`` when
    the path is malformed, absolute, or attempts traversal.  Fails closed on
    any control byte, NUL byte, backslash, Windows drive prefix, leading ``/``,
    or ``..`` segment.
    """
    if not isinstance(raw_path, str) or not raw_path or not raw_path.strip():
        return None, "invalid_path:empty"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        return None, "invalid_path:control_char"
    if "\\" in raw_path:
        return None, "invalid_path:backslash"
    if raw_path.startswith("/"):
        return None, "absolute_path"
    if _WINDOWS_DRIVE_RE.match(raw_path):
        return None, "absolute_path:drive"

    raw_segments = raw_path.split("/")
    cleaned_segments: list[str] = []
    for segment in raw_segments:
        if segment in {"", "."}:
            continue
        if segment == "..":
            return None, "path_traversal"
        cleaned_segments.append(segment)

    if not cleaned_segments:
        return None, "invalid_path:empty"
    return "/".join(cleaned_segments), None


def _is_low_allowlisted(normalized_path: str) -> bool:
    lower = normalized_path.lower()
    if not any(lower.startswith(prefix) for prefix in _LOW_ALLOWLIST_PREFIXES):
        return False
    basename = lower.rsplit("/", 1)[-1]
    if basename in _LOW_EXCLUDED_EXACT_NAMES:
        return False
    if any(lower.startswith(prefix) for prefix in _LOW_EXCLUDED_PREFIXES):
        return False
    return True


def _is_medium_allowlisted(normalized_path: str) -> bool:
    lower = normalized_path.lower()
    return any(
        lower.startswith(prefix) for prefix in (*_LOW_ALLOWLIST_PREFIXES, *_MEDIUM_EXTRA_PREFIXES)
    )


def classify_export_paths(
    changed_paths: Sequence[str],
    *,
    added_lines: int,
    file_count: int,
    symlink_paths: Sequence[str] = (),
) -> ExportClassification:
    """Deterministically classify a sealed export's blast radius and hard stops.

    Parameters
    ----------
    changed_paths:
        Repository-relative POSIX paths added, modified, or deleted by the export.
    added_lines:
        Total number of added lines across the export.
    file_count:
        Number of files changed by the export (effective count is bounded below
        by the number of distinct paths in *changed_paths*).
    symlink_paths:
        Optional paths whose git tree entry carries symlink mode ``120000``.
        Any symlink entry escalates the export to :attr:`BlastRadius.HARD_STOP`.
    """
    if added_lines < 0:
        raise ValueError("added_lines must be non-negative")
    if file_count < 0:
        raise ValueError("file_count must be non-negative")

    normalized_paths: list[str] = []
    seen_paths: set[str] = set()
    hard_stop_reasons: list[str] = []

    for raw in changed_paths:
        norm, error_reason = _normalize_repo_path(raw)
        if error_reason is not None or norm is None:
            reason = error_reason or "invalid_path"
            if reason not in hard_stop_reasons:
                hard_stop_reasons.append(reason)
            continue
        if norm not in seen_paths:
            seen_paths.add(norm)
            normalized_paths.append(norm)
        hs_reason = hard_stop_reason_for_path(norm)
        if hs_reason is not None and hs_reason not in hard_stop_reasons:
            hard_stop_reasons.append(hs_reason)

    for raw_sym in symlink_paths:
        norm_sym, error_reason = _normalize_repo_path(raw_sym)
        if error_reason is not None or norm_sym is None:
            reason = f"symlink:{error_reason or 'invalid_path'}"
        else:
            if norm_sym not in seen_paths:
                seen_paths.add(norm_sym)
                normalized_paths.append(norm_sym)
            reason = f"symlink:{norm_sym}"
        if reason not in hard_stop_reasons:
            hard_stop_reasons.append(reason)

    normalized_tuple = tuple(sorted(normalized_paths))
    effective_file_count = max(file_count, len(normalized_tuple))

    if hard_stop_reasons:
        return ExportClassification(
            blast_radius=BlastRadius.HARD_STOP,
            max_rung=AutonomyRung.L2,
            design_required=True,
            hard_stop_reasons=tuple(sorted(hard_stop_reasons)),
            changed_paths=normalized_tuple,
            added_lines=added_lines,
            file_count=effective_file_count,
        )

    if not normalized_tuple:
        # Fail closed when no allowlisted paths were observed.
        return ExportClassification(
            blast_radius=BlastRadius.HIGH,
            max_rung=AutonomyRung.L3,
            design_required=False,
            hard_stop_reasons=(),
            changed_paths=(),
            added_lines=added_lines,
            file_count=effective_file_count,
        )

    all_low = all(_is_low_allowlisted(path) for path in normalized_tuple)
    if all_low and added_lines <= LOW_MAX_ADDED_LINES and effective_file_count <= LOW_MAX_FILES:
        return ExportClassification(
            blast_radius=BlastRadius.LOW,
            max_rung=AutonomyRung.L6,
            design_required=False,
            hard_stop_reasons=(),
            changed_paths=normalized_tuple,
            added_lines=added_lines,
            file_count=effective_file_count,
        )

    all_medium = all(_is_medium_allowlisted(path) for path in normalized_tuple)
    if (
        all_medium
        and added_lines <= MEDIUM_MAX_ADDED_LINES
        and effective_file_count <= MEDIUM_MAX_FILES
    ):
        return ExportClassification(
            blast_radius=BlastRadius.MEDIUM,
            max_rung=AutonomyRung.L3,
            design_required=False,
            hard_stop_reasons=(),
            changed_paths=normalized_tuple,
            added_lines=added_lines,
            file_count=effective_file_count,
        )

    return ExportClassification(
        blast_radius=BlastRadius.HIGH,
        max_rung=AutonomyRung.L3,
        design_required=False,
        hard_stop_reasons=(),
        changed_paths=normalized_tuple,
        added_lines=added_lines,
        file_count=effective_file_count,
    )
