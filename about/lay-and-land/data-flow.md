# Data Flow

> **Status:** The classify-and-route ingestion path described here is frozen to fixes and is removed at the hard cutover to the goal runtime ([RFC 0038](../legends-and-lore/rfcs/0038-goal-runtime-and-capability-authorization.md)); until then this page describes the current behavior.

Primary data paths through the Butlers system, with trust boundaries and
validation points marked.

This page is a snapshot, not a contract. Each flow names its source module or
its authoritative spec; when they disagree with this page, they win.

---

## 1. Ingestion Flow (External Event to Butler Session)

This is the primary path for all externally-originated messages.

```mermaid
sequenceDiagram
    participant Ext as External Source
    participant Con as Connector
    participant SW as Switchboard
    participant Triage as Triage Pipeline
    participant LLM as LLM Classifier
    participant Target as Target Butler
    participant Spawner as Spawner
    participant CLI as LLM CLI Session

    Ext->>Con: Raw event (API-specific format)
    Note over Con: Normalize to ingest.v1 envelope
    Note over Con: Discretion filter (FORWARD/IGNORE)
    Con->>SW: MCP call: ingest(envelope)
    Note over SW: Pydantic validation (contracts.py)

    SW->>SW: Durable buffer insert (hot path)
    Note over SW: Trust boundary: identity resolution

    SW->>Triage: Thread affinity check
    Triage-->>SW: thread_id (existing or new)

    SW->>LLM: classify(message, butler_capabilities)
    LLM-->>SW: target_butler + confidence

    Note over SW: Build route.v1 envelope
    SW->>Target: MCP call: route.execute(envelope)

    Note over Target: route_inbox INSERT (accepted)
    Target-->>SW: {status: accepted}

    Target->>Target: Background: mark processing
    Target->>Spawner: trigger(prompt, context)
    Spawner->>Spawner: Acquire semaphore (per-butler + global)
    Spawner->>Spawner: Resolve model (catalog + overrides)
    Note over Spawner: Generate ephemeral MCP config
    Note over Spawner: Inject TRACEPARENT
    Spawner->>CLI: Invoke LLM CLI
    CLI->>Target: MCP tool calls
    CLI-->>Spawner: Session result (tokens, cost, tool_calls)
    Note over Target: route_inbox mark processed
    Note over Target: Session log INSERT
```

### Validation and trust boundaries

1. **Connector -> Switchboard**: The `ingest.v1` Pydantic model validates
   schema version, source channel, source provider, sender identity, and
   timestamp format. Invalid envelopes are rejected.

2. **Switchboard identity resolution**: Before routing, the Switchboard
   resolves the sender's channel identifier (e.g., telegram_chat_id) through
   `relationship.entity_facts` to a `public.entities` row and injects identity
   context (entity_id, roles). Owner messages get elevated trust.

3. **Switchboard -> Target Butler**: The `route.v1` envelope is validated by
   Pydantic models. The target butler checks `trusted_route_callers` to ensure
   only the Switchboard can submit routes.

4. **LLM session boundary**: The spawned LLM CLI receives a locked-down MCP
   config pointing exclusively at its own butler's MCP server. It cannot reach
   other butlers or infrastructure directly.

---

## 2. Scheduled Task Flow

Butlers execute scheduled tasks independently of external events.

```mermaid
sequenceDiagram
    participant Loop as Scheduler Loop
    participant DB as Schedule DB
    participant Spawner as Spawner
    participant CLI as LLM CLI Session
    participant Butler as Butler MCP

    Loop->>DB: tick(): query due tasks
    DB-->>Loop: Due task list (cron match)

    alt dispatch_mode = "prompt"
        Loop->>Spawner: trigger(prompt=task.prompt)
        Spawner->>CLI: Invoke LLM CLI
        CLI->>Butler: MCP tool calls
        CLI-->>Spawner: Session result
    else dispatch_mode = "job"
        Loop->>Loop: Execute job function directly
        opt Job algorithm requires an LLM (memory consolidation)
            Loop->>Spawner: trigger via live daemon Spawner
            Spawner->>CLI: Invoke catalog-selected LLM CLI
            CLI-->>Spawner: Structured result
        end
    end

    Note over Loop: Sleep tick_interval_seconds
    Note over Loop: Repeat
```

