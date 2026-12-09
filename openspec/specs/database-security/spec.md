# Database Security: Role Enforcement Model

## Purpose
Defines the PostgreSQL role-based enforcement model for butler schema isolation. Specifies the SET ROLE mechanism, the public schema write authorization matrix, the connector role model, and the fail-closed runtime role policy.

## Requirements

### Requirement: Runtime Role Enforcement via SET ROLE
Each butler daemon SHALL assume its designated PostgreSQL runtime role on every database connection acquired from the pool. The role constrains the connection's privileges to the butler's own schema plus specifically authorized public table writes.

#### Scenario: Role assumption on pool acquire
- **WHEN** a butler's asyncpg pool acquires a connection
- **THEN** the pool's `setup` callback executes `SET ROLE "butler_{schema}_rw"` before the connection is returned to the caller
- **AND** all subsequent queries on that connection run with the role's privileges
- **AND** when the connection is returned to the pool, asyncpg's `RESET ALL` restores the connecting user's privileges

#### Scenario: Role naming convention
- **WHEN** a butler has schema name `{name}` (e.g., `general`, `health`, `switchboard`)
- **THEN** its runtime role is `butler_{name}_rw` (e.g., `butler_general_rw`, `butler_health_rw`)
- **AND** this convention is defined in `core_001_foundation.py` and must not be changed without a migration

#### Scenario: Role verification at startup
- **WHEN** the `Database.connect()` method is called with a `role` parameter
- **THEN** it opens a temporary connection to check `pg_roles` for the role's existence
- **AND** if the role exists, it sets `_role_verified = True` and registers the `_setup_connection` callback
- **AND** a missing or unreadable role, failed role assumption or missing role configuration for a butler schema refuses before a usable runtime pool is returned in every environment
- **AND** the connecting identity actually assumes the configured role before pool publication, including a lazy pool; owned partial resources are closed on failure or cancellation, with causal errors and content-blind diagnostics
- **AND** the verification connection is closed before pool creation and does not consume a pool slot

#### Scenario: Database class role parameter
- **WHEN** a `Database` instance is created
- **THEN** the `__init__` method accepts an optional `role: str | None` parameter (default `None`)
- **AND** a butler schema with `role` absent or mismatched refuses on connect; schema-less administrative/provisioning utilities remain distinct from butler runtime pools and confer no runtime authority
- **AND** the `from_env()` class method does not set the role -- the caller (lifecycle.py) derives and sets it

### Requirement: Public Schema Write Authorization Matrix
Butler runtime roles SHALL have write access to a specific set of public tables. The authorization matrix is maintained as a migration-managed grant set.

#### Scenario: Core infrastructure table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these core infrastructure public tables:
  - `public.ingestion_events` — INSERT, UPDATE, DELETE (ingestion pipeline, owntracks retention)
  - `public.user_context` — INSERT, UPDATE (context bus, RFC 0009)
  - `public.model_round_robin_counters` — INSERT, UPDATE (model routing)
  - `public.token_usage_ledger` — INSERT (token tracking)

#### Scenario: Identity and contacts table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these identity public tables:
  - `public.entities` — INSERT, UPDATE, DELETE (identity module, bootstrap)
  - `public.contacts` — INSERT, UPDATE (contacts module)
  - `public.contact_info` — INSERT, UPDATE, DELETE (contacts, relationship)
  - `public.entity_info` — INSERT, UPDATE, DELETE (credentials, entity management)

#### Scenario: External account registry table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these account registry public tables:
  - `public.google_accounts` — INSERT, UPDATE (Google OAuth registry)
  - `public.steam_accounts` — INSERT, UPDATE, DELETE (Steam account registry)

#### Scenario: QA and healing table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these QA public tables:
  - `public.healing_attempts` — INSERT, UPDATE
  - `public.qa_dismissals` — INSERT, UPDATE, DELETE
  - `public.qa_findings` — INSERT, UPDATE
  - `public.qa_repo_config` — UPDATE
  - `public.qa_patrols` — INSERT, UPDATE

