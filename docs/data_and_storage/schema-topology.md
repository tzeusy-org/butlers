# Schema Topology

> **Purpose:** Describe the single-database, multi-schema PostgreSQL topology that provides data isolation between butlers while sharing cross-cutting identity tables.
> **Audience:** Backend developers, DBAs, anyone deploying or extending butlers.
> **Prerequisites:** Familiarity with PostgreSQL schemas, asyncpg.

## Overview

![Schema Topology](./schema-topology.svg)

Butlers uses a **single PostgreSQL database** with **per-butler schemas** plus a `public` schema for cross-butler identity data. The database is named `butlers`.

## Database Layout

```
PostgreSQL Database: butlers
├── public          -- Extensions + cross-butler identity tables (entities, entity_info, …)
├── switchboard     -- Switchboard butler's private tables
├── general         -- General butler's private tables
├── relationship    -- Relationship butler's private tables
├── health          -- Health butler's private tables
└── <butler_name>   -- Any additional butler's private schema
```

### Cross-Butler Tables (in `public`)

The `public` schema contains tables that multiple butlers need to read. It is the canonical location for identity resolution data:

- **`public.entities`** -- Entity graph nodes. Each entity has a `canonical_name`, `entity_type`, `roles` array, and `metadata` JSONB. `merged_into`, `deleted`, `unidentified` and `placeholder_name` (core_318) are trigger-kept copies of `metadata` and `canonical_name` for the public MCP row filter (RFC 0039 D2); application code keeps reading and writing `metadata`.
- **`public.entity_graph_withheld_counts`** -- Withheld graph stubs per entity and `<source_schema>.<source_table>` (core_318). A definer trigger on `public.entity_graph_edges` is the only writer, and that trigger also keeps `publish_key`; butler roles read it. The trigger is deferred to commit and takes one advisory lock per source first (core_319), so counts change at commit and their row order cannot deadlock. Both exist for the public MCP projection (RFC 0039 D2).
- **`public.entity_info`** -- Key-value pairs attached to entities. Used for credential storage (e.g., `google_oauth_refresh` tokens). UNIQUE on `(entity_id, type)`.
- **`public.google_accounts`** -- Connected Google account registry with companion entities.
- **`public.memory_catalog`** -- Cross-butler discovery index over memory items: a searchable
  summary plus provenance pointers back to the owning butler's schema. It is not a canonical store;
  full recall routes back to the owning schema.
- **`public.qa_publication_operations`** -- Durable QA publication operation ledger (core_266; core_267 adds forward-only stage, immutable binding and exact reconciliation; core_268 adds set-once `new_object_id` and set-once `result` (checked after the stage-forward rule), a result/stage CHECK and a held-row delete guard; core_298 lets a held `pr_create` reconcile `resource_found` by adopting a PR number; core_300 adds the set-once `egress_started_at` stamp that absence settles from):
  one row per attempt and closed operation kind, with binding/payload digests, stage and result.
  Only `butler_qa_rw` writes (forced RLS); every runtime role reads. An unresolved row holds its
  fingerprint lineage. See [QA Publication Boundary](../operations/qa-publication-boundary.md).
- **`public.qa_publication_exports`** -- Retained sealed QA export bytes (core_294): one immutable
  row per attempt, written by the publisher before its first egress so a failed or ambiguous
  publication stays recoverable after worktree teardown. core_301 adds `pruned_at`: 30 days after
  a terminal attempt closes with no held lineage, the bytes are emptied and the row stays as a
  binding tombstone. Only `butler_qa_rw` writes, and under core_395 only `butler_qa_rw` and the
  table owner (dashboard API) read (forced RLS; unrelated runtime roles have no SELECT grant and
  are fenced by policy). See [QA Publication Boundary](../operations/qa-publication-boundary.md).
- **`public.qa_known_issue_links`** -- Owner and QA links from a finding fingerprint to the bead,
  pull request or issue tracking it (core_372): `state` (`tracked`, `fix_merged`,
  `awaiting_recovery`, `regressed`, `closed`), a required `expires_at` CHECKed to at most 90 days
  after `linked_at`, and `(fingerprint, tracker_ref)` unique. It is the QA suppression control, so
  only `butler_qa_rw` can write it, the dashboard API writes it as the database owner, and every
  other role has no access; the migration converges that ACL exactly on every run.
