# Migration Patterns

> **Purpose:** Explain how Alembic migrations are organized, discovered, and executed across core, module, and butler-specific chains.
> **Audience:** Developers adding new tables or modifying schema.
> **Prerequisites:** [Schema Topology](schema-topology.md), basic Alembic knowledge.

## Overview

Butlers uses Alembic for schema migrations with a **multi-chain branching model**. Instead of a single linear migration history, each migration domain (core infrastructure, individual modules, individual butlers) maintains its own independent revision chain. The daemon runs all applicable chains at startup via a programmatic API -- no CLI invocation required.

## Chain Types

### Core Chain

Location: `alembic/versions/core/`

The core chain manages shared infrastructure tables used by all butlers:

- `state` -- KV state store
- `scheduled_tasks` -- Cron scheduler
- `sessions` -- Session log
- `butler_secrets` -- Credential store
- `public.entities`, `public.entity_info` -- Entity graph
- `public.google_accounts` -- Google OAuth registry
- `ingestion_events` -- Switchboard ingestion log
- `model_catalog` -- LLM model definitions

Core migrations use the branch label `"core"` and revision IDs like `core_001`, `core_002`, etc.

### Module Chains

Location: `src/butlers/modules/<module_name>/migrations/`

Each module that needs its own tables maintains a migration chain within its source directory. The migration runner discovers these automatically by scanning `src/butlers/modules/*/migrations/` for directories containing `.py` files.

Example: the memory module at `src/butlers/modules/memory/migrations/` has 25+ revisions (branch label `"memory"`) creating tables like `episodes`, `facts`, `rules`, `entities`, `predicate_registry`, etc.

A module migration file follows this structure:

```python
"""memory_baseline"""
revision = "mem_001"
down_revision = None
branch_labels = ("memory",)
depends_on = None

def upgrade() -> None:
    op.execute("CREATE TABLE IF NOT EXISTS episodes (...)")

def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS episodes CASCADE")
```

Key conventions:
- `branch_labels` is set on the first revision in the chain (the root).
- `down_revision` chains within the module (e.g., `mem_002` has `down_revision = "mem_001"`).
- Migrations use raw SQL via `op.execute()` rather than Alembic's ORM-based operations.

### Butler-Specific Chains

Location: `roster/<butler_name>/migrations/`

Individual butlers can have their own migration chains for butler-specific tables. These are discovered by scanning `roster/*/migrations/` directories. Module chains take precedence if both exist for the same name.

## Discovery and Resolution

The `butlers.migrations` package (`src/butlers/migrations/__init__.py`) handles chain discovery:

1. **`_discover_module_chains()`** -- Scans `src/butlers/modules/*/migrations/` for Python files.
2. **`_discover_butler_chains()`** -- Scans `roster/*/migrations/` for Python files.
3. **`get_all_chains()`** -- Returns all chains in order: shared chains (`["core"]`) first, then module chains, then butler-specific chains. Duplicates are excluded.

The `_resolve_chain_dir()` function maps a chain name to its filesystem path:
- `"core"` resolves to `alembic/versions/core/`
- Module names resolve to `src/butlers/modules/<name>/migrations/`
- Butler names resolve to `roster/<name>/migrations/`

## Schema-Scoped Migration Execution

When running migrations, the target schema can be specified. This is critical for the multi-schema topology:

```python
await run_migrations(db_url, chain="all", schema="general")
```

When a schema is specified:
- Alembic's `version_table_schema` option is set so `alembic_version` tracking lives within the target schema.
- A custom `butlers.target_schema` option is passed through for migrations that need to create schema-qualified objects.

The `run_migrations()` function iterates through resolved chains and calls `command.upgrade(config, f"{chain}@head")` for each.

## Version Location Configuration

Alembic's `version_locations` setting is always configured with ALL known chain directories, regardless of which chain is being upgraded. This ensures Alembic can resolve every revision in `alembic_version` even when upgrading a single branch. Without this, cross-chain references would fail resolution.

## Migration Ordering at Startup

The butler daemon startup sequence runs migrations in this order:

1. Core migrations (`chain="core"`)
2. Butler-specific migrations (if `has_butler_chain(butler_name)` returns True)
3. Declared module migration directories, in dependency order, excluding the already-run butler chain

Each chain is upgraded to its head independently. Alembic tracks which revisions have been applied per-chain in the `alembic_version` table within the target schema.

## Writing New Migrations

To add a migration to an existing module chain:

1. Create a new Python file in the module's `migrations/` directory.
2. Set `revision` to a unique ID (convention: `<prefix>_<number>`).
3. Set `down_revision` to the previous revision in the chain.
4. Do NOT set `branch_labels` (only the root revision has this).
5. Implement `upgrade()` and `downgrade()` using `op.execute()` with raw SQL.

To create a new module migration chain:

1. Create `src/butlers/modules/<name>/migrations/` directory.
2. Create `__init__.py` (empty).
3. Create the first migration with `branch_labels = ("<name>",)` and `down_revision = None`.
4. CLI and daemon discover the non-empty directory through `get_module_migration_chains()`; no hook override is needed.

