## Why

QA autonomy is currently a global binary switch backed by a cause-blind circuit breaker: a single
structural capability gap or one bad patch halts every unrelated failure class, while successful
merges carry no non-agent recovery proof and cannot earn graduated trust. Repository doctrine
forbids self-granted authority (`vision.md`) and auto-minted standing rules (`RFC 0021`), yet
explicitly calls for progressive autonomy earned through verifiable evidence.

On 2026-11-22 the owner released gate `bu-l34qcx` adopting the Run 25 Move 15 (`bu-ejow5p.15`)
direction:

- Per-failure-class durable rung state in QA-owned standing-rule tables under RFC 0015, with
  automatic deterministic demotion and owner-only D13 step-up promotion.
- Trusted non-agent promotion evidence: a human-authored `self-healing` red-then-green CI job,
  deterministic blast-radius and permanent hard-stop classification at export sealing, deployed
  recovery verification, and a 7-day post-merge regression/revert watch.
- A **draft** RFC 0015 amendment (`RFC 0040`) and OpenSpec contract for separate restorative-first
  steward actors (L4 to L6) outside QA and `butlers-up`, keeping production deployments manual
  permanently.

## What changes

- Adds the `qa-autonomy-stewards` capability specification covering:
  - Component [1]: per-failure-class trust ladder (`L0`..`L6`), deterministic class keys with
    permanent `L2` cap for `unknown`/`<unknown>` exception types, permanent doctrine hard-stop
    exclusions, automatic deterministic demotion, per-class execution breakers, owner D13 step-up
    promotion with version CAS and replay idempotence, backup-restore reset, and role-fenced
    persistence.
  - Component [2]: human-authored label-gated red-then-green CI verification (`qa-red-green` folded
    into `alls-green`), deterministic blast-radius tiers, 7-day post-merge regression/revert watch,
    and idempotent track-record projection excluding the 164 historical `legacy_unverified` QA PRs.
  - Component [3] (`v1-reserved`, DRAFT / NOT YET ADOPTED): separate restorative-first steward
    actors outside QA (Revert steward -> Rollback steward [dev only] -> Merge steward -> Deploy
    steward [dev only]), permanent refusal of merge/queue in QA's publisher transport, owner kill
    switch, and permanent manual production deployments.
- Companion RFC draft: `about/legends-and-lore/rfcs/0040-qa-autonomy-stewards.md`.

## Not decided here

- No steward rung above `L3` (`L4`, `L5`, `L6`) is adopted, enabled, or implemented by this change.
- Each steward implementation slice (Revert, Rollback, Merge, Deploy), any `security.md`
  process-bound deployment control key exception for `dev`, any `MANIFESTO.md` / `RFC 0015`
  no-merge amendment, and any GitHub ruleset `bypass_actors` change remains held behind its own
  explicit owner approval gate.
- Production deployments stay manual permanently.

Tracking: `bu-ejow5p.15`. Companion implementation PRs: PR #6304 (`00007e2048`, merged) for the
pure classifier, sealed-export classification, and `qa-red-green` CI job; durable DB/dispatch/API
slices follow separately. Spec and RFC wording lands in a PR marked `(needs owner approval)`.
