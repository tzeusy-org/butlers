---
name: butler-relentless-jarvis-pursuit
description: >
  Recurring generative audit pursuing a world-class JARVIS-like system across the Butlers
  ecosystem: per-page /th-design UX audits plus ecosystem ideation lenses (new connectors,
  inference/model-routing flow, knowledge-graph growth, cross-butler interaction,
  proactivity), grounded in heart-and-soul; backward compatibility waived. Outputs a dated
  dossier under docs/redesigns/, an artifact report, and a gated beads epic. Also carries
  the QC counterpart as a subskill (subskills/ui-maturity-audit) verifying surfaces are real
  and wired, not skins over stubs. Triggers: "run the JARVIS pursuit", "deep-dive audit of
  the frontend ecosystem and UX", "generate new feature ideas for the butler ecosystem",
  "QC the dashboard", "is this flow actually wired", "is the X page real or just a skin",
  "did the redesign actually ship the behaviour". Not for spec-vs-code drift bead-filing
  (reconcile-spec-to-project) or single-component visual critique (impeccable).
metadata:
  owner: tze
  authors:
    - tze
    - Claude Fable 5
    - OpenAI Codex
  status: active
  last_reviewed: "2026-10-23"
compatibility: >
  Needs repo-root access, bd (beads) against the shared Dolt server, and the Workflow tool
  for the fan-out. The dev stack being up is optional (auditors work statically; live
  verification is a bonus).
---

# Butler Relentless JARVIS Pursuit

A **recurring, generative** audit. The goal is not to verify correctness (that is
the `ui-maturity-audit` subskill) but to relentlessly close the gap between what Butlers is today
and a truly world-class JARVIS-like system: the operator console for a sovereign, one-person
AI household staff. Each run produces *new* redesign moves and *new* ecosystem extensions —
never a re-filing of what a prior run already found.

Invoking this skill is the owner's explicit opt-in to multi-agent orchestration: run the
fan-out phases with the **Workflow tool**.

**Standing emphasis (owner, 2026-09-02): feature exploration first.** Successive runs were
converging on UX-polish findings; the owner wants the generative center of gravity on *new
capability* — what the system could newly perceive, do, or say for the owner — with UX audit
as the supporting half, not the headline. Concretely: Phase 2 (ecosystem lenses) is the
primary fan-out and gets the larger share of agent-hours; Phase 1 groups surfaces more
coarsely; the ranked move list leads with feature/ecosystem moves (see Phase 3).

**Precedent:** the 2026-07-03 run (`docs/redesigns/2026-07-03-jarvis-audit.md`,
epic `bu-86c4c`, 28 subagents). Its historical structured output remains available through
the dossier's pinned Git-history pointer. Reuse the dossier shape and dedup findings,
with the current output policy below.

## Reasoning Architecture

Ground reasoning-topology ideas in `about/heart-and-soul/architecture.md` and
RFC 0038: one whole-goal lead, optional focused children at depth one, durable
domain responsibilities, and grants derived from goal origin. Judge moves by
whole-goal outcomes and useful proactive care, not by adding reasoning agents
per domain. Do not propose features on the frozen classify-and-route path.

## Routing: pursuit vs. QC

Two modes live under this skill. Load **one** body per task:

| Ask | Mode | Load |
|---|---|---|
| Generate new redesign moves / feature ideas; "run the JARVIS pursuit"; deep-dive audit toward the ideal | **Pursuit** (generative) | the rest of this file |
| "Is this flow actually wired", "QC the dashboard", "is the page real or a skin", "did the redesign ship the behaviour" | **QC** (verification) | [subskills/ui-maturity-audit/SKILL.md](subskills/ui-maturity-audit/SKILL.md) |

The modes feed each other. A pursuit run that follows a released pursuit epic should start
with a scoped QC pass over the surfaces the fleet shipped (did the moves actually land as
designed?) — its `live-confirmed / source-confirmed / inferred` verdicts become part of the
Phase 0 baseline, and tier-board *movement* is only claimed for surfaces QC confirmed. In the
other direction, the QC subskill's [failure taxonomy](subskills/ui-maturity-audit/references/failure-taxonomy.md)
is a standing input to the Phase 1 auditor prompts (the "systemic sins" list), and NEW failure
shapes a pursuit run discovers get appended there (its maintenance contract).

## Phase 0 — Ground and scope (inline, before any fan-out)

