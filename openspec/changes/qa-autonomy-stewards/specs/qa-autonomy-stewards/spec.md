## ADDED Requirements

### Requirement: Per-failure-class durable rung state and deterministic class key
The QA trust ladder SHALL maintain durable per-class rung state over seven monotonically ordered rungs (`L0` observe, `L1` diagnose, `L2` propose, `L3` PR, `L4` steward-merge, `L5` steward-rollback dev-only, `L6` steward-deploy dev-only), keyed deterministically by `(source_type, exception_type, call_site_package)`. Any class whose `exception_type` is missing, empty, `unknown`, `<unknown>`, `none`, or `<none>` SHALL be permanently capped at `L2` and MUST NOT be suggested for or promoted above `L2`. Dispatch admission SHALL evaluate `effective_rung = min(class_rung, capability_rung)`; a missing or disabled publisher SHALL cap `capability_rung` at `L2` and raise a typed standing condition without demoting any class or incrementing an execution failure streak.

ID: REQ-qa-autonomy-stewards-001
Source: bu-ejow5p.15 Component [1]; owner gate bu-l34qcx (2026-11-22); RFC 0040
Scope: v1-mandatory

#### Scenario: New class starts at L1 while capability rung caps admission at L2
- **WHEN** a novel finding maps to a new deterministic failure class `(source_type, exception_type, call_site_package)` and no publisher is configured
- **THEN** the class row starts at `L1` with `capability_rung = L2` and `effective_rung = min(class_rung, capability_rung)`
- **AND** five capability-gap outcomes leave the execution breaker closed and `capability_rung` at `L2`

#### Scenario: Unknown exception class is permanently capped at L2
- **WHEN** a finding carries `exception_type` equal to `unknown`, `<unknown>`, empty, or missing
- **THEN** `build_failure_class_key` normalizes `exception_type` to `unknown` with `max_allowed_rung = L2`
- **AND** no promotion suggestion above `L2` can be minted or accepted for that class

#### Scenario: Capability rung drops when publisher is disabled
- **WHEN** the QA publisher becomes unavailable or is disabled
- **THEN** `capability_rung` drops to `L2` so every class has `effective_rung <= L2`
- **AND** no class row is demoted and a typed standing condition is surfaced

### Requirement: Permanent doctrine hard-stop exclusions at export sealing
Export sealing SHALL deterministically classify every added, modified, deleted, or symlinked (`120000`) path against the permanent doctrine hard-stop exclusion list (CI workflows and governance scripts, `.githooks/**`, `scripts/k8s/**`, migrations, `about/**`, `openspec/**`, `MANIFESTO.md`/`AGENTS.md`/`CLAUDE.md` at any depth, `deploy/helm/**`, `deploy/seccomp/**`, `deploy/egress-profiles.toml`, token-bounded `prod`/`production` paths, security/credential/approval/confirm/custody/broker/sandbox/egress/db_authority code, and QA self-governance/publication/anonymizer/isolation/verifier/dashboard router code). Any export matching a hard-stop path, containing a symlink, or presenting an invalid, absolute, or traversal path SHALL classify as `blast_radius = hard_stop`, cap `max_rung` at `L2`, and set `design_required = true` regardless of class rung.

ID: REQ-qa-autonomy-stewards-002
Source: bu-ejow5p.15 Component [1] Slice 3; RFC 0015 line 521; RFC 0040
Scope: v1-mandatory

#### Scenario: Export touching workflows, migrations, doctrine, security, prod, or symlinks is hard-stopped
- **WHEN** a sealed export adds, modifies, or deletes a file under `.github/workflows/`, `alembic/versions/`, `roster/qa/MANIFESTO.md`, `deploy/helm/`, `config/production/`, security/broker/QA governance paths, or introduces a git symlink (`120000`)
- **THEN** the export classification records `blast_radius = hard_stop`, `max_rung = L2`, `design_required = true`, and non-empty `hard_stop_reasons`

