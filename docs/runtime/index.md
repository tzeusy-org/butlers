# Runtime

> **Scope:** How the system behaves when running — processes, scheduling, sessions, tool execution.
> **Belongs here:** Spawner flow, scheduler execution, session lifecycle, model routing, tool call capture.
> **Does NOT belong here:** Static architecture (see [Architecture](../architecture/index.md)), initial setup, testing.

- [Spawner](spawner.md) — LLM CLI spawner: lock, config gen, SDK invoke, parse
- [Scheduler Execution](scheduler-execution.md) — tick loop, cron dispatch, staggering
- [Session Lifecycle](session-lifecycle.md) — session creation, logging, completion
- [Model Routing](model-routing.md) — model catalog, selection, complexity classification
- [Goal Runner](goal-runner.md) — RFC 0038 goal invocations: goal tools, delegation, budgets, Stop, recovery
- [Tool Call Capture](tool-call-capture.md) — tool call interception and analysis
- [Signed Confirms](signed-confirms.md) — authenticated informational choices, custody and recovery
- [QA Dispatch Persistence](qa-dispatch.md) — how the QA dispatch infrastructure-condition gate persists its decision
- [Capability Health](capability-health.md) — RFC 0038 S6 per-dependency health reducer, publisher and reader
- [Implementation Notes](implementation-notes.md) — session routing binding, approval authority, runtime-attention reissue, QA suppression
