# Model Catalog

## Purpose

The model catalog is the canonical registry of available model configurations for dynamic model routing. It defines named model aliases with runtime adapter types, model identifiers, extra CLI arguments, complexity tier assignments, and priority ordering. Per-butler overrides allow customization layered on top of global defaults. The `resolve_model()` function selects the appropriate model at spawn time.

## Requirements

### Requirement: Model Catalog Schema
The system SHALL maintain a `public.model_catalog` table as the canonical registry of available model configurations. Each entry defines a named model alias, its runtime adapter type, the actual model identifier, optional extra CLI arguments, a complexity tier assignment, an enabled flag, and a priority for tie-breaking.

Entries SHALL also carry nullable allowance_account, an operator-supplied nonsecret account label; NULL SHALL retain the existing runtime_type fallback. Assigning a label SHALL NOT provision provider credentials or change quota/breaker semantics.

#### Scenario: Catalog entry structure
- **WHEN** a model catalog entry is created
- **THEN** it contains: `id` (UUID PK), `alias` (text, UNIQUE), `runtime_type` (text, NOT NULL), `model_id` (text, NOT NULL), `extra_args` (JSONB, default `[]`), `complexity_tier` (text, NOT NULL), `enabled` (boolean, default true), `priority` (int, default 0), `session_timeout_s` (int, NOT NULL, default 1800), `last_verified_at` (timestamptz, nullable), `last_verified_latency_ms` (int, nullable), `last_verified_ok` (bool, nullable), `last_verified_error` (text, nullable), `created_at` (timestamptz), `updated_at` (timestamptz)
- **AND** `session_timeout_s` was added by migration `core_073` when the per-session timeout moved off `runtime_config` onto the catalog
- **AND** the `last_verified_at` / `last_verified_latency_ms` / `last_verified_ok` columns back the verification filter used during resolution (see Model Resolution); `last_verified_ok` is a single nullable boolean (NULL = never verified, `true` = last probe passed, `false` = last probe failed), not a multi-valued connection-state column
- **AND** `last_verified_error` was added by migration `core_167` and stores the truncated exception text from the most recent failed verification (NULL when never verified or the last verification succeeded); it is display-only and does not participate in resolution eligibility

#### Scenario: Alias uniqueness
- **WHEN** a catalog entry is created with an alias that already exists
- **THEN** the insert is rejected with a unique constraint violation

#### Scenario: Valid complexity tiers
- **WHEN** a catalog entry specifies a `complexity_tier`
- **THEN** the value MUST be one of the canonical tiers defined by complexity-classification "Complexity Enum" (enforced by the `chk_model_catalog_complexity_tier` CHECK constraint)
- **AND** any other value is rejected with a constraint violation
- **AND** the `specialty` tier carries both the lightweight latency-sensitive evaluations (e.g. connector noise filtering that runs outside the butler session spawner) and the healing agent sessions
- **AND** the `local` tier is reserved for self-hosted models (e.g. Ollama via OpenCode)

#### Scenario: Valid runtime types
- **WHEN** a catalog entry specifies a `runtime_type`
- **THEN** the value MUST correspond to a registered runtime adapter (e.g. `claude`, `codex`, `gemini`, `opencode`, `api`)

#### Scenario: Extra args format
- **WHEN** `extra_args` is provided
- **THEN** it MUST be a JSON array of strings, where each string is a single CLI token (e.g. `["--config", "model_reasoning_effort=high"]`)

#### Scenario: Explicit account label and legacy default
- **WHEN** the existing catalog API creates a route with a valid allowance_account label or omits it
- **THEN** the label SHALL be persisted and returned, or the column SHALL be NULL when omitted or null
- **AND** NULL SHALL continue to use runtime_type as the allowance account key without guessing or backfilling credentials

#### Scenario: Same-runtime routes retain distinct account assignments
- **WHEN** two routes on one runtime_type are assigned different labels through the catalog API and one account is exhausted until a future reset
- **THEN** the exhausted account's routes SHALL be excluded and an otherwise eligible route on the other account SHALL still resolve
- **AND** identical labels SHALL intentionally retain the current account-key grouping across routes

### Requirement: Model Alias Concept
A model alias is a named configuration combining a base model with optional extra runtime arguments. Aliases SHALL be rows in the model catalog - there is no separate alias table. The alias serves as the human-readable identifier while `model_id` is the actual model string passed to the runtime adapter.

#### Scenario: Alias with extra args
- **WHEN** a catalog entry has alias `gpt-5.4-high`, model_id `gpt-5.4`, and extra_args `["--config", "model_reasoning_effort=high"]`
- **THEN** the spawner passes `model_id` as the model parameter and merges `extra_args` into the runtime invocation args

#### Scenario: Alias without extra args
- **WHEN** a catalog entry has alias `claude-opus` and empty extra_args `[]`
- **THEN** the spawner passes `model_id` as the model parameter with no additional args from the catalog

### Requirement: Butler Model Overrides Schema
The system SHALL maintain a `public.butler_model_overrides` table for per-butler customization layered on top of the global catalog. Overrides are sparse - most butlers use global defaults.