#### Scenario: Path normalization and traversal tricks cannot bypass hard-stop classification
- **WHEN** a path input uses leading `./`, redundant slashes, mixed case, backslashes, leading `/`, NUL bytes, or `..` traversal segments such as `alembic/../alembic/versions/x.py`
- **THEN** classification fails closed with `blast_radius = hard_stop`, `max_rung = L2`, and `design_required = true`
- **AND** non-production names such as `src/butlers/core/producer.py` are not falsely flagged as `prod_config`

### Requirement: Deterministic automatic demotion and per-class execution breakers
Automatic demotion SHALL execute deterministically without requiring owner action whenever an owner rejects a PR in the class (closed without merge), a QA squash commit is reverted on `main`, a regression generation is linked to a QA merge, or `await-ready` emits `rollback = recommended` for a deploy containing a QA commit. Demotion SHALL drop only the affected class to `L1` or `L2`, increment its `rule_version`, and reset its promotion counters. Three consecutive execution failures in one class SHALL open only that class's execution breaker while unrelated classes continue. When two distinct classes demote within the observation window, every class SHALL be capped fleet-wide until owner review.

ID: REQ-qa-autonomy-stewards-003
Source: bu-ejow5p.15 Component [1]; owner gate bu-l34qcx (2026-11-22); RFC 0040
Scope: v1-mandatory

#### Scenario: Owner rejection demotes only the owning class
- **WHEN** the owner closes a QA PR without merge for failure class A
- **THEN** class A demotes immediately to `L2` with its counters reset and `rule_version` incremented
- **AND** unrelated failure class B retains its current rung and counters

#### Scenario: Revert of a QA squash commit on main demotes the owning class
- **WHEN** a commit newly reachable from `main` reverts a QA squash SHA belonging to class A
- **THEN** class A demotes automatically and persists the revert commit SHA on the demotion record

#### Scenario: Regression or await-ready rollback recommendation demotes the owning class
- **WHEN** a regression generation links to a QA merge in class A, or `await-ready` emits `rollback = recommended` for a release containing that merge
- **THEN** class A demotes automatically and resets its promotion counters

#### Scenario: Three consecutive execution failures open only the affected class breaker
- **WHEN** class A records three consecutive execution failures
- **THEN** class A's per-class execution breaker opens and halts new dispatch for class A
- **AND** unrelated failure class B continues dispatching normally

#### Scenario: Two classes demoting within the window cap the fleet
- **WHEN** two distinct failure classes demote within the configured observation window
- **THEN** a fleet-wide rung cap is imposed across every failure class until cleared by owner review

### Requirement: Owner-confirmed step-up promotion, concurrency CAS, replay, backup-restore reset, and rollback
Deterministic code SHALL mint a promotion suggestion bound to `(class_key, rule_version, evidence_digest)` when a class satisfies its promotion thresholds (`L2 -> L3`: 5 adopted proposals and 0 rejections in the last 10 attempts; `L3 -> L4`: 10 merged PRs with verified recovery, passing `qa-red-green` proof, `low` blast radius, and zero regressions over 7 days), and SHALL NEVER auto-promote a class. Promotion SHALL succeed only when confirmed by the owner with a valid RFC 0038 D13 step-up nonce and matching current `rule_version` compare-and-set. A racing demotion SHALL win over a concurrent promotion, a replayed promotion nonce SHALL return its stored outcome idempotently, restoring from backup SHALL reset every class to `max(L2, min_rung)` until owner re-confirmation, and disabling the trust-ladder rollback flag SHALL restore legacy global-breaker semantics while retaining durable class rows.

ID: REQ-qa-autonomy-stewards-004
Source: bu-ejow5p.15 Component [1]; RFC 0021 line 210; RFC 0038 D13; RFC 0040
Scope: v1-mandatory