1. **Load doctrine** (these define "world-class" for this repo — every subagent prompt must
   cite them):
   - `about/heart-and-soul/vision.md` — what the system is for; the success criterion.
   - `about/heart-and-soul/design-language.md` and the normative spec
     `openspec/specs/dashboard-design-language/spec.md` (Dispatch language; `frontend/src/index.css`
     is normative for values).
   - `docs/frontend/purpose-and-single-pane.md` — the single-pane / detect→diagnose→act doctrine.
   - Butler manifestos (`roster/*/MANIFESTO.md`) for the ecosystem lenses.
2. **Build the page inventory** from `frontend/src/router-config.tsx` — the route table is the
   source of truth, NOT a directory listing of `frontend/src/pages/`. Under the standing
   feature-first emphasis, group routes into *coarse* surfaces (~10–14 UX agents, e.g. all of
   settings+secrets+permissions = one surface) so the freed agent-hours go to Phase 2 lenses.
3. **Build the "already known" ledger** — the dedup input injected into EVERY subagent prompt:
   - Prior pursuit dossiers: `ls docs/redesigns/*-pursuit.md docs/redesigns/*-audit.md` and read their move lists + tier boards.
   - Open work: `bd list --json` filtered to open/in-progress design and feature beads; note
     epics still executing (e.g. children of prior pursuit epics).
   - Recently merged redesign PRs on the audited surfaces (`git log --oneline -50`).
   Summarize into a compact bullet list: "known and in-flight — do not re-report".
4. **Snapshot the tier-board baseline** from the most recent prior dossier so the new run can
   report movement (weak→functional, functional→solid, …).

## Phase 1 — UX pursuit fan-out (Workflow)

One subagent per page surface plus four cross-cutting sweeps (shell/discoverability, visual
language, interaction speed, accessibility). Prompt templates and the structured-output JSON
schema live in [references/dispatch-prompts.md](references/dispatch-prompts.md). Non-negotiables
baked into every prompt:

- Hold the surface to the **/th-design bar** (each agent loads
  `/home/tze/.claude/skills/th-design/SKILL.md` and the one subskill relevant to its lens).
- Judge against the **north star** (quote it from the prior dossier's "North star" section, or
  re-derive from vision.md) — earned calm, no fabricated data, unbroken drill-down spine,
  keyboard-first, one visual language.
- **Backward compatibility is waived.** Propose the ideal design; redesigns and removals are
  in scope.
- Every finding cites evidence as `file:line`. Every surface gets a verdict tier:
  `world-class | solid | functional | weak | broken`, a "JARVIS gap" paragraph, and a ranked
  move list.
- The "already known" ledger is included verbatim; findings that duplicate it must be dropped
  by the agent, not the synthesizer.

## Phase 2 — Ecosystem pursuit fan-out (Workflow, runs concurrently with Phase 1)

**This is the primary fan-out** under the standing feature-first emphasis: run every standing
lens *plus* 2–4 rotating lenses per run, and give the deepest lenses two agents (one
breadth-ideation, one that takes the prior run's single best unbuilt idea and designs it to
integration-point depth). Rotating-lens candidates: voice & ambient interfaces, household
automation/IoT, finance & commerce, health & wellbeing, travel & logistics, media & content,
agent self-improvement (butlers proposing their own tooling), owner-absent operation
(delegation, trust boundaries, spend autonomy). Pick rotations that no prior run has mined —
the dossier history is the record. One ideation agent per lens. Standing lenses (add/remove
per run as the owner directs):

| Lens | Ground in | Pursuit question |
|---|---|---|
| New connectors | `adding-connectors-and-modules` skill, existing account registry, roster manifestos | Which external services would most expand what butlers can perceive/do for the owner? |
| Inference flow | `src/butlers/core/model_routing.py`, `public.model_catalog`, spawner + session lifecycle | Where does the trigger→spawn→act loop waste latency, money, or capability? Smarter tiering, caching, session reuse, streaming? |
| Knowledge graph | `docs/modules/memory.md`, memory module, `relationship.entity_facts` vs `relationship.facts` split | How does the graph grow scalably and stay trustworthy — promotion, decay, provenance, cross-butler reads? |
| Cross-butler interaction | Switchboard, MCP-only doctrine (`about/heart-and-soul/architecture.md`) | What would butlers accomplish by genuinely collaborating that none can alone? |
| Proactivity & triggers | Scheduler, calendar events, connector ingestion, notification flow | Where should the system act or surface things before being asked — without becoming noisy? |

