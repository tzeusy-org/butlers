"""Structure-only allowlist packet schema and validators for QA-to-fleet handoffs (bu-ejow5p.10).

Packets crossing from the QA runtime to the fleet carry ONLY typed, regex-validated
structural fields. Free-text fields (``event_summary``, ``evidence_lines``, ``hypothesis``,
``diff_snapshot``, ``context``, ``structured_evidence``) are excluded by construction so
no PII or prompt-injection text can ever cross the boundary.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from butlers.core.qa.models import QaFinding

HANDOFF_PACKET_SCHEMA_VERSION: Final[int] = 1

HandoffState = Literal[
    "pending",
    "offered",
    "merged_seen",
    "deployed",
    "verified",
    "regressed",
    "dismissed",
    "expired",
]

HANDOFF_STATES: Final[tuple[str, ...]] = HandoffState.__args__
OPEN_HANDOFF_STATES: Final[frozenset[str]] = frozenset(
    {"pending", "offered", "merged_seen", "deployed"}
)
ACTIVE_HANDOFF_STATES: Final[frozenset[str]] = frozenset({"offered", "merged_seen", "deployed"})

HandoffSourceType = Literal[
    "log_scanner",
    "session_records",
    "butler_reports",
    "tool_call_failures",
    "infra_state",
]
ALLOWED_SOURCE_TYPES: Final[frozenset[str]] = frozenset(HandoffSourceType.__args__)

ALLOWED_PACKET_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "handoff_id",
        "incident_key",
        "source_butler",
        "exception_type",
        "call_site",
        "fingerprints",
        "source_types",
        "severity_min",
        "occurrence_total",
        "patrols_seen",
        "first_seen",
        "last_seen",
        "state",
        "generation",
        "regression_of",
        "dossier_case_id",
    }
)

#: Strict fully-qualified Python exception class name (no whitespace, punctuation, or prose).
EXCEPTION_TYPE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
MAX_EXCEPTION_TYPE_LEN: Final[int] = 200

#: Strict app-frame call site: ``src/.../*.py:function`` or ``roster/.../*.py:function``.
CALL_SITE_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:src|roster)/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_-]+\.py:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
MAX_CALL_SITE_LEN: Final[int] = 300

SOURCE_BUTLER_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
FINGERPRINT_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: Operational exception classes stay with the condition ledger rather than fleet handoff.
DEFAULT_OPERATIONAL_EXCEPTION_CLASSES: Final[frozenset[str]] = frozenset(
    {
        "TimeoutError",
        "asyncio.TimeoutError",
        "ConnectionError",
        "ConnectionRefusedError",
        "ConnectionResetError",
        "BrokenPipeError",
        "httpx.TimeoutException",
        "httpx.ConnectTimeout",
        "httpx.ReadTimeout",
        "httpx.WriteTimeout",
        "httpx.PoolTimeout",
        "httpx.ConnectError",
        "httpx.RemoteProtocolError",
        "asyncpg.exceptions.TooManyConnectionsError",
        "asyncpg.exceptions.CannotConnectNowError",
        "asyncpg.exceptions.ConnectionDoesNotExistError",
        "anthropic.AuthenticationError",
        "anthropic.RateLimitError",
        "anthropic.APIConnectionError",
        "anthropic.APITimeoutError",
        "openai.AuthenticationError",
        "openai.RateLimitError",
        "openai.APIConnectionError",
        "openai.APITimeoutError",
        "google.api_core.exceptions.Unauthenticated",
        "google.api_core.exceptions.ResourceExhausted",
        "google.api_core.exceptions.ServiceUnavailable",
        "google.api_core.exceptions.DeadlineExceeded",
    }
)


class HandoffPacketValidationError(ValueError):
    """Raised when a structural field fails the handoff packet allowlist validator.

    Carries a fixed machine-readable ``reason`` code and never echoes untrusted input text.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Handoff packet refused: {reason}")


def validate_source_butler(value: Any) -> str:
    if not isinstance(value, str) or not SOURCE_BUTLER_RE.fullmatch(value):
        raise HandoffPacketValidationError("invalid_source_butler")
    return value


def validate_exception_type(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > MAX_EXCEPTION_TYPE_LEN
        or value.lower() == "unknown"
        or not EXCEPTION_TYPE_RE.fullmatch(value)
    ):
        raise HandoffPacketValidationError("invalid_exception_type")
    return value


def validate_call_site(value: Any) -> str:
    if (
        not isinstance(value, str)
        or len(value) > MAX_CALL_SITE_LEN
        or not CALL_SITE_RE.fullmatch(value)
    ):
        raise HandoffPacketValidationError("invalid_call_site")
    path_part = value.split(":", 1)[0]
    segments = path_part.split("/")
    if any(not seg or seg.startswith(".") or set(seg) <= {"."} for seg in segments):
        raise HandoffPacketValidationError("invalid_call_site")
    return value