#### Scenario: qa_patrols write access is an accepted trust boundary
- **WHEN** the runtime-role grants on `public.qa_patrols` are reviewed
- **THEN** every runtime role retaining INSERT and UPDATE (and the broad public baseline leaving DELETE effectively open) is an explicitly accepted risk, not a defect
- **AND** the accepted risk is that a compromised or defective runtime role could insert a qualifying row that masks or resolves the paging QA-patrol-overdue condition, forge a recorded handoff mode, or delete patrol rows
- **AND** narrowing the access (bootstrap ACL finalizer or forced RLS) requires a separate change, because a migration `REVOKE` alone does not persist against `scripts/init-db.sql` re-grants

#### Scenario: Memory and domain table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these domain public tables:
  - `public.memory_catalog` — INSERT, UPDATE (memory module)
  - `public.facts` — INSERT, UPDATE (finance anomaly detection, ON CONFLICT DO UPDATE)

#### Scenario: Insight pipeline table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to these insight public tables:
  - `public.insight_candidates` — INSERT, UPDATE, DELETE (insight broker)
  - `public.insight_cooldowns` — INSERT, DELETE (cooldown tracking)
  - `public.insight_engagement` — INSERT, UPDATE, DELETE (engagement tracking)
  - `public.insight_settings` — INSERT, UPDATE (delivery settings)

#### Scenario: Expected-signal producer-owned writes

- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can SELECT from `public.expected_signals`
- **AND** it can INSERT or UPDATE only rows whose `producer_role` equals its active runtime role
- **AND** forced row-level security prevents one runtime role from replacing another role's signal key

#### Scenario: Dispatch attempt provenance table writes
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can write to the dispatch attempt provenance table:
  - `public.model_dispatch_attempts` — SELECT, INSERT (failover provenance, core_104 migration)

#### Scenario: Read-only public tables
- **WHEN** a butler operates under SET ROLE enforcement
- **THEN** it can only SELECT (not INSERT, UPDATE, or DELETE) from public tables not in the write authorization matrix
- **AND** this includes `public.model_catalog`, `public.token_limits`, and any future public tables that do not have explicit write grants

#### Scenario: Adding new public tables to the matrix
- **WHEN** a new public table is created by a migration and butlers need to write to it
- **THEN** a subsequent core migration SHALL add targeted GRANT statements for that table to all butler runtime roles
- **AND** the write authorization matrix in this spec SHALL be updated

### Requirement: Connector Role Enforcement
Connectors SHALL use the `connector_writer` role for database access, enforced via the same SET ROLE mechanism as butler roles.

#### Scenario: Connector SET ROLE
- **WHEN** a connector process creates an asyncpg connection pool
- **THEN** it passes a `setup` callback that executes `SET ROLE "connector_writer"` on every connection acquire
- **AND** this grants the connector: full CRUD on `connectors.*` tables, SELECT on all public tables, and the same targeted write grants on public tables as butler roles

#### Scenario: Connector role verification
- **WHEN** a connector starts up
- **THEN** it verifies `connector_writer` exists in `pg_roles`
- **AND** if the role does not exist, it logs a warning and operates without SET ROLE (same fallback as butler roles)

#### Scenario: Connector role utility module
- **WHEN** a connector needs SET ROLE enforcement
- **THEN** it imports `connector_setup_role` from `src/butlers/connectors/db_role.py`
- **AND** the utility provides a pre-built asyncpg setup callback and a role verification helper

### Requirement: Fail-Closed Runtime Role Policy