#### Scenario: Thresholds met mint a suggestion and owner step-up confirms promotion
- **WHEN** a class satisfies the `L2 -> L3` evidence threshold (5 adopted proposals, 0 rejections in the last 10) and the owner submits a valid D13 step-up nonce bound to the current `rule_version`
- **THEN** a deterministic suggestion is shown first without auto-promoting
- **AND** after owner confirmation with the valid nonce, the class advances to `L3`, persists the step-up receipt and evidence digest, and increments `rule_version`

#### Scenario: Promotion without a valid step-up nonce is refused
- **WHEN** a promotion request arrives with a missing, expired, or invalid step-up nonce
- **THEN** the promotion is refused and the class rung remains unchanged

#### Scenario: Concurrent demotion and promotion racing on the same class end demoted
- **WHEN** a demotion and an owner promotion execute concurrently against the same class row
- **THEN** version compare-and-set lets the demotion increment `rule_version` and win
- **AND** the stale promotion nonce is refused so the class ends demoted

#### Scenario: Replayed promotion nonce returns stored outcome idempotently
- **WHEN** an already-consumed D13 promotion nonce is replayed
- **THEN** the endpoint returns the original stored promotion outcome without minting a second transition

#### Scenario: Backup restore resets classes until owner re-confirms
- **WHEN** the QA database is restored from backup
- **THEN** every failure class resets to `max(L2, min_rung)` until the owner explicitly re-confirms higher rungs

#### Scenario: Rollback flag returns to legacy global-breaker semantics without losing class rows
- **WHEN** the trust-ladder feature flag is disabled for rollback
- **THEN** dispatch reverts to legacy global-breaker semantics while retaining all durable `qa_autonomy_classes` rows

### Requirement: Role-fenced autonomy persistence and honest operator summary
The `public.qa_autonomy_classes` and `public.qa_autonomy_suggestions` tables SHALL enforce enabled and forced Row-Level Security so non-QA runtime database roles cannot write to `qa_autonomy_*`. The QA dashboard summary SHALL expose per-class rung state together with its active limiting cause and SHALL NEVER report `healthy` while the effective rung is below target.

ID: REQ-qa-autonomy-stewards-005
Source: bu-ejow5p.15 Component [1]; RFC 0006; RFC 0040
Scope: v1-mandatory

#### Scenario: Non-QA runtime roles cannot write qa_autonomy tables
- **WHEN** a session executing under a non-QA butler runtime role (`SET ROLE`) attempts `INSERT`, `UPDATE`, or `DELETE` on `public.qa_autonomy_classes` or `public.qa_autonomy_suggestions`
- **THEN** PostgreSQL refuses the write via forced RLS and role privileges

#### Scenario: Dashboard summary reports class rung and cause honestly
- **WHEN** a failure class has an effective rung below its target rung (due to publisher absence, demotion, execution breaker, or hard-stop cap)
- **THEN** the dashboard summary displays the class rung and its limiting cause
- **AND** the summary never claims `healthy` while the effective rung is below target

### Requirement: Human-authored label-gated red-then-green CI verification
The CI workflow (`.github/workflows/ci.yml`) SHALL include a human-authored `qa-red-green` job triggered on `pull_request` events (`opened`, `synchronize`, `reopened`, `labeled`) carrying the `self-healing` label, and SHALL include `qa-red-green` in `alls-green`'s `needs`. On a `self-healing`-labelled PR, `alls-green` SHALL fail if `qa-red-green` reports `skipped` or any non-success result, while unlabelled PRs, `merge_group`, and `push` events SHALL allow `qa-red-green = skipped`. The check script (`scripts/qa_red_green_check.py`) SHALL reject test/build/CI infrastructure modifications (`infra_touched`), reject collection/import-only base failures (`red_uncertain`), reject tests that pass at merge base (`unproven_fix`), reject any head failure or skip (`head_failed`), pass with `qualifies = true` only when reproducer tests fail at base and pass at head with zero skips, and complete neutral (`neutral_no_tests`, `qualifies = false`) when no eligible tests were added or modified.

