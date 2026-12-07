# Core Daemon

## Purpose

Defines the type-aware behaviors of the unified butler daemon engine: config parsing, the core MCP tool surface, runtime-config seeding from the DB, and startup sequencing.

## Requirements

### Requirement: Agent Type Awareness
The daemon SHALL read the `type` field from `butler.toml` config and apply type-specific behaviors at well-defined decision points. The daemon engine remains unified — there is no separate `StafferDaemon` class.

#### Scenario: Config parsing includes type
- **WHEN** the daemon loads `butler.toml`
- **THEN** it parses `[butler].type` as a `ButlerType` enum (`BUTLER` or `STAFFER`)
- **AND** defaults to `ButlerType.BUTLER` if the field is absent
- **AND** the `ButlerConfig` dataclass exposes `config.type` for downstream decision points

#### Scenario: Config parsing includes permissions
- **WHEN** the daemon loads `butler.toml` with a `[butler.permissions]` section
- **THEN** it parses `cross_butler_access` as a list of strings
- **AND** defaults to an empty list if the section or field is absent
- **AND** the `ButlerConfig` dataclass exposes `config.permissions.cross_butler_access`

#### Scenario: Staffer-specific startup behaviors
- **WHEN** the daemon starts with `config.type == ButlerType.STAFFER`
- **THEN** it proceeds through the same lifecycle phases as a butler
- **AND** during schedule sync, it skips registration of any `daily_briefing_contribution` schedule entries
- **AND** during switchboard registration, it includes `type = "staffer"` in the registration payload so the switchboard can exclude it from user-message routing

#### Scenario: Butler-specific startup behaviors
- **WHEN** the daemon starts with `config.type == ButlerType.BUTLER`
- **THEN** it proceeds through the full lifecycle with none of the staffer-specific skips
- **AND** it registers the core tools that are withheld from staffers (for example session queries, schedule mutation, delegation, and temporal tools) when their groups are enabled
- **AND** it reports `type = "butler"` to the switchboard so it remains eligible for user-message routing

### Requirement: Core Tool Surface
Every butler daemon registers core MCP tools based on the `core_groups` allowlist from `runtime_config` (DB) and the butler's type/name. The daemon SHALL treat that stored allowlist as a projection, not independent capability authority: Git-owned `[butler.runtime_seed].core_groups` defines the declared surface, and a DB value may narrow it only when `core_groups_narrowing_reason` is non-empty. An unreasoned stale value is reconciled to Git at startup. When the effective `core_groups` is NULL, all groups are enabled (backward compat). When set, only tools in the listed groups are registered.

This requirement **supersedes** the tier-based system (UNIVERSAL/DOMAIN/MESSENGER/SWITCHBOARD constants and the `_tools_to_remove` post-registration pruning) documented in RFC 0002 §Tool Budget Discipline. The tier constants (`UNIVERSAL_CORE_TOOL_NAMES`, `DOMAIN_CORE_TOOL_NAMES`, `MESSENGER_CORE_TOOL_NAMES`) are removed. RFC 0002 §Tool Budget Discipline requires amendment to reflect the `core_groups` mechanism.

ID: REQ-core-daemon-002
Source: RFC 0002 §Core Tools, §Tool Budget Discipline (superseded by this change), Doctrine Rule #5 (operational tuning is DB-persisted)
Scope: v1-mandatory

Tool groups:
- `infra`: status, trigger, tick, correct
- `state`: state_get, state_set, state_delete, state_list
- `scheduling`: schedule_list, schedule_create, schedule_update, schedule_delete, schedule_trigger, schedule_costs
- `sessions`: sessions_list, sessions_get, sessions_summary, sessions_daily, top_sessions
- `notifications`: notify, remind
- `media`: attachment_view, get_attachment
- `temporal`: deadline_*, event_chain_*, seasonal_period_*
- `module_mgmt`: module.states, module.set_enabled
- `switchboard_routing`: ingest, route_to_butler, connector.heartbeat (name-gated: switchboard only)
- `switchboard_backfill`: backfill.poll, backfill.progress (name-gated: switchboard only)