The scheduler loop runs as an asyncio task within each butler daemon. The
default tick interval is 60 seconds. Schedule definitions in `butler.toml` are
synced to the database on startup.

Job-mode tasks (`dispatch_mode = "job"`) execute Python functions directly;
the scheduler does not automatically turn their payload into an LLM prompt.
Most jobs, including `memory_episode_cleanup` and `eligibility_sweep`, are
zero-LLM. `memory_consolidation` is the explicit exception: its deterministic
Python handler claims and groups episodes, then uses the daemon's live Spawner
once per non-empty `(tenant_id, butler)` group so model selection and timeouts
remain governed by the model catalog. A core-owned memory runtime hook resolves
the started module's pool and configured embedding engine at dispatch time;
this keeps private memory schemas such as `chronicler_mem` and the module's
per-model engine cache authoritative instead of falling back to the daemon's
domain pool or the default embedding model.

---

## 3. Response Flow (Outbound Delivery)

When an LLM session needs to communicate with the user, it calls the `notify()`
MCP tool.

```mermaid
sequenceDiagram
    participant CLI as LLM CLI Session
    participant Butler as Butler MCP
    participant Queue as Originating Butler Queue
    participant SW as Switchboard
    participant Module as Output Module
    participant Ext as External API

    CLI->>Butler: notify(channel, intent, message, request_context)
    Butler->>Butler: Resolve notify.v1 envelope and delivery policy

    alt routine implicit-owner send/insight held by Owner Attention Policy [start,end) or DND/sleeping
        Butler->>Queue: INSERT full notify.v1 envelope with deliver_at
        Note over Queue: Policy uses exact configured end; existing scheduler flushes stored envelope with no re-gate
        Queue->>SW: MCP call: notify(...)
    else immediate or existing non-owner delivery path
        Butler->>SW: MCP call: notify(...)
    end

    alt channel = "telegram"
        SW->>Module: Telegram module: send/reply/react
        Module->>Ext: Telegram Bot API
    else channel = "email"
        SW->>Module: Email module: send
        Module->>Ext: SMTP
    end
```

### Notify intents

| Intent | Behavior |
|---|---|
| `send` | Proactive outbound message (scheduled tasks, no request_context needed) |
| `insight` | Proactive insight delivery (same transport mechanics as `send`) |
| `reply` | Contextual response to an ingested message (requires request_context) |
| `react` | Emoji reaction on the source message (Telegram only, requires request_context) |

In-room voice is a candidate explicit-only branch of `notify.v1`; it is not
implemented. Its flow and trust hops are specified in
[RFC 0034](../legends-and-lore/rfcs/0034-messenger-voice-egress.md).

---

## 4. Identity Resolution Flow

Maps a raw channel identifier to a known entity with roles.

```mermaid
graph LR
    A["Channel ID<br/>(type=telegram_chat_id, value=-12345)"] -->|"handle predicate lookup"| B["relationship.entity_facts"]
    B -->|"entity_id"| C["public.entities"]
    C -->|"roles array"| D["['owner'] / ['family'] / ..."]
```

Invoked by Switchboard ingestion (identity preamble), `notify()` recipient
resolution, and approval gates. Source:
`src/butlers/identity.py::resolve_contact_by_channel()`. Schema, predicates and
unknown-sender handling: [Identity Model](../../docs/concepts/identity-model.md).

---

## 5. Memory Flow

```mermaid
graph TD
    A["LLM Session"] -->|"memory_store_episode()"| B["Episodes<br/>(raw, TTL)"]
    B -->|"memory_consolidation job"| C["Facts / Rules<br/>(embeddings)"]
    D["memory_search / memory_recall"] -->|"pgvector + full text"| C
    E["episode cleanup + decay jobs"] --> B
    E --> C
```

