# Design: QA Per-Failure-Class Trust Ladder and Autonomy Stewards

## Context

`RFC 0040` (`about/legends-and-lore/rfcs/0040-qa-autonomy-stewards.md`) drafts the RFC 0015
amendment for graduated, evidence-backed QA autonomy (`bu-ejow5p.15`). This OpenSpec change
captures the testable behavioral contract across all three components while keeping un-adopted
steward actors (`L4`..`L6`) explicitly scoped as `v1-reserved` and gated behind individual owner
approvals.

## Architectural Decisions

### 1. QA-Owned Standing-Rule Tables Under RFC 0015 (Not RFC 0038 Broker Grants)

- `public.qa_autonomy_classes` stores one durable row per deterministic class key
  `(<source_type>, <exception_type>, <call_site_package>)` with `current_rung`, `max_rung`,
  monotonic `rule_version`, `minted_rule_id`, `step_up_receipt`, `evidence_digest`, and per-class
  execution-breaker state.
- `public.qa_autonomy_suggestions` records deterministic promotion suggestions referencing the exact
  `rule_version` and `evidence_digest`.
- Forced RLS restricts writes to the QA runtime role (`butler_qa_rw`) and privileged migration
  owner; non-QA runtime roles cannot write `qa_autonomy_*`.
- Effective dispatch rung is `min(class_rung, capability_rung)`. A missing or paused publisher sets
  `capability_rung = L2` without incrementing execution failure streaks or demoting any class.

### 2. Permanent Doctrine Hard-Stop Exclusions at Export Sealing

- Evaluated deterministically inside `src/butlers/core/qa/autonomy/` and wired into
  `build_sealed_export` (`src/butlers/core/qa/publication/export.py`, merged in PR #6304).
- Any export touching workflows, `.githooks/**`, CI/governance scripts, migrations, doctrine files
  (`about/**`, `openspec/**`, `MANIFESTO.md`/`AGENTS.md`/`CLAUDE.md` at any depth), `deploy/helm/**`,
  `deploy/seccomp/**`, `deploy/egress-profiles.toml`, token-bounded `prod`/`production` paths,
  security/credential/approval/confirm/custody/broker/sandbox/egress/db_authority code, QA
  self-governance/publication/anonymizer/isolation/verifier/dashboard router code, git symlinks
  (`120000`), or invalid/traversal/absolute paths is permanently capped at `L2` with
  `blast_radius = "hard_stop"` and `design_required = true`.
- File deletions are walked alongside additions and modifications so deleting a hard-stop file
  cannot bypass classification.

### 3. Trusted Non-Agent Evidence Pipeline

- **Human-authored `qa-red-green` CI job (`scripts/qa_red_green_check.py`, `.github/workflows/ci.yml`):**
  triggered on `pull_request` (`opened`, `synchronize`, `reopened`, `labeled`) when carrying the
  `self-healing` label, and required by `alls-green` whenever that label is present (`skipped`
  counts as failure on `self-healing` PRs; unlabelled PRs, `merge_group`, and `push` remain
  unaffected). Rejects `infra_touched`, collection/import-only base failures (`red_uncertain`),
  base passes (`unproven_fix`), and head skips/failures (`head_failed`); emits neutral
  `neutral_no_tests` (`qualifies = false`) when no eligible tests changed.
- **Post-merge watch (7 days) and idempotent projection:** joins merged QA squash SHAs against
  `public.deployments` and Move F recovery receipts, scans `main` for reverts of QA squash SHAs,
  and recomputes per-class cohorts deterministically from immutable events. The 164 historical QA
  PRs remain `legacy_unverified` context only.

### 4. Separate Restorative-First Steward Actors Outside QA (Draft, Un-Adopted)

- QA's restricted publisher transport (`src/butlers/core/qa/publication/transport.py`) permanently
  refuses merge, review, approval, and merge-queue actions.
- Stewards run outside QA and outside `butlers-up`, ordered restorative-first:
  1. **Revert steward (L3 capability):** one idempotent revert PR per regression-linked merge `X`;
     never forces over conflicts.
  2. **Rollback steward (L5, `dev` only):** acts only on `await-ready` `recommended` receipt with a
     QA commit in the release; never acts on `operator_review`; records `public.deployments`
     `source = 'rollback'`; pages owner with no retry loop on helm/image failure.
  3. **Merge steward (L4):** separate GitHub identity; blocks fail-closed on any unknown predicate;
     dequeues or flags on mid-queue class demotion.
  4. **Deploy steward (L6, `dev` only):** refuses unless previous release is ready and Rollback
     steward is active.
- Single owner kill switch halts all stewards within one cycle.
- **Production deployments stay manual permanently.**

## Risks and Mitigations

- **Forged promotion evidence:** prevented by banning agent receipts from promotion counts, enforcing
  `infra_touched` and JUnit failure-class checks in `qa-red-green`, and computing blast radius from
  the hash-verified sealed export.
- **Race between demotion and owner promotion:** prevented by monotonic `rule_version`
  compare-and-set so demotion wins and invalidates stale promotion nonces.
- **Accidental steward credential exposure to QA:** prevented by strict process/identity separation
  outside `butlers-up`, explicit `security.md` key-exception gating before L5/L6 implementation,
  and permanent exclusion of `prod` credentials.