Butler runtime pools SHALL establish their designated role before serving queries in every environment. Missing or unverifiable roles, inability to assume the role, and missing role configuration for a butler schema SHALL fail startup or the affected connection acquire. No development setting SHALL permit shared-user runtime continuation. Every acquire SHALL re-establish the designated role, including after connection reset or revoked membership. Partial resources owned by a failed connect SHALL be closed without returning a usable connection. Diagnostics SHALL omit DSNs, credentials and private driver payloads while preserving the causal exception for internal diagnosis. This SHALL NOT alter connector pools, dashboard DatabaseManager, managed bootstrap, migration provisioning or grants. Independent DND RLS/ACL, singleton and database-time admission checks SHALL remain required; verified runtime role establishment alone SHALL NOT authorize a DND mutation or durable admission.

ID: REQ-database-security-012
Source: about/legends-and-lore/rfcs/0006-database-schema-and-isolation.md (Database Connection Scoping); bu-wws1eq recorded owner decision (2026-10-21)
Scope: v1-mandatory

#### Scenario: Runtime role cannot be established
- **WHEN** a butler schema lacks its designated role configuration, or role verification or assumption fails
- **THEN** startup or acquisition refuses before returning a usable runtime connection in every environment
- **AND** owned partial resources are closed and diagnostics omit private values
- **AND** no setting permits shared-user runtime continuation or self-bootstrap

#### Scenario: Unprovable DND admission fails closed
- **WHEN** a caller cannot prove its active runtime role, DND RLS/ACL boundary, singleton guard or database-time revalidation
- **THEN** DND mutation and durable admission refuse before DND row, guard, audit or admission changes
- **AND** migration-owner or shared-user authority does not substitute for the required evidence

#### Scenario: Membership revoked before reacquisition
- **WHEN** an established runtime connection is released and the connecting login loses membership in the designated role
- **THEN** the next acquire refuses before returning the connection or executing caller queries
- **AND** successful prior verification or an SSL retry does not disable the setup callback

### Requirement: Role Membership
The shared database user SHALL be a member of all runtime roles to enable SET ROLE.

#### Scenario: Role membership grant
- **WHEN** the `core_065` migration runs
- **THEN** it executes `GRANT butler_{name}_rw TO CURRENT_USER` for each butler schema
- **AND** it executes `GRANT connector_writer TO CURRENT_USER`
- **AND** this uses `CURRENT_USER` so it works regardless of the migration user's name
- **AND** the grant uses `_execute_best_effort` to tolerate environments where role membership cannot be granted

### Requirement: Reviewed Bootstrap Before Supported Alembic Execution

Every supported database, including ordinary dev, SHALL complete the reviewed `scripts/init-db.sql` using its distinct privileged cluster-superuser bootstrap identity before its first online Alembic migration, and SHALL rerun that managed procedure when its managed role/schema/interface surface changes. Online programmatic and direct Alembic admission SHALL read the actual target database's current catalog before extension, target-schema, version-table or revision mutations; missing, unreadable or untrusted required bootstrap provenance SHALL fail closed with a bounded prerequisite error pointing to `scripts/init-db.sql`. The check SHALL validate required extensions, the current bootstrap-managed runtime-role/schema and migration-membership/default-ACL profile, and the exact trusted protected admin signatures/ownership/definer/search-path profile, without executing installers, issuing grants, changing roles or trusting a writable completion marker. Installer-ready and legitimately finalized protected states SHALL both be accepted: completion may consume one-shot installer grants, and a repeated or second-schema migration SHALL NOT demand those consumed grants when the boundary is correctly finalized. Applied protected migrations SHALL retain their independent state-specific guards. The managed bootstrap SHALL end every normal role it normalizes (the migration login, runtime and connector roles, the optional calendar role and the restore-drill roles) with `NOBYPASSRLS`, so a pre-existing role created with `BYPASSRLS` cannot skip forced row-level security, and the prerequisite check SHALL refuse while any of those roles still has `BYPASSRLS`. The managed bootstrap prerequisite SHALL NOT enable the executor, supply its secret, activate a drill or widen normal migration/runtime privileges; ordinary dev SHALL retain its base-only service selection. Connectivity/authentication errors SHALL remain distinguishable from a successfully inspected missing prerequisite, and diagnostics SHALL omit connection credentials, private row contents and raw SQL values. Supported privileged downgrade operations SHALL retain their existing managed authorization and data-preservation constraints; a bootstrap check SHALL NOT authorize a normal role to perform them. No invocation SHALL run the privileged script blindly before every migration, self-bootstrap, waive provenance or mark a partial migration as complete. The required default-ACL admission profile SHALL cover stable bootstrap authority and own-schema/base privileges; ordinary migration-owned Relationship SELECT defaults on Switchboard SHALL remain outside that profile: applied core_001 revokes them during legitimate bounded replay, and head (core_339) ends with the relationship, messenger and travel runtime roles holding SELECT on `switchboard.message_inbox` alone and no schema-wide Switchboard read or default privilege, so there is no read default for admission to require. Their absence SHALL NOT waive any stable required privilege or attest working runtime read access; actual catalog and effective-role readback SHALL independently distinguish the bounded absent state from the repaired state without trusting a revision, marker or object name as provenance.

