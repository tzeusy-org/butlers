"""Data models for the QA per-failure-class autonomy trust ladder (bu-ejow5p.15).

Defines the seven graduated autonomy rungs (L0 observe through L6 dev-only
steward deploy), deterministic blast-radius tiers, canonical failure-class
keys, and sealed-export classifications.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum


class AutonomyRung(IntEnum):
    """Graduated autonomy rungs for a QA failure class.

    Rungs are ordered monotonically so ``min(class_rung, capability_rung)`` and
    threshold comparisons behave deterministically.  L4-L6 represent steward
    actors outside QA and are not activated until separately adopted by the
    owner.
    """

    L0 = 0  # observe
    L1 = 1  # diagnose
    L2 = 2  # propose (owner-hand rung)
    L3 = 3  # pr (trusted publisher)
    L4 = 4  # steward_merge
    L5 = 5  # steward_rollback (dev only)
    L6 = 6  # steward_deploy (dev only)

    @property
    def label(self) -> str:
        """Human-readable rung name."""
        return _RUNG_LABELS[self]

    @property
    def code(self) -> str:
        """Short rung code (``"L0"``..``"L6"``)."""
        return self.name

    @classmethod
    def from_str(cls, raw: str) -> AutonomyRung:
        """Parse a rung code (``"L2"``) or label (``"propose"``) case-insensitively."""
        cleaned = raw.strip()
        upper = cleaned.upper()
        if upper in cls.__members__:
            return cls[upper]
        lower = cleaned.lower()
        for rung, label in _RUNG_LABELS.items():
            if lower == label:
                return rung
        raise ValueError(f"Unknown autonomy rung: {raw!r}")


_RUNG_LABELS: dict[AutonomyRung, str] = {
    AutonomyRung.L0: "observe",
    AutonomyRung.L1: "diagnose",
    AutonomyRung.L2: "propose",
    AutonomyRung.L3: "pr",
    AutonomyRung.L4: "steward_merge",
    AutonomyRung.L5: "steward_rollback",
    AutonomyRung.L6: "steward_deploy",
}


class BlastRadius(StrEnum):
    """Deterministic blast-radius classification of a sealed export."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    HARD_STOP = "hard_stop"


@dataclass(frozen=True, slots=True)
class FailureClassKey:
    """Deterministic failure-class identity derived from a QA finding.

    Any class with ``exception_type == "unknown"`` is permanently capped at
    :attr:`AutonomyRung.L2` (owner-hand proposal) so unparsed or redacted
    errors can never be promoted to autonomous PR publication or above.
    """

    source_type: str
    exception_type: str
    call_site_package: str
    canonical_key: str
    max_allowed_rung: AutonomyRung

    @property
    def is_unknown_exception(self) -> bool:
        return self.exception_type == "unknown"


@dataclass(frozen=True, slots=True)
class ExportClassification:
    """Deterministic blast-radius and hard-stop classification for an export."""

    blast_radius: BlastRadius
    max_rung: AutonomyRung
    design_required: bool
    hard_stop_reasons: tuple[str, ...] = ()
    changed_paths: tuple[str, ...] = ()
    added_lines: int = 0
    file_count: int = 0

    @property
    def is_hard_stop(self) -> bool:
        return self.blast_radius == BlastRadius.HARD_STOP
