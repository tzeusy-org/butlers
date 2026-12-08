# RFC 0040: QA Per-Failure-Class Trust Ladder and Autonomy Stewards (RFC 0015 Amendment)

**Status:** Draft -- NOT YET ADOPTED (2026-12-08). Per the 2026-11-22 owner release on `bu-l34qcx`,
this document DRAFTS the RFC 0015 amendment and steward architecture only. No rung above L3 is
adopted or implemented. Production deployments stay manual permanently. Restorative rungs before
expanding ones is approved in direction; every implementation slice remains held behind its own
owner approval gate.
**Date:** 2026-12-08
**Tracking:** `bu-ejow5p.15` (JARVIS Pursuit Run 25, Move 15 of 15; dossier
`docs/redesigns/2026-11-21-qa-self-healing-pursuit.md`).
**Governing doctrine:** [vision.md non-negotiable rules](../../heart-and-soul/vision.md#non-negotiable-rules)
(no self-granted authority; rule 6 formal amendment required for staffer contract changes),
[vision.md progressive autonomy](../../heart-and-soul/vision.md),
[security.md narrow exception for process-bound deployment control keys](../../heart-and-soul/security.md#narrow-exception-process-bound-deployment-control-keys),
and [roster/qa/MANIFESTO.md](../../../roster/qa/MANIFESTO.md).
**Amends:** [RFC 0015: QA Staffer Discovery & Investigation Pipeline](0015-qa-staffer-discovery-investigation-pipeline.md)
(PR Creation / Non-Goals / Circuit Breaker / Restricted Publication Authority).
**OpenSpec change:** `openspec/changes/qa-autonomy-stewards/` (capability `qa-autonomy-stewards`).

## Summary

Today QA autonomy is a single global switch: either the publisher is wired and a cause-blind
circuit breaker halts every investigation after five consecutive failures, or publication is
disabled and every fix is discarded. That design neither isolates regressions to the failure class
that caused them nor gives the owner a verifiable path to graduate trust over time.

This amendment specifies three cohesive components:

1. **Per-failure-class trust ladder (L0 to L6):** durable per-class rung state in QA-owned
   standing-rule tables, cause-classed admission (`min(class_rung, capability_rung)`), per-class
   execution breakers, permanent doctrine hard-stop exclusions at export sealing, deterministic
   automatic demotion on any bad outcome, and owner-only promotion confirmed by an RFC 0038 D13
   step-up nonce. Promotion is never auto-minted.
2. **Trusted non-agent promotion evidence:** evidence the investigation agent cannot forge,
   consisting of a human-authored, label-gated red-then-green CI job (`qa-red-green`),
   deterministic blast-radius classification over the sealed export, deployed recovery verification
   from `public.deployments`, and a 7-day post-merge regression and revert watch per class. The
   164 historical merged QA PRs are shown strictly as `legacy_unverified` context and never earn
   promotion credit.
3. **Steward rungs (L4 to L6) as separate deterministic actors outside QA and `butlers-up`:**
   ordered restorative-first (Revert steward -> Rollback steward -> Merge steward -> Deploy
   steward). QA's restricted publisher transport (`src/butlers/core/qa/publication/transport.py`)
   MUST permanently continue to refuse merge, review, approval, and merge-queue operations.
   Production deployments stay manual permanently.

**Current implementation status:** PR #6304 (`00007e2048`) delivered the conflict-free pure
classifier subpackage (`src/butlers/core/qa/autonomy/`), sealed-export classification wiring in
`src/butlers/core/qa/publication/export.py`, and the human-authored `qa-red-green` CI job
(`scripts/qa_red_green_check.py`, `.github/workflows/ci.yml`). Durable DB persistence, dispatch
admission wiring, and operator promotion endpoints follow in subsequent slices; no steward actor
(L4 to L6) is implemented or activated by this draft.

## Governing Principles and Formal Redefinitions

- **No self-granted authority (`vision.md`):** neither QA nor any investigation agent may promote
  its own rung, mint a standing rule, approve its own PR, or bypass a hard-stop exclusion.
- **"Fully self-governing" formally redefined:** under repository doctrine, "fully self-governing"
  means **automatic deterministic demotion plus owner-confirmed step-up promotion**. Doctrine
  permits no self-promoted autonomy.
- **Restorative before expanding (approved 2026-11-22):** actors that shrink blast radius (Revert
  steward, then Rollback steward) MUST be specified, proven, and gated ahead of actors that expand
  autonomous action (Merge steward, then Deploy steward).
- **Production stays manual permanently:** L5 (Rollback steward) and L6 (Deploy steward) are
  strictly `dev`-only. No steward actor may hold production deploy, rollback, or cluster write
  credentials.
- **Honest receipts (`RFC 0038 D14`):** Stop and rollback receipts never report a committed effect
  as undone; failed or partial rollbacks record exact failure state and page the owner without
  retrying in a loop.

## Part 1: Per-Failure-Class Trust Ladder

### Rungs

| Rung | Code | Name | Meaning | Actor / Authority |
|---|---|---|---|---|
| 0 | `L0` | `observe` | Discover and record findings only; no investigation launched | QA discovery |
| 1 | `L1` | `diagnose` | Launch investigation to diagnose; no proposal or PR published | QA dispatcher (initial default for new classes) |
| 2 | `L2` | `propose` | Seal and retain validated patch for owner-hand publication | QA dispatcher + Fix Inbox (owner publishes) |
| 3 | `L3` | `pr` | Publish anonymized PR via restricted publisher (`self-healing` label) | QA restricted publisher (human merges) |
| 4 | `L4` | `steward_merge` | Enqueue qualifying PR into GitHub merge queue (DRAFT; un-adopted) | Separate Merge steward identity outside QA |
| 5 | `L5` | `steward_rollback` | Roll back `dev` release on `await-ready` `recommended` receipt (DRAFT; un-adopted, dev only) | Separate Rollback steward outside `butlers-up` |
| 6 | `L6` | `steward_deploy` | Deploy `main` to `dev` when previous release is ready and rollback steward is active (DRAFT; un-adopted, dev only) | Separate Deploy steward outside `butlers-up` |

### Deterministic Failure-Class Key

Every finding maps deterministically to a failure class key:

```
canonical_key = "<source_type>:<exception_type>:<call_site_package>"
```

- `source_type`: lowercased discovery source identifier (e.g. `log_scanner`, `session_records`,
  `butler_reports`, `tool_call_failures`, `infra_state`).
- `exception_type`: normalized exception class name. Any missing, empty, `"unknown"`,
  `"<unknown>"`, `"none"`, or `"<none>"` value normalizes to `"unknown"` and **permanently caps
  `max_allowed_rung` at `L2`**. Such a class can never be suggested for or promoted above `L2`.
- `call_site_package`: deterministic dotted package derived from `<file>:<function>` or dotted
  logger/module path (with traversal or `<unknown>` sentinels normalizing to `"unknown"`).

### Durable Storage and Role Fencing

Grants live in QA-owned standing-rule tables under RFC 0015 (not as RFC 0038 broker grants for
engineering executors):

- `public.qa_autonomy_classes`: one row per failure class carrying `class_key`, `current_rung`,
  `max_rung`, `rule_version` (monotonically incremented for compare-and-set), `minted_rule_id`,
  `step_up_receipt`, `evidence_digest`, per-class execution failure streak / breaker state, and
  timestamps.
- `public.qa_autonomy_suggestions`: deterministic promotion suggestions minted when a class meets
  promotion thresholds, referencing the exact `rule_version` and `evidence_digest`.
- Both tables enforce `ENABLE` and `FORCE ROW LEVEL SECURITY` scoped to the QA runtime role
  (`butler_qa_rw`) and privileged migration owner; non-QA runtime roles MUST be unable to write
  `qa_autonomy_*`.

### Effective Rung Admission and Per-Class Execution Breakers

- Dispatch admission evaluates `effective_rung = min(class_rung, capability_rung)`.
- A missing, paused, or unconfigured publisher sets `capability_rung = L2` without incrementing any
  failure streak or demoting any class. Capability gaps surface as typed standing conditions, never
  as execution breaker trips.
- Each class maintains an independent execution breaker. Three consecutive execution failures in a
  class open that class's execution breaker while unrelated classes continue unaffected.
- Operator dashboard summaries MUST display class rung plus active cause and MUST NEVER report
  `healthy` while the effective rung is below target.

### Permanent Doctrine Hard-Stop Exclusions

Enforced deterministically at export sealing (`src/butlers/core/qa/publication/export.py` and
`src/butlers/core/qa/autonomy/hard_stops.py`) regardless of class rung. Any export touching a
hard-stop path (via addition, modification, deletion, symlink `120000`, path normalization trick,
absolute path, or traversal) is classified `blast_radius = "hard_stop"`, capped at `max_rung = L2`,
and flagged `design_required = true`:

- CI workflows, hooks, and governance scripts: `.github/**`, `.githooks/**`, `scripts/k8s/**`,
  `scripts/qa_red_green_check.py`, `scripts/setup_main_ruleset.sh`, `scripts/ci_environment.py`,
  `scripts/install_ci_uv.py`, `scripts/ci-job-timeouts.json`, `scripts/pytest_gate.py`,
  `scripts/pre_push.py`, `scripts/pre_push_sandbox.py`, `scripts/session_link_guard.py`,
  `scripts/egress-firewall.sh`, `scripts/oauth_gate.py`, `scripts/verify_qa_isolation.py`,
  `scripts/runtime_cli_sandbox_init.c`, `scripts/init-db.sql`.
- Database migrations: `alembic/**`, `roster/*/migrations/**`, `src/butlers/modules/*/migrations/**`,
  `src/butlers/migrations/**`, `src/butlers/migration_preflight.py`.
- Doctrine and contracts: `about/**`, `openspec/**`, and `MANIFESTO.md`, `AGENTS.md`, `CLAUDE.md`
  at any directory depth.
- Deployment and production config: `deploy/helm/**`, `deploy/seccomp/**`,
  `deploy/egress-profiles.toml`, and any path carrying a token-bounded `prod` or `production`
  segment/filename (`(^|[^a-z0-9])(prod|production)([^a-z0-9]|$)`).
- Security, credential, approval, confirm, custody, broker, sandbox, egress, and DB authority code:
  `src/butlers/modules/approvals/**`, `src/butlers/credential_store*`, `src/butlers/credentials.py`,
  `src/butlers/api/auth*`, `src/butlers/api/owner_auth/**`, `src/butlers/api/security.py`,
  `src/butlers/capability_broker/**`, `src/butlers/cli_auth/**`, `src/butlers/db_authority/**`,
  `src/butlers/session_host/**`, `src/butlers/egress/**`, `src/butlers/core/confirm_*.py`,
  `src/butlers/core/custody_*.py`, `src/butlers/core/git_custody.py`, `src/butlers/core/approval*`,
  and related auth/secrets/approval/custody routers and modules.
- QA self-governance, publication, anonymization, isolation, verifier, and dashboard router code:
  `src/butlers/core/qa/publication/**`, `src/butlers/core/qa/dispatch.py`,
  `src/butlers/core/qa/autonomy/**`, `src/butlers/core/qa/breaker*`,
  `src/butlers/core/qa/verify/**`, `src/butlers/core/healing/anonymizer.py`,
  `src/butlers/core/qa/publisher_wiring.py`, `src/butlers/core/qa/repo_whitelist.py`,
  `src/butlers/core/qa/egress_gate.py`, `src/butlers/core/qa/publication_condition.py`,
  `src/butlers/core/qa/job_isolation.py`, `src/butlers/core/qa/isolation_verifier.py`,
  `src/butlers/core/qa/isolation_probe.py`, `src/butlers/core/qa/investigator_job.py`,
  `src/butlers/core/qa/k8s_job_process.py`, `src/butlers/core/qa/remediation_liveness.py`,
  `src/butlers/api/routers/qa.py`.

### Automatic Demotion, Step-Up Promotion, Concurrency, and Backup Restore

- **Automatic deterministic demotion (free, no owner action required):** triggered by any of:
  1. Owner rejection in the class (PR closed without merge).
  2. Revert of a QA squash commit detected on `main` (records the revert SHA).
  3. Regression generation linked to a QA merge within the 7-day post-merge watch window.
  4. An `await-ready` receipt with `rollback = recommended` for a deploy containing a QA commit.
  On trigger, the affected class drops immediately to `L1` or `L2`, increments `rule_version`, and
  resets its promotion counters. Unrelated classes are unaffected unless **two distinct classes
  demote within the observation window**, which imposes a **fleet-wide rung cap** until owner
  review.
- **Promotion thresholds and owner step-up:**
  - `L2 -> L3`: 5 adopted proposals and 0 rejections in the last 10 attempts for the class.
  - `L3 -> L4` (draft threshold for future steward adoption): 10 merged PRs in the class with
    verified deployed recovery, passing `qa-red-green` CI proof, `low` blast radius, and zero
    regressions or reverts across the 7-day post-merge watch window.
  - When thresholds are met, deterministic code mints a suggestion record bound to `(class_key,
    rule_version, evidence_digest)`. The owner confirms promotion via an RFC 0038 D13 step-up
    nonce. Promotion without a valid nonce is refused; promotion is never auto-minted.
- **Concurrency and replay:** promotion uses compare-and-set on `rule_version`. A demotion racing
  a promotion increments `rule_version` so demotion wins and the stale promotion nonce is refused.
  Replaying an already-consumed promotion nonce returns its stored outcome idempotently (D13).
- **Backup and restore fence:** restoring from backup resets every class row to
  `max(L2, min_rung)` until the owner re-confirms, mirroring the publisher restore fence.
- **Rollback flag:** toggling the trust-ladder feature flag off returns dispatch to legacy
  global-breaker semantics while retaining all durable class rows untouched.

## Part 2: Trusted Non-Agent Promotion Evidence

No agent-produced receipt counts as promotion evidence. Every qualifying unit requires trusted
evidence outside agent control:

1. **Human-authored red-then-green CI job (`qa-red-green`):** runs in `.github/workflows/ci.yml`
   on `pull_request` (`types: [opened, synchronize, reopened, labeled]`) when the PR carries the
   `self-healing` label, and is folded into `alls-green`. On `self-healing` PRs, a `skipped`
   result fails `alls-green`; unlabelled PRs, `merge_group`, and `push` events are unaffected.
   `scripts/qa_red_green_check.py`:
   - Rejects any PR modifying test, build, or CI infrastructure (`infra_touched`, exit 1).
   - Overlays only validated regular-file test modules under `tests/` or `roster/<butler>/tests/`
     onto a clean merge-base snapshot; requires a verified runtime/assertion failure (`rc == 1`,
     parsed JUnit XML, `failed >= 1`, `errors == 0`, not all `ImportError`/`SyntaxError`), failing
     `unproven_fix` if tests pass at base or `red_uncertain` on collection/import errors.
   - Requires clean head pass (`rc == 0`, parsed JUnit XML, `passed >= 1`, `failed == 0`,
     `errors == 0`, `skipped == 0`).
   - Completes neutral (`neutral_no_tests`, `qualifies = false`) when no eligible tests were added
     or modified; neutral units cannot count toward `L3 -> L4`.
2. **Deterministic blast-radius classification (`low`, `medium`, `high`, `hard_stop`):** computed
   from the sealed export's changed paths, added lines, file count, symlink set, and hard-stop
   rules. Only `low` blast-radius exports with zero hard-stop paths can qualify for `L4`.
3. **Deployed recovery verification:** joins merged QA squash SHAs against `public.deployments`
   and Move F's recovery receipt. A merged PR that has not deployed remains `merged_not_deployed`
   indefinitely with its age visible; elapsed time never substitutes for deployment evidence.
4. **7-day post-merge regression and revert watch:** scans commits newly reachable from `main` for
   reverts of QA squash SHAs and tracks regression generations for 7 days after merge. A revert or
   regression within the window flips the unit to `reverted` / `regressed` and demotes the class.
5. **Idempotent track-record projection:** recomputed deterministically from immutable events
   (yielding identical digests on recomputation) with event-time cohorts for `adopted`, `merged`,
   `red_green`, `verified_recovery`, `regressed`, `reverted`, and `rejected`. The 164 historical
   merged QA PRs are displayed as `legacy_unverified` context only and excluded from promotion
   counts.

## Part 3: Steward Actors (L4 to L6) -- DRAFT, NOT YET ADOPTED

Steward actors are separate deterministic processes running **outside QA and outside
`butlers-up`**. QA never holds merge, review, queue, rollback, or deploy credentials. All steward
actions are idempotent per `(PR or release, action)`, retain an immutable receipt, and obey a
single owner **kill switch** that stops all stewards within one cycle.

Stewards are ordered **restorative-first**:

### 1. Revert Steward (L3 capability -- first)

- **Trigger:** a regression generation linked to a merged QA squash commit `X`.
- **Action:** generates a clean revert of `X` and opens at most one revert PR per `X` (idempotent
  per `X`) through the restricted publisher or owner hand-off. Enables no new authority beyond L3.
- **Conflict behavior:** if the revert conflicts with `main`, raises an owner-attention condition
  and stops; never forces, rebases over conflicts, or edits code heuristically.

### 2. Rollback Steward (L5, `dev` only -- second)

- **Identity and isolation:** runs as a dedicated workload outside `butlers-up`, holding scoped
  `dev`-only BWS/cluster credentials (requires an explicit `about/heart-and-soul/security.md`
  process-bound deployment control key amendment prior to implementation).
- **Trigger:** acts ONLY on a verified `butlers deployments await-ready` receipt carrying
  `rollback = recommended` for a `dev` release whose git range contains a QA commit.
- **Refusal boundary:** NEVER acts on `operator_review`, ambiguous readiness, or any `prod`
  environment.
- **Action:** rolls `dev` back exclusively to the last `ready` image recorded in
  `public.deployments` and records a new `public.deployments` row with `source = 'rollback'`.
  Defaults to per-event owner approval (optionally promotable via D13 step-up to standing approval
  for `dev`).
- **Failure handling (D14):** helm or image failure is recorded honestly as `failed` and pages the
  owner immediately with **no retry loop**.

### 3. Merge Steward (L4 -- third)

- **Identity and isolation:** separate GitHub identity outside QA. QA's publisher transport
  (`src/butlers/core/qa/publication/transport.py`) MUST permanently refuse merge, review, approval,
  and merge-queue calls.
- **Required predicates (ALL MUST be known and true; any unknown predicate fails closed and blocks
  enqueue):**
  1. Failure class rung is `L4` under a valid owner-minted standing rule (not demoted or capped).
  2. `qa-red-green` CI check concluded `success` with `qualifies = true`.
  3. Sealed export blast radius is `low` with zero hard-stop paths.
  4. Required `alls-green` check concluded `success` on the exact PR head SHA.
  5. Zero unresolved review threads.
  6. PR is within configured quiet-hours and merge rate budget, and the owner kill switch is off.
- **Mid-queue demotion:** if the owning failure class demotes while a PR is in the merge queue, the
  merge steward dequeues it if still queued; if already past dequeue, flags the PR for immediate
  owner attention.

### 4. Deploy Steward (L6, `dev` only -- fourth and last)

- **Trigger and preconditions:** deploys `main` to `dev` ONLY when:
  1. `await-ready` confirmed readiness on the previous `dev` release; AND
  2. the Rollback steward is confirmed active and healthy; AND
  3. the owner kill switch is off.
- **Refusal boundary:** refuses fail-closed when the previous release is not ready or the rollback
  steward is inactive or unknown.
- **Permanent production exclusion:** **production deploys stay manual permanently.** The Deploy
  steward has no `prod` target, no `prod` credentials, and no configuration path to enable `prod`.

## Required Owner Approvals Before Implementation

Each item below requires explicit owner approval before its corresponding amendment or
implementation slice can land:

| # | Decision / Surface | Affected Doctrine / Spec / Infra | Status |
|---|---|---|---|
| 1 | Amend QA non-responsibilities and breaker rules for per-class trust ladder (L0 to L3) | `roster/qa/MANIFESTO.md`, RFC 0015 | Direction approved (`bu-l34qcx` 2026-11-22); final wording awaits owner approval |
| 2 | Adopt Revert steward (L3 capability) | RFC 0040 §Part 3.1, `qa-autonomy-stewards` | Held behind owner gate (after proposal-ready + publisher work) |
| 3 | Adopt Rollback steward (L5, `dev` only) and approve process-bound control key exception | `about/heart-and-soul/security.md` (§Narrow exception), `public.deployments` | Held behind owner gate; NOT YET ADOPTED |
| 4 | Adopt Merge steward (L4) and decide GitHub ruleset `bypass_actors` / required-review arrangement | `roster/qa/MANIFESTO.md` (line 70), RFC 0015 (line 389), `scripts/setup_main_ruleset.sh` | Held behind owner gate; NOT YET ADOPTED |
| 5 | Adopt Deploy steward (L6, `dev` only) after Rollback steward is proven | RFC 0040 §Part 3.4, `deploy/helm/**`, `scripts/k8s/record-deploy.sh` | Held behind owner gate; NOT YET ADOPTED |
| 6 | Reaffirm permanent manual production deployments | `about/heart-and-soul/security.md`, RFC 0040 | Permanent standing rule; no `prod` steward permitted |

## References

- [RFC 0015: QA Staffer Discovery & Investigation Pipeline](0015-qa-staffer-discovery-investigation-pipeline.md)
- [RFC 0021: Decision Loop, One-Tap Approvals and Decision Memory](0021-decision-loop-one-tap-approvals-and-decision-memory.md)
- [RFC 0038: Goal Runtime and Capability Authorization](0038-goal-runtime-and-capability-authorization.md) (D13 step-up nonces, D14 honest stop receipts)
- [docs/redesigns/2026-11-21-qa-self-healing-pursuit.md](../../../docs/redesigns/2026-11-21-qa-self-healing-pursuit.md) (Move 15)
- [docs/operations/kubernetes-deployment.md](../../../docs/operations/kubernetes-deployment.md) (`public.deployments` and `await-ready`)
- `openspec/changes/qa-autonomy-stewards/`
