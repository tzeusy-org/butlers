# QA Investigation Dispatch

## Purpose

Unified investigation lifecycle management for all QA-originated issues regardless of discovery source. Creates worktrees, spawns LLM agents, monitors phase and workflow deadlines, creates anonymized PRs, and records outcomes. Subsumes and replaces the per-butler self-healing dispatch engine, preserving its 10-gate sequence within a single QA-owned pipeline. Investigation agents operate in sandboxed worktree environments with dedicated GitHub credentials from the secrets store, and the pipeline may chain multiple runtime sessions under one investigation.

## Requirements

### Requirement: Investigation Creation from QA Finding
The QA dispatcher SHALL create investigations for novel findings, using the existing `healing_attempts` table with a QA-specific source marker. Journal-event and notes IDs SHALL be UUIDv7 for time-ordered sortability; the reused `healing_attempts.id` and `qa_findings.id` primary keys retain their legacy `gen_random_uuid()` (UUIDv4) defaults.

#### Scenario: Create investigation from finding
- **WHEN** a novel finding passes admission gates and is accepted for investigation
- **THEN** a row is inserted in `public.healing_attempts` with: `id` (UUIDv4, from the table's legacy `gen_random_uuid()` default), `fingerprint` matching the finding, `butler_name` matching the finding's `source_butler`, `status = "investigating"`, `severity` from the finding, `exception_type` and `call_site` from the finding, `sanitized_msg` from the finding's `event_summary`
- **AND** the row includes `qa_patrol_id` linking it to the originating patrol cycle
- **AND** the finding's `qa_findings.healing_attempt_id` is updated with the new attempt ID

#### Scenario: Concurrency cap enforcement
- **WHEN** the number of QA-originated active investigations (`count_active_attempts(pool, qa_only=True)`) reaches `max_concurrent_investigations`
- **THEN** remaining novel findings in this patrol cycle are skipped (not dispatched immediately)
- **AND** skipped findings are recorded with `dedup_reason = "concurrency_cap"` and `dispatch_queued = TRUE` in their `qa_findings` rows — this is a durable backlog that survives daemon restart
- **AND** at the start of each subsequent patrol cycle, `get_dispatch_queued_findings()` atomically fetches and clears queued rows (using `FOR UPDATE SKIP LOCKED`) and prepends them to the triage batch, giving cap-skipped findings a guaranteed future dispatch opportunity
- **AND** a log INFO message indicates skipped findings count

### Requirement: Gate Sequence Preservation

The QA dispatcher SHALL preserve the existing admission protections for each
novel finding before investigation. Triage performs a fast non-atomic dedup
check to filter obvious duplicates early; dispatch performs the authoritative
atomic claim only after normal eligibility and active-infrastructure-condition
suppression have both been evaluated.

#### Scenario: Gates applied per-finding after triage
- **WHEN** a novel finding passes triage's fast dedup check
- **THEN** the dispatcher applies normal eligibility checks for recursion,
  opt-in, fingerprint, severity, cooldown, concurrency cap, circuit breaker,
  and model resolution
- **AND** after those checks pass but before `create_or_join_attempt`, an
  `infra_state` finding is matched against an active infrastructure condition
  by explicit canonical source and fingerprint
- **AND** only a finding without a matching active condition proceeds to the
  authoritative atomic novelty claim and then to worktree/session launch
- **AND** findings rejected by a normal eligibility gate or active-condition
  suppression are recorded with their explicit rejection reason in
  `qa_findings.dedup_reason`
- **AND** any rejection before the first investigation session launches is tracked as a
  dispatch decision, not an execution failure

#### Scenario: Active infrastructure condition is checked before attempt claim
- **WHEN** an otherwise eligible `infra_state` finding matches an `open` or
  `aging` infrastructure-condition episode
- **THEN** the dispatcher writes the decision-only `infra_condition_open`
  dispatch event before calling `create_or_join_attempt`
- **AND** it returns without creating, joining, deleting, or changing a
  `healing_attempt`
- **AND** it invokes no LLM, creates no runtime session, and creates no
  worktree

### Requirement: Gate Rejections Do Not Count as Execution Failures

QA admission-control outcomes SHALL remain distinct from launched
investigation outcomes.

#### Scenario: Circuit breaker or cooldown rejection before launch
- **WHEN** a finding is rejected by cooldown, concurrency cap, circuit
  breaker, or no-model before any QA investigation session launches
- **THEN** no investigation attempt is marked `failed` solely because of that
  rejection
- **AND** the rejection does NOT contribute to the QA circuit-breaker failure
  streak
- **AND** the dashboard exposes it as a dispatch decision rather than a
  failed execution

#### Scenario: Active infrastructure condition rejection before claim
- **WHEN** an otherwise eligible `infra_state` finding is suppressed because
  its canonical condition remains active
- **THEN** `healing_dispatch_events` records `decision = infra_condition_open`
  with null attempt linkage
- **AND** no `healing_attempts` row, worktree, runtime session, or LLM
  invocation exists as a consequence of that suppression
- **AND** the event does NOT contribute to QA circuit-breaker execution
  history

#### Scenario: Infra-condition suppression links back to the suppressing condition (bu-ep4ks.3)
- **WHEN** an `infra_state` finding is rejected because an active standing
  condition (`public.infra_conditions`, same `source`/`fingerprint`
  identity) already covers it
- **THEN** the rejection is recorded as a `healing_dispatch_events` row with
  `decision="infra_condition_open"`, carrying the same `fingerprint` as the
  suppressing condition
- **AND** `GET /api/healing/dispatch-events` accepts a `fingerprint` filter
  (combinable with `decision`) so a dashboard surface can look up every
  dispatch a given standing condition suppressed
- **AND** this suppression is no longer invisible: the Standing Conditions
  panel (see `system-overview-page` spec) surfaces a per-condition count of
  suppressed QA dispatches derived from this join

### Requirement: Worktree-Based Investigation
Each investigation SHALL run in a dedicated git worktree branched off latest `main`, using shared worktree infrastructure.

#### Scenario: Worktree creation
- **WHEN** an investigation is dispatched
- **THEN** `git fetch origin main` is run first to ensure the latest `main`
- **AND** a worktree is created under `.healing-worktrees/qa/<source_butler>/<fingerprint-prefix>-<epoch>/` via `create_healing_worktree(prefix="qa")` (the fingerprint prefix is the first 12 hex characters)
- **AND** the branch name follows the pattern `qa/<source_butler>/<fingerprint-prefix>-<epoch>`

#### Scenario: Worktree cleanup on completion
- **WHEN** an investigation completes (any terminal status)
- **THEN** the worktree is removed via `git worktree remove --force`
- **AND** the local branch is deleted if no PR was created

### Requirement: Investigation Agent Sandbox
Investigation agents SHALL receive a sandboxed environment without GitHub publication credentials or butler runtime secrets. The environment allowlist is enforced; filesystem and secret isolation of an investigator from the daemon is NOT enforced while investigators share the daemon's pod as root, and arrives with the per-attempt pod boundary (`bu-ejow5p.11`).

ID: REQ-qa-investigation-dispatch-001
Source: owner-adopted QA publication contract 90d904ee0e4cb9a8c2b23ca07739bf580d167fa9e2f1d7f0a5b0a59959b2d8e9; RFC0015
Scope: v1-mandatory

#### Scenario: Agent environment
- **WHEN** the investigation agent is spawned in a worktree
- **THEN** no process in the daemon resolves `BUTLERS_QA_GH_TOKEN`; investigation agents are given no GitHub credential or generic publication capability in their environment
- **AND** if configured, the QA staffer resolves `BUTLERS_QA_GIT_AUTHOR_NAME` and `BUTLERS_QA_GIT_AUTHOR_EMAIL` and injects them as `GIT_AUTHOR_*` / `GIT_COMMITTER_*` so non-interactive `git commit` does not depend on per-worktree `git config`
- **AND** the agent's environment contains only: `PATH`, and build-tool variables (`UV_CACHE_DIR`, etc.)
- **AND** its environment does NOT contain: butler DB connection strings, API keys, OAuth tokens, user data, or any `BUTLERS_*` env vars (this is the enforced allowlist; it does not prevent a root process in the same pod from reading the daemon's memory or files)
- **AND** it does NOT have MCP server connections (the spawner automatically sets empty MCP server config when `trigger_source="qa"`, preventing access to live production state and suppressing the Codex adapter's MCP-discovery retry path)
- **AND** its working directory is the worktree; filesystem confinement to it is not enforced (same pod, root) until `bu-ejow5p.11`

#### Scenario: Agent runs from a QA helper workspace
- **WHEN** the investigation agent is spawned in a worktree
- **THEN** its current working directory is a QA-owned helper subdirectory inside the worktree, not the repository root
- **AND** that helper directory contains a local `AGENTS.md` override that disables unrelated repo-level workflow instructions such as `bd` usage, generic session-close rules, or self-managed PR/push steps
- **AND** the helper directory exposes the repo roots needed for normal QA commands (`src/`, `tests/`, `roster/`, `frontend/`, `pyproject.toml`, `uv.lock`) so repo-relative validation commands still work unchanged

#### Scenario: Publication unavailable without an isolated publisher
- **WHEN** an investigation agent succeeds with commits, or a follow-up agent finishes on an open PR
- **THEN** no `git push` and no `gh pr create` runs, and there is no fallback that restores token injection
- **AND** the investigation transitions to `failed` with reason `publication_unavailable`; a follow-up records the same reason in `last_follow_up_error` and the PR is left unchanged
- **AND** the dispatcher keeps only a read-only token (`BUTLERS_QA_GH_READ_TOKEN`) for PR-status polling and its own fetch/worktree preparation; a missing read token leaves PR status `unknown`, never `closed`
- **AND** investigator containment is not enforced while investigators share the daemon's pod as root, so the daemon never resolves a write-scoped GitHub credential: a leftover `BUTLERS_QA_GH_TOKEN` key is detected by presence only, refused, and reported as an action-needed condition once per patrol

#### Scenario: Dispatcher git subprocesses in the shared clone are isolated
- **WHEN** the dispatcher runs git against the shared clone or an agent worktree (main refresh, follow-up fetch, worktree create/remove, managed-clone refresh, commit diff snapshot, no-op branch detection)
- **THEN** the subprocess runs with an allowlisted environment that carries no butler runtime secret, and command-line git config that neutralises hooks, fsmonitor, credential helpers, `core.sshCommand`, `core.askPass` and the `ext::` and `git://` transports
- **AND** named-remote fetches pin `--upload-pack=git-upload-pack` and the commit diff snapshot passes `--no-ext-diff --no-textconv` and no-op branch detection passes `--no-show-signature`, so agent-planted `.git/config` commands and drivers never execute

#### Scenario: GitHub credentials from secrets store
- **WHEN** the QA staffer needs GitHub access
- **THEN** it retrieves only the read-only polling token at key `BUTLERS_QA_GH_READ_TOKEN` (managed via the dashboard at /secrets); the write-scoped key is never resolved
- **AND** the dedicated one-repository credential uses minimum documented provider grants; the trusted publisher confines effective operations to its attempt-bound branch publication, PR create/update and fixed sanitized labels
- **AND** the agent and publisher action surface SHALL NOT merge, approve, review or queue; humans remain in the merge seat. Coarse provider grants may include greater permission, and trusted-publisher compromise remains an explicit residual risk, not provider-side absence of permission
- **AND** if the read-only secret is not found, polling is skipped, PR status stays `unknown` and one action-needed alert is raised per patrol
- **AND** the QA staffer performs no repository write, so a `git_auth_failed` write-denial applies only to the future isolated publisher, not to investigations or the dispatcher

### Requirement: QA Investigation Agent Prompt
The QA investigation agent SHALL receive a prompt that includes the error context from the discovery source, not from a live session. No raw logs or user data are included.

#### Scenario: Agent prompt composition
- **WHEN** the investigation agent is spawned
- **THEN** its prompt includes: error fingerprint, exception type, sanitized event summary, call site (module path), source butler name, occurrence count and time range, discovery source type, and reproduce-first instructions to: read relevant source code, identify root cause, write a failing regression test without modifying test infrastructure (`conftest.py`, `pyproject.toml`, or shared test harnesses), verify failure on base with the exact-node pytest ladder (`uv run --no-sync pytest <path/to/test_file.py::test_name> -q --tb=short -n 0`), implement a minimal fix, re-run the exact node and owning test file (including `roster/<butler>/tests/` for roster work) plus `uv run ruff check` on changed files rather than the full unscoped test suite, record the exact pytest node IDs in `reproducer_nodes` inside `./.qa/investigation_notes.json` (leaving `[]` only when no automated reproducer is possible), and commit with a descriptive message
- **AND** the prompt states that the dispatcher independently runs red/green verification and owns the verification receipt rather than accepting an agent self-report
- **AND** the prompt explicitly instructs the agent to NOT include any user data, PII, or sensitive content in commits or PR descriptions
- **AND** the prompt explicitly instructs the agent to ignore unrelated repository workflow instructions and to not run `bd`, push branches manually, or open PRs itself

#### Scenario: Agent uses specialty model tier
- **WHEN** the investigation agent is spawned
- **THEN** it uses `Complexity.SPECIALTY` for model resolution (the legacy `self_healing` tier was retired in migration core_093 and is accepted only as a deprecated alias that remaps to `specialty`)
- **AND** if no model is available in the `specialty` tier, the investigation is skipped with status `failed` and reason `"no_model_available"`

#### Scenario: Agent context from reactive butler reports
- **WHEN** the finding originated from a `butler_reports` source (via `report_error`) with a non-empty `context` field
- **THEN** the agent's diagnostic reasoning is included in the investigation prompt (after anonymization)
- **AND** this gives the investigation agent a head start on diagnosis

### Requirement: Structured Evidence Payloads
QA findings and investigations SHALL carry structured evidence in addition to any free-form summary text.

The evidence set is bounded by what each discovery source exposes through its
sanctioned access path (RFC 0010).  The current implementation delivers Phase 1
evidence (identifiers and source-specific metadata available without additional
DB migrations).  Richer evidence fields (`request_id`, `trace_id`, `runtime_type`,
`model`, tool-call summaries) are deferred to a future Phase 2 that extends the
`v_qa_recent_failures` view.

#### Scenario: Session-records finding includes structured evidence (Phase 1)
- **WHEN** a finding originates from the `session_records` source
- **THEN** `structured_evidence` contains:
  - `source`: `"session_records"`
  - `status`: the session failure status (`"error"` | `"timeout"` | `"crash"`)
  - `session_ids`: a list of up to 5 session UUIDs (as strings) that share this fingerprint, drawn from the `v_qa_recent_failures` view
- **AND** the investigation prompt includes a `## Structured Evidence` section listing the available identifiers without embedding raw sensitive payloads

#### Scenario: Log-scanner finding includes structured evidence (Phase 1)
- **WHEN** a finding originates from the `log_scanner` source
- **THEN** `structured_evidence` contains:
  - `source`: `"log_scanner"`
  - `log_file`: the filename (stem) of the log file where the fingerprint was first seen
  - `level`: the log level of the first occurrence (e.g. `"error"`, `"critical"`)
  - `trigger_source`: the `trigger_source` field from the structured JSON log entry if present; omitted if absent
- **AND** the investigation prompt includes a `## Structured Evidence` section listing the available identifiers without embedding raw sensitive payloads

#### Scenario: Large evidence bundle attached out-of-band (Phase 2 — not yet implemented)
- **NOTE** Out-of-band worktree artifact persistence for large evidence bundles is deferred to Phase 2.
- **WHEN** the available diagnostic evidence is too large for the prompt (Phase 2 only)
- **THEN** QA persists a redacted evidence artifact in the worktree
- **AND** the prompt points the agent to that artifact for detailed inspection

### Requirement: QA Self-Recursion Barrier
QA SHALL suppress autonomous investigation of failures originating from QA self-healing sessions. The suppression decision is driven by a `source_session_trigger_source` field carried on every `QaFinding`.

#### Scenario: QaFinding carries source session trigger_source
- **WHEN** a discovery source produces a `QaFinding`
- **THEN** the finding MUST include `source_session_trigger_source` (nullable str): the `trigger_source` value from the session record or log entry that produced the error
- **AND** for `session_records` source: `source_session_trigger_source` is read directly from the session row's `trigger_source` column
- **AND** for `log_scanner` source: `source_session_trigger_source` is extracted from the structured JSON log field `trigger_source` if present; `null` if absent
- **AND** for `butler_reports` source: `source_session_trigger_source` is derived from the source_butler's active session context at the time of `report_finding`; the `report_finding` tool SHALL accept an optional `trigger_source` parameter and include it in the buffered finding
- **AND** `source_session_trigger_source` is stored in the `qa_findings` row for auditing

#### Scenario: QA finding originated from QA self-healing session
- **WHEN** a finding's `source_butler == "qa"` AND `source_session_trigger_source` is in `{"healing", "qa"}` (QA investigation sessions use `trigger_source="qa"`; healing sessions use `trigger_source="healing"`)
- **THEN** normal autonomous investigation is suppressed
- **AND** the finding is routed to a QA meta-review/operator lane (visible at `GET /api/qa/meta-review`)
- **AND** no standard QA investigation workflow is launched for that finding

#### Scenario: QA finding with unknown trigger source
- **WHEN** a finding's `source_butler == "qa"` AND `source_session_trigger_source` is null or not in `{"healing", "qa"}`
- **THEN** the finding is treated as potentially recursive and routed to the meta-review/operator lane as a precaution
- **AND** a log WARNING is emitted: "QA finding from QA butler with unrecognized trigger_source; routing to meta-review"

#### Scenario: Non-QA finding is never suppressed by this barrier
- **WHEN** a finding's `source_butler` is any value other than `"qa"`
- **THEN** the self-recursion barrier does NOT apply regardless of `source_session_trigger_source`

### Requirement: Anonymized PR Pipeline
Trusted deterministic publication SHALL create attempt-bound PRs from validated immutable agent proposals through the anonymization pipeline, ensuring no sensitive data reaches the public GitHub repository. **All personal details and sensitive data MUST be anonymized.**

#### Scenario: PR creation with anonymization
- **WHEN** the investigation agent has committed fixes
- **THEN** all tree/commit content, messages, author metadata, PR text and fixed labels are validated before first push to the server-bound repository/branch; the validated bytes cannot be swapped before use
- **AND** the PR title and body are passed through `anonymize()` and `validate_anonymized()`
- **AND** the PR labels are passed through the same `anonymize()` + `validate_anonymized()` gate (labels are externally visible on the public destination)
- **AND** the PR is created via `gh pr create` with the sanitized labels (default `["self-healing", "automated"]`)
- **AND** the PR body includes: root cause analysis, affected butler(s), fix summary, patrol cycle reference (patrol ID, not raw log content), and a note that it was auto-generated by the QA staffer

#### Scenario: Committed proposal cannot be published
- **WHEN** the investigation agent commits a diff but branch push or PR creation fails or its outcome is uncertain
- **THEN** the dispatcher retains the sealed artifact, bounded diff, investigation notes and durable expected-head/resource/operation stage outside agent control before teardown
- **AND** the case API derives `proposal_state = "unpublished"` only with definite proof that no PR exists and the retained diff is non-empty; absent local PR metadata alone is insufficient
- **AND** an ambiguous outcome remains explicitly ambiguous pending exact bound-resource read-only reconciliation, with no blind retry, remote deletion or false published/unpublished claim
- **AND** the attempt records only the actual sanitized failure or ambiguity category rather than claiming that no fix was produced
- **AND** no credential value, token fragment, or raw authorization response is added to the proposal state

#### Scenario: Anonymization validation failure
- **WHEN** `validate_anonymized()` detects residual PII in PR content
- **THEN** publication refuses before first push; any ambiguous pre-existing remote outcome is held for exact read-only reconciliation, never implicit deletion
- **AND** the investigation transitions to `anonymization_failed`
- **AND** a fixed sanitized failure category is recorded without raw provider errors or sensitive source content

#### Scenario: PR description links back to dashboard
- **WHEN** a PR is created and `[modules.qa].dashboard_base_url` is configured
- **THEN** the PR body includes a link to the investigation detail page: `<dashboard_base_url>/qa/investigations/<attempt_id>`
- **AND** if `dashboard_base_url` is not configured, the link is omitted (the dashboard may be on a private tailnet and the link would leak the hostname to a public PR)

### Requirement: Phased Investigation Workflow
The QA investigation infrastructure SHALL support phase-session tracking for investigations. Phase sessions are recorded and tracked via `record_phase_session` and `update_phase_session_status`. The v1 implementation uses a single combined `investigate` phase; separate diagnose, implement, and verify phases are a future extension enabled by this infrastructure.

#### Scenario: Diagnose, implement, and verify use separate sessions
- **WHEN** QA investigates a finding that requires diagnosis, code changes, and verification
- **THEN** it SHALL record at least one phase session (currently a single `investigate` phase) to track the session with lineage for audit and recovery
- **AND** each session uses its own per-session timeout budget
- **AND** each session uses its own per-session timeout budget
- **AND** the investigation remains open across phases until it reaches a terminal result or the overall deadline expires

### Requirement: Investigation Timeout Watchdog
QA SHALL enforce both per-session timeouts and an overall investigation hard limit.

#### Scenario: Individual phase session exceeds timeout
- **WHEN** an investigation phase session runs longer than its configured session timeout
- **THEN** that phase session is cancelled
- **AND** QA records the phase timeout in investigation tracking
- **AND** the overall investigation remains governed by its remaining deadline budget

#### Scenario: Overall investigation deadline exceeded
- **WHEN** the total investigation runtime exceeds the configured hard limit (default: 60 minutes)
- **THEN** the investigation transitions to `timeout`
- **AND** any active phase session is cancelled
- **AND** the worktree is cleaned up

### Requirement: Investigation Outcome Recording
All investigation outcomes SHALL be recorded for dashboard reporting, PR tracking, and trend analysis. Journal-event and notes record IDs SHALL be UUIDv7; the reused `healing_attempts.id` and `qa_findings.id` primary keys retain their legacy `gen_random_uuid()` (UUIDv4) defaults.

#### Scenario: Successful investigation with PR
- **WHEN** the investigation agent creates a PR
- **THEN** the `healing_attempts` row is updated: `status = "pr_open"`, `pr_url`, `pr_number`, `branch_name`
- **AND** the `closed_at` timestamp is set

#### Scenario: PR status tracking
- **WHEN** a healing attempt has `status = "pr_open"`
- **THEN** the QA staffer periodically checks PR status via `gh pr view --json state` (on each patrol cycle)
- **AND** this runs in the QA staffer daemon context (not in an agent worktree), using `GH_TOKEN` resolved from `CredentialStore.resolve("BUTLERS_QA_GH_TOKEN")`
- **AND** if the PR is merged, status transitions to `pr_merged`
- **AND** if the PR is closed without merge, status transitions to `failed` with `error_detail = "pr_closed_without_merge"`

#### Scenario: Failed investigation
- **WHEN** the investigation agent fails (tests don't pass, no fix found, crash)
- **THEN** the `healing_attempts` row is updated: `status = "failed"`, `error_detail` with sanitized failure reason
- **AND** the `closed_at` timestamp is set

#### Scenario: Agent determines issue is unfixable
- **WHEN** the investigation agent concludes the issue cannot be automatically fixed
- **THEN** the `healing_attempts` row is updated: `status = "unfixable"`, `error_detail` with the agent's reasoning
- **AND** the `closed_at` timestamp is set

### Requirement: Investigation Notes Artifact
The investigation agent SHALL emit a structured `investigation_notes` JSON artifact at terminal state. The artifact lives at `./.qa/investigation_notes.json` inside the worktree; the dispatcher reads, validates, and persists it before worktree teardown.

#### Scenario: Agent emits investigation notes JSON
- **WHEN** the investigation agent reaches a terminal step (commit complete or unfixable verdict)
- **THEN** it writes a JSON file at `./.qa/investigation_notes.json` inside its worktree
- **AND** the JSON conforms to the `InvestigationNotes` schema (`schema_version`, `headline`, `hypothesis`, `blurb_segments`, `claims`, `evidence_lines`, `counter_evidence`, `why_this_fix`, `diff_snapshot`, and optional `reproducer_nodes` validated as up to 20 safe pytest node IDs under `tests/` or `roster/<butler>/tests/` naming `test_*.py` or `*_test.py` modules, never `conftest.py` or flag-like tokens)
- **AND** the `verification` field is dispatcher-owned: any agent-supplied value is discarded, and execution verification is recorded separately by the dispatcher as `verification_receipt`
- **AND** the artifact is governed by the portable file contract: the agent writes plain JSON matching the schema, and the dispatcher validates the file after the runtime exits
- **AND** runtime-specific final-response structured-output modes are not required for this artifact unless the `RuntimeAdapter.invoke()` contract gains an explicit artifact-file schema channel
- **AND** `headline`, `hypothesis`, and `blurb_segments` describe only observed behavior and established diagnosis, never proposed code as though it were already active
- **AND** `why_this_fix` always remains proposal language because the artifact is written before publication and is never authority that proposed code is active or landed

#### Scenario: Dispatcher reads and persists notes
- **WHEN** the agent signals completion and before worktree teardown
- **THEN** the dispatcher reads `./.qa/investigation_notes.json`, validates against `InvestigationNotes`, and persists the parsed payload into `qa_findings.structured_evidence.investigation_notes` for every finding linked to the attempt
- **AND** the `qa_investigation_notes_parse_total{status}` Prometheus counter is incremented with `status="ok"` when the artifact parses cleanly, `status="partial"` when best-effort extraction recovers some fields, and `status="failed"` when no usable fields are recoverable
- **AND** parsing failure does NOT cause the investigation to transition to `failed`; the agent's terminal state is preserved and the notes simply remain absent

#### Scenario: Notes fields are agent-authored (not re-anonymized internally)
- **WHEN** the dispatcher persists `investigation_notes`
- **THEN** the `evidence_lines[]` payload is written verbatim from the agent's emission, since the dashboard surface that consumes it is operator-only
- **AND** the dispatcher does NOT re-pass `evidence_lines[]` through `anonymize()` before storage
- **AND** this exception is bounded to the `evidence_lines[]` field — all other narrative fields are anonymized by the agent on emission and are safe for either internal or external surfaces

### Requirement: Commit-Time Diff Snapshot
The dispatcher SHALL capture a unified diff of the agent's commit at commit time and persist it as a structured line-kind sequence inside `investigation_notes.diff_snapshot`.

#### Scenario: Diff captured before worktree teardown
- **WHEN** the agent's final commit step succeeds and before the worktree is removed
- **THEN** the dispatcher runs `git -C <worktree> diff --no-color HEAD~1..HEAD --unified=3`
- **AND** the dispatcher parses the unified-diff output into a list of `{ kind, text }` objects where `kind ∈ {"meta", "+", "-", " "}` (meta covers `diff --git` and `@@` hunk headers and filename markers)
- **AND** the parsed snapshot is written into `qa_findings.structured_evidence.investigation_notes.diff_snapshot`

#### Scenario: Large diff truncation
- **WHEN** the diff snapshot exceeds 10 000 lines
- **THEN** the snapshot is truncated to the first 10 000 lines
- **AND** a final `{ kind: "meta", text: "... (truncated, N more lines)" }` marker is appended where `N` is the dropped-line count

#### Scenario: No commit (unfixable verdict)
- **WHEN** the agent terminates without producing a commit (e.g. status transitions to `unfixable`)
- **THEN** the dispatcher writes `diff_snapshot: []` (empty array)
- **AND** no `git diff` is invoked

### Requirement: Journal Event Emission — Dispatch
The dispatcher SHALL emit structured journal events into `public.qa_investigation_events` for every dispatch-owned step in a case's lifecycle.

#### Scenario: drafted event on PR creation
- **WHEN** an investigation creates a PR and transitions to `status = 'pr_open'`
- **THEN** the dispatcher inserts a `qa_investigation_events` row with `step = 'drafted'`, `attempt_id`, `text` summarizing the PR (`"PR #<number> · <branch>"`), and a `detail` containing `+<additions> / −<deletions> · <files_touched> files`
- **AND** the event's `ts` is the PR creation timestamp

#### Scenario: wait event on CI pending
- **WHEN** the PR status poller observes that a PR is `pr_open` with CI status `pending`
- **THEN** the poller inserts a `qa_investigation_events` row with `step = 'wait'`, `text` describing the wait state (`"CI · <N> checks pending"`), and a `detail` listing the pending check names if available
- **AND** wait events are de-duplicated: at most one wait event is recorded per attempt per patrol cycle

#### Scenario: merged event on PR merge
- **WHEN** the PR status poller observes that a PR has transitioned to `pr_merged`
- **THEN** the dispatcher inserts a `qa_investigation_events` row with `step = 'merged'`, `text = "CI green · merged"`, and `detail` describing the next-patrol outcome when available (`"next patrol clean · case closed"`)

#### Scenario: escalated event on unfixable terminal
- **WHEN** an attempt transitions to `status = 'unfixable'` OR `status = 'failed'` with an `error_detail` indicating human action is required
- **THEN** the dispatcher inserts a `qa_investigation_events` row with `step = 'escalated'`, `text` summarizing the reason, and a `detail` referencing the user-action surface (e.g., `"surfaced on /overview attention"`)

### Requirement: Raw Log Retention and Cleanup
QA SHALL purge raw log content from
`qa_findings.structured_evidence.investigation_notes.evidence_lines[]` on a
documented schedule, while preserving the other narrative fields indefinitely.

#### Scenario: Daily retention cleanup
- **WHEN** the daily QA cleanup job runs (configured by `[modules.qa].retention_cleanup_hour`, default 04:00 UTC)
- **THEN** for every `qa_findings` row whose linked `healing_attempts.closed_at` is non-null and older than 14 days, OR which has no linked attempt and `created_at` older than 30 days, the `evidence_lines[]` field is stripped from `structured_evidence.investigation_notes`
- **AND** all other narrative fields (`headline`, `hypothesis`, `why_this_fix`, `diff_snapshot`, `counter_evidence`, `blurb_segments`, `claims`) are preserved
- **AND** the `qa_findings_retention_purged_total` Prometheus counter is incremented by the number of rows updated in the run

#### Scenario: Non-terminal cases are exempt
- **WHEN** a `qa_findings` row's linked `healing_attempts` row has `closed_at IS NULL` (case is still in non-terminal state)
- **THEN** the row's `evidence_lines[]` is retained regardless of `created_at` age, until the case reaches a terminal state and 14 days have elapsed

#### Scenario: Cleanup job logs but does not crash on partial failure
- **WHEN** the cleanup job encounters a JSONB shape that does not match the documented `investigation_notes` schema
- **THEN** the job skips that row, logs a WARNING with the row id and the malformed-shape reason, and continues with the next row
- **AND** the job's overall result remains successful so long as at least one row was successfully cleaned

### Requirement: Anonymization-on-Egress Guarantee
QA SHALL not allow `evidence_lines[]` content (or any raw log content) to reach any GitHub-bound payload. The PR title, PR body, PR labels, and any branch commit messages SHALL pass through `anonymize()` + `validate_anonymized()` before reaching `gh pr create` or `git commit -m`. The gate runs unconditionally (every destination is treated as public).

#### Scenario: PR pipeline cannot emit raw evidence lines
- **WHEN** the investigation agent has emitted `investigation_notes` and the dispatcher constructs the PR title and body
- **THEN** the PR title and body are composed from the anonymized fields the agent produced for that purpose (sanitized event summary, fingerprint reference, narrative summary), NOT from `evidence_lines[].msg`
- **AND** the PR title and body pass through `anonymize()` then `validate_anonymized()`
- **AND** `validate_anonymized()` failure refuses before first push without deleting a remote branch and transitions the attempt to `anonymization_failed`

#### Scenario: PR labels are sanitized fail-closed
- **WHEN** the dispatcher assembles the `--label` arguments for `gh pr create`
- **THEN** each label is scrubbed via `anonymize()` and checked by `validate_anonymized()` before `gh pr create` runs
- **AND** if any label still contains residual sensitive content, the flow blocks before the first external mutation, retains any previously published resource unchanged, and transitions the attempt to `anonymization_failed` (QA path also increments the anonymization-failure counter)
- **AND** only the sanitized labels reach the `gh pr create --label` arguments

#### Scenario: Unit-level boundary test
- **WHEN** the test suite runs
- **THEN** `tests/core/qa/test_anonymization_boundary.py` asserts that every code path that constructs `gh pr create` arguments or `git commit -m` messages invokes `anonymize()` immediately prior, and that no such path takes a parameter whose name or type aliases to `evidence_lines`

### Requirement: Patrol-Level Admission Halt

An open QA circuit breaker SHALL halt the rest of a patrol's dispatch as one decision. The batch
dispatcher SHALL read the breaker before each launch, and the halt SHALL run before and take
precedence over the per-finding gates. It SHALL hold every remaining finding for a later patrol,
record one dispatch event for the patrol, and claim or delete no attempt. After the concurrency cap
is reached the breaker SHALL NOT be read again, because the remainder is already held. A breaker
whose state cannot be read SHALL count as tripped.

ID: REQ-qa-investigation-dispatch-014
Source: bu-ejow5p.3 (run 25 move 3), slice S1; owner decision on bu-ejow5p.3 adopting the bead design
Scope: v1-mandatory

#### Scenario: An open breaker holds the whole patrol

- **WHEN** the breaker is open when a patrol dispatches its novel findings
- **THEN** every finding is stamped `dedup_reason = circuit_breaker` and `dispatch_queued = TRUE` in one write
- **AND** exactly one `healing_dispatch_events` row with `decision = circuit_breaker` is recorded for the patrol
- **AND** no `healing_attempts` row is inserted, claimed or deleted
- **AND** each finding's dispatch result carries reason `circuit_breaker`

#### Scenario: A breaker that trips mid-patrol holds the rest

- **WHEN** the breaker trips after the first k findings of a patrol were dispatched
- **THEN** findings k+1 through n are all held and queued behind one dispatch event
- **AND** none of them is dropped or claimed

#### Scenario: A failed hold is not reported as held

- **WHEN** the write that holds the findings fails
- **THEN** the `hold_failed` dispatch decision is counted
- **AND** the findings' dispatch results carry reason `hold_failed`, not `circuit_breaker` or `concurrency_cap`
- **AND** no dispatch event claims the findings were held

#### Scenario: A reset between the read and the hold costs one patrol

- **WHEN** an owner reset closes the breaker after it was read open and before the hold is written
- **THEN** the findings stay held and queued
- **AND** the next patrol admits them, so the worst case is a one-patrol delay

### Requirement: Open Breaker Probes Itself Back To Health

An open QA circuit breaker SHALL admit exactly one finding as a half-open probe once its backoff
has elapsed, with no owner action. The backoff SHALL start at 15 minutes after the newest failure
of the streak and double for each failure the streak has gained since the trip, capped at 2 hours.
A probe SHALL be admitted only when no QA investigation is in flight and SHALL be serialized across
dispatchers and daemons by a lock held across its claim. The breaker SHALL keep no state of its own:
its trip time, cause and next probe time SHALL be derived from the launched-execution rows that
admission already shares with the dashboard.

ID: REQ-qa-investigation-dispatch-015
Source: bu-ejow5p.3 (run 25 move 3), slice S3; owner decision on bu-ejow5p.3 approving autonomous probing with a 15 minute to 2 hour backoff
Scope: v1-mandatory

#### Scenario: A probe is admitted after the backoff

- **WHEN** the breaker is open, its backoff has elapsed and no QA investigation is in flight
- **THEN** the first eligible finding is dispatched as the probe and a `breaker_probe` dispatch event is recorded
- **AND** the remaining findings of the patrol are held behind the breaker

#### Scenario: Two dispatchers admit one probe

- **WHEN** two patrols reach the elapsed backoff at the same time
- **THEN** exactly one probe is launched
- **AND** the other patrol holds all of its findings

#### Scenario: A probe's outcome moves the breaker

- **WHEN** the probe investigation succeeds
- **THEN** the failure streak is broken and the breaker is closed
- **AND** when it fails, the next probe waits twice as long, up to 2 hours

#### Scenario: A finding a gate rejects does not spend the probe

- **WHEN** the first finding is rejected by a per-finding gate before any investigation launches
- **THEN** the next finding is considered for the probe

#### Scenario: An unreadable schedule does not probe

- **WHEN** the breaker rows or the active-attempt count cannot be read
- **THEN** no probe is admitted

#### Scenario: A refused probe leaves no probe record

- **WHEN** the finding chosen as the probe is refused by a per-finding gate
- **THEN** no `breaker_probe` event or metric is recorded

#### Scenario: The halt event names the real cause

- **WHEN** the breaker holds a patrol
- **THEN** the event says whether the breaker was unreadable, a probe was already in progress, or the failures tripped it

### Requirement: Isolated Attempts Derive The Diff Snapshot From The Sealed Export

For an attempt that ran in an isolated Job, the dispatcher SHALL derive the diff snapshot from the
sealed export of the agent's branch and the trusted base objects of the dispatcher's own
repository, and SHALL NOT run git over the agent-written clone. The snapshot SHALL be the net
`base..head` diff in the same line model as the commit-time snapshot, bounded in file size, file
count and line count; a file that is binary or over the size bound SHALL render as a placeholder
line, not content. When the export cannot be sealed or the diff cannot be derived, the dispatcher
SHALL record an empty snapshot and SHALL NOT fail the attempt.

ID: REQ-qa-investigation-dispatch-016
Source: bu-ejow5p.20 (run 25, follow-up from bu-ejow5p.11 PR-C)
Scope: v1-mandatory

#### Scenario: An isolated attempt shows its diff

- **WHEN** an isolated attempt commits a change and its export seals
- **THEN** the dossier diff shows the same added and removed lines `git diff` shows for `base..head`
- **AND** no git process runs over the pod-written clone

#### Scenario: A refused export gives an empty snapshot

- **WHEN** the sealer refuses the branch or the base objects are unavailable
- **THEN** the snapshot is `[]` and the attempt continues to the publisher's decision

### Requirement: The Investigator Receives A Dispatcher-Built Evidence Bundle

Before launching an investigation the dispatcher SHALL build an evidence bundle from data it can
observe: the failing sessions and tool-call failures of the finding, log lines matching its
fingerprint in its window, the call-site file's recent git history, and recent dispatch outcomes
for the source butler. Every body SHALL pass the anonymizer and its validator, each item SHALL
carry a stable id and a content digest, and the bundle SHALL carry a revision and a total digest.
A source that cannot be read SHALL be marked unavailable and never invented; items and bytes SHALL
be capped with an explicit truncated status. The dispatcher SHALL record the bundle on the
finding before launch and SHALL write only a read-only copy to the agent's input area. Git history
SHALL run on the dispatcher's own repository with a pinned argument vector, no external diff or
textconv, and no repository, global or system configuration. If any body cannot be made clean the
launch SHALL be refused, and that refusal SHALL NOT count as a launched execution for the circuit
breaker.

ID: REQ-qa-investigation-dispatch-017
Source: bu-ejow5p.13 (run 25)
Scope: v1-mandatory

#### Scenario: A source is unreadable

- **WHEN** the tool-call failure view cannot be read
- **THEN** that section is marked unavailable and the investigation still launches with the rest

#### Scenario: A body cannot be anonymized

- **WHEN** an evidence item still carries sensitive content after anonymization
- **THEN** no agent is launched and the attempt is not counted toward the breaker

### Requirement: Investigation Notes Cite The Evidence Bundle And Unsupported Lines Are Marked

Investigation notes at schema version 2 SHALL carry a `ref` on each evidence line naming the
evidence bundle item it quotes. When persisting notes the dispatcher SHALL verify each line
against the evidence it recorded before launch, never against any agent-visible copy: a line is
supported only if its `ref` names a recorded item and its `msg`, after whitespace normalisation,
is either that item's whole text or a span of at least 16 characters of it. All other lines SHALL
be stored with `unsupported = true`, and a claim that cites no supported line SHALL be stored with
`unsupported = true`. A case with no supported claim, including one with no claims, SHALL NOT be
`patch_ready`. The dispatcher SHALL discard every agent-supplied `unsupported` flag and
`verification` value and store an explicit `verification` of `verified` (with the bundle digest)
or `unverified`. When no bundle is available a later persist SHALL keep flags already stored by a
`verified` pass and otherwise store `unverified`. The dossier SHALL label unsupported lines and
claims and SHALL state when citations were not verified.

ID: REQ-qa-investigation-dispatch-018
Source: bu-ejow5p.13 (run 25)
Scope: v1-mandatory

#### Scenario: An invented citation

- **WHEN** the agent cites a ref that is not in the recorded bundle, or a one-character quote of a longer item
- **THEN** that line and any claim resting only on it are stored unsupported and shown as such

#### Scenario: Only unsupported claims

- **WHEN** every claim of a case rests only on unsupported lines
- **THEN** the dossier renders them as an unsupported claim and the case cannot be `patch_ready`

#### Scenario: An unsupported diagnosis retains no patch

- **WHEN** an investigation commits a change but every claim in its notes is unsupported (or, with a recorded bundle, its notes are missing or unparsable)
- **THEN** nothing is retained or published, and the attempt ends `failed` with a `diagnosis_unsupported` reason
- **AND** the breaker counts it as an execution success and the fingerprint is held like a retained proposal

### Requirement: Dispatcher-Executed Red/Green Patch Verification Receipt

After an investigation agent exits with commits and passes diagnosis citation validation, trusted
dispatcher code SHALL independently verify the proposed patch before any publication or retention
decision and SHALL hold the attempt's worktree lease until verification completes. Verification
receipts SHALL be produced exclusively by the dispatcher (`verify_patch` via
`_verify_investigation_patch`), never from agent self-report. The verifier SHALL run in a sanitized
environment derived from the agent allowlist with `GH_TOKEN` and blocked secret prefixes
(`BUTLERS_`, `DATABASE_`, `POSTGRES_`, `DB_`, `PG`, `GITHUB_`, `TELEGRAM_`, `GOOGLE_`, `OPENAI_`,
`ANTHROPIC_`, `CLAUDE_`) stripped, `PYTHONPATH` pinned to the materialized tree,
`PYTHONDONTWRITEBYTECODE=1`, and a per-run wall-clock timeout (default 300 seconds) that terminates
the subprocess process group on expiry.

The verifier SHALL resolve `base_sha`, `head_sha`, tree digests, and changed files from the
verified `SealedExport` and the dispatcher's own `.git/objects` when a sealed export is present
(and SHALL fail closed with `export_unsealed` without running git against the repository when
`isolated` is true and no sealed export exists), or via isolated git subprocesses otherwise. Diffs
touching build, test, or CI infrastructure (`conftest.py`, `sitecustomize.py`, `usercustomize.py`,
`pyproject.toml`, `pytest.toml`, `.pytest.toml`, `pytest.ini`, `.pytest.ini`, `setup.cfg`,
`tox.ini`, `ruff.toml`, `.ruff.toml`, `.coveragerc`, `Makefile`, `uv.lock`; paths under `.github/`,
`src/butlers/testing/`, or `scripts/`; or any non-test file under `tests/` or
`roster/<butler>/tests/`) SHALL short-circuit as `infra_touched` and SHALL NOT reach `patch_ready`.

For non-infrastructure diffs with validated `reproducer_nodes`, the dispatcher SHALL materialize a
clean `base` tree and `green` (`head`) tree (rejecting symlinks and path escapes), build a `red`
tree by overlaying only changed pure test modules (`tests/` or `roster/<butler>/tests/` `test_*.py`
or `*_test.py`, excluding `conftest.py`) onto `base`, and execute `python -m pytest` with
`-p no:cacheprovider -n 0 --tb=short --junitxml=...` (and `-c <tree>/pyproject.toml` when present).
RED SHALL pass its reproducer gate only on an assertion or runtime failure (`exit_code == 1`, at
least one failure, zero errors, zero skips, JUnit XML present, and not solely `ImportError`,
`ModuleNotFoundError`, `SyntaxError`, or `IndentationError`); collection/import/syntax errors classify
as `red_uncertain`, skipped or uncollected runs classify as `not_run`, and passing on base
classifies as `no_red`. When RED fails as a valid reproducer, the dispatcher SHALL run the same
nodes on `green` (requiring `exit_code == 0`, at least one pass, zero failures, zero errors, and
zero skips) and SHALL run `ruff check` on changed Python files in `green` when GREEN does not time
out. Any rerun matching `(base_tree_digest, head_tree_digest, reproducer_nodes)` against an
existing non-transient persisted receipt (excluding `verify_timeout` and `verifier_error`) SHALL
reuse that receipt idempotently with `reused = true`.

The dispatcher SHALL persist the `VerificationReceipt` (`schema_version = 1`) into
`qa_findings.structured_evidence.verification_receipt` for every linked finding (excluded from
prompt evidence rendering) and SHALL record a `cross-checked` journal event carrying its compact
summary. Only `diagnosis_outcome = "patch_ready"` (`reason = "verified"`) may proceed to
publication. Every other outcome SHALL fail closed to `diagnosis_outcome = "patch_unverified"`,
retain the sealed proposal for operator review (never auto-published even when a publisher is
configured, while preserving `anonymization_failed` if retention detects residual PII), close the
attempt as `failed` with a `patch_unverified:` error detail and an `escalated` journal event, be
excluded from the circuit-breaker failure streak via `QA_BREAKER_EFFECTIVE_STATUS_SQL`, and hold
the finding's fingerprint (`publication_paused`) while its retained export remains unpruned within
the hold window.

ID: REQ-qa-investigation-dispatch-019
Source: bu-ejow5p.14 (run 25 move 14), PR #6297; bu-ejow5p.25; owner decision on bu-l34qcx adopting run 25 moves
Scope: v1-mandatory

#### Scenario: Valid reproducer fails on base and passes on head

- **WHEN** a non-infrastructure patch provides valid `reproducer_nodes` that fail on an assertion or runtime error in the RED tree (`base` overlaid with changed test modules only) and pass with zero skips and zero errors in the GREEN tree (`head`), and `ruff check` completes without timing out
- **THEN** the dispatcher persists a `VerificationReceipt` with `diagnosis_outcome = "patch_ready"`, `reason = "verified"`, base/head SHAs and tree digests, operator commands, exit codes, durations, test counts, and sanitized output tails bounded to 4000 characters
- **AND** the dispatcher records a `cross-checked` journal event with the receipt summary and allows the patch to proceed to publication or unpublished-proposal retention

#### Scenario: Missing, invalid, or non-reproducing test fails closed

- **WHEN** `reproducer_nodes` is empty, contains an invalid path or flag-like token, or passes on the RED base tree
- **THEN** the dispatcher produces `diagnosis_outcome = "patch_unverified"` with reason `no_reproducer`, `invalid_reproducer_nodes`, or `no_red` respectively
- **AND** when RED does not fail as a valid reproducer, GREEN pytest and `ruff check` are skipped

#### Scenario: Collection errors, import errors, and skips never count as passing verification

- **WHEN** RED exits with a collection/usage/internal error or fails solely with `ImportError`, `ModuleNotFoundError`, `SyntaxError`, or `IndentationError`
- **THEN** the receipt records `red.outcome = "red_uncertain"` and `diagnosis_outcome = "patch_unverified"` with `reason = "red_uncertain"`
- **WHEN** either RED or GREEN exits with no tests collected (exit code 5), skips any test, runs zero tests, or lacks readable JUnit XML
- **THEN** that phase records `outcome = "not_run"` and `diagnosis_outcome = "patch_unverified"` with `reason = "not_run"`

#### Scenario: Infrastructure edits are flagged infra_touched

- **WHEN** the committed diff modifies `conftest.py`, `pyproject.toml`, `pytest.toml`, `.github/` workflows, `src/butlers/testing/`, `scripts/`, or any non-test file inside `tests/` or `roster/<butler>/tests/`
- **THEN** the dispatcher short-circuits without executing pytest or `ruff check`
- **AND** persists a receipt with `diagnosis_outcome = "patch_unverified"`, `reason = "infra_touched"`, `infra_touched = true`, and the sorted `infra_touched_files` list

#### Scenario: Isolated attempt without sealed export fails closed

- **WHEN** verification runs for an isolated attempt (`isolated = true`) and `sealed_export` is absent
- **THEN** the verifier fails closed with `diagnosis_outcome = "patch_unverified"` and `reason = "export_unsealed"` without invoking git against the repository

#### Scenario: Matching tree digests and reproducer nodes reuse the receipt idempotently

- **WHEN** an existing persisted receipt has the same `(base_tree_digest, head_tree_digest, reproducer_nodes)` and a non-transient `reason` (neither `verify_timeout` nor `verifier_error`)
- **THEN** the dispatcher reuses that receipt with `reused = true` without re-executing pytest or `ruff check`

#### Scenario: Unverified patch is retained for review, never auto-published, and excluded from the breaker

- **WHEN** verification returns `diagnosis_outcome = "patch_unverified"` (even when a publisher is configured)
- **THEN** the dispatcher retains the sealed proposal via `retain_unpublished_proposal` without pushing a branch or creating a PR (falling back to `anonymization_failed` if residual PII is detected)
- **AND** the attempt closes as `failed` with `error_detail` prefixed by `patch_unverified:` naming the receipt reason, records an `escalated` journal event, and completes its phase session
- **AND** `QA_BREAKER_EFFECTIVE_STATUS_SQL` maps the attempt to effective status `patch_unverified` so it does NOT count toward the circuit-breaker failure streak
- **AND** `get_paused_proposal` holds the finding's fingerprint (`publication_paused`) while the retained export remains unpruned within the hold window
