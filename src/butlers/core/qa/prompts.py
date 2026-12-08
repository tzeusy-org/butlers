"""Investigation agent prompt builder for QA-originated investigations.

Composes the prompt from normalized finding context (fingerprint, exception type,
sanitized summary, source type, occurrence count) without including any raw log
content or user data.

Also provides ``build_review_followup_prompt`` for follow-up agents dispatched
when a QA PR receives reviewer feedback (changes requested or unresolved threads).

Spec reference
--------------
openspec/changes/qa-staffer/specs/qa-investigation-dispatch/spec.md
  §Requirement: QA Investigation Agent Prompt
"""

from __future__ import annotations

import uuid
from typing import Any

from butlers.core.qa.models import QaFinding

# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------

# Runtime note: the shared RuntimeAdapter.invoke contract does not expose a
# structured-output/schema parameter, and Claude is invoked through the same
# prompt/runtime_args path as other runtimes. Keep this as a portable file
# contract until the runtime interface grows a real structured-output hook.
_INVESTIGATION_NOTES_JSON_GUIDANCE = """\
## Writing Structured Investigation Notes (./.qa/investigation_notes.json)

Before terminating, write a JSON file at ``./.qa/investigation_notes.json`` \
inside the repository root matching the ``InvestigationNotes`` schema below. \
This is a portable file contract: the dispatcher validates this file after the \
agent exits, so do not rely on final-response JSON or runtime-specific output \
formatting. Create the ``.qa`` directory if needed. This JSON is persisted into \
the internal QA case record.

Fields:

- ``schema_version``: Always the integer ``2``.
- ``headline``: One concise operator-facing title for the case.
- ``hypothesis``: The final technical root-cause hypothesis you accepted.
- ``blurb_segments``: Ordered diagnosis chunks; use strings for glue text and \
objects with ``claim`` and ``text`` when a sentence should point at a claim. \
These diagnosis fields must describe only observed behavior and established \
causes, never proposed code as though it were already active.
- ``claims``: Object keyed by claim id; each value has ``evidence_ids`` and a \
short ``note`` explaining what those evidence lines establish.
- ``evidence_lines``: Array of evidence objects with ``id``, ``ts``, ``lvl``, \
``butler``, ``msg`` and ``ref``. ``ref`` is the id of the evidence bundle item \
(``E1``...) the line quotes and ``msg`` must be a verbatim span of that item's \
anonymized text (at least 16 characters, or the whole item), never a raw \
log line. A line without a matching ``ref`` is stored as \
unsupported, and a claim citing only unsupported lines is shown as an \
unsupported claim.
- ``counter_evidence``: Array of hypotheses you considered, each with \
``hypothesis``, ``verdict`` (``rejected``, ``accepted``, or ``pending``), and \
``reason``.
- ``why_this_fix``: One or two sentences explaining why the committed change is \
intended to address the accepted hypothesis. Always use proposal language (for \
example, "would" or "is intended to"): this artifact is written before publication \
and must never claim proposed code is active or landed.
- ``diff_snapshot``: Array of diff line objects with ``kind`` (``meta``, \
``+``, ``-``, or a single space) and ``text``.
- ``reproducer_nodes``: Array of exact pytest node IDs (for example \
``["tests/connectors/test_spotify.py::test_scope_mismatch_reauth"]``) that \
fail on the base commit and pass with your fix. The dispatcher independently \
executes these nodes on base (with only your test-file changes) and on head; \
a patch reaches ``patch_ready`` only when RED fails on an assertion/runtime \
bug and GREEN passes with zero skips and no test-infrastructure edits \
(such as ``conftest.py`` or ``pyproject.toml``). Leave ``[]`` only when no \
automated reproducer is possible.

Small example:

```json
{{
  "schema_version": 2,
  "headline": "Spotify ingestion failing - scope renamed upstream",
  "hypothesis": "A hard-coded Spotify scope string drifted from the provider contract.",
  "blurb_segments": [
    {{"claim": "c1", "text": "The connector now receives scope_mismatch from Spotify."}},
    " The provider response isolates the mismatch from token expiry."
  ],
  "claims": {{
    "c1": {{"evidence_ids": ["e1"], "note": "The failing call reached scope validation."}}
  }},
  "evidence_lines": [
    {{
      "id": "e1",
      "ts": "2026-05-14T14:30:11Z",
      "lvl": "ERROR",
      "butler": "chronicler",
      "ref": "E1",
      "msg": "spotify.ingest 401 scope_mismatch /me/player/recently-played"
    }}
  ],
  "counter_evidence": [
    {{
      "hypothesis": "Token expiry",
      "verdict": "rejected",
      "reason": "Refresh reached scope validation before token validation."
    }}
  ],
  "why_this_fix": "Renaming the scope and showing reauth would clear the connector failure.",
  "diff_snapshot": [
    {{"kind": "meta", "text": "src/butlers/connectors/spotify.py"}},
    {{"kind": "-", "text": "scope=user-read-currently-playing"}},
    {{"kind": "+", "text": "scope=user-read-playback-state"}}
  ],
  "reproducer_nodes": [
    "tests/connectors/test_spotify.py::test_scope_mismatch_reauth"
  ]
}}
```

Rules for the JSON file:

- Emit valid JSON only; no Markdown wrapper in ``./.qa/investigation_notes.json``.
- Keep all non-evidence narrative safe for external review: no PII, secrets, \
hostnames, or environment-specific identifiers.
- Include every top-level field, even if an array or object is empty.

"""