#### Scenario: Override entry structure
- **WHEN** a butler model override is created
- **THEN** it contains: `id` (UUID PK), `butler_name` (text, NOT NULL), `catalog_entry_id` (UUID, FK to model_catalog.id ON DELETE CASCADE, NOT NULL), `enabled` (boolean, NOT NULL, default true), `priority` (int, nullable), `complexity_tier` (text, nullable), `source` (text, nullable)
- **AND** a UNIQUE constraint on `(butler_name, catalog_entry_id)` prevents duplicate overrides
- **AND** the `source` column tags the override's origin (e.g. `e2e-benchmark` for benchmark pinning) for identification and cleanup
- **AND** note: `enabled` is NOT NULL (default true), so an override row always carries an explicit enabled value; only `priority` and `complexity_tier` are nullable and inherit the global value via COALESCE when NULL

#### Scenario: Override disables a global entry
- **WHEN** an override for butler `finance` sets `enabled = false` for catalog entry `gpt-5.4-high`
- **THEN** the `gpt-5.4-high` model is excluded from resolution for the `finance` butler
- **AND** other butlers still see `gpt-5.4-high` as enabled

#### Scenario: Override remaps complexity tier
- **WHEN** an override for butler `switchboard` sets `complexity_tier = 'cheap'` for a catalog entry normally at `workhorse`
- **THEN** the `switchboard` butler treats that model as available at the `cheap` tier

#### Scenario: Override changes priority
- **WHEN** an override for butler `general` sets `priority = 50` for a catalog entry with global priority `0`
- **THEN** resolution for `general` uses priority `50` (making it more preferred, since higher priority wins) while other butlers use `0`

#### Scenario: NULL override fields inherit global values
- **WHEN** an override has `priority = NULL` or `complexity_tier = NULL`
- **THEN** the corresponding global catalog value is used (`COALESCE(bmo.field, mc.field)` semantics)
- **AND** because `enabled` is NOT NULL, `COALESCE(bmo.enabled, mc.enabled)` always resolves to the override's own `enabled` value (the override cannot inherit the global enabled flag)

### Requirement: Model Resolution

The system SHALL provide model resolution functions that select catalog entries at spawn time by querying the catalog with butler-specific overrides applied. The primary `resolve_model(pool, butler_name, complexity_tier)` function selects the appropriate model configuration for initial spawn, `resolve_model_with_effective_tier()` additionally returns the effective tier that produced the candidate, and `next_same_tier_candidate()` supports same-tier failover. Higher `priority` is more preferred (the resolver selects the MAX effective priority in the winning tier).

#### Scenario: Resolution with global defaults only
- **WHEN** `resolve_model(pool, "finance", "workhorse")` is called and no overrides exist for `finance`
- **THEN** the function returns the enabled global catalog entry for tier `workhorse` with the HIGHEST `priority` value
- **AND** the return value is a tuple of `(runtime_type, model_id, extra_args, catalog_entry_id, session_timeout_s)`

#### Scenario: Resolution with butler overrides
- **WHEN** `resolve_model(pool, "switchboard", "cheap")` is called and an override remaps a `workhorse` entry to `cheap` for `switchboard`
- **THEN** the remapped entry is included in the candidate set for `cheap`

#### Scenario: Resolution with disabled override
- **WHEN** `resolve_model(pool, "health", "reasoning")` is called and an override disables the preferred `reasoning` entry for `health`
- **THEN** the disabled entry is excluded and the next-highest-priority `reasoning` entry is selected

#### Scenario: Tier fallthrough when requested tier empty
- **WHEN** `resolve_model(pool, butler_name, complexity_tier)` finds no qualifying entry in the requested tier
- **THEN** the resolver falls through to the next tier in canonical order (`reasoning` > `workhorse` > `cheap` > `specialty` > `local` > `legacy`) and selects the first qualifying candidate found
- **AND** any subsequent same-tier failover is restricted to the effective tier that produced that selected candidate

#### Scenario: No candidates fails closed
- **WHEN** `resolve_model()` finds no enabled qualifying entries in any tier
- **THEN** the function returns `None`
- **AND** a live Spawner with a database pool returns a pre-invocation `ModelResolutionError: no_eligible_catalog_entries` because catalog-keyed permission, budget, breaker, and provenance gates cannot run without an entry
- **AND** only explicit pool-free direct-adapter harnesses may invoke `DEFAULT_RUNTIME_TYPE` with no model after the adapter baseline satisfies the dispatch intent
- **AND** the caller SHALL NOT pair a hard-coded model from one provider with another provider's runtime
- **AND** when the pool-free direct runtime cannot prove every required capability, the caller returns a pre-invocation `ModelResolutionError` without launching an adapter