### Granting to runtime roles

Never spell the runtime-role fleet out by hand. A literal "every butler" tuple
freezes the fleet on the day it was written: the lists written before the
concierge existed all omit `butler_concierge_rw`. Grant through
`butlers.db_authority.roles`: `butler_roles()` (every `butler_<schema>_rw`,
derived from `roster/*/butler.toml`) or `runtime_roles()` (those plus
`connector_writer`). Both raise rather than return a partial list when the
roster is unreadable. A narrow, deliberate reader list (one or two named
butlers) stays literal.

`tests/config/test_literal_role_list_ratchet.py` fails on a new literal fleet
list in a revision: seven or more runtime roles or roster schema names in one
tuple, list or set, or seven or more roles in one SQL string. Existing sites are
frozen in its baseline, which only shrinks. `tests/config/test_db_authority_roles.py`
holds the four fleet arrays in `scripts/init-db.sql` and
`butlers.bootstrap_prerequisite._BUTLERS` equal to the roster.

### Public grant manifest

`butlers.db_authority.grants.PUBLIC_RELATIONS` has one row per `public`
relation stating each runtime role's table privileges. A migration that creates
a `public` table, view or partitioned parent adds its row in the same PR;
partitions follow their parent. Most rows are still `LEGACY_FLEET_DML`, the
blanket DML `scripts/init-db.sql` grants: an unreviewed inheritance waiting for
a per-table decision, not an approval. Boundary rows (DND fencing, the
runtime-attention outbox, cost claims, consolidation runs, `state`) are spelled
out with a reason so a deny-by-default rebuild cannot widen them.

Rows record migration intent: what a freshly migrated database grants. Where an
`init-db.sql` replay re-widens (or otherwise changes) a relation, its row also
carries the replay result and is listed in `REPLAY_WIDENED`. A migration that
narrows a `public` table must therefore add a boundary or replay-widened row, not
leave the legacy blanket in place.

`tests/integration/test_db_authority_grants_catalog.py` diffs a migrated
database against the manifest, before and after an `init-db.sql` replay.
`butlers db check-grants` runs the same read-only, content-blind diff against
a real database (`--database`, default `butlers`) and exits non-zero on any
difference. A deployed database has been through init-db replays, so pass
`--after-init-db-replay` to compare with the replay result. `butlers db apply-grants`
(below) converges a database to the manifest; removing init-db's blanket grants is a
later slice of bu-dss7he.6.

The CNPG-managed `butlers_projection_publisher` (RFC 0039 D9) is declared beside the runtime
roles, not among them: `PROJECTION_PUBLISHER` and `publisher_relations()` state that it holds
`SELECT` on exactly the `public` tables of the projection manifest, and nothing once
publication `butlers_public_v1` does not exist. `butlers db check-grants` diffs it too, and
skips it where the role is absent (Compose, testcontainers).

CNPG's metrics exporter is declared the same way, as `CNPG_METRICS_EXPORTER`: it holds `CONNECT`
on the database, granted by `init-db.sql` when the role exists, and no privilege on any `public`
relation, so it has no manifest row. The manifest is relation-level, so neither
`check-grants` nor `apply-grants` reads or revokes that database grant.

`butlers db apply-grants` converges a live database to the manifest: it revokes
whatever exceeds a row (the migration-intent ceiling) and grants only what the
row and an `init-db.sql` replay both allow, so it narrows and never re-grants a
privilege the bootstrap removed. The default is a dry run that prints one
REVOKE/GRANT line per change (relation, role and privilege names only);
`--execute` runs it in one transaction under an advisory lock and rolls back
unless a re-plan is empty. Relations the connecting login neither owns nor is a
member of (definer-owned boundary tables) cannot be revoked by it, so their
changes print as `SKIPPED (login does not own it)` and are never claimed;
the [migrator login](migrator-login.md) transfer leaves purpose-owned relations
with their owners, so these stay skipped. Column-level grants are outside the
manifest: a table-level REVOKE drops them, so apply snapshots and restores them
and fails if they differ afterwards. A plan containing GRANT lines (widening) is
refused under `--execute` unless `--allow-grants` is passed. The migrations initContainer runs the dry run on every
deploy and `--execute` only when `database.applyGrants` is true (off by default;
enabling it is an owner act).

### Database-global protected public boundaries

Core migrations may be replayed once for each target schema even when they
create a database-global `public` object. Such a migration must be guarded and
idempotent: the first target installs the object and every later target proves
the finalized catalog shape before it no-ops. Do not add an accidental
dependency on a specialist schema merely because a Switchboard consumer will
arrive later.

When the object needs a constrained `SECURITY DEFINER` interface, keep the
ordinary migration login out of its ownership. Stage a fixed, privileged
bootstrap installer in `scripts/init-db.sql`, transfer ownership to a
membership-free NOLOGIN definer role, pin the function search path, revoke
`PUBLIC` before specific grants, and verify the final catalog in the migration.
The bootstrap must also run a post-baseline ACL finalizer on each init-db rerun:
the repository's legacy broad public-table/default grants otherwise reappear.