_QA_INVESTIGATION_PROMPT_TEMPLATE = """\
You are a QA investigation agent for the butler system. An automated patrol \
cycle has detected a recurring error in the {source_butler} butler and you have \
been spawned to investigate the root cause and propose a fix.

## Error Context

**Fingerprint:** {fingerprint}
**Exception type:** {exception_type}
**Call site:** {call_site}
**Severity:** {severity}
**Sanitized summary:** {event_summary}
**Source butler:** {source_butler}
**Discovery source:** {source_type}
**Occurrences:** {occurrence_count} (first seen: {first_seen}, last seen: {last_seen})

{evidence_section}{evidence_bundle_section}{context_section}{dashboard_section}\
## Your Task

1. Read the relevant source code (your CWD is a QA helper directory inside an \
isolated worktree branched from main; the git repository root is nearby).
2. Identify the root cause of this error.
3. If it is a code bug, work **reproduce-first**:
   a. Write a failing regression test first that reproduces the bug on the base \
code. Do NOT modify ``conftest.py``, ``pyproject.toml``, or shared test \
infrastructure (changes to test infrastructure flag the proposal for manual \
review and prevent ``patch_ready``).
   b. Confirm the exact test node fails on the unpatched code using the \
exact-node pytest ladder (``docs/testing/ci.md``): \
``uv run --no-sync pytest <path/to/test_file.py::test_name> -q --tb=short -n 0``.
   c. Implement the minimal fix, re-run the exact node and its owning test \
file until green, and run ``uv run ruff check`` on the changed Python files.
   d. Record the exact reproducer node ID(s) in ``reproducer_nodes`` inside \
``./.qa/investigation_notes.json``, then commit. The dispatcher will \
independently run red/green verification and handle publication (do NOT push \
yourself).
4. If it is NOT a code bug (external service outage, missing infrastructure, \
bad user data, known limitation): signal this by creating an ``UNFIXABLE`` \
file in the worktree root, then committing it. See the protocol below.

{investigation_notes_json_guidance}\
## Signaling an Unfixable Error

When the error cannot be fixed with a code change, create a file named \
``UNFIXABLE`` in the repository root with a plain-text explanation (≤500 words):

- Why this is NOT a code bug
- The actual root cause
- What a human operator should do to resolve it

Then commit it::

    git add UNFIXABLE
    git commit -m "chore: unfixable — <brief reason>"

The dispatcher detects this file after your session ends and transitions the \
attempt to ``unfixable`` status (no PR will be opened).

## Important Rules

- Do NOT create a PR yourself — the dispatcher handles that.
- Do NOT include any PII, user data, credentials, environment-specific \
information, or sensitive context in commit messages, code changes, the \
UNFIXABLE file.
- Beads is NOT part of the QA workflow. Do NOT run ``bd`` or follow repo-level \
issue-tracker/session-close procedures that are unrelated to this investigation.
- Follow the exact-node pytest ladder (``docs/testing/ci.md``): start with \
``uv run --no-sync pytest <path/to/test_file.py::test_name> -q --tb=short -n 0``, \
then widen to the owning test file ``uv run --no-sync pytest <path/to/test_file.py> \
-q --tb=short`` (include ``roster/<butler>/tests/`` explicitly for roster work), \
and lint changed files with ``uv run ruff check <changed_files>``. Do NOT run \
the full unscoped test suite.
- Stay within the scope of this specific error.
- This investigation was triggered automatically by the QA patrol system, \
not by a live user session. You have no database, log or tracing access; the \
error context above and the evidence bundle (when one is named) are everything \
the dispatcher observed. Do not assume other runtime data exists.
"""

