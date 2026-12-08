"""Receipt models, JUnit XML parsing, pytest classification, and persistence."""

from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

#: Default wall-clock cap (5 minutes) per verifier subprocess run.
DEFAULT_VERIFY_TIMEOUT_SECONDS: Final[float] = 300.0
#: Maximum characters retained from subprocess combined stdout/stderr in a receipt.
MAX_OUTPUT_TAIL_CHARS: Final[int] = 4000

#: Failure message prefixes indicating import/syntax collection issues rather than a reproducer.
_UNCERTAIN_FAILURE_PREFIXES: Final[tuple[str, ...]] = (
    "ImportError:",
    "ModuleNotFoundError:",
    "SyntaxError:",
    "IndentationError:",
)

#: Verdicts that represent transient verifier errors rather than deterministic tree outcomes.
_NON_REUSABLE_REASONS: Final[frozenset[str]] = frozenset({"verify_timeout", "verifier_error"})

_SUMMARY_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)\b")

PytestOutcome = Literal["fail", "pass", "red_uncertain", "not_run", "timeout", "error"]
RuffOutcome = Literal["pass", "fail", "skipped", "timeout", "error"]
DiagnosisOutcome = Literal["patch_ready", "patch_unverified"]


class _ReceiptModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PytestRunReceipt(_ReceiptModel):
    """Execution receipt for a single RED or GREEN pytest invocation."""

    command: list[str]
    exit_code: int | None = None
    duration_ms: int = 0
    outcome: PytestOutcome
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    timed_out: bool = False
    output_tail: str = ""


class RuffRunReceipt(_ReceiptModel):
    """Execution receipt for ``ruff check`` on changed Python files."""

    command: list[str]
    exit_code: int | None = None
    duration_ms: int = 0
    outcome: RuffOutcome
    changed_python_files: list[str] = Field(default_factory=list)
    timed_out: bool = False
    output_tail: str = ""


class VerificationReceipt(_ReceiptModel):
    """Trusted dispatcher-executed verification receipt for one QA patch."""

    schema_version: Literal[1] = 1
    diagnosis_outcome: DiagnosisOutcome
    reason: str
    base_sha: str | None = None
    head_sha: str | None = None
    base_tree_digest: str | None = None
    head_tree_digest: str | None = None
    reproducer_nodes: list[str] = Field(default_factory=list)
    infra_touched: bool = False
    infra_touched_files: list[str] = Field(default_factory=list)
    red: PytestRunReceipt | None = None
    green: PytestRunReceipt | None = None
    ruff: RuffRunReceipt | None = None
    reused: bool = False
    verified_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def summary_dict(self) -> dict[str, Any]:
        """Compact summary safe for QA journal event data."""
        return {
            "diagnosis_outcome": self.diagnosis_outcome,
            "reason": self.reason,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "base_tree_digest": self.base_tree_digest,
            "head_tree_digest": self.head_tree_digest,
            "reproducer_nodes": list(self.reproducer_nodes),
            "infra_touched": self.infra_touched,
            "infra_touched_files": list(self.infra_touched_files),
            "red_exit_code": self.red.exit_code if self.red else None,
            "red_outcome": self.red.outcome if self.red else None,
            "green_exit_code": self.green.exit_code if self.green else None,
            "green_outcome": self.green.outcome if self.green else None,
            "ruff_outcome": self.ruff.outcome if self.ruff else None,
            "reused": self.reused,
        }


@dataclass(frozen=True)
class _ParsedJunit:
    tests: int
    passed: int
    failed: int
    errors: int
    skipped: int
    failure_messages: tuple[str, ...]
    from_xml: bool


