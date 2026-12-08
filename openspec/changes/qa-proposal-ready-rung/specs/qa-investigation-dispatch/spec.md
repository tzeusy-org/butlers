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

#### Scenario: Agent runs from a QA helper workspace
- **WHEN** the investigation agent is spawned in a worktree
- **THEN** its current working directory is a QA-owned helper subdirectory inside the worktree, not the repository root
- **AND** that helper directory contains a local `AGENTS.md` override that disables unrelated repo-level workflow instructions such as `bd` usage, generic session-close rules, or self-managed PR/push steps
- **AND** the helper directory exposes the repo roots needed for normal QA commands (`src/`, `tests/`, `roster/`, `frontend/`, `pyproject.toml`, `uv.lock`) so repo-relative validation commands still work unchanged

#### Scenario: Publication unavailable without an isolated publisher
- **WHEN** an investigation agent succeeds with commits, or a follow-up agent finishes on an open PR
- **THEN** no `git push` and no `gh pr create` runs, and there is no fallback that restores token injection
- **AND** a follow-up records `publication_unavailable` in `last_follow_up_error` and the PR is left unchanged
- **AND** the dispatcher keeps only a read-only token (`BUTLERS_QA_GH_READ_TOKEN`) for PR-status polling and its own fetch/worktree preparation; a missing read token leaves PR status `unknown`, never `closed`
- **AND** investigator containment is not enforced while investigators share the daemon's pod as root, so the daemon never resolves a write-scoped GitHub credential: a leftover `BUTLERS_QA_GH_TOKEN` key is detected by presence only, refused, and reported as an action-needed condition once per patrol
- **AND** a committed investigation is sealed and retained as an unpublished proposal (next scenario) rather than discarded; its attempt still ends `failed` with reason `publication_unavailable`, and no new attempt status exists

#### Scenario: A committed investigation is kept as an unpublished proposal
- **WHEN** an investigation succeeds with commits and no publisher is injected
- **THEN** the dispatcher seals the exact `base..head` commits with the same validator the publisher uses and retains the sealed export, with no credential, push or PR
- **AND** the phase session completes, and the case dossier reports `proposal_state = unpublished` with the retained diff and notes
- **AND** the attempt carrying a retained export and the `publication_unavailable` reason counts as an execution success for the circuit breaker: it breaks a failure streak and is never counted as a failure, both in dispatch admission and in `GET /api/qa/circuit-breaker`, which share one definition
- **AND** a validator refusal (anonymization residue, unsafe objects, unbound base or identity) records the publisher's refusal receipt, ends the attempt as the publisher path does today, and counts as an execution failure
- **AND** an export that cannot be retained for this attempt (retention store error, or an existing export row on a re-run: `export_unretained`, `unknown_attempt`, `export_changed`, `export_pruned`) ends the attempt `failed` with reason `publication_unretained`, which counts as an execution failure and holds nothing
- **AND** timeouts, agent failures and other genuine execution failures keep counting, so five in a row still trip the breaker

#### Scenario: A held proposal suppresses re-investigation while publication is absent
- **WHEN** no publisher is injected and a novel finding has a fingerprint whose latest unpublished proposal closed within the hold window (7 days, never more than the 30-day export retention) and whose retained export is not pruned
- **THEN** the dispatcher records a decision-only `publication_paused` dispatch event and `dedup_reason = publication_paused` before calling `create_or_join_attempt`
- **AND** no `healing_attempts` row, worktree, runtime session or LLM invocation exists as a consequence
- **AND** the gate is inert whenever a publisher is injected, and a pruned export or an expired window makes the fingerprint eligible again for exactly one re-investigation
- **AND** nothing publishes a retained proposal automatically today, because no publisher exists; flagging exports as sealed before isolation is proven, so each needs owner approval per pull request, is deferred to `bu-ejow5p.11` (the per-attempt credential-free investigator with an executable isolation verifier)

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