#### Scenario: Priority tie-breaking prefers evidence, falls back to round-robin
- **WHEN** multiple enabled entries exist for the same butler+tier at the same effective priority
- **THEN** the resolver SHALL compute an evidence-based routing score for each tied candidate from recent `public.model_dispatch_attempts` history (success rate, p95 `duration_ms`, and a reference per-call USD cost -- `butlers.core.model_routing.compute_routing_score`)
- **AND** WHEN at least two tied candidates have `_EVIDENCE_MIN_SAMPLES` (5) or more qualifying (`success`/`runtime_failure`) attempts in the trailing evidence window, the resolver SHALL select the candidate with the highest score
- **AND** WHEN fewer than two tied candidates meet that evidence threshold (a new catalog, sparse history, or all-tied scores), the resolver SHALL fall back to the original per-`(butler_name, complexity_tier)` round-robin counter in `public.model_round_robin_counters`, ordering candidates by `created_at ASC, id ASC` and selecting index `counter % total`
- **AND** the counter is incremented atomically only when a winning tier exists (empty-tier fallthrough attempts never increment any counter), regardless of which selection path is used
- **AND** a candidate's score is never fabricated below the evidence threshold: `compute_routing_score` returns `score=None` and callers MUST treat that as "no opinion", not a low score

#### Scenario: Verification filter
- **WHEN** the resolver evaluates candidate rows
- **THEN** rows with `last_verified_ok = false` are excluded (`mc.last_verified_ok IS DISTINCT FROM false`); rows never verified (`NULL`) or verified-ok (`true`) qualify
- **AND** `last_verified_ok` is a single nullable boolean recording the outcome of the most recent verification probe: `NULL` = never verified, `true` = last probe passed, `false` = last probe failed. There is no multi-valued connection-state column.
- **AND** the boolean is set by the model-settings verification endpoint (see `dashboard-model-settings`, which persists `last_verified_at`, `last_verified_latency_ms`, `last_verified_ok`, and `last_verified_error`), not by the resolver; the resolver only reads it.
- **AND** the `enabled` flag is independent of verification: resolution requires effective `enabled = true` AND `last_verified_ok IS DISTINCT FROM false` AND the dispatch-outcome circuit breaker not open (see Dispatch-Outcome Circuit Breaker), so an operator may disable a verified-ok model (excluded) or keep a never-verified model enabled (qualifies).

#### Scenario: Return type includes catalog_entry_id and session_timeout_s
- **WHEN** `resolve_model()` returns a match
- **THEN** the return type is `tuple[str, str, list[str], UUID, int]` (`(runtime_type, model_id, extra_args, catalog_entry_id, session_timeout_s)`)
- **AND** `catalog_entry_id` is the UUID primary key of the matched `public.model_catalog` row
- **AND** `session_timeout_s` is the per-session runtime timeout from that catalog row

#### Scenario: Next eligible same-tier candidate
- **WHEN** the spawner requests the next eligible model after an attempted
  `catalog_entry_id` fails or is skipped
- **THEN** the resolver SHALL search only the exact effective complexity tier that
  produced the original candidate
- **AND** it SHALL apply global catalog values plus butler override COALESCE semantics
- **AND** it SHALL exclude all previously attempted or skipped `catalog_entry_id` values
- **AND** the Spawner SHALL admit only candidates recorded as fit-eligible for the original dispatch intent; a candidate excluded for a required capability is recorded as a non-invoked suppressed attempt and skipped
- **AND** it SHALL return the next highest-priority enabled model in that same tier

#### Scenario: Discretion quota skip uses the same effective tier
- **WHEN** the discretion dispatcher selects a catalog entry and its pre-invocation
  `check_token_quota()` result is `allowed=False`
- **THEN** it SHALL treat that catalog entry as a per-entry availability skip, without
  invoking its adapter
- **AND** it SHALL exclude the skipped `catalog_entry_id` and seek the next candidate only
  in the already selected effective complexity tier
- **AND** it SHALL consume one slot from the dispatcher's existing bounded same-tier
  failover-attempt budget
- **AND** it SHALL emit bounded operational provenance limited to the catalog model,
  effective tier, quota-window state, bounded attempt count, and a stable quota-skip reason;
  it SHALL NOT add prompt, system-prompt, caller identity, or Spawner session provenance

#### Scenario: Discretion same-tier quota exhaustion is terminal
- **WHEN** quota skips and/or eligible runtime failures consume every candidate in the
  discretion dispatcher's effective complexity tier, or consume its bounded attempt budget
- **THEN** the dispatcher SHALL raise `RuntimeError` tagged
  `same_tier_failover_exhausted`
- **AND** it SHALL NOT retry a candidate from a different effective complexity tier

#### Scenario: Initial tier fallthrough remains separate
- **WHEN** initial model resolution finds no candidate in the requested tier
- **THEN** the existing canonical tier fallthrough behavior MAY select a candidate from
  the next eligible tier
- **AND** any subsequent failover attempts SHALL remain restricted to the effective tier
  that produced that selected candidate

#### Scenario: Verification filter applies to failover candidates
- **WHEN** a next-candidate query evaluates model catalog rows
- **THEN** disabled rows (effective `enabled = false`), rows that failed their last verification
  (`last_verified_ok = false`), and rows whose dispatch-outcome circuit breaker is open SHALL NOT
  be returned as failover candidates
- **AND** the eligibility test is exactly the same contract used by the primary resolver: effective
  `enabled = true` AND `last_verified_ok IS DISTINCT FROM false` AND breaker not open. There is no
  separate connection-state machine (no distinct error / offline / deprecated / rate-limited /
  anomaly states); `last_verified_ok`, `enabled`, and breaker state are the canonical and only
  eligibility signals.