### SECURITY DEFINER search path

Every `SECURITY DEFINER` function sets `search_path = pg_catalog, pg_temp`,
exactly. Any other value is a hijack surface:

- A schema on the path that a less-privileged role can `CREATE` in lets that
  role plant a better-matching overload. `public` is `CREATE`-able by the
  migration login, and a butler schema is `CREATE`-able by its runtime role. An
  exact `format(text, text)` beats the catalog's variadic `format`, and it then
  runs as the definer's owner.
- Leaving `pg_temp` implicit, as in `pg_catalog` alone, is no better. An
  implicit `pg_temp` is searched first for relation and type names.

The body must therefore schema-qualify every relation and every non-catalog
function. A body that needs its own schema resolves it once, at migration time,
and bakes it in as a literal. `current_schema()` inside a pinned definer
returns `pg_catalog`. See `roster/switchboard/migrations/039_pin_definer_search_paths.py`.
Other `proconfig` entries, such as `row_security=on`, are fine.

`butlers.core.definer_search_path.is_pinned()` is the one predicate for this
rule. `tests/migrations/test_definer_search_path_pins.py` applies it to every
definer in `pg_proc` after the bootstrap and every definer-bearing chain, with
an empty allowlist. A chain that gains its first definer must be added to that
guard's bootstrap, and the guard fails until it is.

Durable evidence is not a disposable fixture. A downgrade may remove a
protected boundary only when it is empty and has no active consumer; a nonempty
outbox must refuse rollback with forward-remediation guidance. Avoid foreign
keys/cascades to mutable source records when the evidence must survive source
catalog or attempt deletion.

`core_291` applies this rule to the shared ambient projection grant store. Its
transaction advisory lock serializes the schema-version census with other
291 upgrades and downgrades. A schema leaving 291 retains the entire table,
rows, owner, RLS, policies and ACLs while another schema is still at 291 or
later. An unknown core revision or missing current consumer refuses rollback
with migration-history remediation. Exclude only the literal reserved `pg_`
namespace prefix from the census: supported user schemas such as `pgpeer` and
`pga` remain consumers. SQL `LIKE 'pg_%'` also matches those user schemas because
its underscore is a wildcard. The last consumer takes an exclusive table
lock before checking emptiness, so minting cannot race an empty-store drop.
Any row, including a revoked grant, refuses rollback with roll-forward guidance;
revoking grants does not erase their history or authorize deletion. Only a
genuinely empty store without another migrated consumer can be removed. Reapply
291 as the established ordinary migration owner to recreate an empty store with
its existing creator ACLs. Full-chain peer-schema replay uses the original
ordinary migration login: core196 proves the exact finalized read-only interface
for that caller and skips its absence-only installer. A bootstrap superuser
defeats that normal-caller proof and re-enters the installer, which correctly
refuses pre-existing authority objects. Keep managed rollback/catalogue
observation separate from full-chain replay; do not stamp past the installers or
broaden the ordinary login to make a fixture pass.

A string literal inside a stored function body is not reachable the way a schema
object is. `ALTER ... RENAME` is expressible against an existing object, so a
rename converges through a finalizer that re-runs; a literal baked into the text
a one-shot upgrader emits does not, and editing that upgrader reaches fresh
bootstraps only. Define such a body once, in a bootstrap-owned installer both the
one-shot upgrader and the re-runnable finalizer call — see
`runtime_attention_admin.install_legacy_debounce_marker()` — so the two paths
cannot drift. `CREATE OR REPLACE FUNCTION` preserves the OID, owner, and ACL, so
triggers stay bound across the rewrite. Adopt the body *after* the finalizer's
rename step has proven the object exists; adopting it first would let a missing
rename create a second function under the new name while the trigger still points
at the old OID, which looks like convergence and is not. And rewrite the body, not
the rows: a backfill corrects history and then drifts again on the next insert, so
assert on a row written *after* the change, never on historical rows alone.