ID: REQ-database-security-011
Source: bu-kqnum.8.10 owner decision and clarification (2026-08-15); about/legends-and-lore/rfcs/0006-database-schema-and-isolation.md; scripts/init-db.sql; REQ-database-security-006
Scope: v1-mandatory

#### Scenario: Existing unbootstrapped core_195 is refused before side effects
- **WHEN** a genuine disposable database has the complete historical core chain applied through core_195 and lacks trusted managed bootstrap provenance, and its ordinary migration login requests an online upgrade
- **THEN** admission fails with the bounded bootstrap-prerequisite error naming `scripts/init-db.sql`, while separate readback confirms unchanged core_195 tracking, planted application data and the extension/schema/version/object inventory captured before the request

#### Scenario: Managed bootstrap permits the same existing database upgrade
- **WHEN** the distinct disposable bootstrap superuser successfully runs the checked-in fail-fast `scripts/init-db.sql` for that database and its actual normal migration login, with no executor secret or enablement, and the normal login retries the upgrade
- **THEN** core_196 and the requested supported later revisions complete, a separate normal-login readback witnesses the expected revision and planted data, and genuine runtime-role controls retain the protected interface restrictions

#### Scenario: First fresh online migration requires bootstrap
- **WHEN** a fresh supported database is inspected through either the programmatic runner or direct online Alembic entry point before its first migration
- **THEN** absent prerequisites refuse before extension, schema or version-table DDL, whereas the same request after the real managed bootstrap succeeds without requiring migration-created protected tables to exist in advance

#### Scenario: Finalized repeated and multi-schema migrations remain valid
- **WHEN** the first schema has legitimately finalized the protected interfaces and consumed their one-shot installer grants, and the normal login repeats its upgrade or upgrades another target schema with multiple known chain heads
- **THEN** read-only admission accepts the legitimate finalized state, all-chain revision resolution and per-schema tracking remain correct, planted data survives, and no installer privilege is restored or privileged bootstrap repeated automatically
- **AND** a genuine checked-init, bounded core_076 and second-schema continuation remains admitted while the ordinary Relationship-to-Switchboard read default is absent, required own-schema privilege loss still refuses without catalog changes, and head repair (core_339) restores actual runtime SELECT on `switchboard.message_inbox` only, with no Switchboard read default and no other Switchboard table readable, without losing the planted row

#### Scenario: Normal roles end bootstrap without BYPASSRLS
- **WHEN** a normal runtime, connector or migration role already exists with `BYPASSRLS` and the managed bootstrap runs
- **THEN** the role ends `NOBYPASSRLS` and a rerun changes nothing, so the forced-RLS DND boundary again filters that role's direct DML
- **AND** until the bootstrap is rerun, online admission refuses with a bounded "missing or untrusted" prerequisite error, and passes once the role is normalized

