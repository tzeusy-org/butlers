# JARVIS pursuit, run 27: butler dev sandboxes (2026-11-29)

**Reader:** the owner deciding which sandbox moves to release. **Status:** held; nothing below is built.
**Epic:** `bu-tpc8ho`. **Release gate:** `bu-7mvzbq` (owner-held; closing it releases the fleet).
**Report:** https://claude.ai/artifact/6uRPJ95z2ev7qz6oeCp8Xf

## Direction

Let a live Claude session ask for "a sandboxed health butler" and get one in seconds. The sandbox
is a disposable, confined instance of the real roster butler, booted from the session's own
worktree on synthetic data. The session drives it, reads a short receipt of what the butler did,
and tears it down. Nothing it does can reach butlers-dev, a real person or the internet.

Most of the parts already exist. `DaemonBooter` (`src/butlers/testing/daemon.py`) runs the real
`ButlerDaemon.start()` with real modules, real FastMCP and the real Spawner. On the orca host it
boots a real roster butler in 6-14 s and serves 138-164 tools. But it only runs inside pytest, its
fake model never calls a tool, `notify()` errors instead of being captured, and nothing stops it
from reaching live data. Run 27 turns that test fixture into a product, in seven slices that each
ship alone, then extends it.

The north star is unchanged: [earned calm and absorbed mental labor](pursuit-ledger.md#north-star).
A sandbox serves it indirectly. It lets every change to a butler be shown working before it
reaches the owner's real staff.

## Scope and evidence

- Lens: the owner's question, "whatever a butler can do in dev, have that be a sandbox a live
  Claude session can spin up". Non-standard run: no dashboard tier board.
- Source baseline `e820e22ec`. Evidence is static and source-confirmed, plus probes on the orca
  host's native PG17: unix-socket clone in 80 ms, exact per-step row diff via logical decoding,
  107-byte socket-path limit, and roster boot timings. Neither butlers-dev nor any real account
  was touched.
- Seven read-only agents in three batches, never more than three in flight. Six lenses covered
  substrate, session interface, validation, isolation and trust, multi-butler and goal runtime,
  and the fleet dev loop. A seventh deep-designed v1 from the first five.
- They returned 44 candidate moves and 86 findings (10 critical). Fourteen moves are ranked here,
  three verified defects were filed outside the gate, and seven owner decisions were filed.
  Novelty was checked against the pursuit ledger, `openspec/` and Beads.
- Prior work it builds on: `bu-xn2ug7` (the `butlers-rehearsal` namespace), `bu-juscql` (replay
  evaluation), `bu-rvgzmf` (one test harness), `bu-n5e8l8` (scenario DbAssertions), run 25's QA
  epic `bu-ejow5p`. Each overlap is a note on the bead, not a new bead.
- Per-agent structured output stays in a gitignored local harvest file. The durable record is
  this dossier plus the structured `design` and `acceptance` fields of each bead.

## Filed outside the gate

Verified by the orchestrator against `main`, independent of the sandbox:

- **`bu-sufha1` (security, owner act, P1).** The live dev database namespace `postgres-dev` has
  no NetworkPolicy, and neither does `butlers-rehearsal`. Any pod in the rehearsal namespace,
  where the agent holds admin, can open a TCP connection to the live dev database; only Postgres
  auth stands in the way. Add an ingress policy on `postgres-dev` and default-deny in
  `butlers-rehearsal`. Agents cannot manage these namespaces.
- **`bu-8kz70h` (bug, P2).** A gated tool whose module failed startup aborts the whole butler
  boot (`src/butlers/config.py:649-657`). Relationship gates `calendar_respond`, so a revoked
  Google grant would stop relationship in live dev. It is also the first blocker for sandboxes.
- **`bu-e4wm0y` (bug, P3).** The Claude Code adapter reads `ANTHROPIC_API_KEY` from the process
  environment (`src/butlers/core/runtimes/claude_code.py:617-618`), contrary to the credential
  tier rules in `about/heart-and-soul/security.md`.

## Ranked moves

Moves 1-7 are sandbox v1 in build order; 8-14 extend it. Cost is comparative.

| Rank | Move | Cost | Bead |
|---|---|---|---|
| 1 | Sandbox Postgres cluster and durable templates | M | `bu-tpc8ho.1` |
| 2 | `butlers sandbox up/call/ls/down` with DB attestation | M | `bu-tpc8ho.2` |
| 3 | Network-namespace confinement and breakout probe | M | `bu-tpc8ho.3` |
| 4 | Zero-credential fidelity and the outbox | M | `bu-tpc8ho.4` |
| 5 | Scripted runtime, `drive` and receipts | M | `bu-tpc8ho.5` |
| 6 | Exact per-step DB diff | S | `bu-tpc8ho.6` |
| 7 | Sandbox MCP tools, skill and RFC 0040 | S | `bu-tpc8ho.7` |
| 8 | Receipts reviewers re-run | M | `bu-tpc8ho.8` |
| 9 | Sandbox clock | M | `bu-tpc8ho.9` |
| 10 | Constellations: Switchboard plus N butlers | M | `bu-tpc8ho.10` |
| 11 | Goal-mode constellations for the RFC 0038 gate | L | `bu-tpc8ho.11` |
| 12 | Real-model runs through a key-injecting relay | M | `bu-tpc8ho.12` |
| 13 | One scenario format for e2e and sandboxes | L | `bu-tpc8ho.13` |
| 14 | Kubernetes substrate | L | `bu-tpc8ho.14` |

1. **Sandbox Postgres cluster.** One user-owned PG17 cluster per host, unix socket only, with
   migration templates keyed by chain heads that survive across processes. A sandbox boot becomes
   an 80 ms clone, not 8-12 s of re-migration. It replaces the seven hand-copied conftest stubs
   and four private clusters the fleet lanes run today. Includes a reaper and a `PgEndpoint`
   seam in the test kit. Needs `bu-qcavvq`.

2. **`butlers sandbox up|call|ls|down`.** A pytest-free lift of `DaemonBooter` boots the real
   roster butler from the worktree and returns a JSON handle. Two traps close before anyone uses
   it. The daemon refuses any database without a sandbox attestation stamp bound to the cluster.
   The inner process gets an explicit env allowlist, so no inherited `DATABASE_URL`, API key or
   kubeconfig reaches it. Today's env fallback to `localhost:5432` with user and password
   `butlers` (`src/butlers/db.py:315-326`) cannot fire.

3. **Confinement.** Each sandbox runs under bubblewrap in its own network namespace and is
   reachable only over a unix socket. Twelve roster `butler.toml` files dial `localhost:41100`,
   the same port the debug skill port-forwards from live butlers-up. About 70 code paths open
   their own HTTP clients. Configuration alone cannot cover that; a namespace makes it
   unreachable. The handle is returned only after an in-namespace probe shows refusals for
   `:41100`, `:5432`, host loopback and a public IP. Needs `bu-be06kh`.

4. **Zero-credential fidelity and the outbox.** A central fakes registry labels every module
   native, fake, journal or disabled, with a reason. All 13 roster butlers boot with no real
   credential. An outbox Switchboard takes every `notify`/`route`, and an SMTP sink takes email,
   into an inspectable journal. Seeded people use reserved identifiers only. The credential store
   refuses anything not minted for this sandbox. After `bu-8kz70h`.

5. **Scripted runtime, `drive` and receipts.** The stand-in model executes a scripted plan through
   the spawner-issued MCP endpoint (`src/butlers/core/spawner.py:2650-2671`). That exercises
   approval gates, tool-call capture and the outbox at zero model spend. `drive trigger|tick|schedule`
   records numbered steps. `report` returns an 8 KB, cursor-paged receipt of sessions, tool
   calls, approvals, outbox entries and warnings.

6. **Exact DB diff.** A logical-decoding slot per sandbox gives each step's exact inserts,
   updates and deletes, schema-qualified, with no hand-written SQL. It also emits DbAssertion
   skeletons for e2e scenarios.

7. **Sandbox tools in the session.** `claude mcp add butlers-sandbox -- butlers sandbox serve`
   exposes `sandbox_up/call/drive/report/down/list`. Closing the session tears down every sandbox
   it started. A `butler-sandbox` subskill teaches the hard rules: synthetic only, never
   butlers-dev, confined by default. It gives subagents a one-line brief: "validate X in a
   sandboxed health butler and return the receipt". RFC 0040 and an `openspec` butler-sandbox
   capability set the trust boundary. Needs `bu-ez5205`.

8. **Receipts reviewers re-run.** Declarative probes live under `roster/<butler>/probes/`.
   A probe writes a receipt with the head SHA and a `## sandbox-gate exit=N` terminator using
   `pytest_gate` semantics, and `replay` re-checks it at the reviewer's head. A `Sandbox-Receipt:`
   PR block, a lane step and a reviewer step complete it. Only the zero-credential boot census
   joins required CI. Needs `bu-rsuhk1`.

9. **Sandbox clock.** `tick(now=)` plus a due-row shift lets a session "advance 3 days and tick"
   to test briefings, reminders and approval expiry without waiting. A global fake clock is
   infeasible: there are about 1,200 wall-clock reads in `src/butlers`.

10. **Constellations.** Switchboard plus N roster butlers on one clone, with real inter-butler
    MCP. Notify travels Switchboard to Messenger to the outbox. The manifest is a strict
    superset of `sandbox.toml`.

11. **Goal-mode constellations for the RFC 0038 gate.** No code assembles the RFC 0038 control
    plane, even in tests, and the cutover gate needs 158 scenarios with failing-before evidence.
    One `build_control_plane` factory, a gate-scenario trace script and a library of scripted
    attacker leads run on constellations. `bu-fd3le7`, `bu-dj4jql` and `bu-jnhxc5` consume them.
    Needs `bu-1jhs5p`.

12. **Real-model runs.** `--runtime live` requires a budget. The model call goes through a
    host-side relay that injects a dedicated sandbox key, and a host daily cap applies. The relay
    is shared with the QA investigator's model route (`bu-ejow5p.11`), so it is built once.
    Needs `bu-4frraa`.

13. **One scenario format.** The e2e runner and the sandbox converge on one SandboxScenario.
    The same scenario runs deterministically in CI, with a real model in rehearsal, and from a
    session. Export refuses non-synthetic provenance. This subsumes `bu-n5e8l8` and retires the
    e2e harness's routing dimension, which runs on frozen code. Needs `bu-1jhs5p`.

14. **Kubernetes substrate.** The same manifest renders as a pod with a Postgres sidecar, a
    lease, a janitor and default-deny egress. That serves hosts with no native Postgres and gate
    cases that need real NetworkPolicy. Its render-only first slice is also the "no outbound
    credentials" proof `bu-xn2ug7` asks for. Needs `bu-9mrdoc` and `bu-sufha1`.

## Owner decisions

Each is a tze-assigned bead; closing the gate does not answer them.

| Bead | Question | Recommended | Blocks |
|---|---|---|---|
| `bu-ez5205` | Own RFC 0040 plus an openspec capability, or a spec only? | RFC 0040 + spec + security.md subsection | 7 |
| `bu-qcavvq` | May tests and sandboxes use an external native Postgres instead of testcontainers-only? | Yes; CI keeps testcontainers | 1 |
| `bu-be06kh` | Always confine local sandboxes in a network namespace? | Always, with a labelled `--unconfined` for scripted runs | 3 |
| `bu-4frraa` | Real-model runs: where, which key, may lanes use them? | Relay + dedicated key + low daily cap; lanes only on `needs-live-model` beads | 12 |
| `bu-rsuhk1` | Which sandbox checks join required CI? | Only the zero-credential boot census | 8 |
| `bu-1jhs5p` | Legacy classify-and-route as a test-only constellation mode; retire the real-LLM e2e harness? | Yes to both, deleted at the switch | 11, 13 |
| `bu-9mrdoc` | Where may Kubernetes sandboxes run? | Defer; later a separate namespace with a quota | 14 |

## Dropped or deferred

- **EMBODY** (the session becomes the butler's model turn). Deferred: RFC 0038 freezes
  per-butler session spawning (`about/legends-and-lore/rfcs/0038-goal-runtime-and-capability-authorization.md:1589-1591`),
  so it would invest in a mode the switch deletes. Scripted plans cover "pretend the model called
  X". It returns as "act as the session host for one goal" after the switch.
- **Seeding from butlers-dev data**, even scrubbed: rejected (public repo, real owner data).
  Real requests enter only through the owner-curated `bu-xn2ug7` replay set.
- **Sandboxes in the live dev dashboard:** rejected; that dashboard shows real owner data.
- **docker compose as a substrate:** the orca host has no Docker socket.
- **Cassettes, a Telegram base-URL seam and a contacts fake:** v1 disables those modules with a
  stated reason.
- **The control-plane assembly factory** is folded into move 11, not ranked alone, because
  `bu-jnhxc5` and `bu-dhloi1.255` own the production wiring.
- **Dropping the agent's `get secrets` and port-forward rights in `postgres-dev`:** noted on
  `bu-sufha1` for the owner.

## Release

Closing `bu-7mvzbq` releases all fourteen children to the fleet, subject to their dependency
edges and the decision beads above. Releasing a subset means closing the rest first.
`bu-sufha1`, `bu-8kz70h` and `bu-e4wm0y` are outside the gate: the first is an owner act, and the
two bugs are dispatchable now.