ID: REQ-qa-autonomy-stewards-006
Source: bu-ejow5p.15 Component [2] Slice 2; RFC 0015 line 521; docs/testing/ci.md; RFC 0040
Scope: v1-mandatory

#### Scenario: Reproducer fails at base and passes at head on a self-healing PR
- **WHEN** a `self-healing` PR adds or modifies Python tests under `tests/` or `roster/<butler>/tests/` that fail with a verified runtime/assertion failure against the merge base and pass with zero skips at head
- **THEN** `qa-red-green` exits 0 with `outcome = red_green_verified` and `qualifies = true`

#### Scenario: Test passing at merge base fails as unproven_fix
- **WHEN** an added or modified test passes against the merge base without reproducing the bug
- **THEN** `qa-red-green` exits non-zero with `outcome = unproven_fix` and `qualifies = false`
- **AND** `alls-green` fails so the PR is not mergeable

#### Scenario: Import error at base, skipped test at head, or infra edit fails closed
- **WHEN** the base phase fails only via `ImportError`/`SyntaxError` (`rc = 2` or import-only JUnit failure), OR the head phase skips any test (`skipped > 0`), OR the PR modifies test/CI/build infrastructure such as `conftest.py` or `pyproject.toml`
- **THEN** `qa-red-green` exits non-zero (`red_uncertain`, `head_failed`, or `infra_touched`) with `qualifies = false`

#### Scenario: No test added completes neutral and cannot count toward L3 to L4
- **WHEN** a `self-healing` PR changes production code with zero eligible test files added or modified and zero infrastructure files touched
- **THEN** `qa-red-green` exits 0 with `outcome = neutral_no_tests` and `qualifies = false`
- **AND** the PR cannot be counted as a qualifying unit toward `L3 -> L4` promotion

#### Scenario: Labelled PR treats skipped qa-red-green as failure while unlabelled PRs stay green
- **WHEN** `alls-green` evaluates a `self-healing`-labelled PR where `qa-red-green` reported `skipped`
- **THEN** `alls-green` fails closed
- **AND** when `alls-green` evaluates an unlabelled PR, `merge_group`, or `push` where `qa-red-green` reported `skipped` and all unconditional workloads succeeded, `alls-green` passes

### Requirement: Deterministic blast-radius classification and post-merge regression/revert watch
Every sealed export SHALL receive a deterministic blast-radius tier (`low`, `medium`, `high`, or `hard_stop`) from path allowlists, added-line and file-count caps, symlink checks, and hard-stop rules. Merged QA PRs SHALL enter a 7-day post-merge watch linked to `public.deployments` SHAs, Move F recovery receipts, and `main` revert scans. Track-record projections per class SHALL be recomputed idempotently from immutable events, SHALL keep undeployed merges visibly marked `merged_not_deployed` without elapsed time substituting for deployment evidence, and SHALL exclude the 164 historical `legacy_unverified` QA PRs from promotion counts.

ID: REQ-qa-autonomy-stewards-007
Source: bu-ejow5p.15 Component [2]; owner gate bu-l34qcx (2026-11-22); RFC 0040
Scope: v1-mandatory

#### Scenario: Qualifying low-radius fix with red-green proof, deployed recovery, and clean 7-day window earns one unit
- **WHEN** a QA PR passes `qa-red-green` (`qualifies = true`), has `blast_radius = low` with zero hard-stop paths, merges, appears in a `public.deployments` row with Move F's verified recovery receipt, and completes 7 days with zero regressions or reverts
- **THEN** the class track-record projection counts exactly one qualifying unit

#### Scenario: Regression within the 7-day window flips unit to regressed and demotes class
- **WHEN** a regression generation links to a merged QA PR within the 7-day post-merge watch window
- **THEN** the unit flips to `regressed` and triggers automatic demotion of its failure class