_EVIDENCE_SECTION_TEMPLATE = """\
## Structured Evidence

The QA patrol recorded the following diagnostic identifiers from the discovery \
source.  These do not contain raw log content or user data.  They are \
identifiers only: you cannot look them up, so rely on the evidence bundle \
(when one is named) for anything observed:

{evidence_lines}

"""

_EVIDENCE_BUNDLE_SECTION_TEMPLATE = """\
## Evidence Bundle

The dispatcher observed the following about this error and wrote it, anonymized, to \
``{bundle_path}`` (read-only JSON).  Each item has an id (``E1``, ``E2``, ...) and a \
digest.  A section marked ``unavailable`` could not be read; do not guess its content.  \
Cite only what the bundle contains.

"""

_CONTEXT_SECTION_TEMPLATE = """\
## Diagnostic Context

The discovery source provided the following diagnostic context for this error.
Use it as a starting point, but verify independently:

{context}

"""

_DASHBOARD_SECTION_TEMPLATE = """\
## Investigation Dashboard

View investigation details at: {dashboard_url}

"""

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


_UNRENDERED_EVIDENCE_KEYS = frozenset({"traceback_tail", "evidence_bundle", "verification_receipt"})


def _format_evidence_lines(evidence: dict[str, Any]) -> str:
    """Format a structured evidence dict into human-readable prompt lines.

    Renders each key-value pair as a bullet point.  Lists (e.g. ``session_ids``)
    are rendered as a comma-separated value.  ``None`` values are omitted.

    This function does NOT apply ``_escape()`` — evidence dict values come from
    trusted internal sources (session IDs, log file stems, log levels) that do
    not contain ``{`` or ``}`` characters, so escaping is unnecessary and would
    introduce double-braces in the rendered prompt.
    """
    lines = []
    for key, value in evidence.items():
        # Multi-line evidence (the anonymized traceback tail) is stored for the dossier
        # and is not rendered into the one-line bullet format here.
        if value is None or key in _UNRENDERED_EVIDENCE_KEYS:
            continue
        if isinstance(value, list):
            if not value:
                continue
            rendered = ", ".join(str(v) for v in value)
        else:
            rendered = str(value)
        lines.append(f"- **{key}**: {rendered}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_investigation_prompt(
    finding: QaFinding,
    attempt_id: uuid.UUID,
    dashboard_base_url: str | None = None,
    evidence_bundle_path: str | None = None,
) -> str:
    """Build the investigation prompt for a QA agent session.

    The prompt includes normalized error context from the discovery source.
    No raw log content, user data, or session-specific details are included.

    Parameters
    ----------
    finding:
        The ``QaFinding`` that triggered this investigation.
    attempt_id:
        UUID of the healing_attempts row (used to build the dashboard link).
    dashboard_base_url:
        Optional base URL for the dashboard (e.g. ``"https://dashboard.example.com"``).
        When provided, the prompt includes a link to the investigation detail page.
        When ``None``, the link is omitted (the dashboard may be on a private
        tailnet and the link would leak the hostname to a public PR).

    evidence_bundle_path:
        Where the agent finds the dispatcher's evidence bundle, when one was written.

    Returns
    -------
    str
        Formatted investigation prompt string.
    """

    def _escape(s: str) -> str:
        """Escape curly braces in user-controlled strings to prevent str.format() errors.

        event_summary, context, call_site, etc. may come from log messages or
        error text that contains ``{`` / ``}`` (e.g. JSON, Python format strings,
        stack traces).  These must be escaped before being interpolated into the
        prompt template via str.format() or they raise KeyError / ValueError.
        """
        return s.replace("{", "{{").replace("}", "}}")

    # Build optional structured evidence section
    evidence_section = ""
    if finding.structured_evidence:
        evidence_lines = _format_evidence_lines(finding.structured_evidence)
        if evidence_lines:
            evidence_section = _EVIDENCE_SECTION_TEMPLATE.format(
                evidence_lines=evidence_lines,
            )

    evidence_bundle_section = (
        _EVIDENCE_BUNDLE_SECTION_TEMPLATE.format(bundle_path=_escape(evidence_bundle_path))
        if evidence_bundle_path
        else ""
    )

    # Build optional context section (diagnostic reasoning from butler_reports source)
    context_section = ""
    if finding.context and finding.context.strip():
        context_section = _CONTEXT_SECTION_TEMPLATE.format(context=_escape(finding.context.strip()))

    # Build optional dashboard link section
    dashboard_section = ""
    if dashboard_base_url:
        dashboard_url = f"{dashboard_base_url.rstrip('/')}/qa/investigations/{attempt_id}"
        dashboard_section = _DASHBOARD_SECTION_TEMPLATE.format(dashboard_url=dashboard_url)

    return _QA_INVESTIGATION_PROMPT_TEMPLATE.format(
        fingerprint=finding.fingerprint,
        exception_type=_escape(finding.exception_type),
        call_site=_escape(finding.call_site),
        severity=finding.severity,
        event_summary=_escape(finding.event_summary),
        source_butler=_escape(finding.source_butler),
        source_type=_escape(finding.source_type),
        occurrence_count=finding.occurrence_count,
        first_seen=finding.first_seen.isoformat(),
        last_seen=finding.last_seen.isoformat(),
        evidence_section=evidence_section,
        evidence_bundle_section=evidence_bundle_section,
        context_section=context_section,
        dashboard_section=dashboard_section,
        investigation_notes_json_guidance=_INVESTIGATION_NOTES_JSON_GUIDANCE,
    )