A later revision can make a teardown one-way. When that happens, record it in the operator
documentation for the subsystem: a rollback that a database can no longer perform is unavailable,
not merely untested. The runtime-attention boundary is the worked example; see the
[Runtime Attention runbook](../operations/runtime-attention.md#stop-paging).

## Verification

To confirm the migration chain structure described here matches the running system:

```bash
# 1. Core migration chain is at head in each butler's schema
psql -h localhost -U butlers -d butlers -c \
  "SELECT version_num FROM general.alembic_version;"
# Expected: the latest core_NNN revision (check alembic/versions/core/ for the highest number)

# 2. Module migration chains are tracked separately
psql -h localhost -U butlers -d butlers -c \
  "SELECT version_num FROM general.alembic_version;"
# Expected: multiple rows if module chains are active (one per chain at head)

# 3. Migration runner applies all chains at startup without error
butlers db migrate --only general 2>&1
# Expected: output for each chain (core, memory, etc.) showing "Already at head" or migration steps

# 4. Discovered module chains match source directories
python3 -c "
from butlers.migrations import get_all_chains
chains = get_all_chains()
print(chains)
"
# Expected: list starting with "core" followed by module names and butler names

# 5. Module migration file follows the branch-label convention
grep -r "branch_labels" src/butlers/modules/memory/migrations/ | head -5
# Expected: only the FIRST (root) migration file contains branch_labels = ("memory",);
# subsequent files have no branch_labels

# 6. New migration does not break existing butler on upgrade
uv run pytest tests/test_migrations.py -q --tb=short 2>&1 | tail -20
# Expected: all migration integrity tests pass
```

## Metadata visibility and evidence-preserving rollback

The core smoke comparison reads `information_schema.columns` through the ordinary
migration login. `Tables only in fresh DB` is a privilege-filtered inventory
observation. A missing entry can mean that the object exists under another creator
without effective table privileges; it does not establish that downgrade failed to
recreate the table. Diagnose this in a disposable database with a positive qualified
administrative catalog witness. Record the session and effective role, table owner,
effective and inherited privileges, database/schema ownership, per-creator default ACLs, enabled/forced RLS,
and the function owner, EXECUTE grants and pinned search path separately.

The initial core_255 correction in PR #4347 changed two independent behaviors at
once: it added a targeted Switchboard table grant and retained `insight_amendments`
on downgrade. The historical initial source dropped an empty amendment table;
managed bootstrap then recreated it under its own owner. The ordinary migration
login's default privileges applied to its own creations, not the bootstrap creator.
Both a grant-only control and a keep-only control must therefore accompany the
initial-source reproduction. Retention can mask the inventory failure by preserving
ownership and ACLs. That does not make retention the cause of correct grants.

The documented decision is to keep the current core_255 migration unchanged. Its
narrow grant already exposes bootstrap-created amendment metadata through the
ordinary login's configured inherited Switchboard membership. Actual runtime
`SET ROLE` identities still face the Switchboard row policy, including after two
production `init-db.sql` replays re-widen public DML. Metadata equality, row visibility,
DDL ownership and SECURITY DEFINER execution are four separate checks. Runtime table
grants do not confer ownership needed to ALTER a bootstrap-created table. DROP has
an additional schema-owner authority: in the fresh PostgreSQL 17 fixture, the
ordinary login owns its database and implicitly owns `public` through
`pg_database_owner`. It can drop bootstrap-owned contained objects without being
able to ALTER the table or REPLACE the functions. These are separate operations,
not a reason to destroy correction rows. See PostgreSQL's
[database-owner role](https://www.postgresql.org/docs/17/predefined-roles.html),
[DROP TABLE contract](https://www.postgresql.org/docs/17/sql-droptable.html) and
[generic DROP ownership check](https://github.com/postgres/postgres/blob/REL_17_STABLE/src/backend/commands/dropcmds.c).
The core_258 grant convergence and a dynamic-head round-trip remain separate smoke
checks; a passing current head comparison cannot identify which historical change
fixed a core_255 comparison.

Ordinary migration traversal must be tested while the table is still bootstrap
owned, before any ordinary DROP/recreate changes the owner. The current empty
DROP diagnostics with and without the targeted grant both exercise the canonical
`run_migrations(..., chain="core", schema="health")` entrypoint. The exact current
bootstrap-created install also exercises that entrypoint after its complete role
matrix and two `init-db.sql` replays, with all 43 planted rows still present. Only
the independent health version table is positioned at core_254; the already-run
shared predecessors remain intact and core_255 is actually traversed. The tests
record the reached upgrade frame, rejected SQL statement and `42501`, then read
the catalog, rows and version tables through separate connections to prove that
ownership and evidence survived and health did not advance past core_254.
Metadata PASS therefore does not mean ordinary replay succeeds in this current
bootstrap-owned state. The hypothetical empty-DROP controls are diagnostics; the
exact current bootstrap-created replay is an existing failure, not a repaired
supported path. A later ordinary replay over an ordinarily owned retained table
is a separate positive control and does not discharge this failure.

The concrete forward proposal is scoped bootstrap convergence before ordinary
core replay: within the existing privileged bootstrap boundary, resolve the
configured migration identity from `butlers.connecting_user`, guard the qualified
amendment table's existence and converge only its ownership to that trusted
migration identity. Preserve every row, runtime ACL entry, policy and ENABLE/FORCE setting;
retain the existing runtime role matrix and test rollback/durable version state.
This follows the bootstrap's existing contract that Alembic objects belong to the
normal migration user for future ALTER. It requires a separately reviewed
bootstrap change and disposable-PG validation of first install, retained-table
replay, repeated convergence and the same positive/negative role controls.
It is a proposal, not an adopted owner change or a verified repair. No applied
core_255 rewrite, new core allocation, broad grant, DROP or runtime owner privilege
is authorized here. Function-owner convergence landed separately (`bu-jjv2du`; see
Managed amendment-owner convergence below).

A bounded core_255-to-core_254 rollback intentionally retains complete amendment
rows in all four states, while their referenced candidates remain. It removes
candidate `premise` and `delivery_ref`, folds candidate `withdrawn` to `filtered`, and
folds ledger `withdrawn` to `suppressed` and `amended` to `delivered`. Reupgrade cannot
recover the removed candidate fields. The surviving table does not mean that older
code can deliver corrections. From `core_312` the table has no candidate FK, so its rows
also outlive candidate cleanup; the retention rule is in `docs/operations/data-retention.md`.

Retaining a table also does not converge function ownership. A managed-bootstrap
reupgrade can recreate the two definers under the bootstrap owner. An ordinary
schema replay cannot REPLACE those functions and its best-effort DDL can leave the
owner unchanged. In the fresh database-owner fixture, ordinary rollback can DROP
them through schema ownership; the function is then unavailable (`42883`) until
ordinary reupgrade recreates it under the ordinary owner. Record the actual
database/schema authority and function absence or ownership at each step. Do not
extrapolate this DROP authority to a migration login that lacks schema ownership.
The `bu-q7vx1q.33` items were merged into `bu-q7vx1q.32` and settled by `core_312`: caller
validation (the definer inserts only for a resolved `owner_conditions` row with exactly that
source, fingerprint and `resolved_at`), FK lifecycle (the candidate FK is dropped; orphaned
rows settle to `orphaned`) and FORCE RLS (declined: the table owner is the migration role,
so it would change nothing for runtime callers). The definer also pins TimeZone/DateStyle
(session-independent dedup keys) and ignores the caller's summary. Function-owner
convergence is not part of that scope, but `core_312` no longer hides it: its upgrade
asserts that the replacement, the dropped key and the widened CHECK took effect and raises
otherwise, so a database whose definer is bootstrap-owned fails `core_312` until the
privileged bootstrap converges its owner (`bu-jjv2du`, below). This investigation adds no
authority or waiver for that choice.

The real-PG controls live in
`tests/migrations/test_core_255_insight_premise_binding_migration.py`. They use the
complete canonical predecessor chain and bootstrap, a checksum-verified historical
test fixture, isolated empty destructive variants, planted positive row witnesses,
and actual role execution. Source inspection, mock results and collection are not
SQL proof. See the new `Premise Amendment Migration Evidence` requirement in
`openspec/specs/proactive-insight-engine/spec.md` for the bounded contract.

### Managed amendment-owner convergence

The diagnostic narrative above records the bootstrap-owned state before this follow-up. The
managed privileged `scripts/init-db.sql` producer now classifies the exact
`public.insight_amendments` relation before any durable DDL/DCL. It requires the existing
configured ordinary LOGIN identity, refuses a runtime/connector/recovery target or third owner,
and treats absence as a first-install no-op. Catalog snapshots are session-local, initialized by
the initial preflight on every invocation and independently revalidated by the later block; they
confer no caller authority. A refused preflight stops the client before any ownership
transition. The owner block sits after the existing role/schema/ACL block and before the restore
interface boundary. Only the current bootstrap owner may transfer the fixed table under `ACCESS
EXCLUSIVE MODE NOWAIT`; the block rechecks its OID, ordinary persistent kind, owner and target
under the lock. Already-target ownership performs no ownership DDL.

This is an explicit privileged managed-bootstrap step before ordinary canonical replay, not an
automatic runtime elevation or a repair by DROP/recreation. PostgreSQL changes owner references
in table/column ACL grantor and grantee fields and may consolidate duplicates. Index, TOAST and
owned-sequence ownership follows the table. These expected effects are measured separately from
unchanged row values, logical definitions, FK, runtime effective privileges/grant options,
policies and RLS flags. The trusted migration owner bypasses the current non-FORCE RLS as an
owner; actual runtime `SET ROLE` acquisitions must retain their own row and write restrictions.
The same atomic block then converges the table's two core_255 SECURITY DEFINER functions,
`public.enqueue_premise_amendments(text, text, timestamptz, text)` and
`public.resolve_finance_bill_status(uuid)` (`bu-jjv2du`). The rule is the table's: an absent
function or one the target already owns is a no-op, only the bootstrap owner is transferred
(`ALTER FUNCTION ... OWNER TO`, which keeps the body, `proconfig` and EXECUTE grants; owner
references in the ACL follow the new owner), and a third owner refuses in the read-only preflight
and again in the block. They converge only while the table exists, because core_255 installs them
with it. Without this, a bootstrap-owned definer runs as the superuser and blocks every ordinary
`CREATE OR REPLACE`, and `core_312` fails loud. Run the bootstrap before migrating: dev's
`bootstrap-dev` does it on every deploy; prod's operator runs `scripts/init-db.sql` before
`deploy-prod` ([kubernetes-deployment.md](../operations/kubernetes-deployment.md)). Ownership is
not caller authority: the definer still verifies its caller's claim (core_312).

The existing real-PG node preserves its 43-row/45-role/six-variant/two-replay historical failure
by neutralizing only the uniquely delimited owner block in a complete source-bound fixture. Its
original DBAPI helper is unchanged: one `cursor.execute(whole_source)` in autocommit uses a
multi-statement implicit transaction. That historical species cannot prove the documented
psql-file prefix commits. Separate controls invoke the unmodified regular file with `psql -X -v
ON_ERROR_STOP=1 -f`, then ordinary dynamic-head migrations and different-connection data/version
readback. A byte-identical, two-chunk `-f -` scheduling control delivers the complete legacy
prefix, observes its planted schema grant committed, acquires an external lock and supplies the
unchanged suffix. It must reach the late NOWAIT error, release the external lock before target
readback, and retain the earlier committed grant while the owner block stays atomic. Precisely
bound source-copy identity/rollback diagnostics are labelled separately from both unmodified
producer species. Child deadlines include bounded kill, concurrent pipe draining and reap; no
raw client diagnostics or credentials become receipts.

A passing source/static/collection check is not SQL proof. Hosted normal run
[37869001709](https://github.com/tzeusy-org/butlers/actions/runs/37869001709) at source
`6ab2c0255650753cb915f1e40168ec36d0c061a7` passed all five owning PostgreSQL cases without
skips. Its populated-state node reached both Health and General dynamic heads, the separate
readbacks, all historical controls, unmodified regular-file psql success, staged late NOWAIT,
identity/race/rollback refusals and released-lock restored positives. Independent SOURCE and
preparation review qualified these controls for normal own native sync/archive. Fresh final-head
normal and independent review, protected validation and actual landing remain required before
this follow-up is called delivered. Applied core_255, the historical q34 assertions and
function/caller/FK/FORCE-RLS hardening scopes remain unchanged; this evidence does not establish
their separate authority contract or equate the trusted migration owner with runtime roles.

## Implementation Notes

- Supported online entrypoints first verify the reviewed bootstrap profile before
  extension, target-schema or version/revision mutations. Ordinary dev is included;
  direct runtime fallback does not waive migration admission. See
  [reviewed bootstrap](reviewed-bootstrap.md) for separate privileged/normal
  identities, genuine core195 repair and finalized repeat/downgrade boundaries.

- Alembic loads every `*.py` in a versions directory, so a stray file with a duplicate `revision`
  breaks the chain even when chain tests only check expected filenames.
- Revision identifiers are global across chains and branches. Parallel branches collide: two PRs
  once both minted `core_164` and merged green. Before publishing a migration, take the next number
  from every live branch (`git ls-remote --heads origin`, then `git ls-tree -r --name-only
  origin/<branch> -- alembic/versions/core/`), not just `origin/main`, and re-run
  `tests/config/test_migration_chain_head.py` against the merge result. The merge queue runs that
  guard on the exact merged tree before anything lands on `main`.
- Head-pinned assertions derive the head: use `butlers.testing.migration.assert_at_chain_head()` or
  `butlers.migrations.get_chain_head(chain)`. An AST guard in `test_migration_chain_head.py` fails a
  literal revision compared with an `alembic_version` read; a deliberate pin carries
  `# pinned-revision: <why>` on the marker line.
- Rollback is not uniform: `core_196` and `core_198` install trusted-bootstrap boundaries whose
  downgrade may refuse. A test that rolls back an old migration bounds its upgrade to the revision it
  owns (`core@<rev>`, or `create_migrated_test_db(..., revisions={"core": "core_NNN"})`), never
  `core@head` then down. `tests/config/test_bounded_revision_downgrade_guard.py` derives the
  boundary set from the migration sources.
- `create_migrated_test_db()` returns the ordinary migration login, which has no privileges on
  `public.runtime_attention_outbox` (FORCE RLS). Read such tables through
  `migration_bootstrap_db_url()` from a module-scoped db-name fixture.
- Core revisions replay against shared `public.*` data whenever a new schema is added, so a CHECK
  replacement in a historical revision must carry the cumulative vocabulary. For
  `attention_ledger`, core168/core241/core255 installers accept all eight adopted outcomes on
  upgrade and downgrade: delivered, coalesced, deferred, suppressed, failed, expired, withdrawn,
  amended. A later forward revision cannot repair an earlier `ADD CHECK` that already fails on
  shared rows. Correct that historical installer; do not stamp past it, drop the CHECK, delete rows,
  or map newer outcomes to make an upgrade pass. Downgrades retain their documented own-value
  folds (168 failed -> deferred; 241 expired -> suppressed; 255 withdrawn -> suppressed and
  amended -> delivered), but their CHECK remains cumulative for other schemas. Prove replay with
  a real-Postgres test that migrates a second schema from base after seeding every current outcome,
  reads ids/count/provenance through a separate connection, and compares the final schema and
  vocabulary with a fresh dynamic-head database. Test downgrade/reupgrade separately at each
  bounded revision, preserving every row and all provenance outside the documented outcome fold.
- A shared-DDL downgrade that counts schema-local consumers selects `alembic_version` namespaces
  with `left(namespace.nspname, 3) <> 'pg_'`, never `NOT LIKE 'pg_%'`: LIKE's `_` is a wildcard, so
  supported names such as `pgpeer` or `pga` would be omitted, undercounting retained consumers and
  dropping shared objects they still use. The core246-305 consumer scans were corrected in place
  (a forward revision cannot change an earlier downgrade); the real-PG pgpeer control in
  `tests/migrations/test_dashboard_job_health_migration.py` executes every core scan and rejects the
  old clause.
- Table rewrites (rename old, create new) keep the old index names on the backup table; new index
  names must not collide.
- `run_migrations` builds its Alembic config through
  `src/butlers/migrations/__init__.py::_build_alembic_config`, which escapes `%` as `%%` in
  `sqlalchemy.url`; percent-encoded libpq options
  otherwise raise `configparser` interpolation errors.
- Compare `timestamptz` with a `DATE` UTC-explicitly: `ts >= (v_month::timestamp AT TIME ZONE
  'UTC')`. A bare `ts >= v_month` promotes through the session `TimeZone`.
- Diagnose cross-process migration failures from the actual child exception. A
  `pg_proc_proname_args_nsp_index` violation in `core_272` is a shared-function
  first-create race, even when observed by a runtime-attention concurrency test.
  Earlier transaction locks are released by intervening autocommit revisions.
  `core_272` therefore acquires its own fixed, `pg_catalog`-qualified transaction
  advisory lock on the migration connection for both upgrade and downgrade,
  retaining it through function DDL, ACL changes and the outer commit or rollback.
  Lock waits are bounded to five seconds, preserving any shorter existing
  `lock_timeout` and restoring it after successful statements. SQL errors retain
  their original class and the outer rollback clears the local timeout. The
  dedicated real-Postgres concurrency owner observes actual waiting backends,
  repeats first-create contention, removes only the serializer as a negative
  control, and checks lifecycle ordering, rollback, bounded refusal and cleanup.
- CLI migration entrypoints (`butlers db migrate`, compose's `migrations` service) apply the same
  module schema override as daemon startup: memory chains honour `[modules.memory].memory_schema`
  (e.g. chronicler's `chronicler_mem`), not the owning butler schema.
- A migration that rewrites enum-like `TEXT` values under a `CHECK` must drop or replace the
  constraint before writing; fresh-schema tests pass either way, live upgrades do not.
- Derive the expected core head from `alembic/versions/core/` in tests, never a pinned constant.
- Two open PRs taking the same `core_NNN`: merge the first, then rebase the second, `git mv` it to
  the next number, repoint `down_revision`, update chain-head literals in tests, and push with
  `--force-with-lease`. Renumber before review so the reviewed head is final.

### SQL and database traps

Moved verbatim from `AGENTS.md` (Database and migrations).

- `tests/contracts/test_schema_reach.py` fences foreign-butler SQL literals across `src/` and
  `roster/`. Its single reasoned allowlist must shrink when reads disappear; stale entries fail.
  Unresolved dynamic relation slots require explicit justification, and the Chronicler router
  retains its stricter zero-foreign-relation rule.

- Public-table GRANTs are not an authority boundary: `scripts/init-db.sql` deliberately re-widens
  them. Tables such as `public.cost_claims` rely on enabled and forced RLS keyed to the runtime role,
  so migration tests must replay bootstrap and write under real `SET ROLE` identities.
- In partitioned-index migrations a blocking `pg_advisory_lock()` waiter can hold a snapshot that
  `CREATE INDEX CONCURRENTLY` waits on. Poll `pg_try_advisory_lock()` in autocommit with the waits
  outside PostgreSQL (see `core_231`).
- Core-chain migrations must tolerate core-only databases: guard cross-schema
  `ALTER/UPDATE/GRANT` with `to_regclass(...)` or `information_schema` checks.
- At runtime under `SET ROLE`, `to_regclass('other_schema.tbl')` raises
  `InsufficientPrivilegeError` instead of returning NULL. Probe reachability first with
  `SELECT COALESCE((SELECT has_schema_privilege(oid,'USAGE') FROM pg_namespace WHERE nspname='<s>'), false)`
  (a subquery: Postgres does not guarantee `AND` short-circuits).
- `src/butlers/db.py` parses `sslmode` from `DATABASE_URL` / `POSTGRES_SSLMODE` for both daemon and
  API pools. With it unset, a STARTTLS `unexpected connection_lost()` retries once with
  `ssl="disable"`.
- asyncpg type traps: bind `datetime.date`/`datetime` objects, never ISO strings, even with a `::date`
  cast (the codec encodes before the cast runs); pass explicit bound values rather than
  `$2 ± interval '1 day'`, which asyncpg can infer as `interval`.
- `ON CONFLICT (cols) DO UPDATE` against a partial unique index must repeat the index's `WHERE`
  predicate.
- Core revisions replay per schema against shared `public.*` data; see migration-patterns for the
  cumulative-CHECK rule.
- The asyncpg JSONB codec encodes write parameters: pass dicts/lists straight to `$N::jsonb`.
  `json.dumps(...)` double-encodes into a JSONB string, and under
  `COALESCE(col, '{}'::jsonb) || $N::jsonb` that corrupts the row into an array. Reads need no
  `json.loads` either.
- Never add a second advisory lock inside `dispatch_outcomes` producers: the `ON CONFLICT DO NOTHING`
  insert already waits on the conflicting transaction.
- Converge a stored-function literal by re-running its installer (the `finalize_interface`
  pattern), never by backfilling rows.
- Never string-match `"does not exist"` to detect a missing table: a missing column matches too.
  Catch `asyncpg.exceptions.UndefinedTableError` for the silent path and log everything else.
- JSONB `||` is right-biased: for creation-wins merges write `new || existing`, not the reverse.
- Any raised exception aborts the whole Postgres transaction, so "catch and continue" inside one
  needs a savepoint (a nested `connection.transaction()` in asyncpg). Absorb one error class only
  (e.g. `InsufficientPrivilegeError` from a best-effort call beside the primary write), and prove the
  commit by reading back from a separate pool acquisition. Do not wrap a gated call that is the
  transaction's purpose (`_routing.py` durable dashboard acceptance).
- A savepoint does not make DDL durable: a partition created inside a transaction is dropped by its
  rollback. Call ensure-partition functions on the pool, outside the transaction (see
  `roster/switchboard/tools/ingestion/ingest.py`), and test by forcing the rollback then checking
  from a separate acquisition.

## Related Pages

- [Schema Topology](schema-topology.md) -- Database layout and search path
- [State Store](state-store.md) -- The `state` table created by core migrations

### Ordinary owner-held goal ledger

The dark RFC0038 ledger (`sw_047`) follows the existing `sw_035` enabled,
non-FORCE RLS pattern. The trusted migration login owns the six tables and can
use ordinary `row_security=off` backup; only the exact Switchboard runtime passes
the command policies. Replay `init-db.sql` and test real runtime identities,
including denied connector/Chronicler identities and owner memberships. Verify
the existing complete backup and restore scripts retain every ledger row, owner,
policy and constraint. No backup exclusion or new privileged owner is needed.
Downgrade refuses durable goals/admission history. `core_273` likewise refuses
to discard configured admission limits. These migrations do not activate callers.

A new ledger table (RLS-enabled, Switchboard, `sw_047` onward) must join the
explicit grant model, which lives in the database (`switchboard.ledger_grant_model`,
seeded by `sw_091`). `core_001` and `init-db.sql` re-grant full DML on
every Switchboard table, and the owner's default privileges give a new table
full DML (never TRIGGER or REFERENCES, since `core_400`); the model is what narrows it. In the migration that creates the table,
after its own grants and policies:

```sql
INSERT INTO switchboard.ledger_grant_model (relation, privileges, update_columns)
VALUES ('my_table', ARRAY['SELECT','INSERT'], ARRAY[]::text[]);  -- update_columns: column-level UPDATE
SELECT switchboard.apply_ledger_grants();
```

Its downgrade deletes the row before dropping the table (`apply_ledger_grants`
refuses a row naming a missing table). Give every row-level BEFORE INSERT/UPDATE
guard on the table an AFTER ROW constraint trigger with the same function. Do not
edit `sw_091`'s `LEDGER_GRANTS`: it is the frozen seed.
`tests/migrations/test_sw091_ledger_privilege_fence.py` compares the live model with
every RLS-enabled Switchboard table and fails until both hold. See
[goal ledger: privilege fence](../architecture/goal-ledger-and-admission.md#ledger-privilege-fence-bu-m1u7zy21).

### Served identity evidence

Serving evidence is additive core-owned data (`core_290`). Do not edit historical revisions or backfill serving from requested labels. Multiple schema replays must preserve the public table checks and exact data. Keep existing one aggregate partitioned ledger record; per-model usage belongs in a separate evidence table so every quota/ceiling read does not double count. A populated downgrade refuses instead of deleting serving receipts; prove refusal with planted sentinels and separate readback. Replaying bootstrap/runtime roles is required for SQL evidence; a mock and a role string are not grant/RLS proof.

Managed reapplication creates `public.model_served_usage` as the actual established owner of `public.model_dispatch_attempts`, using that owner's existing per-creator default ACLs and then restoring the calling role. This preserves ordinary writer visibility after privileged empty downgrade/re-upgrade without adding a grant profile or principal. Discretion's pool fixtures must install the same `register_jsonb_codec` initializer as runtime pools: the atomic attempt/usage recorder binds structured JSONB evidence. An unconfigured-pool refusal is a fixture diagnostic, not permission to stringify evidence, weaken atomicity or change the runtime outcome.
