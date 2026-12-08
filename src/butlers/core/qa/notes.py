"""Investigation notes schema and tolerant parser for QA self-healing output."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)


class _NotesModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class BlurbSegment(_NotesModel):
    claim: str
    text: str


class Claim(_NotesModel):
    evidence_ids: list[str]
    note: str
    #: Set by the dispatcher when none of the cited lines is supported (never agent-trusted).
    unsupported: bool = False


class EvidenceLine(_NotesModel):
    id: str
    ts: str
    lvl: str
    butler: str
    msg: str
    #: Notes v2: the dispatcher-issued bundle item id this line quotes (``E1``...).
    ref: str | None = None
    #: Set only by the dispatcher; incoming values are ignored.
    unsupported: bool = False


class CounterEvidenceItem(_NotesModel):
    hypothesis: str
    verdict: Literal["rejected", "accepted", "pending"]
    reason: str


class DiffLine(_NotesModel):
    kind: Literal["meta", "+", "-", " "]
    text: str


class Verification(_NotesModel):
    """Whether the dispatcher checked these notes against its recorded evidence bundle."""

    state: Literal["verified", "unverified"] = "unverified"
    #: Digest of the recorded bundle the notes were checked against (``verified`` only).
    bundle_digest: str | None = None


#: Maximum number of pytest reproducer node IDs accepted per investigation.
MAX_REPRODUCER_NODES = 20
#: Maximum character length of a single pytest node ID.
MAX_REPRODUCER_NODE_LEN = 512
_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_test_module_path(path: str) -> bool:
    """Return True if *path* is a safe test file under ``tests/`` or ``roster/*/tests/``."""
    if not path or path.startswith(("/", "~", "-")) or "\\" in path:
        return False
    parts = path.split("/")
    if any(
        not part or part in (".", "..") or not _SAFE_PATH_SEGMENT_RE.fullmatch(part)
        for part in parts
    ):
        return False
    in_tests = parts[0] == "tests" or (
        len(parts) >= 3 and parts[0] == "roster" and parts[2] == "tests"
    )
    if not in_tests:
        return False
    filename = PurePosixPath(path).name
    if filename == "conftest.py" or not filename.endswith(".py"):
        return False
    return filename.startswith("test_") or filename.endswith("_test.py")


def validate_reproducer_node(raw_node: str) -> str:
    """Validate and normalize one pytest node ID, rejecting path traversal and flag injection."""
    if not isinstance(raw_node, str):
        raise ValueError("reproducer node must be a string")
    node = raw_node.strip()
    if not node:
        raise ValueError("reproducer node must not be empty")
    if len(node) > MAX_REPRODUCER_NODE_LEN:
        raise ValueError("reproducer node exceeds maximum length")
    if _CONTROL_CHAR_RE.search(node):
        raise ValueError("reproducer node contains control characters")
    if node.startswith("-"):
        raise ValueError("reproducer node must not start with '-' (flag injection)")

    file_part, *item_parts = node.split("::")
    if not is_test_module_path(file_part):
        raise ValueError(f"reproducer node file path is not a valid test module: {file_part!r}")
    for item in item_parts:
        if not item or item.startswith("-"):
            raise ValueError(f"reproducer node selector is invalid: {item!r}")
    return node


def validate_reproducer_nodes(nodes: Sequence[str]) -> list[str]:
    """Validate and deduplicate a sequence of pytest reproducer node IDs."""
    if len(nodes) > MAX_REPRODUCER_NODES:
        raise ValueError(f"reproducer_nodes exceeds maximum of {MAX_REPRODUCER_NODES}")
    seen: set[str] = set()
    validated: list[str] = []
    for raw_node in nodes:
        node = validate_reproducer_node(raw_node)
        if node not in seen:
            seen.add(node)
            validated.append(node)
    return validated


ReproducerNodes = Annotated[list[str], AfterValidator(validate_reproducer_nodes)]


class InvestigationNotes(_NotesModel):
    schema_version: Literal[1, 2]
    headline: str
    hypothesis: str
    blurb_segments: list[str | BlurbSegment]
    claims: dict[str, Claim]
    evidence_lines: list[EvidenceLine]
    counter_evidence: list[CounterEvidenceItem]
    why_this_fix: str
    diff_snapshot: list[DiffLine]
    #: Exact pytest node IDs that fail on base and pass on head (notes v2+).
    reproducer_nodes: ReproducerNodes = Field(default_factory=list)
    #: Set only by the dispatcher; whatever the agent wrote here is discarded.
    verification: Verification = Verification()


ParseStatus = Literal["ok", "partial", "failed"]


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _bundle_texts(bodies: Mapping[str, object]) -> dict[str, str]:
    """Item id -> whitespace-normalised text from the dispatcher-held bundle bodies."""
    texts: dict[str, str] = {}
    sections = bodies.get("sections")
    for section in sections if isinstance(sections, list) else []:
        items = section.get("items") if isinstance(section, dict) else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                texts[item["id"]] = _normalized(str(item.get("text") or ""))
    return texts


#: A quote shorter than this proves nothing (a single character is contained in any item), so it
#: only counts when it is the item's whole text.
MIN_QUOTE_CHARS = 16


def reset_verification(notes: InvestigationNotes) -> InvestigationNotes:
    """Discard every agent-supplied verification claim: nothing is verified yet."""
    return notes.model_copy(
        update={
            "evidence_lines": [
                line.model_copy(update={"unsupported": False}) for line in notes.evidence_lines
            ],
            "claims": {
                claim_id: claim.model_copy(update={"unsupported": False})
                for claim_id, claim in notes.claims.items()
            },
            "verification": Verification(),
        }
    )


def _quote_supported(msg: str, item_text: str | None) -> bool:
    if not msg or item_text is None:
        return False
    if msg == item_text:
        return True
    return len(msg) >= MIN_QUOTE_CHARS and msg in item_text


def verify_evidence_against_bundle(
    notes: InvestigationNotes, bodies: Mapping[str, object]
) -> InvestigationNotes:
    """Mark evidence lines and claims the dispatcher's own bundle record does not support.

    ``bodies`` is the dispatcher-held anonymized bundle (never the agent-visible copy). A line
    is supported only when its ``ref`` names a bundle item and its ``msg``, after whitespace
    normalisation, is the item's whole text or a span of at least ``MIN_QUOTE_CHARS``
    characters of it, so an invented, edited or trivially short quote cannot pass. A claim is
    unsupported when it cites no supported line. Only ``msg`` is checked: ``ts``, ``lvl`` and
    ``butler`` are agent-reported because bundle items carry no such metadata. Agent-supplied
    flags and verification state are discarded.
    """
    texts = _bundle_texts(bodies)
    lines = []
    supported: set[str] = set()
    for line in notes.evidence_lines:
        ok = line.ref is not None and _quote_supported(_normalized(line.msg), texts.get(line.ref))
        if ok:
            supported.add(line.id)
        lines.append(line.model_copy(update={"unsupported": not ok}))
    claims = {
        claim_id: claim.model_copy(
            update={"unsupported": not any(e in supported for e in claim.evidence_ids)}
        )
        for claim_id, claim in notes.claims.items()
    }
    digest = bodies.get("digest")
    return notes.model_copy(
        update={
            "evidence_lines": lines,
            "claims": claims,
            "verification": Verification(
                state="verified", bundle_digest=digest if isinstance(digest, str) else None
            ),
        }
    )


def carry_forward_verification(
    notes: InvestigationNotes, stored: Mapping[str, object] | None
) -> InvestigationNotes:
    """Keep an earlier verification when the bundle bodies are no longer available.

    A re-persist after retention pruning has nothing to check against; it must not turn flags
    the dispatcher already stored back into clean ones. Only a stored ``verified`` result is
    carried, and a line inherits its stored flag only when its id, ``ref`` and normalised
    ``msg`` all still match the stored line: a rewritten quote is unverified, so unsupported.
    A claim's flag is recomputed from the carried line flags, so it can never outlive the
    lines it cites.
    """
    notes = reset_verification(notes)
    verification = stored.get("verification") if isinstance(stored, Mapping) else None
    if not isinstance(verification, Mapping) or verification.get("state") != "verified":
        return notes
    stored_lines = stored.get("evidence_lines") if stored else None
    earlier: dict[str, tuple[object, str, bool]] = {
        str(line["id"]): (
            line.get("ref"),
            _normalized(str(line.get("msg", ""))),
            bool(line.get("unsupported")),
        )
        for line in (stored_lines if isinstance(stored_lines, list) else [])
        if isinstance(line, Mapping) and "id" in line
    }
    lines = []
    supported: set[str] = set()
    for line in notes.evidence_lines:
        before = earlier.get(line.id)
        unchanged = (
            before is not None and before[0] == line.ref and before[1] == _normalized(line.msg)
        )
        unsupported = True if not unchanged or before is None else before[2]
        if not unsupported:
            supported.add(line.id)
        lines.append(line.model_copy(update={"unsupported": unsupported}))
    claims = {
        cid: claim.model_copy(
            update={"unsupported": not any(e in supported for e in claim.evidence_ids)}
        )
        for cid, claim in notes.claims.items()
    }
    digest = verification.get("bundle_digest")
    return notes.model_copy(
        update={
            "evidence_lines": lines,
            "claims": claims,
            "verification": Verification(
                state="verified", bundle_digest=digest if isinstance(digest, str) else None
            ),
        }
    )


def can_be_patch_ready(notes: InvestigationNotes) -> bool:
    """A case needs at least one supported claim: no claims is no evidenced diagnosis."""
    return any(not claim.unsupported for claim in notes.claims.values())


_FIELD_ADAPTERS = {
    name: TypeAdapter(
        Annotated[field.annotation, *field.metadata] if field.metadata else field.annotation
    )
    for name, field in InvestigationNotes.model_fields.items()
}
_MISSING_FIELD_DEFAULTS = {
    "schema_version": 1,
    "headline": "",
    "hypothesis": "",
    "blurb_segments": [],
    "claims": {},
    "evidence_lines": [],
    "counter_evidence": [],
    "why_this_fix": "",
    "diff_snapshot": [],
    "reproducer_nodes": [],
    "verification": Verification(),
}


def parse_investigation_notes(raw: str) -> tuple[InvestigationNotes | None, ParseStatus]:
    """Parse agent-authored investigation notes without raising on malformed input."""

    try:
        decoded = json.loads(raw)
    except Exception:
        return None, "failed"

    if not isinstance(decoded, dict):
        return None, "failed"

    # Strip dispatcher metadata before either validation path so it cannot affect note recovery.
    decoded.pop("verification", None)
    claims = decoded.get("claims")
    if isinstance(claims, dict):
        for claim in claims.values():
            if isinstance(claim, dict):
                claim.pop("unsupported", None)
    evidence = decoded.get("evidence_lines")
    if isinstance(evidence, list):
        for line in evidence:
            if isinstance(line, dict):
                line.pop("unsupported", None)

    try:
        return InvestigationNotes.model_validate(decoded), "ok"
    except Exception:
        pass

    partial_kwargs = {}
    recovered_any = False
    for field_name, adapter in _FIELD_ADAPTERS.items():
        if field_name in decoded:
            try:
                partial_kwargs[field_name] = adapter.validate_python(decoded[field_name])
            except ValidationError:
                pass
            except Exception:
                pass
            else:
                recovered_any = True
                continue

        if field_name in _MISSING_FIELD_DEFAULTS:
            default = _MISSING_FIELD_DEFAULTS[field_name]
            partial_kwargs[field_name] = (
                default.copy() if isinstance(default, (list, dict)) else default
            )

    if not recovered_any:
        return None, "failed"

    return InvestigationNotes.model_construct(**partial_kwargs), "partial"