def validate_fingerprint(value: Any) -> str:
    if not isinstance(value, str) or not FINGERPRINT_RE.fullmatch(value):
        raise HandoffPacketValidationError("invalid_fingerprint")
    return value


def validate_source_type(value: Any) -> str:
    if not isinstance(value, str) or value not in ALLOWED_SOURCE_TYPES:
        raise HandoffPacketValidationError("invalid_source_type")
    return value


def validate_severity(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 4):
        raise HandoffPacketValidationError("invalid_severity")
    return value


def compute_incident_key(source_butler: str, exception_type: str, call_site: str) -> str:
    """Compute the deterministic ``sha256(source_butler|exception_type|call_site)`` key."""
    butler = validate_source_butler(source_butler)
    exc = validate_exception_type(exception_type)
    site = validate_call_site(call_site)
    raw = f"{butler}|{exc}|{site}".encode()
    return hashlib.sha256(raw).hexdigest()


def is_operational_exception(
    exception_type: str,
    operational_classes: frozenset[str] = DEFAULT_OPERATIONAL_EXCEPTION_CLASSES,
) -> bool:
    """Return True if *exception_type* belongs to the operational exception class list."""
    if exception_type in operational_classes:
        return True
    tail = exception_type.rsplit(".", 1)[-1]
    return tail in operational_classes


def validate_finding_structure(finding: QaFinding) -> tuple[str, str, str, str, str, int]:
    """Validate ONLY the structural allowlist fields of a ``QaFinding``.

    Never reads ``event_summary``, ``context``, ``source_file``, or ``structured_evidence``.
    """
    source_butler = validate_source_butler(finding.source_butler)
    exception_type = validate_exception_type(finding.exception_type)
    call_site = validate_call_site(finding.call_site)
    fingerprint = validate_fingerprint(finding.fingerprint)
    source_type = validate_source_type(finding.source_type)
    severity = validate_severity(finding.severity)
    return source_butler, exception_type, call_site, fingerprint, source_type, severity