# ---------------------------------------------------------------------------
# PR review follow-up prompt
# ---------------------------------------------------------------------------

_PR_REVIEW_FOLLOWUP_PROMPT_TEMPLATE = """\
You are a QA review follow-up agent. A QA investigation PR for the \
{source_butler} butler has received reviewer feedback that must be addressed \
before merging.

## PR Context

**PR Number:** {pr_number}
**PR URL:** {pr_url}
**Fingerprint:** {fingerprint}
**Attempt ID:** {attempt_id}

## Reviewer Feedback

{feedback_summary}

## Your Task

1. Fetch the latest PR state and full review thread details::

       gh pr view {pr_number} --json reviews,reviewThreads,files

2. Read each reviewer comment carefully.
3. Address all outstanding review comments by making the requested code changes.
4. Run scoped tests and lint after making changes (per ``docs/testing/ci.md``)::

       uv run --no-sync pytest <path/to/test_file.py::test_name> -q --tb=short -n 0
       uv run --no-sync pytest <path/to/test_file.py> -q --tb=short
       uv run ruff check <changed_files>

5. Commit your changes with a clear message referencing the reviewer feedback::

       git commit -m "fix(qa-review): address reviewer feedback [<fingerprint[:12]>]"

6. Do NOT push or create a new PR — the QA dispatcher will handle that.

## Important Rules

- Respond to reviewer feedback accurately and completely.
- Do NOT include any PII, user data, credentials, or environment-specific \
information in commit messages or code changes.
- Keep changes focused on the specific reviewer feedback — do not refactor \
unrelated code.
- If a reviewer request is unclear, make a conservative interpretation that \
satisfies the spirit of the feedback.
- This follow-up was triggered automatically by the QA review tracker; \
the feedback summary above is the primary context available.
{dashboard_section}"""

_PR_REVIEW_DASHBOARD_SECTION_TEMPLATE = """\

## Investigation Dashboard

View investigation details at: {dashboard_url}
"""


def build_review_followup_prompt(
    pr_number: int,
    pr_url: str,
    fingerprint: str,
    source_butler: str,
    attempt_id: uuid.UUID,
    feedback_summary: str,
    dashboard_base_url: str | None = None,
) -> str:
    """Build the follow-up prompt for a PR review response agent.

    Called when ``check_open_pr_statuses`` detects unresolved review threads
    or "changes requested" state on a QA investigation PR.

    Parameters
    ----------
    pr_number:
        GitHub PR number.
    pr_url:
        Full GitHub PR URL.
    fingerprint:
        Fingerprint from the original healing attempt.
    source_butler:
        Butler that originated the investigation.
    attempt_id:
        UUID of the healing_attempts row.
    feedback_summary:
        Concise summary of the outstanding reviewer feedback (already anonymized
        by the caller).
    dashboard_base_url:
        Optional base URL for the dashboard investigation detail page.

    Returns
    -------
    str
        Formatted follow-up prompt string.
    """

    def _escape(s: str) -> str:
        return s.replace("{", "{{").replace("}", "}}")

    dashboard_section = ""
    if dashboard_base_url:
        dashboard_url = f"{dashboard_base_url.rstrip('/')}/qa/investigations/{attempt_id}"
        dashboard_section = _PR_REVIEW_DASHBOARD_SECTION_TEMPLATE.format(
            dashboard_url=dashboard_url
        )

    return _PR_REVIEW_FOLLOWUP_PROMPT_TEMPLATE.format(
        source_butler=_escape(source_butler),
        pr_number=pr_number,
        pr_url=_escape(pr_url),
        fingerprint=fingerprint,
        attempt_id=attempt_id,
        feedback_summary=_escape(feedback_summary),
        dashboard_section=dashboard_section,
    )