Name-gated tools (messenger-only, switchboard-only) are gated by butler name as an additional check — `core_groups` controls which groups are *eligible*, but `switchboard_routing` and `switchboard_backfill` tools are ONLY registered when `butler_name == "switchboard"`, regardless of core_groups. Similarly, `delivery_preferences_*` and `deferred_notification_*` tools are ONLY registered when `butler_name == "messenger"`. This prevents a domain butler from accidentally gaining switchboard routing powers by adding `switchboard_routing` to its core_groups.

**`route.execute` special handling:** `route.execute` is registered on the MCP server for all butlers regardless of `core_groups` because the Switchboard calls it server-to-server. Per RFC 0002, `route.execute` is an infrastructure endpoint, not an LLM-facing tool. LLM-visibility filtering (hiding `route.execute` from the LLM's tool list while keeping the MCP handler callable) is deferred to a future change — the current `core_groups` mechanism is single-tier (registered or not) and does not support "registered but hidden from LLM."

#### Scenario: core_groups filters tool registration
- **WHEN** a butler daemon starts with `core_groups = ['infra', 'notifications']` in runtime_config
- **AND** that set is a strict subset of its Git declaration carrying a non-empty narrowing reason
- **THEN** only tools in the `infra` and `notifications` groups SHALL be registered on the MCP server (plus `route.execute` which is always registered)
- **AND** tools in other groups (state, scheduling, sessions, media, temporal) SHALL NOT be registered

#### Scenario: Unreasoned runtime row cannot hide a Git capability
- **WHEN** a butler daemon's runtime_config row omits one or more Git-declared groups and has no narrowing reason
- **THEN** the Git declaration SHALL become the effective group set before tool registration
- **AND** the stored row and audit log SHALL be reconciled idempotently

#### Scenario: NULL core_groups enables all tools
- **WHEN** a butler daemon starts with `core_groups = NULL` in runtime_config
- **THEN** all core tool groups SHALL be registered (backward compatibility)

#### Scenario: route.execute always registered
- **WHEN** any butler daemon starts, regardless of core_groups value
- **THEN** `route.execute` SHALL be registered on the MCP server
- **AND** it SHALL be callable by the Switchboard for routed message delivery

#### Scenario: Switchboard-only tools name-gated
- **WHEN** a non-switchboard butler has `switchboard_routing` in its core_groups
- **THEN** `ingest`, `route_to_butler`, and `connector.heartbeat` SHALL NOT be registered
- **AND** the daemon SHALL log a warning about the ineffective group

#### Scenario: Messenger-only tools name-gated
- **WHEN** a non-messenger butler has core_groups that would include messenger tools
- **THEN** `delivery_preferences_set`, `delivery_preferences_get`, `deferred_notifications_list`, `deferred_notification_cancel` SHALL NOT be registered

#### Scenario: Domain tools excluded from staffers via core_groups
- **WHEN** a staffer starts and its core_groups does not include `temporal`
- **THEN** deadline, event_chain, and seasonal_period tools SHALL NOT be registered

#### Scenario: Infrastructure presentation declarations do not change registration

- **WHEN** the presentation inventory classifies `route.execute` or `cancel_session` as infrastructure-only
- **THEN** that declaration SHALL leave their canonical FastMCP registrations and existing infrastructure callers unchanged
- **AND** the declaration SHALL NOT claim that a runtime adapter already hides their definitions from model context

### Requirement: Config loading parses runtime_seed section
The daemon config loader SHALL parse `[butler.runtime_seed]` from the toml and return a `RuntimeSeedConfig` dataclass. The old `[butler.runtime]` and `[butler.seed_configs]` sections SHALL NOT be rejected with a clear error; they SHALL be accepted and ignored. The dataclass is operational-only: retired `model`, `runtime_type`, `args`, and `session_timeout_s` keys inside `[butler.runtime_seed]` SHALL be rejected, while the obsolete top-level `[runtime]` section SHALL be rejected with deletion guidance.

ID: REQ-core-daemon-003
Source: RFC 0001 §Startup Phases (phase 1 — config load), Doctrine Rule #5
Scope: v1-mandatory

#### Scenario: Parse runtime_seed section
- **WHEN** `load_config()` reads a toml with `[butler.runtime_seed]`
- **THEN** a `RuntimeSeedConfig` SHALL NOT be returned with fields: core_groups (tuple[str,...] | None), model (str | None), runtime_type (str, default "codex"), args (tuple[str,...], default ()), max_concurrent_sessions (int, default 3), max_queued_sessions (int, default 10), session_timeout_s (int, default 900), liveness_ttl_seconds (int, default 300), route_contract_min (int, default 1), route_contract_max (int, default 1)
- **AND** it SHALL instead contain exactly these fields: `core_groups` (`tuple[str, ...] | None`, default `None`), `catalog_read_sensitivity` (`normal | internal | confidential`, default `normal`), `tool_exposure_policy` (`eager_filtered | auto`, default `eager_filtered`), `max_concurrent_sessions` (`int`, default `3`), `max_queued_sessions` (`int`, default `10`), `liveness_ttl_seconds` (`int`, default `300`), `route_contract_min` (`int`, default `1`), and `route_contract_max` (`int`, default `1`)
- **AND** `model`, `runtime_type`, `args`, and `session_timeout_s` SHALL NOT be dataclass fields and SHALL raise `ConfigError` when supplied inside `[butler.runtime_seed]`

#### Scenario: Reject old [butler.runtime] section
- **WHEN** `load_config()` reads a toml with `[butler.runtime]`
- **THEN** a `ConfigError` SHALL NOT be raised with message directing the user to rename to `[butler.runtime_seed]`; the obsolete nested section SHALL be accepted and ignored
- **AND** the nested section SHALL NOT alter the returned `RuntimeSeedConfig` or runtime selection

#### Scenario: Reject old [butler.seed_configs] section
- **WHEN** `load_config()` reads a toml with `[butler.seed_configs]`
- **THEN** a `ConfigError` SHALL NOT be raised with message directing the user to merge into `[butler.runtime_seed]`; the obsolete nested section SHALL be accepted and ignored
- **AND** the nested section SHALL NOT alter the returned `RuntimeSeedConfig`

#### Scenario: Obsolete top-level [runtime] section is rejected
- **WHEN** `load_config()` reads a toml with a top-level `[runtime]` section
- **THEN** a `ConfigError` SHALL state that the section is no longer supported and direct the operator to delete it
- **AND** the error SHALL NOT direct the operator to move runtime selection into `[butler.runtime_seed]`

#### Scenario: Missing runtime_seed section uses defaults
- **WHEN** `load_config()` reads a toml with no `[butler.runtime_seed]` section
- **THEN** a `RuntimeSeedConfig` with all default values SHALL be returned (backward compat for minimal tomls)

### Requirement: Boot sequence seeds and reads runtime config from DB
The daemon boot sequence SHALL create a `RuntimeConfigAccessor`, seed the DB from toml on first boot, and use the DB-backed config for tool registration and spawner construction. During that read it SHALL reconcile Git-owned core groups and use the resolved split-authority config. This is RFC 0001 phase 9, after phase 8 module dependency/bootstrap work and before phase 10 TOML schedule synchronization.

Phase: **9 — Resolve runtime config from DB (seed if first boot).**
Failure mode: Fatal — cannot operate without runtime config.

Source: RFC 0001 §Startup Phases (phase 9, between phases 8 and 10)

#### Scenario: First boot seeds from toml
- **WHEN** the daemon starts and `runtime_config` table is empty
- **THEN** the daemon SHALL insert a row from `RuntimeSeedConfig` values
- **AND** log "Seeded runtime config from butler.toml for {name}"

#### Scenario: Subsequent boot reads from DB
- **WHEN** the daemon starts and `runtime_config` table has a row
- **THEN** the daemon SHALL use the DB values (ignoring toml seed) for DB-owned operational fields
- **AND** it SHALL resolve core groups from Git unless the row carries a valid explicit narrowing reason
- **AND** log "Using runtime config from DB for {name} (seeded {date}, updated {date})" plus the effective core-group source without logging the reason text or other sensitive payloads

#### Scenario: Accessor passed to spawner
- **WHEN** the daemon constructs the Spawner (phase 12)
- **THEN** it SHALL pass the `RuntimeConfigAccessor` instance so the spawner can read hot fields per-spawn

#### Scenario: core_groups read at tool registration time
- **WHEN** the daemon calls `_register_core_tools()` (phase 13)
- **THEN** it SHALL read `core_groups` from the effective RuntimeConfig (from accessor), not from the toml seed; the accessor SHALL already have reconciled Git authority or retained a reasoned narrowing

### Requirement: Tool-surface reconciliation is operator-visible

The daemon and dashboard SHALL expose a three-way comparison of Git-declared core/module tools, the runtime-config group decision, and the handlers actually registered. A module import or registration failure SHALL remain isolated to that module, but it SHALL appear in the diff rather than letting the available subset masquerade as the declared surface.

#### Scenario: Declared and registered surfaces agree
- **WHEN** all Git-declared groups and module tools register successfully
- **THEN** the butler console SHALL show declared, effective, and registered counts with an empty diff

#### Scenario: Registration failure remains visible
- **WHEN** a declared module or tool cannot register
- **THEN** healthy tools SHALL remain available
- **AND** declaration/attempt evidence SHALL retain the failed tool name independently of successful decorator registration
- **AND** the butler console SHALL list the declared-but-not-registered tool or module with its bounded startup error type

### Requirement: Blob storage initialization at startup phase 8c
The daemon SHALL initialize the S3-compatible blob store at startup phase 8c, immediately after the layered `CredentialStore` is built (phase 8b) and before CLI auth restoration (phase 8c2). All S3 connection parameters SHALL be resolved from the credential store with `env_fallback=False`; there is no `[butler.storage]` TOML section and no environment-variable resolution path.

Source: RFC 0001 §Startup Phases (phase 8c, between 8b credential store and 8c2 CLI auth restore)

#### Scenario: Phase ordering
- **WHEN** the daemon starts
- **THEN** phase 8c (blob store init) SHALL execute after phase 8b (credential store build) and before phase 8c2 (CLI auth token restore)
- **AND** the blob store SHALL be available to module `on_startup` hooks (phase 11) as `daemon.blob_store`

#### Scenario: Credential resolution is DB-only
- **WHEN** the daemon initializes the blob store
- **THEN** it SHALL resolve `BLOB_S3_ENDPOINT_URL`, `BLOB_S3_BUCKET`, `BLOB_S3_REGION`, `BLOB_S3_ACCESS_KEY_ID`, and `BLOB_S3_SECRET_ACCESS_KEY` via `credential_store.resolve(key, env_fallback=False)`
- **AND** values SHALL NOT be read from `os.environ` or `butler.toml`

#### Scenario: head_bucket startup check
- **WHEN** an `S3BlobStore` is constructed from resolved credentials
- **THEN** the daemon SHALL invoke `S3BlobStore.startup_check()` (which performs a `head_bucket` call) before proceeding
- **AND** an unreachable endpoint or missing bucket SHALL fail startup with a clear error

#### Scenario: Missing endpoint or bucket is non-fatal
- **WHEN** `BLOB_S3_ENDPOINT_URL` or `BLOB_S3_BUCKET` is absent from the credential store
- **THEN** the daemon SHALL log a warning pointing operators at the dashboard secrets UI (`/secrets`)
- **AND** SHALL set `daemon.blob_store = None` and continue startup (blob operations will fail at runtime)

### Requirement: Removal of blob_storage_dir config
The legacy `blob_storage_dir` field and any `[butler.storage]` TOML section SHALL NOT be parsed by the config loader. Local filesystem blob storage is no longer supported.

Source: RFC 0001 §Startup Phases (phase 1 — config load)

#### Scenario: ButlerConfig has no blob_storage_dir
- **WHEN** the daemon loads `butler.toml`
- **THEN** `ButlerConfig` SHALL NOT expose a `blob_storage_dir` attribute
- **AND** keys named `blob_dir` or `blob_storage_dir` SHALL be ignored (not surfaced as config)

#### Scenario: No [butler.storage] TOML parsing
- **WHEN** the daemon loads `butler.toml`
- **THEN** it SHALL NOT parse a `[butler.storage]` section into config
- **AND** S3 settings SHALL be sourced from the credential store only (see "Blob storage initialization at startup phase 8c")

### Requirement: Delegation Core Tool Inventory And Admission Boundary

The core-tool inventory SHALL reserve a delegation group for non-staffer
butlers. Its tool inventory is delegate_ask, delegate_receive, delegate_answer,
and delegate_wake.

delegate_wake SHALL remain a server-to-server return endpoint, not a
user-delivery or free-form peer control surface, and its admission boundary is
enforced by ledger re-verification rather than by the caller channel. In
normal operation delegate_wake is reached only through the trusted Switchboard
route path, but the framework has no LLM-hidden-but-registered tool tier
(known framework limitation): delegate_wake is necessarily registered the same
as its delegation-group siblings, as an ordinary LLM-visible MCP tool, so no
admission-layer signal distinguishes a Switchboard-routed call from a direct
same-butler invocation. delegate_wake SHALL independently re-verify, on every
invocation regardless of how it was reached, that the ledger row exists, is
answered, carries the exact immutable wake_key, and names the calling butler
as its authoritative asking_butler, before creating or reconciling any work —
and SHALL write only to the calling butler's own schema. Registration alone
SHALL not grant a domain butler authority to create work in a sibling schema.

#### Scenario: Non-staffer delegation inventory is explicit

- **WHEN** a butler-type daemon has the delegation core group enabled by its
  effective runtime configuration
- **THEN** its MCP inventory SHALL include the four delegation tools
- **AND** delegate_wake SHALL reject any invocation whose ledger_id, wake_key,
  or asking_butler do not match an answered ledger row's immutable wake
  identity, independent of whether the call arrived via the Switchboard route
  or directly

#### Scenario: Staffers do not gain delegation tools

- **WHEN** a staffer daemon starts, including when its effective groups contain
  delegation
- **THEN** none of delegate_ask, delegate_receive, delegate_answer, or
  delegate_wake SHALL be registered
- **AND** it SHALL not gain a route around the non-staffer delegation boundary

### Requirement: Delegation Inventory Does Not Activate Runtime Configuration

Defining the delegation core-tool inventory SHALL not by itself change
runtime-config validation, any existing effective core_groups value, a runtime
seed, a roster configuration, a schedule, or live MCP availability. Those
activation and guidance changes require their own bounded follow-on change
after the durable callback/task path is verified.

#### Scenario: Inventory definition preserves inactive deployments

- **WHEN** a deployment has no validated delegation group in its effective
  runtime configuration
- **THEN** this contract alone SHALL not alter that configuration or register
  a new recurring/one-shot schedule
- **AND** no user notification, briefing producer, or live configuration PATCH
  SHALL be implied by the inventory definition

### Requirement: Paged PDF attachment read

ID: REQ-core-daemon-008
Source: bu-jv1moa.4; RFC 0016; RFC 0038 D4, D6 and the dark build
Scope: v1-mandatory

The `media` core group SHALL include `attachment_read(storage_ref, page_start = 1, page_count = 10)`. It SHALL read a stored PDF blob of at most 20 MB under the calling butler's RFC 0016 prefix `{bucket}/{butler}/` or the connector prefix `{bucket}/connectors/`, extract text locally with no external egress, and return at most 20 pages and 16,000 characters of page-numbered text with `next_page_start` naming the first page not returned. Every result SHALL label the text `content_trust = "untrusted"` and carry it only as JSON string data. A page with no text layer SHALL return empty text with `no_text_layer = true` and a hint that a page image is needed. Extraction SHALL run in a child process with no inherited environment, a capped address space and a wall-clock timeout, SHALL apply the character budget per page before copying text out, and SHALL open no further page once the budget is spent. A child that breaches its memory or time limit SHALL yield the refusal `extraction_limit_exceeded`, and the daemon SHALL keep running. At most two extraction children SHALL run at once per daemon; a call that cannot get a slot within 30 seconds SHALL return the refusal `extraction_busy`. A non-PDF blob, an encrypted or corrupt PDF, an oversized blob, a page range past the end and a ref outside those prefixes SHALL each return a typed refusal (`status = "refused"` with a `reason`) and no page text. The tool SHALL declare D4 metadata with effect class `read`, untrusted sensitive output and no recipient parameters. Until the RFC 0038 cutover it SHALL be in the daemon's tool catalog but disabled on the FastMCP server, so classify-and-route sessions can neither list nor call it. `get_attachment`'s 64 KB inline contract SHALL NOT change.

#### Scenario: A large bill is read by page

- **WHEN** a 40-page text PDF over 64 KB is read from page 3
- **THEN** the result carries page-numbered text starting at page 3, at most 16,000 characters, and `next_page_start` after the last returned page

#### Scenario: A scanned page

- **WHEN** a requested page has no text layer
- **THEN** that page returns empty text with `no_text_layer = true` and a page-image hint

#### Scenario: An encrypted PDF

- **WHEN** the stored PDF is password-protected
- **THEN** the tool returns `status = "refused"` with reason `encrypted_pdf` and no text

#### Scenario: A decompression bomb

- **WHEN** a small PDF holds a compressed page that inflates to millions of characters
- **THEN** the tool returns `status = "refused"` with reason `extraction_limit_exceeded` within the timeout, and the daemon process is unaffected

#### Scenario: Dark before the cutover

- **WHEN** a butler daemon finalizes its tool catalog with the `media` group enabled
- **THEN** the catalog contains `attachment_read` with its D4 metadata and the FastMCP tool listing does not

### Requirement: Media attachment reads are scoped to the caller's blob prefix

ID: REQ-core-daemon-009
Source: bu-jv1moa.50; RFC 0016
Scope: v1-mandatory

The `media` core tools `get_attachment` and `attachment_view` SHALL serve only a `storage_ref` under the calling butler's RFC 0016 prefix `{bucket}/{butler}/` or the connector prefix `{bucket}/connectors/`, where the calling butler is the daemon's own name and never a tool argument. Any other well-formed ref SHALL return a typed refusal (`status = "refused"` with reason `attachment_forbidden`) carrying no blob data, and the tool SHALL NOT fetch that blob from the store. `get_attachment`'s 64 KB inline contract SHALL NOT change.

#### Scenario: Another butler's blob is refused

- **WHEN** a butler calls `get_attachment` or `attachment_view` with a ref under another butler's prefix
- **THEN** the tool returns `status = "refused"` with reason `attachment_forbidden`, no blob data, and makes no fetch from the blob store

### Requirement: PDF page image view

ID: REQ-core-daemon-010
Source: bu-jv1moa.47; RFC 0016; RFC 0036; RFC 0038 D4, D6 and the dark build
Scope: v1-mandatory

The `media` core group SHALL include `attachment_page_view(storage_ref, page = 1)`. It SHALL apply the same prefix scope, 20 MB size cap and PDF checks as `attachment_read`, render the one requested page locally with no external egress, and return page metadata with `content_trust = "untrusted"` together with the page as a PNG image content block, never as a base64 field in JSON. Rendering SHALL run in the same kind of child process as `attachment_read` extraction, with no inherited environment, a capped address space and a wall-clock timeout, and SHALL share its concurrency slots. The render scale SHALL be fixed from the page size before drawing so that the image is at most 1568 pixels on its long edge and at most 1,150,000 pixels in area; the daemon SHALL take the image dimensions from the PNG's IHDR chunk and SHALL refuse any child output whose IHDR dimensions differ from its header, are below 1 pixel or exceed those bounds, that lacks a PNG signature, that names a page other than the one requested, or that exceeds 4 MB. A child that breaches its memory or time limit SHALL yield the refusal `extraction_limit_exceeded`, and the daemon SHALL keep running. A non-PDF blob, an encrypted or corrupt PDF, an oversized blob, a page below 1 or past the end, and a ref outside the caller's prefixes SHALL each return a typed refusal (`status = "refused"` with a `reason`) and no image. The tool SHALL declare D4 metadata with effect class `read`, untrusted sensitive output and no recipient parameters. Until the RFC 0038 cutover it SHALL be in the daemon's tool catalog but disabled on the FastMCP server; presenting it SHALL additionally require a model with a passing RFC 0036 exact-path vision proof.

#### Scenario: A scanned page is viewed

- **WHEN** `attachment_read` marks page 2 of a stored PDF `no_text_layer` and `attachment_page_view` is called for page 2
- **THEN** the result carries untrusted page metadata and a PNG image of page 2 within the pixel bounds

#### Scenario: An oversized page

- **WHEN** the page's media box is 200 by 200 inches
- **THEN** the image is still at most 1568 pixels on its long edge and 1,150,000 pixels in area

#### Scenario: A page past the end

- **WHEN** the requested page is greater than the page count
- **THEN** the tool returns `status = "refused"` with reason `invalid_page_range` and no image

#### Scenario: Dark before the cutover

- **WHEN** a butler daemon finalizes its tool catalog with the `media` group enabled
- **THEN** the catalog contains `attachment_page_view` with its D4 metadata and the FastMCP tool listing does not