def _parse_junit_xml(junit_path: Path, combined_output: str) -> _ParsedJunit:
    if junit_path.is_file():
        try:
            root = ET.fromstring(junit_path.read_text(encoding="utf-8", errors="replace"))
            suites = root.findall("testsuite") if root.tag == "testsuites" else [root]
            tests = 0
            failures = 0
            errors = 0
            skipped = 0
            failure_messages: list[str] = []
            for suite in suites:
                tests += int(suite.attrib.get("tests", "0"))
                failures += int(suite.attrib.get("failures", "0"))
                errors += int(suite.attrib.get("errors", "0"))
                skipped += int(suite.attrib.get("skipped", "0"))
                for tc in suite.findall("testcase"):
                    for fail_el in tc.findall("failure"):
                        failure_messages.append(fail_el.attrib.get("message", ""))
            passed = max(0, tests - failures - errors - skipped)
            return _ParsedJunit(
                tests=tests,
                passed=passed,
                failed=failures,
                errors=errors,
                skipped=skipped,
                failure_messages=tuple(failure_messages),
                from_xml=True,
            )
        except (ET.ParseError, ValueError, OSError):
            pass

    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for line in reversed(combined_output.splitlines()):
        matches = _SUMMARY_COUNT_RE.findall(line)
        if matches:
            for num_str, label in matches:
                num = int(num_str)
                if label in ("error", "errors"):
                    counts["errors"] += num
                elif label in ("skipped", "xfailed"):
                    counts["skipped"] += num
                elif label == "xpassed":
                    counts["passed"] += num
                elif label in counts:
                    counts[label] += num
            break
    total = counts["passed"] + counts["failed"] + counts["errors"] + counts["skipped"]
    return _ParsedJunit(
        tests=total,
        passed=counts["passed"],
        failed=counts["failed"],
        errors=counts["errors"],
        skipped=counts["skipped"],
        failure_messages=(),
        from_xml=False,
    )


def _all_failures_uncertain(parsed: _ParsedJunit) -> bool:
    if not parsed.failure_messages:
        return False
    return all(
        msg.lstrip().startswith(_UNCERTAIN_FAILURE_PREFIXES) for msg in parsed.failure_messages
    )


def _classify_pytest_run(
    *,
    phase: Literal["red", "green"],
    exit_code: int,
    parsed: _ParsedJunit,
) -> PytestOutcome:
    if exit_code in (2, 3, 4):
        return "red_uncertain" if phase == "red" else "error"
    if parsed.errors > 0:
        return "red_uncertain" if phase == "red" else "fail"
    if exit_code == 5 or parsed.skipped > 0 or parsed.tests == 0 or not parsed.from_xml:
        return "not_run"
    if exit_code == 0:
        if parsed.passed >= 1 and parsed.failed == 0:
            return "pass"
        return "not_run"
    if exit_code == 1:
        if parsed.failed >= 1:
            if phase == "red" and _all_failures_uncertain(parsed):
                return "red_uncertain"
            return "fail"
        return "red_uncertain" if phase == "red" else "fail"
    return "error"


def _try_reuse_receipt(
    existing_receipt: VerificationReceipt | Mapping[str, Any] | None,
    *,
    base_tree_digest: str,
    head_tree_digest: str,
    reproducer_nodes: list[str],
) -> VerificationReceipt | None:
    if existing_receipt is None:
        return None
    if isinstance(existing_receipt, VerificationReceipt):
        candidate = existing_receipt
    elif isinstance(existing_receipt, Mapping):
        try:
            candidate = VerificationReceipt.model_validate(existing_receipt)
        except ValidationError:
            return None
    else:
        return None

    if candidate.reason in _NON_REUSABLE_REASONS:
        return None
    if (
        candidate.base_tree_digest == base_tree_digest
        and candidate.head_tree_digest == head_tree_digest
        and candidate.reproducer_nodes == reproducer_nodes
    ):
        return candidate.model_copy(update={"reused": True})
    return None


async def persist_verification_receipt(
    pool: Any,
    attempt_id: uuid.UUID,
    receipt: VerificationReceipt,
) -> None:
    """Persist a verification receipt on the attempt's finding(s) in ``structured_evidence``."""
    await pool.execute(
        """
        UPDATE public.qa_findings
        SET structured_evidence = jsonb_set(
                COALESCE(structured_evidence, '{}'::jsonb),
                '{verification_receipt}',
                $2,
                true
            )
        WHERE healing_attempt_id = $1
        """,
        attempt_id,
        receipt.model_dump(mode="json"),
    )