- **`public.owner_places`** -- The owner place registry (core_303): named places with a stable
  UUID, kind, five-decimal centre, radius, aliases, exact SSIDs, optional HA zone, `paused`,
  CAS `version` and soft `deleted_at`. Written only by the owner Home dashboard editor (the table
  owner); non-FORCE RLS lets only `butler_travel_rw` and `butler_chronicler_rw` read it and no
  runtime role write it. See [Home Butler](../butlers/home.md#owner-places).
- **`public.qa_publication_refusals`** -- QA publisher refusal receipts (core_302): one immutable,
  content-free row (status, category) per attempt the publisher refused before retaining an export,
  so the case API can prove such an attempt `unpublished`. Only `butler_qa_rw` writes (forced RLS);
  every runtime role reads. See [QA Publication Boundary](../operations/qa-publication-boundary.md).
- **`public.owner_delivery_*`** -- Canonical owner-delivery ledger (core_317, dark): subjects,
  presentations, single-use token verifiers, append-only receipts and the RFC 0023 source map,
  plus the `owner_delivery_rollout` flag. In `public` because subject CAS, the owning approval
  decision and the receipt share one butler-role transaction. Non-FORCE RLS limits each
  `butler_<schema>_rw` to its own `owning_schema` rows; triggers enforce immutability,
  generation fences and append-only history for every role. See
  [Owner delivery](../api_and_protocols/owner-delivery.md).
- **`public.condition_*`** -- Goal-condition store (core_323, labels core_324, dark): instances, per-source
  cursors, append-only receipts and unique fire intents for `butlers.conditions`. In `public`
  because RFC 0038 S3 makes condition instances shared coordination projections. Only
  `butler_switchboard_rw` is granted anything, and non-FORCE RLS keeps every other role out even
  after an init-db replay re-grants public DML. See [Goal conditions](conditions.md).
- **`public.vendor_doors`** and **`public.public_suffix_rules`** -- Owner-confirmed vendor-door registry
  and the vendored Public Suffix List snapshot behind `public.registrable_domain` (core_336, dark).
  In `public` because Finance, Switchboard and Messenger resolve doors from separate schemas. No
  role holds INSERT, UPDATE, DELETE or TRUNCATE; every write is a SECURITY DEFINER function bound
  to its caller through `current_setting('role', true)`, and the dashboard capability role
  `dashboard_vendor_doors` is the only reader of proposals. The view `public.vendor_doors_current`
  shows confirmed rows of the live owner. See [Vendor doors](vendor-doors.md).
- **`public.custody_holds`** and **`public.custody_commands`** -- Endpoint custody holds (core_293)
  and the immutable receipts of the protected hold, release and replace commands that write them
  (core_347). In `public` because every owner-only definer consumer checks holds. Row level
  security with no policy and no runtime grant: only the database owner's definers read or write
  them, from a current dashboard owner session or the host. Since core_348 a release or replace
  also closes the episode's fleet case once every generation of that episode is resolved, and
  core_349 adds the content-blind `public.custody_target_episode` read beside `custody_target_held`.
  core_351 adds `public.custody_case_held(correlation_key)`, a boolean the fleet-case lapse sweep
  uses so an `endpoint_custody:` case never lapses while its episode still has an unreleased hold.
  See
  [Endpoint Custody Holds](../identity_and_secrets/owner-identity.md#endpoint-custody-holds).
- **`public.security_questions`** and **`public.security_answers`** -- One durable "was this
  you?" question per authenticated `switchboard.security_event` (core_350): Switchboard's
  publisher-local outbox (the only writer of questions, walking a one-way presentation state) and
  the owner's answer, written only by the definer `public.security_question_dashboard` from a
  current dashboard session and CSRF. A `no` binds owner-selected exact targets through
  `public.custody_dashboard` in the same transaction. Row level security; Switchboard has one
  policy and no other runtime role has a grant.
- **`public.calendar_rsvp_policies`** -- The owner's standing invitation judgment (core_388): an
  ordered list of closed typed predicates (organizer verdict and role, focus or out-of-office
  overlap, conflict with an accepted event, outside declared hours, recurring, attendee count,
  lead time; never a title or description), a verdict, a `send_updates` choice, a rising `version`
  and `revoked_at`. A policy is revoked, never deleted. Written and listed only by the definer
  `public.calendar_rsvp_policy_dashboard` (`dashboard_auth_api` EXECUTE only) from a current
  dashboard session and CSRF; row level security with no policy and no runtime-role grant. No MCP
  tool reads or writes it. A policy only prepares an answer; it never sends one. Only the docket
  job's butler (Relationship) holds SELECT (core_389).
- **`public.calendar_rsvp_ledger`** -- How the owner dealt with each prepared answer (core_390), per
  policy and version: `approved_as_prepared`, `owner_rejected`, `answered_same`,
  `answered_elsewhere`; no "edited" outcome, and system rejections are excluded. Append-only, one
  row per card. Written only through the recorder definer `public.calendar_rsvp_ledger_record`
  (EXECUTE for `butler_relationship_rw` alone) and read as counts through
  `public.calendar_rsvp_ledger_dashboard` (`dashboard_auth_api` EXECUTE only, current session).
  Informational: nothing reads it to widen autonomy.
- **`public.custody_candidates_dashboard`** -- Content-blind read of the owner's own channels (fact id,
  kind, masked hint, held flag) for a manual custody hold (core_352; same candidate universe and
  masking as a security question). `dashboard_auth_api` only, current cookie session checked in
  its own transaction; no table.
- **`public.insight_outcomes`** and **`public.insight_class_efficacy`** -- The observe-only
  insight outcome ledger (core_353, bu-s11n0s.15): one row per terminal premised insight
  candidate with what reached the owner (its exposure) and, once, whether its premise resolved,
  when and how precisely; and the per-class, per-priority-band daily verdict rollup the same
  sweep job writes (bu-s11n0s.15 S2, observational, read by `GET /api/attention/efficacy`). Keyed by
  candidate id with no foreign key, so it outlives the candidate retention pruner. Switchboard
  only, fenced by row level security.
- **`public.insight_settings.outcome_shaping` / `shaping_state`** -- The owner-only shaping
  switch (`observe` default, `shape`) and the per-class state that keeps a class change to one
  announcement per 30 days (core_354, bu-s11n0s.15 S3-S5). Columns on the existing settings row;
  no new table or grant.
- **`public.butler_secrets`** -- The shared credential pool (the fallback tier of the
  [Credential Store](credential-store.md)), created at daemon boot by `ensure_secrets_schema`.

### Per-Butler Schemas

Each butler gets its own schema containing tables for:

- `state` -- KV JSONB state store (core)
- `scheduled_tasks` -- Cron-driven task definitions
- `sessions` -- Session log (append-only)
- `butler_secrets` -- Credential store table
- Module-specific tables (e.g., memory module's `episodes`, `facts`, `rules`)

## Schema Search Path

When a butler connects, the `Database` class in `src/butlers/db.py` sets `search_path` from
`schema_search_path()`: the butler's own schema, then `public`. For `general` that is
`general,public`. Unqualified names resolve to the butler's own tables first, then to the
cross-butler tables and extensions in `public`. That is how a module can reference `entities`
without qualifying it.

## Database Provisioning

### Pre-migration setup (privileged cluster superuser required)

Before running Alembic migrations on a fresh database, run
`scripts/init-db.sql` as a privileged cluster superuser. Supply the normal
connecting/migration user through the `butlers.connecting_user` GUC; it must
not be the active bootstrap identity:

```bash
psql -h <host> -U <superuser> -d <dbname> -f scripts/init-db.sql
```

This script:

1. Installs required PostgreSQL extensions (`pgcrypto`, `uuid-ossp`, `vector`,
   `pg_trgm`).
2. Grants each butler runtime role (`butler_{schema}_rw`, one per butler schema as listed in
   `init-db.sql`) and `connector_writer` to the connecting user (`POSTGRES_USER`, typically
   `butlers`).

**Why role membership matters:** Butler runtime code calls `SET ROLE
butler_{schema}_rw` before performing schema-isolated operations.  PostgreSQL
only permits `SET ROLE` to a role that the current user is a member of.
Without the grants in `init-db.sql`, all `SET ROLE` calls fail at runtime.

The `core_065` migration also grants membership via `GRANT role TO
CURRENT_USER`, which covers the migration-time user.  `init-db.sql` ensures
the same membership exists for the runtime connecting user, which may be
different.

### Runtime provisioning

The `Database` class handles provisioning at startup:

1. Connects to the `postgres` maintenance database.
2. Creates the target database if it does not exist (using `CREATE DATABASE ... TEMPLATE template0`).
3. Creates an asyncpg connection pool with `server_settings` that set the `search_path`.

The pool size comes from `BUTLERS_DB_POOL_MIN_SIZE` / `BUTLERS_DB_POOL_MAX_SIZE` (default 1/10; see
`pool_sizes_from_env` in `db.py`), with optional SSL mode support. SSL fallback logic handles environments where the server doesn't support STARTTLS gracefully.

## Connection Parameters

Connection parameters are resolved from environment in this order:

1. **`DATABASE_URL`** -- Full libpq-style URL (e.g., `postgres://user:pass@host:port/dbname?sslmode=require`)
2. **Individual `POSTGRES_*` variables** -- `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_SSLMODE`

Defaults: `localhost:5432`, user `butlers`, password `butlers`.

## Pool Proxy Methods

The `Database` class exposes `fetch()`, `fetchrow()`, `fetchval()`, and `execute()` methods that proxy directly to the underlying asyncpg pool. Modules receive a `Database` instance and call these methods without needing direct pool access.

## Schema Isolation Guarantees

- Each butler can only see its own schema plus `public`.
- Inter-butler communication is MCP-only through the Switchboard -- no direct cross-schema SQL.
- The `public` schema is read-accessible by all butlers but write patterns are controlled by the core migration chain and identity resolution code.

## Verification

To confirm the schema topology described here matches the running system:

```bash
# 1. Per-butler schemas exist in the database
psql -h localhost -U butlers -d butlers -c "\dn"
# Expected: schemas listed include "public", "switchboard", "general",
#           "relationship", "health" (plus any other configured butlers)

# 2. Core tables exist in each butler's schema
psql -h localhost -U butlers -d butlers -c \
  "SELECT table_schema, table_name FROM information_schema.tables
   WHERE table_schema = 'general'
   ORDER BY table_name;"
# Expected: state, scheduled_tasks, sessions, butler_secrets,
#           plus module tables if modules are enabled

# 3. Cross-butler tables are in public schema
psql -h localhost -U butlers -d butlers -c \
  "SELECT table_name FROM information_schema.tables
   WHERE table_schema = 'public' ORDER BY table_name;"
# Expected: entities, entity_info, google_accounts, model_catalog,
#           token_usage_ledger, model_dispatch_attempts, etc.

# 4. Search path resolves butler-schema tables first, then public
# From a butler's connection context, unqualified references resolve correctly:
psql -h localhost -U butlers -d butlers \
  -c "SET search_path = general, public; SELECT COUNT(*) FROM state;"
# Expected: count from general.state, not an error

# 5. PostgreSQL extensions installed in public schema
psql -h localhost -U butlers -d butlers -c \
  "SELECT extname FROM pg_extension ORDER BY extname;"
# Expected: pgcrypto, uuid-ossp, vector, pg_trgm
```

## Implementation Notes

- With `name = "butlers"`, `[butler.db]` requires an explicit `schema` (no implicit fallback). The
  API's `init_db_manager` uses the shared-credentials path (schema `public`), and daemon migration
  URLs carry libpq `options=-csearch_path=...` so Alembic runs in the intended schema.
- `scripts/init-db.sql` is the single privileged bootstrap step. It deliberately grants broad DML
  defaults on migration-user-created `public` objects to every runtime role; rerun it when the
  schema or role surface changes. On PostgreSQL 16+ `SET ROLE` also needs `set_option` on the
  membership, so it re-grants with `WITH SET TRUE` / `WITH INHERIT TRUE`.
- If `scripts/compose.sh` clears its gates but `butlers-up` logs `permission denied for schema
  <butler>` or `permission denied to set role "butler_<name>_rw"`, the dev DB user is missing those
  grants: rerun `init-db.sql` as a privileged role.
- Fencing a `public` table to one role needs RLS (a policy keyed on `current_user`), because
  init-db re-widens grants on every rerun. Do not add `FORCE ROW LEVEL SECURITY` without checking
  the backup path: `pg_dump` runs with `row_security = off` and raises on forced tables for the
  migration user, so `deploy/backup/pg_dump.sh` must exclude them.
- A forced-RLS table with no policy for a command denies that command to every role, including the
  owner (used deliberately to make `core_217` fleet cases undeletable). Constraint and shape tests
  against such tables connect with `butlers.testing.migration.migration_bootstrap_db_url()`
  (superuser; replace `postgresql+psycopg2://` with `postgresql://` for asyncpg); keep `SET ROLE`
  for tests of the policy itself.
- Cross-schema reads of `switchboard` are by named table, never schema-wide. The relationship,
  messenger and travel runtime roles hold SELECT on `switchboard.message_inbox` only (`core_339`
  revokes the `core_077`/`core_143` schema-wide SELECT and default privileges; `sw_079` grants it on a
  fresh database once the Switchboard chain has created the table). They cannot read
  `switchboard.butler_secrets` or any table added later. A new cross-schema read needs its own named
  grant, in the chain that owns the table. In the core chain, which runs once per schema and can
  overlap, only the owning schema's run may rewrite its tables' ACLs: `core_077`, `core_143` and
  `core_339`'s narrowing act only when `current_schema()` is `switchboard`, because the same
  rewrite from another schema's run deadlocks against the owner's open transaction. Every core
  run then ends `core_339` with a narrow repair (`USAGE` plus the `message_inbox` grant), because
  `core_001` in a schema whose chain first runs later revokes all cross-schema access.
- DND mutation authority is bootstrap-only: `scripts/init-db.sql` owns the superuser
  installer/finalizer, and `core_197` may only validate that interface or call its no-argument
  installer. `public.user_context` and its guard, audit and policies belong to
  `dnd_generation_owner` (NOLOGIN, NOINHERIT, NOBYPASSRLS) under forced RLS, reached through a
  SECURITY INVOKER gateway plus a private SECURITY DEFINER `SET ROLE` recheck. Never restore generic
  DND upserts or migration-role authority.
- `dnd_generation_private.mutate` runs with `search_path = pg_catalog, pg_temp`. The migration login
  can `CREATE` in `public`, where a `convert_to(text, text)` decoy would otherwise beat the catalog
  function and run as `dnd_generation_owner`. Its hashes use the built-in `sha256()`, not pgcrypto's
  `digest()` (installed in `public`); the hex output is byte-identical, so existing replay receipts
  stay valid. `dnd_generation_admin.install_private_mutation()` is the single body source, and the
  finalizer re-adopts it on every privileged rerun. An Alembic deploy does not: a database
  bootstrapped before this change keeps the `digest()` body until `scripts/init-db.sql` runs again as
  a cluster superuser. Until then `GET /api/system/stored-functions` reports `mutate` and
  `install_interface` as `drifted` and `install_private_mutation` as `not_deployed`.
- One `permission denied` in `pg_dump`'s lock sweep aborts the whole dump, so derive the exclusion
  list from all three fences as the dump role (no schema `USAGE`, no table `SELECT`, forced RLS or
  RLS on a table it does not own), not from the last error. Never use `--enable-row-security`: it
  dumps only visible rows and yields a backup that looks complete.

## Related Pages

- [Migration Patterns](migration-patterns.md) -- How schema-scoped migrations work
- [State Store](state-store.md) -- The KV JSONB store within each butler schema
- [Credential Store](credential-store.md) -- Secret storage across schemas

## Relationship report attribution topology

`rel_037` is additive after immutable `rel_036`: it owns fact report/confirmation columns,
candidate occurrence uniqueness, private approval lineage and exact identity-decision receipts.
It does not alter the effective-time transition indexes, reserve the held cutover successor,
add a global grant, or change cross-butler schema isolation. Downgrade refuses classified data
instead of erasing provenance. The canonical Relationship resolver/writer remain on the
Relationship runtime role; Switchboard uses their registered MCP interface.

`core_261` separately owns the nullable private `public.dashboard_messages.fact_owner_admission`
field, because dashboard conversations work without Relationship startup. The actual admitted
API producer stamps a new user message and binds its normalized accepted content. Old messages
and core-only installations below this additive revision stay unstamped; retries preserve that
unknown state. A caller's dashboard label, actor, status or boolean is not this producer witness.
The shared public-table grants and trusted-host premise remain unchanged; the stamp is not a
credential or protection against a compromised trusted database actor.

## Dark Switchboard goal ledger

`sw_047` adds `switchboard.{goals,invocations,effects,budgets,admission_decisions,goal_inbox}`
for RFC0038's unwired admission slice. `core_273` adds a nullable explicit
`runtime_config.goal_admission_config` snapshot in each migrated core schema;
only Switchboard's snapshot is consumed. These ordinary owner-held tables enable
non-FORCE RLS for the exact Switchboard runtime, preserving migration-owner full
backup while denying other runtimes after bootstrap regrants. `sw_057` adds the
S1 label columns (`label_*`, `admitted_label_*`, `exposure_cause`) to goals,
invocations, effects and inbox rows, their validating CHECKs and join triggers,
and the owner-only `switchboard.invocation_exposure_measurements` view; it adds
no table and no second `control.goals` schema. `sw_058` (M7, bu-4c7nvp.1.2) adds
the dark typed-boundary stores `goal_handles`, `extraction_cache`,
`goal_child_results` and `source_containments`, each labelled with the sw_057
grammar where it holds content, insert-only for the runtime (a child result
row gains its one result) and guarded against update, delete and truncate.
`sw_059` adds the owner tighten-only law:
`switchboard.owner_policy_{state,terms,receipts,holds}` (the generation
singleton, the terms, one receipt per owner action, and the content-blind
holds). Under RLS the runtime may only read terms and the generation and append
holds. Durability and tighten-only triggers guard every role; `sw_060` admits a
loosening (receipt action `loosen`) only under a `policy_loosen` dashboard
step-up consumed in the same transaction; see the
[capability broker](../architecture/capability-broker.md#owner-law-s1-bu-dhloi110).
`sw_076` adds the dark `switchboard.owner_mode_overlay`: one versioned row per
owner-edited mode (duration, held classes, break-through senders). A loosening
needs a `mode_loosen` step-up consumed in the same transaction; rows are never
deleted, and the runtime role holds no privilege until activation (see
[perception](perception.md#owner-modes-dark-21)). `sw_077` adds the dark
`switchboard.owner_mode_entries` on the same pattern: one versioned row per
entered mode (start, scheduled end, owner cause, exit). Exiting or ending an
active entry sooner needs a `mode_loosen` step-up consumed in the same
transaction; entering or extending does not. See
[goal ledger and admission](../architecture/goal-ledger-and-admission.md) for
source keys, lock order, policy snapshots and actual verification obligations.

`sw_087` adds the derived `switchboard.goal_region_reads` table for the dashboard's
bounded region summary. Its primary key deduplicates `(region, goal_id)` and
`ix_goal_region_reads_recent` orders each region by the goal's creation timestamp
and UUID descending. Region identity remains `split_part(effects.capability, '__', 1)`;
the source effect's timestamp does not affect goal recency. Existing history is
backfilled once under an effects write lock; a synchronous insert trigger handles
future effects in their own transaction, including effects on old goals and
concurrent duplicate participation. This relies on the ledger's existing immutable
goal creation timestamps, immutable effect membership and durable effect history
(`sw_047`, `sw_057`). No new update/delete maintenance path is needed.

The projection uses ordinary ownership and non-FORCE RLS like the ledger, with
SELECT/INSERT policies restricted to the exact Switchboard runtime. It contains
no capability authority or payload. Downgrade drops only this reconstructible
table, index, trigger and function; source goals/effects are retained and a later
upgrade rebuilds the projection. Migration does not activate the goal runtime or
dashboard pages. The one-time backfill locks out effect writes while it scans
existing history; inspect its duration before any separately authorized rollout.

### Steam status evidence

`connectors.steam_status_history` (core_314) is append-only observed Steam
status evidence for the Chronicler projection, unique on `(steam_id, observed_at)`.
The connector records detected changes independently of ingest; Chronicler reads
through its SELECT-only runtime role. The established `connector_writer` role
writes the table. Bootstrap replay maintains the read grant. The table survives
source downgrade so rolling back a producer cannot erase captured observations.

### OwnTracks retention evidence

`connectors.owntracks_retention_batches` and `connectors.owntracks_retention_tombstones`
(core_342, dark) are where the connector will record executing a Chronicler retention grant:
one receipt per grant and one tombstone per forgotten raw row, keyed by its `idempotency_key`.
Both are append-only by trigger, since bootstrap replay re-grants `connector_writer` full DML on
`connectors`. A BEFORE INSERT trigger on `connectors.owntracks_points` skips a tombstoned key.
The downgrade refuses while either table holds a row. See [OwnTracks](../connectors/owntracks.md).

### Dark canonical perception

`core_322` installs the shared, forced owner-only representation under
`perception_owner`: `public.situation_slots`, `public.owner_modes`,
`public.timeline`, `public.perception_conditions`, `public.perception_suppressions`
and `perception_private.{kinds,sources,source_refs,suppression_refs,receipts}`.
The privileged control singleton stays in `perception_admin`; normal migrations
cannot own or read it. `perception_backup` holds only the closed export/schema/
restore functions, with no application tables or runtime grants. All ten durable
populations use the same-snapshot private backup companion. These objects do not
activate any producer or replace context-bus, DND, concern or UI-timeline truth.
See [perception](perception.md) and [backup](../operations/backup-restore.md#private-history-export).