Memory is per-butler: each butler that enables the memory module keeps its own
Episodes, Facts and Rules in its schema. Artifact types, retrieval,
consolidation and decay: [Memory module](../../docs/modules/memory.md). Source:
`src/butlers/modules/memory/`.

---

## 6. Connector Heartbeat Flow

Connectors report liveness to the Switchboard for fleet visibility.

```mermaid
sequenceDiagram
    participant Con as Connector
    participant SW as Switchboard

    loop Every CONNECTOR_HEARTBEAT_INTERVAL_S (default 120s)
        Con->>SW: MCP call: connector.heartbeat(instance_id, stats, health)
        SW->>SW: Update connector registry (last_seen, counters)
    end
```

The Switchboard runs an `eligibility_sweep` job every 5 minutes to mark
connectors as stale when their last heartbeat exceeds the TTL.

---

## 7. Crash Healing Flow

When a spawned session hard-crashes, the Spawner fires `dispatch_healing()` on
the wired `self_healing` module, which fingerprints the error
(`src/butlers/core/healing/`) and dispatches a healing session for recurring
patterns. Fleet-wide failure discovery and investigation is the QA staffer's
job: [RFC 0015](../legends-and-lore/rfcs/0015-qa-staffer-discovery-investigation-pipeline.md).

---

## 8. Relationship Interaction Flow (Dunbar Tiers)

The Relationship butler derives Dunbar tiers (5/15/50/150/500/1500) from
`interaction_*` facts scored with exponential decay (30-day half-life),
weighted by direction, interaction type and group size; tiers are never
assigned by hand. Interaction facts come from `interaction_log()`, called by the
fact-extraction skill and by the daily `interaction_sync` job, which scans
`switchboard.message_inbox` (group-aware, skipping chats over 20 participants)
and confirmed `relationship.calendar_events`.

The scoring formula, weights, hysteresis and sync rules are specified in
[RFC 0013](../legends-and-lore/rfcs/0013-dunbar-group-aware-interaction-scoring.md).
Source: `roster/relationship/tools/dunbar.py`,
`roster/relationship/tools/interactions.py`.

---

## 9. Runtime Config Flow (Dashboard to Spawner)

Operational tuning (core_groups, concurrency, catalog read authority, tool
exposure policy) follows a seed-and-manage pattern. The toml is the seed
source; the DB table is the runtime source of truth; the dashboard is the
mutation interface. Model identity, runtime type, per-session timeouts, and
CLI args are owned by `public.model_catalog` (resolved per spawn), not by
`runtime_config`.

```
butler.toml [butler.runtime_seed]
    |
    | seed_if_empty() on first boot
    v
{schema}.runtime_config (DB table)
    |
    |--- GET/PATCH /api/butlers/{name}/runtime-config (dashboard)
    |
    v
RuntimeConfigAccessor
    |
    +---> _register_core_tools (startup): core_groups                          [COLD, TTL=30s cache]
    +---> Spawner constructor: max_concurrent, max_queued                      [COLD, TTL=30s cache]
    +---> catalog read (call time): catalog_read_sensitivity                   [HOT, TTL=30s cache]
    +---> per-attempt exposure plan: get_tool_exposure_policy()                [HOT, bypasses cache]

public.model_catalog (resolved per spawn via resolve_model)
    |
    +---> Spawner.trigger(): runtime_type, model, extra_args, session_timeout  [HOT]
```

**Write path:** Dashboard PATCH -> DB UPDATE. Cold fields become visible to a
cached reader only after the 30s TTL expires (or a restart). Hot fields are
visible immediately: `catalog_read_sensitivity` is read fresh at call time by
the memory-catalog read path, and `tool_exposure_policy` is read fresh per
attempt via `RuntimeConfigAccessor.get_tool_exposure_policy()`, which never
consults the TTL cache -- required because the dashboard API and the butler
daemon can be separate processes with independent in-memory caches.