#### Scenario: Priority tie-breaking via round-robin
- **WHEN** multiple enabled entries exist for the same butler+tier at the same effective priority
- **THEN** the initial resolver load-balances across them using a per-`(butler_name, complexity_tier)` round-robin counter in `public.model_round_robin_counters`, ordering candidates by `created_at ASC, id ASC` and selecting index `counter % total`
- **AND** the counter is incremented atomically only when a winning tier exists (empty-tier fallthrough attempts never increment any counter)

### Requirement: Dispatch-Outcome Circuit Breaker
The system SHALL exclude a catalog entry from resolution (initial resolve, effective-tier
resolve, and same-tier failover) when its recent dispatch outcomes show it is systemically
failing, without requiring a new schema column or migration — breaker state is derived
entirely from `public.model_dispatch_attempts` at query time
(`butlers.core.model_routing._BREAKER_OPEN_CTE`, `get_breaker_state`, `get_breaker_states`).

#### Scenario: Breaker opens after consecutive systemic failures
- **WHEN** a catalog entry's most recent `_BREAKER_FAILURE_THRESHOLD` (5) dispatch
  attempts with outcome `runtime_failure` or `success` are ALL `runtime_failure`
- **AND** the most recent such attempt occurred within
  `_BREAKER_HALF_OPEN_COOLDOWN_MINUTES` (15) minutes
- **THEN** the entry SHALL be excluded from resolution (initial resolve,
  `resolve_model_with_effective_tier`, and `next_same_tier_candidate`) regardless of
  its `enabled` or `last_verified_ok` values
- **AND** outcomes other than `runtime_failure`/`success` (`quota_skip`, `suppressed`,
  `exhausted`) SHALL NOT count toward or reset the consecutive-failure window — they are
  not systemic-failure signals about the model itself

#### Scenario: Half-open probe restores eligibility
- **WHEN** a breaker-open entry's most recent qualifying attempt is older than the
  half-open cooldown
- **THEN** the entry SHALL become eligible for resolution again — the next resolution
  that selects it IS the probe, with no separate probe-token state