Each lens agent must return **concrete, integration-point-named proposals** (which module, which
schema, which spec would change), scored for owner-value vs. build-cost, deduped against the
known ledger, and manifesto-aligned (a proposal that fits no butler's manifesto must say which
new butler or manifesto amendment it implies).

## Phase 3 — Synthesis (single agent, barrier after Phases 1–2)

Synthesis is the strategic core of the run, so keep it on the **`fable` orchestrator** — do it
inline (preferred: the orchestrator already holds the run's context and doctrine), or spawn one
`fable`/`opus`-`high` agent if you want a clean context window. Either way, read its inputs from the
durable **harvest file**, not from live agent returns, so synthesis works even if the resume chain
or session context was lost (see Execution discipline §3).

- Dedupe across agents and against the known ledger once more.
- Produce: tier board (with movement vs. baseline), systemic themes (cross-page defects with
  exemplars), and a single ranked move list (~10–15 moves). Under the standing feature-first
  emphasis, aim for roughly **60%+ ecosystem/feature moves**, and let a genuinely new
  capability outrank a UX repair of similar owner-value — but never demote a
  trust/correctness defect (fabricated data, failure impersonating health) below a feature;
  those still lead. Each move: what, why (doctrine citation), evidence, rough slice plan.
- **Synthesize each move as a fileable bead, not a headline.** A move is only done when it
  carries the Dispatch Readiness Packet fields (normative shape:
  `~/.dotfiles/ai-bootstrap/skills/personal/th-projects/references/work-allocation.md`
  § Dispatch Readiness Packet), derived from the lens/auditor proposals' named integration
  points: outcome + non-goals · governing intent (doctrine or `openspec/` citation) ·
  surface map (modules, interfaces, trust boundaries, schemas, callers) · behavior matrix
  (happy path plus failure, concurrency, idempotence, rollback — omit an axis only when
  demonstrably irrelevant) · documentation impact (or an explicit "none, because …") ·
  verification (named behavior-executing checks at the real seam). Keep each field to a line
  or two; a move you cannot fill these in for is under-synthesized, not ready to rank.

## Phase 4 — Deliverables

1. **Durable dossier (size-capped)** — land only
   `docs/redesigns/YYYY-MM-DD-jarvis-pursuit.md` via the worktree + PR flow.
   - The md stays under **25 KB**: north star, tier board + movement, themes, and at most
     **15 ranked moves**, one short paragraph each. Per-move detail and structured observations
     belong in the bead's `design`, `acceptance_criteria` and evidence notes, not the md.
   - **No tracked dossier data JSON**, including the newest run. Keep per-agent structured
     output in the gitignored harvest and state files (Execution discipline §3), preserving
     their schemas and atomic resume writes. These local files are not durable reader links.
   - The dossier records bead IDs and the artifact report URL or identifier. If the report
     publishes a structured attachment, name its stable reference and access pattern; keep it
     under **500 KB**, with structured observations only, no transcripts, prompts or raw tool
     output. If artifact publication is unavailable, say so; the Markdown dossier and complete
     Beads fields remain the durable deliverables. Do not pretend a local harvest is published.
   - Preserve existing historical JSON evidence citations as `git show <sha>:<path>` pointers
     to commits that actually contain the files. Do not commit new JSON to manufacture an
     archive pointer. See the [dossier policy](../../../../../docs/redesigns/README.md#pursuit--audit-dossiers).
   - **Retention of md bodies:** a dated dossier body that nothing cites (recount at the PR base:
     `git grep -l -F <basename> -- . ':!docs/redesigns/README.md' ':!docs/redesigns/pursuit-ledger.md'
     ':!<file>'`) and that is older than the three newest runs leaves the tree once its Dropped
     section is folded into `about/legends-and-lore/ideas-ledger.md`. Repoint its README and
     pursuit-ledger rows to `git show <sha>:docs/redesigns/<file>`; open and blocked beads that
     cite the body count as citers to name in the PR body. A body that backs a live program
     (an active held graph or an active openspec change, such as the 2026-10-14 QA remediation
     run) stays even with zero citers until that program closes.
2. **Index-append (same commit as the Markdown dossier)** — append one row for the new run to the
   "Pursuit / audit dossiers" table in `docs/redesigns/README.md` (newest run first, numbered
   sequentially from the prior top row): `| N (YYYY-MM-DD) | [YYYY-MM-DD-jarvis-pursuit.md](YYYY-MM-DD-jarvis-pursuit.md) |`,
   with a trailing `— <lens>` note only for a non-standard-lens run (cf. the 2026-09-02
   dashboard-chat and 2026-07-28 talk-to-butlers rows). Do this for every dated dossier
   this skill writes, so the index cannot rot again.
3. **Artifact report** for the owner (load `artifact-design` skill first) — the readable
   version of the dossier.
4. **Gated beads epic** — see protocol below; every child ships packet-complete (structured
   `design` + `acceptance_criteria`) or the fleet will skip it after release.
5. **Memory** — write/update a `reference` memory with the artifact URL, dossier path, epic id,
   and gate id, linking `[[reference-jarvis-frontend-audit-2026-07]]` and successors.

## Bead-filing protocol (CRITICAL — fleet-trigger hazard)

Creating READY beads in this repo auto-starts the autonomous fleet within minutes. A pursuit
run is *planning*, not execution. Always:

1. Create a `[HOLD]` gate bead first, **assigned to the owner**.
2. Create the epic + one child per move; make every child depend on the gate so all are
   blocked. bd rejects a task blocking an epic ("epics can only block other epics") — so also
   **assign the epic itself to the owner** to keep it off `bd ready`.
3. Every bead description cites source evidence and the Markdown dossier, pinned to its commit
   once committed (`git show <sha>:docs/redesigns/<file>.md`), plus the relevant published artifact
   reference when available. Keep historical JSON citations pinned to their existing commits;
   no new bead depends on a dossier data JSON being tracked or on a local harvest path.
4. **Every child is created with a full Dispatch Readiness Packet in its structured fields** —
   `bd create --design "…" --acceptance "…"` (or `bd update <id> --design/--acceptance` after
   the fact). Normative shape:
   `~/.dotfiles/ai-bootstrap/skills/personal/th-projects/references/work-allocation.md`
   § Dispatch Readiness Packet. `--design` carries outcome + non-goals, governing intent
   (doctrine/spec citation), surface map, behavior matrix, and documentation impact;
   `--acceptance` carries named behavior-executing checks at the real seam (plus any
   source-scan/completeness gate). **Prose in `description` does not count** — the fleet reads
   the structured fields. The Markdown dossier and published artifact are evidence *pointers*,
   never a substitute for these fields; a worker must not have to open the dossier to learn what to build.
   *Why:* the coordinator's dispatch-readiness gate
   (`~/.dotfiles/ai-bootstrap/skills/personal/beads-orchestration/subskills/beads-coordinator/references/coordinator-loop.md`
   § Dispatch readiness gate) silently skips any bead with a blank structured
   `acceptance_criteria` — runs 09 (epic `bu-7exe4`, 2026-09-01) and 10 (epic `bu-0ynlk`,
   2026-09-02) filed 30 packet-less children, the owner released both gates, and the fleet
   executed none of them.
5. **Pre-release lint gate.** Before handing the gate to the owner, run `bd lint <id>` on every
   child and require **zero warnings** — a child that warns is not releasable, fix it with
   `bd update` and re-lint. (`bd create --validate` is the per-create form; use it while filing
   and keep the sweep as the backstop.) Report the lint result in the final message.
6. Bulk creation: `bd create` Dolt-commits per write (~7s, serialized) — use
   `--dolt-auto-commit batch` and one `bd dolt commit` at the end. **Never** use
   `bd create --graph` (its `--dry-run` actually creates beads and drops deps); add edges with
   `bd dep add`.
7. Release is the owner's move: closing the gate bead un-blocks the children and the fleet
   executes. Say this explicitly in the final report.

## Execution discipline (throttle · model routing · checkpoint · resume)

This skill's fan-out **must not spike the owner's usage window.** A run that violates any of the
four rules below is a defect, not a style choice — this is the `/th-engineering` bar applied to
the orchestration script itself: deterministic ordering, idempotent resume, fail-safe writes, no
silent caps. Prefer a boring, resumable script over a clever one.

### 1. Throttle — never more than 3 agents in flight at once

The **only** sanctioned launch path is staggered hourly batches. There is no "all-at-once" mode;
do not offer or build one even under a `+Nk` budget (a larger budget buys *depth over hours*,
never concurrency).

- Order all fan-out `agent()` thunks deterministically, split them into batches of **2–3** via a
  `BATCH_SIZES` array and an `args.batch` cumulative counter. Run batches `0..args.batch-1`
  **sequentially**, each as a single `await parallel(slice)` where **`slice.length <= 3`**.
- **Never pass the full agent array to one `parallel()`/`pipeline()` call** — that hands Workflow
  its default up-to-16-way concurrency and is exactly the mistake that spiked the owner 5%→80% in
  ~15 min on run 06. Batch, always.
- Guard it in code before the first launch: `if (Math.max(...BATCH_SIZES) > 3) throw ...`, and
  `log()` the batch plan so the cap is auditable from the run output.
- One batch per hourly `ScheduleWakeup(3600)` tick: launch batch 1, then re-invoke with
  `{scriptPath, resumeFromRunId: <previous run id>, args: {batch: N+1}}` each tick — prior batches
  hit the resume cache so only the newest 2–3 agents run live. Run synthesis only after the final
  batch. **Workflow-completion notifications are informational only** — never launch the next
  batch early on one; the wakeup drives the cadence. Full ~26-agent run ≈ 12–16h wall clock.

### 2. Dynamic model routing by task complexity

Tier each agent to the actual difficulty of its task — don't blanket the fan-out on one model in
either direction. Assign via `agent(prompt, {model, effort})`:

| Role | `model` | `effort` | Why |
|---|---|---|---|
| **Orchestrator** (this session) — Phase 0 grounding, surface/flow clustering, batch planning, Phase 3 synthesis + dossier authorship | **`fable`** | — | The strategic brain of the run: every high-order judgment (what to audit, how to cluster, what the findings *mean*) stays here. Leverage its intelligence deliberately. |
| Planning-heavy fan-out — the 4 cross-cutting sweepers and the ecosystem lens ideators (they reason across the whole system and must name real integration points) | `opus` | `high` | Genuinely complex cross-system planning; `sonnet` under-powers it |
| Per-page UX auditors — one scoped surface each (the ~20-agent bulk) | `sonnet` | `medium` | Scoped design critique against a known bar; capable here, far cheaper than opus |
| Mechanical passes — surface scoping, QC wiring checks, dedup-vs-ledger extraction | `haiku` | `low` | Pattern-matching and extraction, not judgement |

The lever is *targeting*, not blanket-cheapening. The ~20 single-surface audits (the real bulk) go
to `sonnet`; anything doing cross-system planning or ideation stays on `opus`/`high`; and the run's
strategic judgment — orchestration and synthesis — stays on the `fable` orchestrator. **When
genuinely unsure which tier a task needs, round _up_, not down** — a weak plan costs more than the
model that would have made a good one.

### 3. Checkpoint every agent to disk — a kill loses at most one agent

Never let harvested findings live only in conversation context or an unfinished Workflow run.

- After **each batch** completes (2–3 agents), harvest their structured outputs from the run's
  transcript dir — `journal.jsonl` records each `agent()` return value; `agent-<id>.jsonl` files
  are the fallback — and **append** them to a durable harvest file
  (`docs/redesigns/<date>-jarvis-pursuit-harvest.json`, gitignored and never committed, or the
  scratchpad state dir), keyed by
  agent label.
- Write **atomically**: write to a temp path in the same dir and `rename()` over the target, so a
  crash mid-write never leaves a torn/half-JSON file.
- Maintain a small state file `{last_batch, last_run_id, harvest_path, batch_plan, models}` next
  to it, updated after every batch. The harvest file **plus** the state file must together be
  sufficient to resume **or** hand-synthesize the run from a cold start. Phase 3 reads its inputs
  from the harvest file, not from live agent returns — so the dossier can be rebuilt from disk
  even if the resume chain or the session context is lost.

### 4. Cadence, scale, and resume hygiene

- Default scale (feature-first): ~10–14 page-surface + 4 cross-cutting + ~8–10 lens (standing
  + rotating + deep-design doubles) + 1 synthesis, delivered as 2–3-wide hourly batches. Honor
  any `+Nk` budget as **depth**, never concurrency.
- Keep the state file current so wakeups survive context summarization.
- On a re-run soon after a prior release, expect fewer NEW findings — that is success, not
  failure. Report tier movement prominently; do not pad the move list to hit a count.
- If the fleet is mid-execution on a prior pursuit epic, prefer auditing surfaces it has already
  landed (to measure) and lenses it is not touching (to ideate); note the overlap in the report
  instead of filing colliding beads.
- **Precedent / cautionary tale:** run 06 (2026-07-22) launched ~10 concurrent agents at once and
  took the owner from 5%→80% usage in ~15 minutes; it was killed mid-flight and resumed as
  `[3,2,2,2,2,2,2,2,2,2,2,2]` hourly batches. The four rules above exist to make that first
  mistake structurally unrepresentable.