**Read path:** Spawner.trigger() -> accessor.get() -> cached or DB query ->
RuntimeConfig dataclass (cold fields). Per-attempt tool exposure planning ->
accessor.get_tool_exposure_policy() -> always a fresh DB query (hot field).

**Seed path:** Daemon start() -> accessor.seed_if_empty(toml_seed) ->
INSERT ... ON CONFLICT DO NOTHING -> read back effective row.

---

## 10. Public MCP Read Flow (Draft)

Accepted design, not implemented:
[RFC 0039](../legends-and-lore/rfcs/0039-public-mcp-read-surface.md). The owner's own AI
clients read Butlers data with no LLM, butler or Switchboard on the path.

```mermaid
sequenceDiagram
    participant Cl as ChatGPT / claude.ai
    participant W as Cloudflare Worker
    participant FP as filter-proxy (ns mcp)
    participant P as butlers-public-mcp
    participant DB as Projection DB

    Cl->>W: tools/call (OAuth bearer)
    Note over W: OAuth 2.1 + PKCE, GitHub-id allowlist
    Note over W: Strip x-mcp-*, sign X-MCP-Assertion over exact body
    W->>FP: via cloudflared-mcp and traefik-mcp
    Note over FP: Replace Authorization with hop bearer
    FP->>P: POST (only allowed ingress)
    Note over P: Trust boundary: bearer digest, assertion, replay, body hash
    Note over P: Allowlist, argument validation, budget, kill switch, freshness
    P->>DB: SELECT on mcp_read views (statement_timeout 2s)
    DB-->>P: Rows + replication_as_of()
    Note over P: DLP scan and canary check, audit log line
    P-->>Cl: structuredContent with source {uri, as_of, content_authority}
```

### Validation and trust boundaries

1. **Worker**: authenticates the owner (GitHub id) and the client (`claude.ai`, `chatgpt.com`
   CIMD ids), and signs the per-call assertion. The private key never enters the cluster.
2. **Public pod**: re-checks everything the Worker asserted, against a home-side allowlist that
   duplicates the Worker's on purpose. Network, `pg_hba` and grants are the next layers: egress
   reaches only the PostgreSQL port of `postgres-<env>`, which also serves the primary, so
   `pg_hba` is what admits `mcp_public_ro` to `butlers_public` alone, and the role can read only
   `mcp_read` views.
3. **Response**: DLP redaction and canary detection run on every result. A canary hit latches all
   tools off until restart. `search` and `fetch` never return finance or health records.
   Finance and health results are shared at full breadth (OD17), so only the credential rules
   scan them; the identifier and personal-contact rules run on the other domains.
4. **Freshness**: past 15 minutes of replication lag every tool refuses with `projection_stale`,
   so a kill switch cannot go unseen for longer. While the owner step is pending, every tool
   refuses with `projection_apply_pending`, so a server shipping a narrowed manifest never serves
   unpurged rows; a server still on the old manifest refuses once the new digest replicates.

Reads never write: no `knowledge_read` function reuses memory search, which bumps
`reference_count` (RFC 0039 D12).

---

## 11. Projection Replication Flow (Draft)

```mermaid
graph LR
    M["projection.toml<br/>(checked-in allowlist)"] -->|"butlers public-mcp reconcile<br/>(migration Job, after Alembic)"| PUB["primary: publication butlers_public_v1<br/>column lists + row filters"]
    M -->|"butlers public-mcp owner-sql<br/>(owner step, superuser via kubectl exec;<br/>run by make deploy-dev, OD20)"| SUBDDL["projection: subscriber tables,<br/>mcp_read views, inbox, subscription,<br/>applied digest"]
    M -->|"owner step"| SLOT["primary: slot butlers_public_sub,<br/>publisher USAGE + SELECT sync"]
    SRC["primary tables"] -->|"WAL"| PUB
    PUB -->|"logical replication, one way"| SUB["projection: subscription butlers_public_sub"]
    CHR["chronicler.overrides write<br/>+ 15-min sweep"] -->|"same transaction"| CP["chronicler.episodes_public,<br/>rollups_public"]
    CP --> PUB
```

