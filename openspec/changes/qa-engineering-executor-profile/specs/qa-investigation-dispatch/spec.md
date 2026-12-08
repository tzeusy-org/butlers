## MODIFIED Requirements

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

#### Scenario: Executor prompt excludes butler persona and context
- **WHEN** a session is launched with trigger source `qa`
- **THEN** its system prompt is the core-owned engineering-executor profile only, identical whichever butler's spawner launches it
- **AND** it carries no butler persona, DB prompt override, memory context, situational or timezone preamble, or blind-spot disclosure, and no memory is recalled or stored for the session
- **AND** the session's prompt provenance is the single source `engineering_executor_profile@v1`
- **AND** if the profile cannot be read the launch is refused (`executor_profile_unavailable`) rather than falling back to the persona prompt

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

ID: REQ-qa-investigation-dispatch-005
Source: docs/plans/2026-10-14-qa-month-packet.md; heart-and-soul/development.md; RFC0015; restore-qa-remediation-loop/design.md
Scope: v1-mandatory

#### Scenario: Agent prompt composition
- **WHEN** the investigation agent is spawned
- **THEN** its prompt includes: error fingerprint, exception type, sanitized event summary, call site (module path), source butler name, occurrence count and time range, discovery source type, and instructions to identify the applicable manifesto, RFC and capability requirements, reproduce the failure, implement a bounded correction, follow the exact-node/file/planner test ladder, and commit with an honest verification receipt
- **AND** the prompt explicitly instructs the agent to NOT include any user data, PII, or sensitive content in commits or PR descriptions
- **AND** the prompt explicitly instructs the agent to ignore unrelated repository workflow instructions and to not run `bd`, push branches manually, or open PRs itself

#### Scenario: Agent uses specialty model tier
- **WHEN** the investigation agent is spawned (heading kept for OpenSpec lineage; the exact `workhorse` rung supersedes the `specialty` tier, bu-ejow5p.5)
- **THEN** its dispatch intent requires a workspace-capable runtime (`workspace_agent`) at `reversible` consequence and resolves the exact `workhorse` rung with no tier fallthrough to `cheap`, `specialty` or `local`
- **AND** a runtime that cannot run shell and filesystem tools in the worktree (the direct API adapter) is excluded as unfit, never ranked
- **AND** if no entry at the rung fits, the launch is refused with dispatch reason `no_model`, which is not counted toward the circuit breaker, and no cheaper model is substituted
- **AND** admission resolves under the same butler identity, rung and intent as the launch, so it cannot admit a model the launch would refuse
- **AND** a provider authentication failure inside the executor sandbox is recorded as `executor_env_unfit` and does not count toward the catalog-entry circuit breaker

#### Scenario: Agent context from reactive butler reports
- **WHEN** the finding originated from a `butler_reports` source (via `report_error`) with a non-empty `context` field
- **THEN** the agent's diagnostic reasoning is included in the investigation prompt (after anonymization)
- **AND** this gives the investigation agent a head start on diagnosis

#### Scenario: Diagnosis needs a behavior or authority change
- **WHEN** the proposed remedy changes a governing contract, extends manifesto scope, or requires an unapproved permission
- **THEN** the investigator emits a bound `design_required` outcome with the evidence and proposed contract delta
- **AND** the trusted coordinator retains that proposal for owner review without implementing or publishing the new behavior
- **AND** narrow corrections already defined by the governing spec remain eligible for autonomous implementation and targeted verification