- **AND** if that probe attempt succeeds, the trailing window's `bool_and(outcome =
  'runtime_failure')` becomes false and the breaker closes
- **AND** if that probe attempt fails, a fresh `runtime_failure` row extends the window
  and the breaker re-opens for another cooldown period

#### Scenario: Breaker-open attention push
- **WHEN** a `runtime_failure` provenance write causes a catalog entry's breaker to
  become open
- **THEN** the spawner SHALL call `maybe_push_breaker_open_attention`, which pages the
  owner via the attention ledger (Telegram, `priority="high"` by default) identifying the
  model and its consecutive-failure count
- **AND** the push SHALL be debounced per catalog entry via a `public.audit_log` marker
  (`action="model_breaker_open_notified"`) so re-notification happens at most once per
  `_RENOTIFY_COOLDOWN_MINUTES` window, not on every attempt while the entry remains
  excluded (excluded entries are not re-attempted, so this is a defense-in-depth backstop,
  not the primary rate limit)
- **AND** a failure anywhere in the push (debounce lookup, delivery, ledger write) SHALL
  be caught and logged, never disrupting the failover loop that triggered it

#### Scenario: Breaker state is exposed for operator visibility
- **WHEN** `GET /api/settings/models` is called (see `dashboard-model-settings`)
- **THEN** each entry includes `breaker_open` (bool) and `breaker_consecutive_failures`
  (int), computed via `get_breaker_states` in one batched query alongside the row list —
  not N+1 per-entry queries

#### Scenario: Operator spend rule to a breaker-open model is honored, not excluded
- **WHEN** an operator spend routing rule (`apply_spend_routing_rules`) resolves to a
  catalog entry whose dispatch-outcome circuit breaker is open
- **THEN** the rule SHALL be HONORED — the rule-selected model is returned, NOT excluded —
  because an operator spend rule is an explicit human override, distinct from automatic
  tier/failover resolution (which DOES exclude breaker-open entries); silently excluding it
  would turn an availability signal into a hidden veto of operator configuration
- **AND** the resolver SHALL log a WARNING naming the model, its consecutive-failure count,
  and the rule, and surface the open `BreakerState` on `SpendRoutingResult.breaker_open`
- **AND** the spawner SHALL record ONE informational `public.model_dispatch_attempts` row
  with outcome `breaker_open_override` (a `failure_reason` prefixed
  `Spend rule routed to breaker-open model`) so the "why did this session fail" trail shows
  the breaker was open at rule-resolution time; this outcome is NOT
  `runtime_failure`/`success`, so it neither trips nor resets the breaker
- **AND** existing same-tier failover (`next_same_tier_candidate`, which excludes
  breaker-open entries) SHALL still handle any actual dispatch failure of the honored model

#### Scenario: Deterministic fallback ordering
- **WHEN** multiple non-attempted candidates remain in the effective tier
- **THEN** fallback ordering SHALL be deterministic by effective priority descending,
  then `created_at ASC`, then `id ASC`
- **AND** the resolver SHALL NOT return an already-attempted candidate

### Requirement: Seed Data Migration
The system SHALL seed the model catalog with sensible defaults on first migration (`core_004`), reading the entries from the `model_catalog_defaults.toml` bootstrap file at the repo root. The TOML file is used ONLY for initial database setup; edits to it do NOT affect an existing database (use the Settings UI or API to change the catalog after first setup).

#### Scenario: Default seed entries
- **WHEN** the `core_004` migration runs on a fresh database
- **THEN** the entries from `model_catalog_defaults.toml` are inserted. As of the current bootstrap file:

| Alias | Runtime | Model ID | Extra Args | Tier | Priority | Enabled |
|-------|---------|----------|------------|------|----------|---------|
| `claude-haiku` | `claude` | `claude-haiku-5-5` | `[]` | `cheap` | 10 | false |
| `claude-sonnet` | `claude` | `claude-sonnet-5-5` | `[]` | `workhorse` | 10 | false |
| `claude-opus` | `claude` | `claude-opus-5-5` | `[]` | `reasoning` | 10 | false |
| `gpt-5.4-mini` | `codex` | `gpt-5.4-mini` | `[]` | `cheap` | 25 | true |
| `api-haiku-cheap` | `api` | `claude-haiku-4-5-20251001` | `[]` | `cheap` | 30 | true |
| `gpt-5.3-spark` | `codex` | `gpt-5.3-codex-spark` | `[]` | `workhorse` | 20 | true |
| `gpt-5.4` | `codex` | `gpt-5.4` | `[]` | `workhorse` | 0 | true |
| `gpt-5.4-high` | `codex` | `gpt-5.4` | `["--config", "model_reasoning_effort=high"]` | `reasoning` | 0 | true |
| `gpt-6-luna-max` | `codex` | `gpt-6-luna` | `["--config", "model_reasoning_effort=\"max\""]` | `cheap` | 26 | true |
| `gpt-6.2-sol-low` | `codex` | `gpt-6.2-sol` | `["--config", "model_reasoning_effort=\"low\""]` | `workhorse` | 31 | true |
| `gpt-6.2-sol-high` | `codex` | `gpt-6.2-sol` | `["--config", "model_reasoning_effort=\"high\""]` | `reasoning` | 30 | true |
| `healing-gpt-6.2-sol` | `codex` | `gpt-6.2-sol` | `["--config", "model_reasoning_effort=\"high\""]` | `specialty` | 5 | true |
| `gemini-3.8-flash` | `gemini` | `gemini-3.8-flash` | `[]` | `cheap` | 10 | true |
| `gemini-4-argon` | `gemini` | `gemini-4-argon` | `[]` | `reasoning` | 10 | false |
| `glm-5.3-flash` | `opencode` | `opencode-go/glm-5.3-flash` | `[]` | `workhorse` | 30 | true |
| `mimo-v2.6-flash` | `opencode` | `opencode-go/mimo-v2.6-flash` | `[]` | `workhorse` | 25 | true |
| `deepseek-v4.1-flash` | `opencode` | `opencode-go/deepseek-v4.1-flash` | `[]` | `workhorse` | 15 | false |
| `mimo-v2.6-pro` | `opencode` | `opencode-go/mimo-v2.6-pro` | `[]` | `reasoning` | 30 | true |
| `ollama-default` | `opencode` | `ollama/qwen2.5-coder:7b` | `[]` | `local` | 5 | false |
| `ollama-light` | `opencode` | `ollama/llama3.3:latest` | `[]` | `local` | 5 | false |
| `ollama-heavy` | `opencode` | `ollama/deepseek-r1:32b` | `[]` | `local` | 5 | false |
| `discretion-qwen3.5-9b` | `opencode` | `ollama/qwen3.5:9b` | `[]` | `specialty` | 10 | true |
| `api-haiku-specialty` | `api` | `claude-haiku-4-5-20251001` | `[]` | `specialty` | 20 | true |
| `healing-sonnet` | `claude` | `claude-sonnet-5-5` | `[]` | `specialty` | 10 | false |

- **AND** entries whose `complexity_tier` is not one of the canonical tiers are skipped at load time

#### Scenario: Seed is idempotent
- **WHEN** the migration runs on a database where seed entries already exist
- **THEN** existing entries are not duplicated (ON CONFLICT DO NOTHING on alias)

### Requirement: Adapter Token Reporting Contract
- All runtime adapters SHALL return `input_tokens` and `output_tokens` in their usage dict from `invoke()`.
- The aggregate invoke tuple and all existing token-bucket rules remain. The no-row sentence in "Adapter cannot determine token counts" applies to the legacy standalone non-attempt path only; an invoked dispatch must retain its linked unmeasurable aggregate row under Logical Session Attempt Orchestration. New model-specific rows are separate model_served_usage evidence with usage_source=provider_breakdown; they never duplicate aggregate ledger quota/cost totals. Each adapter exposes the bounded served evidence record, with missing identity/version/cost unknown and configured identity explicitly separate. The normalized input bucket SHALL remain UNCACHED; independent cache-read/cache-creation buckets MAY exceed it. Inclusive provider prompt/cache checks SHALL precede proven subtraction and SHALL NOT become cached<=UNCACHED validation. Missing cache-overlap semantics SHALL remain unknown; complete totals and cost comparisons SHALL NOT double count.

ID: REQ-model-catalog-008
Source: bu-s11n0s.6 original outcome; protected 6cfc4eeac9003c0321a892d02b9865113cdccb72; serving protocol P1-P9
Scope: v1-mandatory

#### Scenario: Adapter reports token usage
- **WHEN** a runtime adapter completes an invocation
- **THEN** it returns a usage dict containing at minimum `{"input_tokens": int, "output_tokens": int}`

#### Scenario: Adapter cannot determine token counts
- **WHEN** a runtime adapter genuinely cannot determine token counts (e.g., CLI process does not expose them)
- **THEN** it returns `{}` or `None` for usage
- **AND** the ledger does not record a row for that invocation

#### Scenario: Known adapters to audit
- **WHEN** the adapter token reporting contract is enforced
- **THEN** the following adapters are verified: `claude`, `codex`, `gemini`, `opencode` (including ollama via opencode), `api` (direct Anthropic Messages API, no subprocess)

### Requirement: Model Catalog Capability Envelope
The `public.model_catalog` table SHALL carry a per-entry capability and context
envelope: a `capabilities` JSONB object (NOT NULL, default `{}`), a nullable
`max_context_tokens` integer, and a nullable `max_output_tokens` integer, added by
migration `core_204`.

#### Scenario: Envelope column shape is constrained in the database
- **WHEN** a catalog entry is written
- **THEN** `capabilities` MUST be a JSON object (`chk_model_catalog_capabilities_object`)
- **AND** `max_context_tokens` and `max_output_tokens` MUST be NULL or positive
- **AND** the feature vocabulary itself is validated in application code rather than
  by a CHECK constraint, because the vocabulary lives with the runtime adapters and a
  database constraint would need re-migrating every time it grows

#### Scenario: Existing entries are unaffected
- **WHEN** the migration runs against a populated catalog
- **THEN** no row is backfilled and every existing entry keeps an empty envelope
- **AND** an empty envelope excludes no candidate, because the adapter baseline
  already answers `tool_use` and `session_resume` for every registered runtime type

#### Scenario: Undeclared context window stays undeclared
- **WHEN** `max_context_tokens` is NULL
- **THEN** the window is treated as undeclared and therefore unproven, so a dispatch
  that requires a context floor excludes the entry rather than guessing a value

#### Scenario: Vision capability requires exact-path evidence
- **WHEN** a catalog row declares `capabilities.vision = true`
- **THEN** the declaration is backed by an end-to-end probe of that exact `runtime_type`, `model_id`, runtime/CLI version, and account path
- **AND** the probe proves an MCP image content block reaches inference by requiring an answer available only from the image bytes, not from prompt text or attachment metadata
- **AND** a text-only model verification, model-brand claim, direct `attachment_view()` unit test, or adapter-wide capability assumption is insufficient evidence
- **AND** rows without that evidence retain unknown vision support and remain excluded from image-bearing external dispatches

#### Scenario: Capability envelope is writable through the catalog API
- **WHEN** the owner creates or updates a catalog entry with a `capabilities` object
- **THEN** the object is validated against the `ModelFeature` vocabulary and boolean values before any write, and an unknown key or non-boolean value is rejected with 422
- **AND** an update that includes `capabilities` replaces the entry's whole envelope
- **AND** every catalog entry response includes the stored `capabilities` object

### Requirement: Fit Before Ranking
When resolution is given a dispatch intent, the system SHALL exclude every candidate
that cannot satisfy the intent's required capabilities, context floor, deadline, or
per-call budget BEFORE selecting the winning tier, before narrowing to the highest
effective priority, and before the tie-break.

#### Scenario: An unusable top-priority entry does not take its tier down
- **WHEN** the highest-priority entry in a tier cannot satisfy the intent and a
  lower-priority entry in the same tier can
- **THEN** the lower-priority entry is selected
- **AND** the excluded entry is recorded on the receipt with its fit findings

#### Scenario: A tier with no fitting candidate is not a winning tier
- **WHEN** every candidate in the requested tier fails hard fit and tier
  fallthrough is allowed
- **THEN** resolution continues to the next canonical tier

#### Scenario: No fitting candidate anywhere returns no selection
- **WHEN** eligible catalog entries exist but none of them fit the intent
- **THEN** resolution yields no selection and the caller returns a pre-invocation
  `ModelResolutionError` without launching an adapter
- **AND** the receipt records why each candidate was excluded, which a bare "no
  candidates" result cannot express

#### Scenario: Override selection cannot bypass hard fit
- **WHEN** a spend rule or private-content policy selects a different catalog entry after intent-aware resolution
- **THEN** the caller SHALL verify that the replacement candidate was fit-eligible for the original intent and effective tier
- **AND** a candidate recorded as `excluded_hard_fit` SHALL remain non-invocable even when an operator rule or locality policy selects it
- **AND** the caller SHALL preserve the candidate's original fit exclusions rather than projecting it as selected

#### Scenario: An intent requiring nothing resolves exactly as before
- **WHEN** an intent requires no capabilities and sets no context floor, deadline,
  or budget
- **THEN** no candidate is excluded and the selected entry is identical to the one
  the pre-existing resolution path selects
- **AND** priority narrowing, evidence-based scoring, and the round-robin tie-break
  are unchanged for intent-aware resolution

#### Scenario: Quota semantics are preserved
- **WHEN** intent-aware resolution runs quota-aware and any fit-surviving
  top-priority candidate in the winning tier lacks quota headroom
- **THEN** tier quota exhaustion is raised with the same representative contract as
  the pre-existing resolution path, so the caller's sequential quota and same-tier
  failover loop still applies

### Requirement: Purpose lane preserves canonical model resolution

A dispatch purpose lane SHALL be observational evidence and SHALL NOT by itself alter catalog
eligibility, priority, effective tier, fit, verification, quota, breaker, provider/runtime
selection, or same-tier failover. `private_content` SHALL NOT require a local runtime, an `ollama/`
model, locality proof, or a special audited remote-model exception. Separately adopted operator
routing rules remain subject to their ordinary authority and evaluation contracts.

#### Scenario: Private-content source uses ordinary catalog selection
- **WHEN** trusted WhatsApp or Telegram context labels a dispatch `private_content`
- **THEN** candidate selection and failover apply the same canonical catalog contracts used for `standard`
- **AND** no candidate is preferred or excluded solely because it is local or remote

#### Scenario: Eligible remote candidate is not refused
- **WHEN** a `private_content` dispatch has an ordinarily eligible remote candidate and no eligible local candidate
- **THEN** routing may invoke that remote candidate under the normal catalog and operator-routing gates
- **AND** it does not require a private-purpose audit exception or emit `private_content_remote_refused`

#### Scenario: Purpose lane does not widen authority
- **WHEN** a dispatch carries either purpose lane
- **THEN** the lane neither bypasses nor replaces fit, verification, quota, breaker, permission, budget, or separately adopted operator-rule checks

### Requirement: Content-blind purpose-lane evidence

Dispatch attempts and token-usage evidence SHALL carry a separate closed `purpose_lane` without
using a raw connector identity as a butler or purpose-lane label. Existing open-ended spend-purpose
fields retain their established meaning.

#### Scenario: Private discretion spend is attributed safely
- **WHEN** a WhatsApp or Telegram discretion adapter reports usage
- **THEN** the usage and dispatch evidence records `private_content`
- **AND** its grouping identity contains no phone, chat, sender, recipient, or thread identifier

### Requirement: Durable Model Resolution Receipt

- Each catalog-backed dispatch attempt SHALL persist the prompt-free model resolution receipt that produced its candidate in `public.model_dispatch_attempts.resolution_receipt`. The receipt SHALL name the policy version, requested and effective intent, winner, ordered candidates, candidate outcomes and exclusions, and tie-break reason. Persisting the receipt MUST NOT change routing eligibility, ordering, or selection.
- The immutable resolution receipt continues to describe the requested/invoked route, not actual serving. The separate served_identity record carries actual-response, CLI-reported, configured and unavailable evidence without overwriting this receipt. requested_not_served requires a complete authoritative response-derived identity set and an exact comparable requested ID; partial, aliases without proven mapping, malformed or request-fallback observations remain comparison unknown. Cold/internal retries retain separate executions and do not become a model failover merely because a reported model differs.

ID: REQ-model-catalog-009
Source: bu-s11n0s.6 original outcome; protected 6cfc4eeac9003c0321a892d02b9865113cdccb72; serving protocol P1-P9
Scope: v1-mandatory

#### Scenario: Breaker exclusion is durable

- **WHEN** an otherwise eligible candidate has an open dispatch-outcome breaker
- **THEN** it remains excluded from selection exactly as before
- **AND** the selected attempt's receipt records that candidate with
  `exclusion="breaker_open"`

#### Scenario: Failover attempt explains its predecessor

- **WHEN** attempt zero fails with a classified failure and same-tier attempt one runs
- **THEN** attempt one's receipt names attempt zero and its failure class
- **AND** its winner names the candidate actually invoked for attempt one

#### Scenario: Transparent cold retry is not a failover

- **WHEN** a provider resume handle fails safely and the same catalog candidate is retried cold
- **THEN** the retry receipt retains the predecessor failure class
- **AND** labels the transition as a same-candidate cold retry, not a same-tier failover

#### Scenario: Oversized candidate evidence remains explicit

- **WHEN** a receipt exceeds the bounded storage projection
- **THEN** the ordered candidate list is truncated to a fitting prefix
- **AND** `truncated=true` and the original `candidate_count` are persisted
- **AND** the receipt is not silently dropped
- **AND** the complete persisted JSON projection remains at or below 32 KiB even
  when winner or intent metadata contains oversized catalog-backed strings

#### Scenario: Post-resolution policy override stays coherent

- **WHEN** a spend rule or private-content lane replaces the resolver's winner
- **THEN** the receipt names the final invoked candidate as its sole selected candidate
- **AND** clears stale exclusions on that candidate
- **AND** records the policy override as the winner reason rather than retaining the
  resolver's earlier tie-break reason

#### Scenario: Attempt identity is atomic

- **WHEN** quota skips or runtime retries precede a persisted attempt
- **THEN** the row's `attempt_index` equals its receipt's `attempt_index`
- **AND** no earlier row for that logical dispatch has the same index

#### Scenario: Discretion dispatches retain receipts

- **WHEN** DiscretionDispatcher resolves a catalog model and records quota-skip,
  success, runtime-failure, or suppression provenance
- **THEN** each recorded attempt carries the same bounded receipt contract
- **AND** receipt capture adds no tool-use requirement and preserves the catalog
  eligibility, ordering, and winner used by its legacy `mcp_servers={}` path
- **AND** malformed or forward-version capability envelopes remain eligible exactly
  when the legacy resolver would have selected them

#### Scenario: Read surfaces distinguish historical absence
- **WHEN** either the recorded-receipt or historical-absence read path is evaluated
- **THEN** every corresponding conditional obligation below is preserved:
- **AND** WHEN session detail or a Models dispatch-attempt read returns a recorded receipt
- **AND** THEN the API includes it without re-deriving a current routing decision
- **AND** the session UI discloses why the model won
- **AND** WHEN no receipt was recorded for a historical or static-fallback session
- **AND** THEN the API returns null and the UI says `No receipt recorded.`

### Requirement: Bounded Serving Evidence Per Attempt
Each invoked dispatch SHALL persist a versioned, bounded, content-free serving record with separate requested/configured, CLI-reported and actual response-derived identities, reported CLI version, scoped cost and closed terminal error evidence. Absent or ambiguous evidence MUST remain unknown; no prompt, response, raw error, denial arguments or provider session identifier is captured. Idempotent attempt replay MUST preserve the first complete receipt and zero-effect refusal on conflict. Every mutable evidence producer SHALL use an invocation-owned worker/collector and SHALL copy its immutable evidence before persistence awaits or worker reuse. Discretion SHALL instantiate a fresh existing create_worker() for each invocation instead of consuming the cached parent's mutable last-call metadata; the spawner SHALL preserve its exclusive pooled worker lifecycle. Competing, cancelled, early-failed and late-final invocations SHALL NOT exchange metadata or refill an unknown record from another call.

ID: REQ-model-catalog-010
Source: bu-s11n0s.6 original outcome; serving protocol P1-P9
Scope: v1-mandatory

#### Scenario: Recorded Claude multi-model metadata preserves scope
- **WHEN** a genuinely recorded pinned init plus final modelUsage contains two model identities
- **THEN** both validated reported IDs and independent usage rows are retained once, their authority/scope is explicit, and init/requested identity is never promoted into actual serving

#### Scenario: Exit-zero terminal failure cannot be successful
- **WHEN** a recorded result has is_error=true, subtype error_max_turns and exit0
- **THEN** the attempt outcome is runtime_failure, the existing route breaker observes it, and max-turns does not automatically authorize a retry

#### Scenario: No model usage remains explicitly unknown
- **WHEN** a recorded result lacks modelUsage or model identity
- **THEN** the original aggregate tokens are retained when measurable, actual serving and absent costs are unknown, and requested model is never copied into served

#### Scenario: Pinned Codex cannot supply omitted identity fields
- **WHEN** the pinned Codex turn.completed has aggregate usage but no model, CLI version or cost
- **THEN** measured tokens survive and each missing identity/version/cost is unknown; free-text banners/messages do not fill fields

#### Scenario: Gemini fallback provenance cannot prove actual serving
- **WHEN** Gemini stats.models can derive from response.modelVersion or req.model without a discriminator
- **THEN** bounded CLI-reported per-model usage is retained with fallback-ambiguous authority and requested_not_served or actual model-quality credit is withheld

#### Scenario: Malformed metadata is bounded and content free
- **WHEN** metadata has URL/path/message/control text, numeric bool/negative/NaN/overflow, excessive models or conflicting finals
- **THEN** the rejected content is not stored/logged/displayed, a closed unknown/malformed/truncated state survives and complete absence/cost claims are prohibited

#### Scenario: Failure and replay preserve one atomic evidence bundle
- **WHEN** same-key replay/concurrency/conflict or any mandatory evidence insert failure occurs
- **THEN** exact replay returns one stable parent and usage bundle, conflict adds no effects, rollback leaves all planted controls unchanged and independent-role readback proves durable state

#### Scenario: Serving truth does not rewrite route authority
- **WHEN** a reported or proven model differs from requested catalog route
- **THEN** the requested receipt/breaker/quota subject remains route reliability, actual serving is attributed only on response evidence, and model mismatch causes no new invocation or capability enablement

#### Scenario: Cumulative costs are not repeated attempt bills
- **WHEN** a resumed result reports a cumulative total with missing or conflicting predecessor scope
- **THEN** the snapshot stays labelled CLI estimate/conversation cumulative and incremental comparison stays unknown rather than charging that total again

#### Scenario: All invoked producers share the same evidence contract
- **WHEN** spawner/discretion/static or an internally retried, timed-out or cancelled adapter is used
- **THEN** every actual execution exposes normalized evidence and no omitted retry/unknown execution disappears; non-invoked provenance has no fabricated usage