Only allowlisted tables and columns leave the primary; a new table or column stays unpublished
until someone adds it to the manifest. Restrictions arrive as DELETEs because filter columns sit
in the replica identity. Memory facts outside finance and health, and the graph edges they
project, pass the same literal predicate allowlists, which hold no contact- or identity-kind
predicate; facts about people other than the owner are published under them (OD21). Credentials, `butler_secrets`, secured `entity_info` rows, connector
tokens, approval tables and raw message bodies are never published (RFC 0039 D2, D4). Both
databases live on `postgres-<env>`, so the owner step pre-creates the replication slot and creates
the subscription with `create_slot = false` and `password_required = false`, on the local socket
as the credential-less publisher (RFC 0039 D3, OD14). It runs at the first sync, after each
manifest change and after each slot invalidation: on dev every `make deploy-dev` runs it after the
migrations (OD20), and elsewhere the owner does; until it has applied the manifest the
public server ships with, every tool except `describe` refuses with `projection_apply_pending`.
An invalidated slot leaves the applied digest matching, so it shows as `projection_stale` and
the slot and lag alerts until the owner step rebuilds.

---

## 12. External Fact Proposal Flow (Draft)

```mermaid
sequenceDiagram
    participant P as butlers-public-mcp
    participant IN as Projection inbox
    participant J as Relationship importer job
    participant AP as Approvals (pending_actions)
    participant O as Owner (passkey dashboard)
    participant EX as Approval executor

    P->>IN: INSERT proposal ON CONFLICT DO NOTHING
    P-->>P: {proposal_id, status: "received"}
    loop Every 5 minutes, no LLM
        J->>IN: SELECT up to 100 rows (mcp_proposals_reader)
        J->>J: Copy to relationship.external_fact_proposals, DELETE inbox rows
        Note over J: Re-validate: allowlist, entities, DLP, duplicate, conflict, caps
        J->>AP: park relationship_assert_fact (no standing rule, no push)
    end
    O->>AP: Approve, reject or edit (typed review card)
    AP->>EX: Execute exact stored call
    EX->>EX: relationship_assert_fact, content_authority=third_party, src=external_mcp
    Note over J: Next pass maps status to applied / owner_rejected / expired / apply_failed
```

Proposal state replicates back to the projection, so `fetch("proposal:<id>")` reports the
outcome. Only entity-to-entity relational predicates are proposable in v1; contact, override and
family predicates are not. A future LLM auto-approval batch is not v1 and needs its own owner
decision (RFC 0039 D13).

---

## Data Path Summary

| Flow | Entry Point | Exit Point | Protocol | Durable? |
|---|---|---|---|---|
| Ingestion | Connector poll/webhook | route_inbox INSERT | ingest.v1 -> route.v1 (MCP) | Yes (durable buffer + route_inbox) |
| Scheduled | Scheduler tick | Session log INSERT | Internal (asyncio) | Yes (schedule DB) |
| Response | LLM session notify() | External API call | MCP -> module-specific | Conditional: eligible routine owner-default holds are durable in the originating butler queue; other direct paths are fire-and-forget |
| Identity | Channel identifier | Resolved entity | SQL (public schema) | N/A (read-only) |
| Memory | Session episode | Facts / rules | SQL + pgvector | Yes |
| Heartbeat | Connector loop | Registry update | MCP | No (ephemeral liveness) |
| Public read (Draft) | Owner AI client via gateway | Tool result | MCP (stateless HTTP) + SQL on projection | No (audit to logs only) |
| Projection replication (Draft) | Primary WAL | Projection tables (same instance) | PostgreSQL logical replication | Rebuildable copy; in the cluster backups, never restored from them |
| Fact proposal (Draft) | `propose_fact` | Owner-approved `relationship_assert_fact` | Inbox INSERT -> job pull -> approvals | Inbox transient; `external_fact_proposals` durable |