#### Scenario: Undeployed merge stays merged_not_deployed indefinitely
- **WHEN** a merged QA PR has not appeared in any `public.deployments` row regardless of elapsed time
- **THEN** its watch state remains `merged_not_deployed` with age visible
- **AND** elapsed time never substitutes for deployment or recovery evidence

#### Scenario: Projection recomputation is idempotent and excludes legacy_unverified PRs
- **WHEN** the per-class track-record projection is recomputed from immutable event rows
- **THEN** recomputation yields the exact same counts and evidence digest
- **AND** historical `legacy_unverified` QA PRs are shown as context only and excluded from qualifying promotion counts

### Requirement: Strict separation of steward actors from QA and permanent manual production deploys
All steward actors (L4 to L6) SHALL execute as separate deterministic processes outside QA and outside `butlers-up`, and SHALL remain un-adopted until individually approved by the owner. QA's restricted publisher transport (`src/butlers/core/qa/publication/transport.py`) SHALL permanently refuse merge, review, approval, and merge-queue operations. Production deployments SHALL stay manual permanently and no steward actor SHALL hold production deploy or rollback credentials. Every steward action SHALL be idempotent per `(PR or release, action)`, retain an immutable receipt, and halt within one cycle when the owner kill switch is engaged.

ID: REQ-qa-autonomy-stewards-008
Source: bu-ejow5p.15 Component [3]; RFC 0015 lines 189, 389, 508; owner gate bu-l34qcx (2026-11-22); RFC 0040
Scope: v1-reserved

#### Scenario: QA publisher transport permanently refuses merge and merge-queue operations
- **WHEN** any caller attempts a merge, review, approval, or merge-queue operation through QA's publisher transport
- **THEN** the transport refuses closed regardless of class rung or steward adoption status

#### Scenario: Kill switch stops all stewards within one cycle
- **WHEN** the owner activates the steward kill switch
- **THEN** every steward actor stops admitting or executing actions within one cycle and records the halted receipt

#### Scenario: Production deployments stay manual permanently
- **WHEN** any steward evaluates a deployment or rollback target
- **THEN** production environments are permanently out of scope and refused fail-closed

### Requirement: Revert steward (L3 capability, restorative-first)
When adopted by the owner, the Revert steward SHALL respond to a regression linked to a merged QA squash commit `X` by opening at most one idempotent revert PR per `X` through the restricted publisher or owner hand-off, enabling no authority above L3. If reverting `X` conflicts with `main`, the Revert steward SHALL raise an owner-attention condition and SHALL NOT force or heuristically resolve conflicts.

ID: REQ-qa-autonomy-stewards-009
Source: bu-ejow5p.15 Component [3]; RFC 0040 §Part 3.1
Scope: v1-reserved

#### Scenario: Regression linked to QA merge X opens one idempotent revert PR
- **WHEN** a regression generation links to merged QA commit `X`
- **THEN** the Revert steward opens exactly one revert PR for `X` and subsequent ticks for `X` are idempotent no-ops retaining the original receipt

#### Scenario: Conflicting revert raises owner attention without forcing
- **WHEN** generating a revert of QA commit `X` produces a merge conflict against `main`
- **THEN** the Revert steward raises an owner-attention condition and aborts without forcing or rewriting unrelated code

### Requirement: Rollback steward (L5, dev only)
When adopted by the owner together with an explicit `security.md` process-bound deployment control key exception, the Rollback steward SHALL run under its own identity outside `butlers-up` and SHALL act ONLY on a verified `await-ready` receipt carrying `rollback = recommended` for a `dev` release containing a QA commit. It SHALL roll back strictly to the last `ready` image recorded in `public.deployments` and record a new `public.deployments` row with `source = 'rollback'`. It SHALL NEVER act on `operator_review`, and on any helm or image failure SHALL record an honest `failed` receipt (RFC 0038 D14), page the owner, and execute no retry loop.

