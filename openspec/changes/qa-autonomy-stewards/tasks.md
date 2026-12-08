## 1. Component [1] & [2] Pure Classifiers and Red-Green CI (Landed in PR #6304)

- [x] 1.1 Implement deterministic `AutonomyRung`, `FailureClassKey` (`unknown`/`<unknown>` capped at `L2`), permanent hard-stop list, and `low`/`medium`/`high`/`hard_stop` blast-radius classifier under `src/butlers/core/qa/autonomy/` (`PR #6304`, commit `00007e2048`).
- [x] 1.2 Wire deterministic classification (including deletions and symlinks) onto `SealedExport` / `build_sealed_export` in `src/butlers/core/qa/publication/export.py` (`PR #6304`).
- [x] 1.3 Implement human-authored `scripts/qa_red_green_check.py`, wire `qa-red-green` into `.github/workflows/ci.yml` (`pull_request` `labeled` trigger + `alls-green` skip-as-failure gate for `self-healing` PRs), and add workflow + fixture-repo tests (`PR #6304`).

## 2. Component [3] Slice 1: RFC 0015 Amendment Draft and OpenSpec Change (This PR -- needs owner approval)

- [x] 2.1 Draft `about/legends-and-lore/rfcs/0040-qa-autonomy-stewards.md` (marked `Draft -- NOT YET ADOPTED`) and index it in `about/legends-and-lore/README.md`.
- [x] 2.2 Author `openspec/changes/qa-autonomy-stewards/` (`proposal.md`, `design.md`, `tasks.md`, and `specs/qa-autonomy-stewards/spec.md` covering every behavior-matrix row from `bu-ejow5p.15`).
- [ ] 2.3 Owner review and approval of draft RFC 0040 and OpenSpec change wording.

## 3. Remaining Component [1] & [2] Durable Implementation Slices (Follow-Up PRs)

- [ ] 3.1 Core migration for `public.qa_autonomy_classes`, `public.qa_autonomy_suggestions`, and post-merge watch state with forced RLS for `butler_qa_rw` + `SET ROLE` isolation tests.
- [ ] 3.2 Dispatch admission (`min(class_rung, capability_rung)`), per-class execution breakers, automatic demotion triggers (owner rejection, revert detection on `main`, regression generation, `await-ready` rollback recommendation), fleet-wide 2-class demotion cap, and backup-restore reset.
- [ ] 3.3 Idempotent track-record projection excluding `legacy_unverified` historical PRs, promotion suggestion minting, D13 step-up promotion endpoint with `rule_version` CAS, and honest QA dashboard summary/dossier doors.

## 4. Component [3] Steward Implementation Slices (Each Held Behind Its Own Owner Gate)

- [ ] 4.1 Revert steward (L3 capability): idempotent revert PR per regression-linked merge `X`, owner-attention on conflict (gated on owner approval after proposal-ready and publisher work).
- [ ] 4.2 Rollback steward (L5, `dev` only): separate identity outside `butlers-up`, `security.md` process-bound key amendment, `await-ready` `recommended` trigger, `source='rollback'` deployment row, kind/k3s integration test (gated on owner approval).
- [ ] 4.3 Merge steward (L4): separate GitHub identity, `MANIFESTO.md`/`RFC 0015` amendment, GitHub ruleset decision, fail-closed predicate verifier, contract test proving QA `transport.py` still refuses merge/queue (gated on owner approval).
- [ ] 4.4 Deploy steward (L6, `dev` only, last): readiness + active rollback-steward gate, dev canary under owner gate; production remains manual permanently (gated on owner approval).