class HandoffPacket(BaseModel):
    """Structure-only allowlist packet emitted for a QA handoff."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = HANDOFF_PACKET_SCHEMA_VERSION
    handoff_id: uuid.UUID
    incident_key: str
    source_butler: str
    exception_type: str
    call_site: str
    fingerprints: tuple[str, ...]
    source_types: tuple[HandoffSourceType, ...]
    severity_min: int = Field(ge=0, le=4)
    occurrence_total: int = Field(ge=0)
    patrols_seen: int = Field(ge=1)
    first_seen: datetime
    last_seen: datetime
    state: HandoffState
    generation: int = Field(ge=1)
    regression_of: uuid.UUID | None = None
    dossier_case_id: uuid.UUID | None = None

    @field_validator("source_butler")
    @classmethod
    def _check_butler(cls, value: str) -> str:
        return validate_source_butler(value)

    @field_validator("exception_type")
    @classmethod
    def _check_exception_type(cls, value: str) -> str:
        return validate_exception_type(value)

    @field_validator("call_site")
    @classmethod
    def _check_call_site(cls, value: str) -> str:
        return validate_call_site(value)

    @field_validator("fingerprints")
    @classmethod
    def _check_fingerprints(cls, values: Sequence[str]) -> tuple[str, ...]:
        cleaned = tuple(sorted({validate_fingerprint(fp) for fp in values}))
        if not cleaned:
            raise HandoffPacketValidationError("empty_fingerprints")
        return cleaned

    @field_validator("source_types")
    @classmethod
    def _check_source_types(cls, values: Sequence[str]) -> tuple[str, ...]:
        cleaned = tuple(sorted({validate_source_type(src) for src in values}))
        if not cleaned:
            raise HandoffPacketValidationError("empty_source_types")
        return cleaned

    @model_validator(mode="after")
    def _check_incident_key(self) -> HandoffPacket:
        expected = compute_incident_key(self.source_butler, self.exception_type, self.call_site)
        if self.incident_key != expected:
            raise HandoffPacketValidationError("incident_key_mismatch")
        return self


def _require_int(row: Mapping[str, Any], key: str, *, minimum: int, reason: str) -> int:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise HandoffPacketValidationError(reason)
    return value


def project_handoff_packet(row: Mapping[str, Any]) -> HandoffPacket:
    """Project a ``public.qa_handoffs`` row onto the structure-only allowlist packet."""
    if "schema_version" in row:
        sv = row["schema_version"]
        if isinstance(sv, bool) or sv != HANDOFF_PACKET_SCHEMA_VERSION:
            raise HandoffPacketValidationError("invalid_schema_version")
    source_butler = validate_source_butler(row.get("source_butler"))
    exception_type = validate_exception_type(row.get("exception_type"))
    call_site = validate_call_site(row.get("call_site"))
    incident_key = row.get("incident_key")
    expected_key = compute_incident_key(source_butler, exception_type, call_site)
    if incident_key != expected_key:
        raise HandoffPacketValidationError("incident_key_mismatch")

    raw_fps = row.get("fingerprints")
    if not isinstance(raw_fps, (list, tuple)) or not raw_fps:
        raise HandoffPacketValidationError("empty_fingerprints")
    fingerprints = tuple(sorted({validate_fingerprint(fp) for fp in raw_fps}))

    raw_sources = row.get("source_types")
    if not isinstance(raw_sources, (list, tuple)) or not raw_sources:
        raise HandoffPacketValidationError("empty_source_types")
    source_types = tuple(sorted({validate_source_type(src) for src in raw_sources}))

    severity_min = validate_severity(row.get("severity_min"))
    state = row.get("state")
    if state not in HANDOFF_STATES:
        raise HandoffPacketValidationError("invalid_state")

    handoff_id = row.get("id") or row.get("handoff_id")
    if isinstance(handoff_id, str):
        try:
            handoff_id = uuid.UUID(handoff_id)
        except ValueError as exc:
            raise HandoffPacketValidationError("invalid_handoff_id") from exc
    if not isinstance(handoff_id, uuid.UUID):
        raise HandoffPacketValidationError("invalid_handoff_id")

    occurrence_total = _require_int(
        row, "occurrence_total", minimum=0, reason="invalid_occurrence_total"
    )
    patrols_seen = _require_int(row, "patrols_seen", minimum=1, reason="invalid_patrols_seen")
    generation = _require_int(row, "generation", minimum=1, reason="invalid_generation")

    try:
        return HandoffPacket(
            schema_version=HANDOFF_PACKET_SCHEMA_VERSION,
            handoff_id=handoff_id,
            incident_key=expected_key,
            source_butler=source_butler,
            exception_type=exception_type,
            call_site=call_site,
            fingerprints=fingerprints,
            source_types=source_types,  # type: ignore[arg-type]
            severity_min=severity_min,
            occurrence_total=occurrence_total,
            patrols_seen=patrols_seen,
            first_seen=row["first_seen"],
            last_seen=row["last_seen"],
            state=state,
            generation=generation,
            regression_of=row.get("regression_of"),
            dossier_case_id=row.get("dossier_case_id"),
        )
    except HandoffPacketValidationError:
        raise
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise HandoffPacketValidationError("invalid_packet_fields") from exc


def build_handoff_packet_from_finding(
    finding: QaFinding,
    *,
    handoff_id: uuid.UUID,
    state: HandoffState = "offered",
    patrols_seen: int = 2,
    occurrence_total: int | None = None,
    generation: int = 1,
    regression_of: uuid.UUID | None = None,
    dossier_case_id: uuid.UUID | None = None,
    extra_fingerprints: Sequence[str] = (),
    extra_source_types: Sequence[str] = (),
) -> HandoffPacket:
    """Build a structure-only ``HandoffPacket`` directly from a ``QaFinding``.

    Never reads ``finding.event_summary``, ``finding.context``, ``finding.source_file``, or
    ``finding.structured_evidence``.
    """
    source_butler, exception_type, call_site, fingerprint, source_type, severity = (
        validate_finding_structure(finding)
    )
    incident_key = compute_incident_key(source_butler, exception_type, call_site)
    return project_handoff_packet(
        {
            "id": handoff_id,
            "incident_key": incident_key,
            "source_butler": source_butler,
            "exception_type": exception_type,
            "call_site": call_site,
            "fingerprints": [fingerprint, *extra_fingerprints],
            "source_types": [source_type, *extra_source_types],
            "severity_min": severity,
            "occurrence_total": (
                finding.occurrence_count if occurrence_total is None else occurrence_total
            ),
            "patrols_seen": patrols_seen,
            "first_seen": finding.first_seen,
            "last_seen": finding.last_seen,
            "state": state,
            "generation": generation,
            "regression_of": regression_of,
            "dossier_case_id": dossier_case_id,
        }
    )


def serialize_handoff_packet(packet: HandoffPacket) -> dict[str, Any]:
    """Serialize a validated ``HandoffPacket`` to a JSON-ready allowlist dict."""
    payload = packet.model_dump(mode="json")
    if set(payload.keys()) != ALLOWED_PACKET_KEYS:
        raise HandoffPacketValidationError("unexpected_packet_keys")
    return payload