#### Scenario: Partial bootstrap and misleading objects do not satisfy admission
- **WHEN** required managed catalog entries are absent or have wrong ownership, signatures, definer mode, pinned search path, membership or required privileges, including a caller-owned lookalike, a temporary/catalog shadow, or a caller-writable completion marker
- **THEN** admission refuses before migration side effects using qualified catalog identities, with a genuinely bootstrapped companion accepted; unchanged private authority objects and data are witnessed independently

#### Scenario: Managed surface change requires privileged rerun
- **WHEN** the reviewed bootstrap and its checked-in prerequisite profile gain a managed role/schema/interface surface that is absent from an existing supported database
- **THEN** the next online admission reports the missing prerequisite and permits retry only after the authorized managed bootstrap rerun; changing comments, a caller label or an unrelated migrated revision cannot satisfy that profile

#### Scenario: Dev service selection and role safety remain independent
- **WHEN** an ordinary dev database is bootstrapped and migrated without selecting the protected restore-drill overlay or providing an executor secret
- **THEN** its normal migration and runtime roles remain nonsuperuser without self-bootstrap or recovery-owner membership, the executor remains unenabled, and base-only services can proceed without weakening the isolated executor or dashboard read-only boundary

#### Scenario: Downgrade and operational failures retain their boundaries
- **WHEN** an online operation encounters connection failure, insufficient catalog visibility, a normal-role request to cross a protected downgrade boundary, or an authorized managed privileged downgrade followed by rebootstrap and upgrade
- **THEN** errors remain truthful and sanitized, unreadable provenance never admits migration, normal roles cannot drop the protected boundary, and only the existing authorized disposable privileged sequence may complete with its actual revision/data state independently read back

### Requirement: Calendar Event Revisions Are Writer-And-Chronicler Only

`connectors.calendar_event_revisions` SHALL grant `connector_writer` only `SELECT` and `INSERT` and
`butler_chronicler_rw` only `SELECT`; no other role, `PUBLIC` included, SHALL hold any privilege on
it, because it keeps verbatim titles, locations and attendees. The connectors schema's default
privileges SHALL be revoked for it at creation and after every `scripts/init-db.sql` bootstrap
replay, and a trigger SHALL refuse `UPDATE`, `DELETE` and `TRUNCATE`.

ID: REQ-database-security-017
Source: bu-uhbhzq.1 (run 24 move 1), slice S2; owner decision 2026-11-22 (run24-calendar-journal = D)
Scope: v1-mandatory

#### Scenario: Only the writer and Chronicler can touch the journal

- **WHEN** the table's ACL is read after migration or after a bootstrap replay
- **THEN** it shows `connector_writer` with SELECT and INSERT, `butler_chronicler_rw` with SELECT, and no other grantee