ID: REQ-qa-autonomy-stewards-010
Source: bu-ejow5p.15 Component [3]; RFC 0038 D14; docs/operations/kubernetes-deployment.md; RFC 0040 §Part 3.2
Scope: v1-reserved

#### Scenario: Recommended rollback on dev release with QA commit rolls back and records deployment row
- **WHEN** `await-ready` emits `rollback = recommended` for a `dev` release containing a QA commit and owner approval (per-event or step-up standing) is satisfied
- **THEN** the Rollback steward rolls `dev` back to the last `ready` image in `public.deployments` and writes a `public.deployments` row with `source = 'rollback'`

#### Scenario: Operator review receipt never triggers rollback
- **WHEN** `await-ready` emits `operator_review`
- **THEN** the Rollback steward takes no rollback action

#### Scenario: Helm or image failure records honest failure and pages owner with no retry loop
- **WHEN** executing a `dev` rollback fails due to a Helm or image error
- **THEN** the Rollback steward records an honest `failed` receipt, pages the owner, and does not retry in a loop

### Requirement: Merge steward (L4, separate GitHub identity)
When adopted by the owner together with the required `MANIFESTO.md` and `RFC 0015` amendments, the Merge steward SHALL run under a separate GitHub identity outside QA and SHALL enqueue a PR ONLY when every required predicate is known and satisfied: the owning failure class is at `L4` under an owner-minted rule, `qa-red-green` passed with `qualifies = true`, blast radius is `low` with zero hard-stop paths, `alls-green` passed on the exact head SHA, zero unresolved review threads exist, the PR is inside quiet-hours and rate budgets, and the kill switch is off. Any unknown or failed predicate SHALL block enqueue fail-closed. If the owning class demotes while a PR is queued, the Merge steward SHALL dequeue it if possible or flag it for owner attention.

ID: REQ-qa-autonomy-stewards-011
Source: bu-ejow5p.15 Component [3]; RFC 0040 §Part 3.3
Scope: v1-reserved

#### Scenario: PR meeting every L4 predicate is enqueued by separate merge steward
- **WHEN** all L4 predicates are verified true for a qualifying `self-healing` PR and the kill switch is off
- **THEN** the separate Merge steward enqueues the PR once idempotently and retains its receipt

#### Scenario: Any unknown or missing predicate blocks enqueue fail-closed
- **WHEN** any required predicate is false or cannot be read (for example a failed GitHub checks read)
- **THEN** the Merge steward refuses to enqueue the PR

#### Scenario: Mid-queue class demotion dequeues or flags the PR
- **WHEN** a failure class demotes while one of its PRs is already in the merge queue
- **THEN** the Merge steward dequeues the PR when possible, or flags the PR for immediate owner attention if already past dequeue

### Requirement: Deploy steward (L6, dev only, last in order)
When adopted by the owner after the Rollback steward is proven active, the Deploy steward SHALL deploy `main` to `dev` ONLY when `await-ready` confirmed readiness on the previous `dev` release, the Rollback steward is active and healthy, and the owner kill switch is off. It SHALL refuse fail-closed when the previous release is not ready or the Rollback steward is inactive, and SHALL never target production.

ID: REQ-qa-autonomy-stewards-012
Source: bu-ejow5p.15 Component [3]; RFC 0040 §Part 3.4
Scope: v1-reserved

#### Scenario: Dev deploy proceeds only when previous release is ready and rollback steward is active
- **WHEN** the previous `dev` release has a verified `ready` receipt, the Rollback steward is confirmed active, and the kill switch is off
- **THEN** the Deploy steward deploys `main` to `dev` idempotently and retains its receipt

#### Scenario: Unready previous release or inactive rollback steward refuses dev deploy
- **WHEN** the previous `dev` release is not `ready` OR the Rollback steward is inactive or unknown
- **THEN** the Deploy steward refuses to deploy fail-closed