### Requirement: Single Replication Role And Owner-Only Surface Controls
Among Butlers-managed roles, the primary database SHALL have exactly one role with the `REPLICATION` attribute, `butlers_projection_publisher`; the CNPG superuser `postgres` and the CNPG-managed `streaming_replica` role are the only other roles allowed to hold it. The publisher SHALL be `LOGIN NOINHERIT`, hold `CONNECT` on `butlers`, `USAGE` on exactly the schemas and `SELECT` on exactly the tables published by `butlers_public_v1`, own no schema, have no `CREATE` privilege, and be a member of no runtime role group; and no role SHALL be a member of the publisher (`pg_auth_members` SHALL hold no row whose `roleid` is the publisher), because a member could `SET ROLE` to it and decode WAL through the SQL slot functions. `scripts/init-db.sql`, which the owner runs as the superuser, SHALL grant that `CONNECT` and sync that `USAGE` and `SELECT` from `pg_publication_tables`, revoking both everywhere else, and the owner step SHALL repeat the sync. Bootstrap normalization and restore-drill guards SHALL keep forcing `NOREPLICATION` on every other Butlers-managed role and SHALL name this role as the only exception. Because a `REPLICATION` role can decode every change in the database regardless of its table grants, the publisher SHALL have no credential at all: `rolpassword` SHALL be NULL, and no `pg_hba` rule SHALL admit it by certificate, so certificates are excluded by `pg_hba` rather than by their absence. It SHALL log in only over the instance's local socket by peer authentication through the CNPG `local` `pg_ident` map, which SHALL hold exactly `local postgres postgres` and `local postgres butlers_projection_publisher`; `host all butlers_projection_publisher all reject` SHALL precede CNPG's catch-all, so every TCP login as the publisher is refused; and no `pg_hba` entry SHALL name the `replication` pseudo-database for it. A contract test and a live check SHALL assert these database facts and the absence of members; the live check's database half needs the superuser and SHALL run inside the owner step's guard and after each `init-db.sql` run. The live check's Kubernetes half SHALL read no Secret data: it SHALL assert that the CNPG `Cluster` resource's managed-role entry for the publisher names no `passwordSecret` and that no ExternalSecret spec in `butlers-<env>` or `butlers-public-<env>` names the publisher. A critical alert SHALL fire when the primary holds a logical replication slot that is neither the subscription's slot `butlers_public_sub` nor one of the current subscription's table-sync slots (`pg_<suboid>_sync_<relid>_<sysid>`, while that table is not yet in state `r`), or a logical slot whose output plugin is not `pgoutput`; physical slots, such as those CNPG manages for its standbys, SHALL NOT trigger it. The role `mcp_subscription_owner` (`LOGIN`, member of `pg_create_subscription` and `mcp_projection_owner`) keeps its login and password copies at the owner's choice (OD15), but no Butlers workload SHALL mount or use that credential, and no rendered Butlers chart SHALL reference the Secret `postgres-mcp-subscription-owner-user`. Schema `mcp_surface` (tables `controls` and `manifest_state`) SHALL sit outside `public`, SHALL be readable by the publisher for replication. `mcp_surface.manifest_state` SHALL be writable only by the migration role, through `butlers public-mcp reconcile`; `mcp_surface.controls` SHALL be writable only by the migration role (used by `butlers public-mcp disable|enable`) and by the dashboard API's database role for its owner route, which SHALL have no write on `manifest_state`. The Relationship runtime role SHALL have `USAGE` on the schema and `SELECT` on `mcp_surface.controls` only, so the proposal importer can honour the switches. Every other runtime role's privileges on the schema SHALL stay revoked, and no runtime role SHALL be able to write it, across a bootstrap rerun.

ID: REQ-database-security-016
Source: RFC 0039 D3 (same-instance subscription; the owner step) and D9 (roles; the publisher is primary-read-all and has no credential; residual risk: superuser-equivalent access to the instance); owner decisions OD10, OD14 and OD15; [Observed] homelab PR Tzeusy/homelab#40 (`pg_hba_file_rules` and the `local` `pg_ident` map on `postgres-dev`); [Observed] `postgres-dev` 2026-11-04 (the publisher has no `CONNECT` on `butlers`, `USAGE` on no Butlers schema, and no members); [Observed] PostgreSQL 17 `CheckSlotPermissions` (checks the current user's `REPLICATION` attribute) and tablesync slot naming; scripts/init-db.sql NOREPLICATION normalization; craft-and-care/security-and-secrets.md Privilege and Boundary Discipline
Scope: v1-mandatory

#### Scenario: Only the publisher can replicate among Butlers roles
- **WHEN** the role catalog is inspected after a bootstrap rerun
- **THEN** the roles with `rolreplication = true` SHALL be exactly `butlers_projection_publisher`, `postgres` and `streaming_replica`

#### Scenario: A second replication role is refused
- **WHEN** any other Butlers-managed role is given `REPLICATION` and the bootstrap or restore-drill guard runs
- **THEN** the guard SHALL fail and name the role

#### Scenario: The publisher logs in only by local peer authentication
- **WHEN** the contract test inspects `pg_hba_file_rules` and `pg_ident_file_mappings` on the primary
- **THEN** the only rule that can admit `butlers_projection_publisher` SHALL be the CNPG `local all all peer map=local` rule, `host all butlers_projection_publisher all reject` SHALL precede the catch-all, no rule naming `replication` SHALL admit it, and the `local` map SHALL hold exactly its two lines

#### Scenario: A TCP login as the publisher is refused
- **WHEN** any client connects over TCP to `butlers` as `butlers_projection_publisher`, from any address
- **THEN** `pg_hba` SHALL reject the connection

#### Scenario: No publisher credential exists anywhere
- **WHEN** the live check runs inside the owner step's guard and against the CNPG `Cluster` resource and the ExternalSecret specs
- **THEN** the publisher's `rolpassword` SHALL be NULL, its CNPG managed-role entry SHALL name no `passwordSecret`, no ExternalSecret spec in `butlers-<env>` or `butlers-public-<env>` SHALL name the publisher, and the check SHALL read no Secret data

#### Scenario: No role can become the publisher
- **WHEN** any role is granted membership in `butlers_projection_publisher` and the contract test or the owner step's live check runs
- **THEN** it SHALL fail and name the member, because `pg_auth_members` must hold no row whose `roleid` is the publisher

#### Scenario: The publisher can run the initial copy
- **WHEN** `init-db.sql` or the owner step has synced the publisher's grants and the subscription starts its initial copy
- **THEN** the publisher SHALL hold `USAGE` on exactly the schemas of `pg_publication_tables` for `butlers_public_v1` and `SELECT` on exactly its tables, and every table's copy SHALL complete without `permission denied for schema`

#### Scenario: Only reconcile writes the manifest digest
- **WHEN** the dashboard API's database role tries to update `mcp_surface.manifest_state`
- **THEN** the update SHALL fail with `insufficient_privilege`, while its update of `mcp_surface.controls` SHALL succeed

#### Scenario: No Butlers workload uses the subscription owner's credential
- **WHEN** the `butlers` and `butlers-public-mcp` charts are rendered
- **THEN** no pod, volume or environment entry SHALL reference `postgres-mcp-subscription-owner-user`

#### Scenario: An unexpected slot raises a critical alert
- **WHEN** a logical slot using the `test_decoding` plugin, or any logical slot other than the subscription's slot and its current table-sync slots, is created on the primary
- **THEN** a critical alert SHALL fire naming the slot

#### Scenario: An initial copy does not raise the slot alert
- **WHEN** the owner step's first sync or rebuild runs and the subscription creates `pgoutput` table-sync slots named `pg_<suboid>_sync_<relid>_<sysid>` for its own oid
- **THEN** the unexpected-slot alert SHALL NOT fire for them

#### Scenario: The importer can read the switches but not write them
- **WHEN** the Relationship runtime role selects from `mcp_surface.controls` and then tries to update it
- **THEN** the select SHALL succeed and the update SHALL fail with `insufficient_privilege`

#### Scenario: Butlers cannot flip kill switches
- **WHEN** any butler runtime role inserts or updates `mcp_surface.controls`, including after a bootstrap rerun
- **THEN** the write SHALL fail with `insufficient_privilege`

## Source References
- Non-Negotiable Rule 3 (MCP-only inter-butler communication; SET ROLE is the database-level enforcement mechanism)
- Non-Negotiable Rule 1 (User-federated; the owner controls the database, while runtime isolation fails closed)
- RFC 0006 (Database Schema and Isolation; defines the schema topology, role naming, and ACL structure that this spec enforces at runtime)
- RFC 0004 (Identity; public schema identity tables are in the write authorization matrix)
- RFC 0009 (Context Bus; `public.user_context` write grants)
- Non-Negotiable Rule 3 (cross-domain access; RFC 0039 names the replication role and projection as the one guarded exception), `about/heart-and-soul/vision.md`.
- `about/heart-and-soul/security.md`, schema isolation, as amended by RFC 0039.
- RFC 0006 (database schema and isolation) and RFC 0039 (`about/legends-and-lore/rfcs/0039-public-mcp-read-surface.md`), D3 and D9; owner decisions OD14 and OD15.
