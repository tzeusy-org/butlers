# Proactive Insight Engine

## Purpose
Defines the central coordination layer for proactive user-facing insights across all butlers. Covers the insight candidate schema, global rate limiting via delivery budget, cooldown tracking, cross-butler deduplication, adaptive delivery with graceful degradation, user-adjustable verbosity presets, and quiet hours suppression. This is the core anti-spam architecture — the system defaults to minimal noise and structurally prevents individual butlers from bypassing delivery controls.

## Requirements

### Requirement: Insight Candidate Schema
Every proactive insight produced by a butler SHALL be represented as a structured candidate row in the `public.insight_candidates` table. Candidates are proposals, not deliveries — they compete for delivery slots during the delivery cycle. Butlers submit candidates via the Switchboard's `propose_insight_candidate()` MCP tool (see Insight Candidate Submission requirement below); they do not write to the table directly.

#### Scenario: Candidate row structure
- **WHEN** the Switchboard's insight broker inserts an insight candidate into `public.insight_candidates`
- **THEN** the row SHALL include: `id` (UUID, primary key), `origin_butler` (TEXT, generating butler name), `priority` (INTEGER, 1-100), `category` (TEXT, domain category), `dedup_key` (TEXT, semantic deduplication key), `cooldown_days` (INTEGER, optional override), `expires_at` (TIMESTAMPTZ, required), `message` (TEXT, human-readable), `channel` (TEXT, optional preferred delivery channel), `metadata` (JSONB, optional butler-specific data), `created_at` (TIMESTAMPTZ, auto-set), `status` (TEXT, default `'pending'`), `delivered_at` (TIMESTAMPTZ, NULL until delivered)

#### Scenario: Valid status transitions
- **WHEN** a candidate's status changes
- **THEN** the only valid transitions SHALL be: `pending` to `delivered`, `pending` to `expired`, `pending` to `filtered`
- **AND** a candidate in `delivered`, `expired`, or `filtered` status SHALL NOT transition to any other status

#### Scenario: Candidate expiry
- **WHEN** a candidate's `expires_at` is in the past at the time of the delivery cycle
- **THEN** the candidate SHALL be marked `status='expired'` and SHALL NOT be considered for delivery

### Requirement: Priority Scoring Convention
Butler-generated insight priorities SHALL follow a standardized range convention to ensure consistent cross-butler ranking.

#### Scenario: Priority range semantics
- **WHEN** a butler assigns a priority to an insight candidate
- **THEN** priorities SHALL follow these ranges: 90-100 for time-critical insights (action needed within 24-48 hours), 70-89 for actionable-soon insights (action within 7 days), 50-69 for informational insights (summaries, milestones, trends), 30-49 for low-urgency nudges (suggestions, reconnections), 1-29 for background observations (verbose mode only)

#### Scenario: Priority boundary validation
- **WHEN** a butler calls `propose_insight_candidate()` with a priority outside 1-100
- **THEN** the tool SHALL return `{"status": "error", "reason": "priority must be between 1 and 100"}` without inserting a row

### Requirement: Deduplication via Semantic Keys
Cross-butler and within-butler deduplication SHALL use semantic `dedup_key` strings rather than message text comparison. Only the highest-priority candidate per `dedup_key` survives the delivery cycle.

#### Scenario: Within-butler deduplication
- **WHEN** the same butler produces two candidates with the same `dedup_key` (e.g., running insight-scan twice before a delivery cycle)
- **THEN** the delivery cycle SHALL retain only the candidate with the higher priority
- **AND** the lower-priority duplicate SHALL be marked `status='filtered'`

#### Scenario: Cross-butler deduplication
- **WHEN** two different butlers produce candidates with the same `dedup_key` (e.g., Relationship and Calendar both producing `birthday:entity-uuid-123:2026`)
- **THEN** the delivery cycle SHALL retain only the candidate with the higher priority
- **AND** ties SHALL be broken by `created_at` ascending (earliest candidate wins)

#### Scenario: Dedup key format convention
- **WHEN** a butler constructs a `dedup_key`
- **THEN** it SHALL follow the format `{category}:{entity-identifier}:{time-scope}` for cross-butler deduplication (no butler prefix — shared namespace)
- **OR** `{butler}:{category}:{entity-identifier}:{time-scope}` for butler-specific insights that should not deduplicate across butlers

#### Scenario: Empty or missing dedup key
- **WHEN** a butler calls `propose_insight_candidate()` without a `dedup_key` or with an empty string
- **THEN** the tool SHALL return `{"status": "error", "reason": "dedup_key is required and must be non-empty"}` without inserting a row

### Requirement: Global Delivery Budget
The system SHALL enforce a global daily delivery budget that caps the total number of insights delivered to the user regardless of how many butlers produce candidates. Individual butlers cannot bypass or increase this budget.

#### Scenario: Budget enforcement during delivery cycle
- **WHEN** the delivery cycle runs and finds N pending candidates after deduplication and cooldown filtering
- **AND** the user's daily budget is B
- **THEN** at most B candidates SHALL be delivered, selected by descending priority with `created_at` ascending as tie-breaker
- **AND** remaining candidates SHALL remain `status='pending'` for the next cycle (not filtered or expired)

#### Scenario: Budget already exhausted
- **WHEN** the delivery cycle runs and B insights have already been delivered today (based on `delivered_at` within the current calendar day in the user's configured timezone)
- **THEN** no additional insights SHALL be delivered
- **AND** pending candidates SHALL remain for the next day's cycle

#### Scenario: Zero budget (verbosity off)
- **WHEN** the user's verbosity is set to `off` or `auto_off` (budget = 0)
- **THEN** the delivery cycle SHALL mark all pending candidates as `status='filtered'` with no delivery, except that under `auto_off` an owner-clause `break_through` candidate is retained and delivered by an urgent cycle
- **AND** butler insight-scan jobs SHALL skip candidate generation entirely (early return)

### Requirement: Verbosity Presets
The user SHALL be able to control insight delivery volume via named presets stored in `public.insight_settings`. The system SHALL default to the most conservative preset.

#### Scenario: Available presets
- **WHEN** the user queries or sets their verbosity level
- **THEN** the valid presets SHALL be: `off` (budget 0), `minimal` (budget 1), `normal` (budget 3), `verbose` (budget 5)
- **AND** a custom integer budget (1-10) SHALL also be accepted

#### Scenario: Default verbosity
- **WHEN** no verbosity setting exists in `public.insight_settings`
- **THEN** the system SHALL default to `minimal` (budget 1)

#### Scenario: Verbosity change via state tool
- **WHEN** a butler runtime instance calls `state_set(key='insight_verbosity', value='normal')` or the user requests a verbosity change through any butler
- **THEN** the setting SHALL be persisted in `public.insight_settings` and take effect at the next delivery cycle

### Requirement: Cooldown Tracking
After an insight is delivered or explicitly dismissed, the system SHALL prevent re-delivery of insights with the same `dedup_key` for a configurable cooldown period.

#### Scenario: Cooldown after delivery
- **WHEN** an insight with `dedup_key='birthday:uuid-123:2026'` is delivered
- **THEN** a cooldown entry SHALL be recorded in `public.insight_cooldowns` with `dedup_key`, `cooldown_until` = `now() + cooldown_days`, and `reason='delivered'`
- **AND** any future candidate with the same `dedup_key` SHALL be filtered out during the delivery cycle until `cooldown_until` has passed

#### Scenario: Default cooldown periods by priority range
- **WHEN** a candidate does not specify a custom `cooldown_days`
- **THEN** the default cooldown SHALL be: priority 90-100 = 1 day, priority 70-89 = 7 days, priority 50-69 = 14 days, priority 30-49 = 30 days, priority 1-29 = 30 days

#### Scenario: Custom cooldown override
- **WHEN** a candidate specifies `cooldown_days=3`
- **THEN** the cooldown period SHALL be 3 days regardless of the candidate's priority range

#### Scenario: Cooldown expiry
- **WHEN** a cooldown entry's `cooldown_until` is in the past
- **THEN** new candidates with that `dedup_key` SHALL be eligible for delivery
- **AND** expired cooldown entries SHALL be cleaned up periodically (retained for audit for 30 days)

#### Scenario: Redelivery after cooldown expiry
- **WHEN** a candidate with a `dedup_key` is delivered again after its prior cooldown entry has expired but has not yet been cleaned up
- **THEN** the existing `public.insight_cooldowns` row for that `dedup_key` SHALL be updated in place (`cooldown_until`, `reason`, `created_at` refreshed to the new delivery) rather than erroring on the `dedup_key` primary key
- **AND** marking the candidate delivered, recording its cooldown, and recording its engagement row SHALL commit as one atomic unit, so a failure partway through never leaves a candidate marked `'delivered'` without its cooldown/engagement bookkeeping

### Requirement: Adaptive Delivery with Graceful Degradation
The system SHALL keep the owner's configured global delivery cap intact while
shaping candidate ordering with per-category engagement weights. A category's
disengagement SHALL never reduce another category's available delivery capacity.
The system SHALL retain total-disengagement auto-off when every delivery has
remained unengaged across the existing fourteen-day safety window.

#### Scenario: Engagement detection
- **WHEN** an insight is delivered
- **THEN** the system SHALL record a row in `public.insight_engagement` with
  `insight_id`, `delivered_at`, `engaged` (BOOLEAN, default FALSE), `category`,
  and `origin_butler`
- **AND** if the OWNER sends any message to any butler within 60 minutes of
  `delivered_at`, the `engaged` field SHALL be set to TRUE
- **AND** ingress from a connector, an automated source, or any non-owner
  (including unresolved/unknown) sender SHALL NOT count toward engagement

#### Scenario: Engagement rate computation
- **WHEN** the delivery cycle ranks eligible candidates
- **THEN** it SHALL derive each category's engagement signal from its last ten
  attributed deliveries
- **AND** a category with no attributed deliveries SHALL retain baseline weight
- **AND** no aggregate engagement rate SHALL reduce the configured global cap

#### Scenario: Budget reduction on low engagement
- **WHEN** a category's engagement rate is at least 0.5
- **THEN** that category's weight SHALL remain at baseline
- **AND** the effective global budget SHALL equal the owner's configured budget

#### Scenario: Moderate disengagement
- **WHEN** a category's engagement rate is at least 0.25 and below 0.5
- **THEN** that category's weight SHALL be reduced to 0.75
- **AND** other categories and the configured global budget SHALL remain unchanged

#### Scenario: Severe disengagement
- **WHEN** a category's engagement rate is below 0.25
- **THEN** that category's weight SHALL be reduced to 0.5
- **AND** other categories and the configured global budget SHALL remain unchanged

#### Scenario: Total disengagement auto-off
- **WHEN** every insight delivered on each of 14 consecutive days remains
  unengaged (at least 1 insight delivered per day)
- **THEN** the system SHALL auto-downgrade verbosity to `auto_off`, a distinct state with budget 0 that is treated as `off` for all routine speech (an owner-declared break-through candidate is the one exception, see Owner-Declared Break-Through Hits Are Observed At Ingest), so an auto-downgrade is distinguishable from the owner's explicit `off`; pre-existing `off` rows remain explicit opt-outs
- **AND** SHALL deliver a final notification: "I've paused proactive insights
  since you haven't found them useful. You can re-enable them anytime."
- **AND** this final notification SHALL be delivered via direct `notify` (not
  through the insight pipeline)
- **AND** for any day in the 14-day window no longer present in
  `public.insight_engagement` (purged), the day's delivered/engaged totals SHALL
  be read from `public.attention_daily_rollup`

#### Scenario: No automatic increase
- **WHEN** a category's engagement evidence improves after its weight was reduced
- **THEN** only that category's later attributed deliveries or an explicit useful
  verdict MAY restore its baseline weight
- **AND** no other category's weight or the configured global budget SHALL change

### Requirement: Quiet Hours Suppression
The system SHALL use the global Owner Attention Policy in
`public.approvals_policy` to configure quiet hours during which routine insights
are not delivered. The policy is evaluated in its IANA timezone as the
end-exclusive interval `[quiet_start_hour, quiet_end_hour)`. Accumulated
candidates are NOT burst-delivered after quiet hours end.

`public.insight_settings` SHALL retain only insight verbosity and budget
controls; it SHALL NOT be a second quiet-hours authority. Missing, incomplete,
invalid, or unreadable policy data SHALL fail open for the regular delivery
cycle after logging the diagnostic condition.

#### Scenario: Canonical quiet-hours configuration
- **WHEN** the owner configures quiet hours through the Owner Attention Policy
- **THEN** the setting is stored in `public.approvals_policy` as
  `quiet_start_hour` (INTEGER, hour 0-23), `quiet_end_hour` (INTEGER, hour
  0-23), and `timezone` (TEXT, IANA timezone)
- **AND** no broker-private quiet-hours setting is read at runtime

#### Scenario: Delivery suppression during quiet hours
- **WHEN** the regular delivery cycle runs and the current time falls within
  the Owner Attention Policy interval
- **THEN** the delivery cycle SHALL skip routine delivery entirely
- **AND** pending candidates SHALL remain for the next non-quiet delivery cycle

#### Scenario: Exact quiet end resumes routine delivery
- **WHEN** the regular delivery cycle runs at exactly `quiet_end_hour` in the
  policy timezone
- **THEN** the policy does not suppress routine candidates on that boundary

#### Scenario: No burst after quiet hours
- **WHEN** the delivery cycle runs after quiet hours have ended
- **AND** candidates accumulated during quiet hours
- **THEN** the daily budget SHALL still apply — at most B insights are delivered
- **AND** candidates that exceed the budget remain pending for the next day
  (they do not get a "bonus" delivery slot)

#### Scenario: No usable policy configured
- **WHEN** `public.approvals_policy` has no complete usable quiet window
- **THEN** delivery SHALL proceed at the scheduled delivery cycle time without
  time-based suppression

### Requirement: Priority-Urgent Bypass of Quiet Hours and the Context Bus
The delivery cycle SHALL allow a candidate whose `priority` is at or above
`URGENT_PRIORITY_THRESHOLD` (90 — RFC 0011's "time-critical" floor) to bypass
both the global Owner Attention Policy and a context-bus `dnd`/`sleeping`
signal. When at least one such candidate is pending during what would otherwise
be a fully-suppressed cycle, the delivery cycle proceeds for urgent candidates
only; candidates below the threshold remain `status='pending'`, untouched, for
a later non-suppressed cycle.

#### Scenario: Urgent candidate delivered during quiet hours, routine candidate untouched
- **WHEN** the delivery cycle runs during active Owner Attention Policy quiet
  hours
- **AND** one pending candidate has `priority=95` and another has `priority=70`
- **THEN** the `priority=95` candidate is delivered (or included in a digest)
- **AND** the `priority=70` candidate's status remains `'pending'` — it is
  neither delivered nor marked `filtered`/`expired` by this cycle

#### Scenario: Fully suppressed cycle when no candidate is urgent
- **WHEN** the delivery cycle runs during active Owner Attention Policy quiet
  hours (or an active context-bus `dnd`/`sleeping` signal)
- **AND** every pending candidate has `priority < 90`
- **THEN** the cycle returns `skipped=True` and delivers nothing
- **AND** one `public.attention_ledger` row is written with `outcome="suppressed"`
  and the triggering `reason`

#### Scenario: Expiry runs regardless of suppression
- **WHEN** the delivery cycle would otherwise be fully suppressed (Owner
  Attention Policy or context bus, no urgent candidate)
- **THEN** the expiry step (marking `expires_at`-past candidates as `expired`)
  still runs unconditionally before the suppression check

### Requirement: Context-Bus Gating of the Delivery Cycle
The delivery cycle SHALL consult the situational context bus
(`public.user_context`) for an active `dnd`, `meeting`, `sleeping`, or
`traveling` signal, deterministically, as an additional suppression input
alongside the global Owner Attention Policy. When more than one such signal
is active, precedence is `dnd`, then `meeting`, then `sleeping`, then
`traveling` — the first of these, in that order, with an active
non-max-held instance wins and is reported as the suppression signal.

The delivery cycle SHALL also treat an active `focused` signal as a
suppression input, ranked immediately after `dnd` and before `meeting` in the
precedence above, with a max-hold TTL of 4 hours, and SHALL report it as
`context_bus:focused` when it wins.

Each signal type has its own max-hold TTL bounding how long that signal
alone may suppress routine delivery, independent of the signal's own (often
much longer) context-bus expiry: `dnd` 4 hours, `meeting` 2 hours, `sleeping`
10 hours, `traveling` 6 hours. A signal whose `set_at` is older than its
max-hold TTL, relative to the delivery cycle's `now`, no longer suppresses
delivery even while it otherwise remains active on the context bus — this
exists because `traveling` may legitimately stay active for up to 30 days
(per the context-bus module's own TTL clamp), and routine insights must not
silently queue for the length of a trip.

#### Scenario: dnd signal suppresses when no quiet hours are configured
- **WHEN** `public.approvals_policy.quiet_start_hour`/`quiet_end_hour` are NULL
  (quiet hours not configured or not active)
- **AND** `public.user_context` has an active `dnd` signal within its max-hold
  TTL
- **AND** no pending candidate is priority>=90
- **THEN** the cycle is suppressed exactly as if quiet hours were active, with
  `reason="context_bus:dnd"`

#### Scenario: meeting or traveling signal suppresses like dnd/sleeping
- **WHEN** `public.user_context` has an active `meeting` or `traveling`
  signal within its max-hold TTL, and no higher-precedence signal is active
- **AND** no pending candidate is priority>=90
- **THEN** the cycle is suppressed with `reason="context_bus:meeting"` (or
  `"context_bus:traveling"`), exactly as `dnd`/`sleeping` suppress today

#### Scenario: focused signal suppresses after dnd within a 4 hour max-hold
- **WHEN** `public.user_context` has an active `focused` signal whose `set_at`
  is within 4 hours of the delivery cycle's `now`, and no `dnd` signal is
  active
- **AND** no pending candidate is priority>=90
- **THEN** the cycle is suppressed with `reason="context_bus:focused"`

#### Scenario: A signal beyond its max-hold TTL no longer suppresses
- **WHEN** `public.user_context` has an active `traveling` signal whose
  `set_at` is more than 6 hours before the delivery cycle's `now`
- **AND** no other suppressing signal is active
- **THEN** the cycle is NOT suppressed by that signal — the context-bus
  consult returns no suppression from it, even though the signal itself
  remains active (not yet expired) on the context bus

#### Scenario: A lower-precedence active signal still suppresses when a higher one has expired its hold
- **WHEN** `public.user_context` has an active `dnd` signal beyond its 4-hour
  max-hold TTL, and an active `meeting` signal within its 2-hour max-hold TTL
- **THEN** the cycle is suppressed with `reason="context_bus:meeting"` — the
  suppression check does not stop at the first (expired-hold) signal in
  precedence order, it falls through to the next eligible one

### Requirement: Owner Attention Policy Is the Only Quiet-Hours Authority
`public.insight_settings` SHALL not contain `quiet_start`, `quiet_end`, or
`quiet_timezone` columns. A guarded core migration SHALL preserve a complete,
valid legacy insight window only when `public.approvals_policy` is incomplete;
a complete canonical Owner Attention Policy wins conflicts.

#### Scenario: Legacy insight fields are removed after guarded migration
- **WHEN** the owner-attention consolidation migration completes
- **THEN** `public.insight_settings` has no quiet-hours fields
- **AND** the broker uses only `public.approvals_policy` at runtime

### Requirement: Attention Ledger Recording of Delivered/Coalesced/Failed Candidates
Every candidate the delivery cycle attempts to deliver SHALL be recorded to `public.attention_ledger`. A single-candidate delivery is recorded with `outcome="delivered"`; when multiple candidates are folded into one digest message (`deliver_count > 1`), each candidate in the digest is recorded with `outcome="coalesced"` — distinguishing "sent alone" from "sent as part of a composed batch" for later dashboard/audit use.

When the `notify_fn` dispatch fails (an error return or an exception), each selected candidate SHALL instead be recorded with `outcome="failed"` and a machine-readable `reason` (`"delivery_error:<detail>"` for an error return, `"unexpected_error:<ExceptionType>"` for an exception), so an insight-delivery outage is provable at the insight choke point instead of reading identically to a benign quiet-hours hold. `failed` MUST NOT be conflated with `deferred`/`suppressed` (benign, chosen holds) — this mirrors the `notify()` boundary's failed-vs-deferred distinction (see `core-notify` spec §"Attention Ledger Recording at the notify() Boundary"). Ledger recording is best-effort/fail-open: a ledger-write failure MUST NOT abort the `delivery_attempt_count`/3-strikes `filtered` bookkeeping it describes.

#### Scenario: Standalone delivery recorded as delivered
- **WHEN** the delivery cycle selects exactly one candidate and delivers it
- **THEN** one `public.attention_ledger` row is written with `outcome="delivered"`, `dedup_key` set to the candidate's `dedup_key`, and `notification_ref` set to the candidate's id

#### Scenario: Digest delivery recorded as coalesced, one row per candidate
- **WHEN** the delivery cycle selects 3 candidates and delivers them as one digest message
- **THEN** 3 `public.attention_ledger` rows are written, each with `outcome="coalesced"` and its own candidate's `dedup_key`/id

#### Scenario: Failed delivery recorded as failed, one row per candidate
- **WHEN** the `notify_fn` call for the selected candidates returns `status="error"` (or raises)
- **THEN** one `public.attention_ledger` row is written per selected candidate with `outcome="failed"`, `source="insight"`, the candidate's `dedup_key`/id, and a `reason` of `"delivery_error:<detail>"` (error return) or `"unexpected_error:<ExceptionType>"` (exception)
- **AND** the existing `delivery_attempt_count` bump and 3-strikes `filtered` transition remain unchanged

#### Scenario: 3-strikes give-up encoded in the failed row's metadata, not a separate row
- **WHEN** a selected candidate's delivery fails for the 3rd time and is marked `filtered`
- **THEN** its `outcome="failed"` ledger row carries `metadata.terminally_filtered=true` and `metadata.retryable=false` — no distinct `suppressed`/`abandoned` row is written, so the terminal give-up is provable via a metadata filter without conflating it with a benign chosen hold
- **AND** a candidate whose failure count is still below 3 records `metadata.retryable=true` (the next cycle retries it)

### Requirement: Hourly Urgent Sub-Cycle
`delivery_cycle()` SHALL accept an `urgent_only` mode used by a dedicated hourly schedule (distinct from the existing daily schedule), so a candidate at or above `URGENT_PRIORITY_THRESHOLD` (90) is delivered within the hour rather than waiting for the next daily cycle.

In this mode:
- candidate selection is narrowed to `priority >= URGENT_PRIORITY_THRESHOLD`
  from the start — routine (sub-threshold) candidates are never selected,
  filtered, deduplicated, or otherwise touched by this cycle;
- the quiet-hours/context-bus consult is skipped outright (not merely
  bypassed after being computed) — an urgent candidate is never suppressed by
  either, so querying them is unnecessary;
- the daily adaptive budget cap does not apply — every eligible urgent
  candidate is delivered (or folded into one digest) this cycle, not just the
  top-B;
- end-of-cycle maintenance (`cleanup_old_rows`, disengagement auto-off) is
  skipped — these are daily-cadence concerns the regular cycle already
  covers once a day.

An explicit `verbosity=off` configuration SHALL still suppress delivery in
`urgent_only` mode (including owner-declared break-through candidates) exactly as it does in the regular cycle — this is a hard
user opt-out, not a time-based deferral the urgent bypass is meant to
override.

#### Scenario: Urgent candidates delivered hourly, routine candidates untouched
- **WHEN** the hourly urgent sub-cycle runs with one candidate at
  `priority=95` and another at `priority=70` both pending
- **THEN** the `priority=95` candidate is delivered
- **AND** the `priority=70` candidate's status remains `'pending'`,
  untouched — it is neither delivered, filtered, nor deduplicated by this
  cycle

#### Scenario: No daily budget cap in urgent_only mode
- **WHEN** the hourly urgent sub-cycle runs with 3 eligible urgent candidates
  pending and the configured daily verbosity budget is 1
- **THEN** all 3 are delivered this cycle, composed into one digest message
  (not capped to 1 by the daily budget)

#### Scenario: Quiet hours and the context bus are bypassed without being queried
- **WHEN** the hourly urgent sub-cycle runs during active quiet hours with an
  eligible urgent candidate pending
- **THEN** the candidate is delivered
- **AND** the context-bus consult is never invoked (the urgent_only path
  narrows to urgent candidates first and skips both suppression checks
  entirely, rather than computing and then ignoring them)

#### Scenario: verbosity=off still suppresses urgent candidates
- **WHEN** `insight_settings.verbosity = 'off'`
- **AND** the hourly urgent sub-cycle runs with an urgent candidate pending
- **THEN** the cycle is skipped and the candidate is marked `filtered`,
  exactly as the regular daily cycle already behaves under `verbosity=off`

#### Scenario: A candidate the urgent sub-cycle already delivered is never re-sent
- **WHEN** the hourly urgent sub-cycle delivers a `priority=95` candidate
- **AND** the next daily cycle runs afterward
- **THEN** the daily cycle's `pending`-status fetch does not include that
  candidate — it was already transitioned to `status='delivered'` by the
  urgent sub-cycle, which is the same row-status guard against double-send
  the daily cycle already relies on for its own deliveries

### Requirement: Insight Candidate Submission via Switchboard MCP
Butlers SHALL submit insight candidates exclusively through the Switchboard's `propose_insight_candidate()` MCP tool. Direct writes to `public.insight_candidates` are prohibited (Rule 3: inter-butler communication is MCP-only through the Switchboard).

#### Scenario: propose_insight_candidate tool signature
- **WHEN** the insight broker module registers its MCP tools
- **THEN** it SHALL expose `propose_insight_candidate(priority: int, category: str, dedup_key: str, message: str, expires_at: datetime, cooldown_days: int | None = None, channel: str | None = None, metadata: dict | None = None, premise: dict | None = None) -> {"status": "accepted" | "filtered" | "error", "reason": str}`

#### Scenario: Origin is derived by the server, never supplied
- **WHEN** a session calls the `propose_insight_candidate()` MCP tool
- **THEN** the tool SHALL have no `origin_butler` parameter, and the staged row's `origin_butler` SHALL be the name of the butler daemon that registered the tool
- **AND** a four-segment (butler-scoped) `dedup_key` whose first segment is not that butler SHALL be refused with `{"status": "error"}` and no row written, while a three-segment (cross-butler) key is accepted
- **AND** in-process producers that import the Python function keep passing their own fixed `origin_butler`

#### Scenario: Successful candidate submission
- **WHEN** a butler calls `propose_insight_candidate()` with valid parameters
- **THEN** the tool SHALL insert a row into `public.insight_candidates` with `origin_butler` set to the calling butler's identity, `status='pending'`, and `created_at=now()`
- **AND** it SHALL return `{"status": "accepted", "reason": "candidate queued for delivery cycle"}`

#### Scenario: Verbosity off rejection
- **WHEN** a butler calls `propose_insight_candidate()` and the global verbosity is `off`
- **THEN** the tool SHALL return `{"status": "filtered", "reason": "verbosity is off"}` without inserting a row

#### Scenario: Dedup key format validation
- **WHEN** a butler calls `propose_insight_candidate()` with a `dedup_key`
- **THEN** the tool SHALL validate that the key matches the format `{segment}:{segment}:{segment}` or `{segment}:{segment}:{segment}:{segment}` (colon-separated, 3 or 4 segments, no empty segments)
- **AND** if the format is invalid, the tool SHALL return `{"status": "error", "reason": "dedup_key must match format {category}:{entity}:{time-scope} or {butler}:{category}:{entity}:{time-scope}"}`

#### Scenario: Missing required fields
- **WHEN** a butler calls `propose_insight_candidate()` with an empty `message` or missing `expires_at`
- **THEN** the tool SHALL return `{"status": "error", "reason": "..."}` with a descriptive message, without inserting a row

#### Scenario: Expired expires_at rejection
- **WHEN** a butler calls `propose_insight_candidate()` with `expires_at` in the past
- **THEN** the tool SHALL return `{"status": "error", "reason": "expires_at must be in the future"}` without inserting a row

### Requirement: Insight Broker Module on Switchboard
The insight broker SHALL be implemented as a Switchboard module (`module-insight-broker`) with the `propose_insight_candidate()` MCP tool and a scheduled task that orchestrates the delivery cycle.

#### Scenario: Module registration
- **WHEN** the Switchboard butler starts with `[modules.insight_broker]` in its `butler.toml`
- **THEN** the insight broker module SHALL register the `propose_insight_candidate` MCP tool and the `insight-delivery-cycle` job

#### Scenario: Delivery cycle execution order
- **WHEN** the `insight-delivery-cycle` job runs
- **THEN** it SHALL execute these steps in order: (1) check the Owner
  Attention Policy — if active, skip and return, (2) expire candidates past
  `expires_at`, (3) filter candidates with active cooldowns, (4) deduplicate
  by `dedup_key` (keep highest priority), (5) compute effective budget (apply
  adaptive reduction), (6) select top-B candidates by priority, (7) deliver
  via `notify` (digest for B>1, standalone for B=1), (8) record cooldowns for
  delivered candidates, (9) record engagement tracking rows, (10) clean up old
  bookkeeping rows (cooldowns older than 30 days past expiry, engagement rows
  older than 30 days); candidates are never deleted by the cycle

#### Scenario: Delivery cycle scheduling
- **WHEN** the Switchboard butler's `butler.toml` configures the `insight-delivery-cycle`
- **THEN** it SHALL run as a daily scheduled task with a configurable cron (default `0 8 * * *` — 8:00 UTC)

### Requirement: Insight Candidate Model
A shared Python dataclass SHALL be available for all butlers to construct well-formed insight candidates for submission via the Switchboard MCP tool.

#### Scenario: InsightCandidate dataclass
- **WHEN** a butler's insight-scan job handler needs to construct a candidate
- **THEN** it SHALL use the `InsightCandidate` dataclass with fields: `priority` (int), `category` (str), `dedup_key` (str), `message` (str), `expires_at` (datetime), `cooldown_days` (int | None), `channel` (str | None), `metadata` (dict | None)
- **AND** the dataclass SHALL provide a `to_mcp_args()` method that returns a dict suitable for passing to the `propose_insight_candidate()` MCP tool call

#### Scenario: Client-side validation
- **WHEN** an `InsightCandidate` is constructed with `priority=0` or `priority=150`
- **THEN** the constructor SHALL raise a `ValueError` with message "priority must be between 1 and 100"
- **AND** this is a convenience validation — the Switchboard tool also validates server-side

### Requirement: Insight Settings Table
User insight preferences SHALL be stored in a dedicated `public.insight_settings` table with a single-row design (one settings record per installation).

#### Scenario: Settings schema
- **WHEN** the `public.insight_settings` table is created
- **THEN** it SHALL include: `id` (INTEGER, primary key, default 1),
  `verbosity` (TEXT, default `'minimal'`), `custom_budget` (INTEGER,
  nullable), and `updated_at` (TIMESTAMPTZ, auto-updated)

#### Scenario: Default row
- **WHEN** the insight system initializes and no settings row exists
- **THEN** a default row SHALL be inserted with `verbosity='minimal'` and all optional fields NULL

### Requirement: Candidate Cleanup
The system SHALL periodically clean up old insight data to prevent unbounded table growth.

#### Scenario: Candidate rows are not deleted by the delivery cycle
- **WHEN** the delivery cycle runs its cleanup step
- **THEN** it SHALL NOT delete any row from `public.insight_candidates`
- **AND** terminal (non-`pending`) candidates SHALL be deleted only by the opt-in, default-off,
  dry-run-capable retention pruner `insight_candidates_prune`, whose default bound is 90 days
  since `created_at` (`docs/operations/data-retention.md`, pruner [C])

#### Scenario: Cooldown row cleanup
- **WHEN** the delivery cycle runs its cleanup step
- **THEN** it SHALL DELETE rows from `public.insight_cooldowns` where `cooldown_until` is older than 30 days in the past

#### Scenario: Engagement row cleanup
- **WHEN** the delivery cycle runs its cleanup step
- **THEN** it SHALL first upsert each affected day's delivered/engaged counts into `public.attention_daily_rollup` (see Requirement: Attention Daily Rollup)
- **AND** it SHALL DELETE rows from `public.insight_engagement` where `delivered_at` is older than 30 days

### Requirement: Attention Daily Rollup
The system SHALL persist a durable daily rollup of owner-engagement signal in `public.attention_daily_rollup`, so the disengagement ratchet's history survives the 30-day `insight_engagement` purge and cannot be poisoned by non-owner ingress.

#### Scenario: Rollup schema
- **WHEN** the `public.attention_daily_rollup` table is created
- **THEN** it SHALL include: `day` (DATE, primary key), `owner_ingress_count` (INTEGER, default 0), `insights_delivered` (INTEGER, default 0), `insights_engaged` (INTEGER, default 0), `updated_at` (TIMESTAMPTZ, auto-updated)

#### Scenario: Owner ingress recorded daily
- **WHEN** the Switchboard's engagement gate resolves an ingress sender to the owner
- **THEN** it SHALL upsert the current UTC day's `owner_ingress_count` in `public.attention_daily_rollup`, incrementing it by 1
- **AND** a rollup-write failure SHALL NOT block ingress routing

#### Scenario: Insight delivery rolled up before purge
- **WHEN** the delivery cycle's cleanup step purges `public.insight_engagement` rows older than 30 days
- **THEN** it SHALL first upsert each affected day's delivered/engaged counts into `public.attention_daily_rollup`

### Requirement: Switchboard insight reader endpoint

The Switchboard SHALL expose a read-only insight reader at `GET /api/switchboard/insights` so dashboard surfaces
can render pending insight candidates without each butler needing read access to the cross-butler
`public.insight_candidates` table. The reader is hosted on the **Switchboard** because the insight
broker (Switchboard) role is the only butler role that already holds SELECT on
`public.insight_candidates`. Per `core_010_insight_tables.py`, `butler_switchboard_rw` is granted full
DML (INSERT/UPDATE/DELETE — hence SELECT) on the table, whereas every other butler role (including
`butler_health_rw`) is granted **INSERT only** and has **no SELECT**. There is no blanket "all butlers
may SELECT all public tables" rule — `database-security` grants butler roles SELECT only on public
tables *outside* the write-authorization matrix, and `public.insight_candidates` is *inside* that
matrix. Hosting the reader on the Switchboard therefore requires **no grant migration** and preserves
schema isolation: a non-Switchboard butler does not gain direct SELECT through a new grant.

The reader SHALL accept a `butler` query parameter that filters by `origin_butler`, a `status`
parameter (default `pending`), and a `limit`. It returns the candidate rows the requesting surface is
allowed to see.

#### Scenario: Read pending health candidates

- **WHEN** the dashboard calls `GET /api/switchboard/insights?butler=health&status=pending`
- **THEN** the Switchboard MUST return insight candidates where `origin_butler = 'health'` and
  `status = 'pending'`
- **AND** each returned item MUST include `id`, `category`, `priority`, `message`, `metadata`,
  `created_at`, `status`, and `expires_at`

#### Scenario: Reader is hosted on the role that already holds SELECT

- **WHEN** the insight reader queries `public.insight_candidates`
- **THEN** it MUST run under the Switchboard (insight broker) role, which already holds access to
  that table
- **AND** no grant migration MUST extend SELECT on that table to the health or dashboard role

#### Scenario: Status filter defaults to pending

- **WHEN** the dashboard calls `GET /api/switchboard/insights?butler=health` with no `status` parameter
- **THEN** only candidates with `status = 'pending'` MUST be returned

#### Scenario: Butler filter scopes the result

- **WHEN** the reader is called with `butler=health`
- **THEN** candidates whose `origin_butler` is not `health` MUST NOT appear in the result

### Requirement: Broker Catch-Up Cycle at Suppression End
When the delivery cycle fully suppresses a routine (non-urgent) cycle —
no candidate at or above `URGENT_PRIORITY_THRESHOLD` pending, and the cycle
returns `skipped=True` with an `outcome="suppressed"` attention-ledger row —
it SHALL reconcile a deterministic one-shot scheduled task that re-invokes
the delivery cycle at the suppression's own computed end instant, instead of
relying solely on the next regularly scheduled cron tick. The suppression
end SHALL be computed as: the Owner Attention Policy's end-exclusive quiet
window boundary when the active suppression is `quiet_hours`; or the
suppressing context-bus signal's `set_at` plus that signal's own max-hold TTL
(per "Context-Bus Gating of the Delivery Cycle") when the active suppression
is a context-bus signal. Reconciliation SHALL be idempotent, keyed by a
single deterministic task identity so a suppressed cycle re-run before the
catch-up fires reschedules the existing task to a materially different
target rather than duplicating it, and best-effort/fail-open: a scheduling
failure SHALL NOT abort or alter the suppressed cycle's return.

A cycle that delivers at least one urgent candidate this tick (the
Priority-Urgent Bypass) was never fully suppressed and SHALL NOT reconcile a
catch-up task. A `daily_hold_mode` cycle that bypasses suppression via the
hard fallback deadline delivers this tick and SHALL NOT reconcile a catch-up
task either. A `daily_hold_mode` cycle that defers on a travel day
(`reason="travel_day_defer"`) IS a fully suppressed skip and SHALL reconcile
a catch-up task for `traveling`'s own max-hold end, exactly like any other
suppressed skip.

#### Scenario: Quiet-hours suppression schedules a catch-up at the policy's end boundary
- **WHEN** the delivery cycle is fully suppressed by the Owner Attention
  Policy quiet-hours window, with no urgent candidate pending
- **THEN** a one-shot catch-up task is reconciled for the exact instant the
  quiet window ends in the policy's configured timezone

#### Scenario: A context-bus signal schedules a catch-up at its max-hold end
- **WHEN** the delivery cycle is fully suppressed by an active context-bus
  signal (`dnd`, `focused`, `meeting`, `sleeping`, or `traveling`), with no urgent
  candidate pending
- **THEN** a one-shot catch-up task is reconciled for that signal's `set_at`
  plus its own max-hold TTL

#### Scenario: A travel-day defer also schedules a catch-up
- **WHEN** `daily_hold_mode=True`, the active suppressing signal is
  `traveling`, and no urgent candidate is pending
- **THEN** the cycle still defers with `reason="travel_day_defer"` (per
  "Hold-Until-First-Active Daily Digest Cadence") AND a one-shot catch-up
  task is reconciled for `traveling`'s max-hold end, even though the hard
  fallback deadline never force-delivers this cycle

#### Scenario: An urgent-bypass cycle does not schedule a catch-up
- **WHEN** the delivery cycle delivers at least one urgent (priority >=
  `URGENT_PRIORITY_THRESHOLD`) candidate this tick, whether or not a
  suppression signal is also active
- **THEN** no catch-up task is reconciled — the cycle was not fully
  suppressed

#### Scenario: Repeated suppression before the catch-up fires reschedules rather than duplicates
- **WHEN** a suppressed cycle reconciles a catch-up task for one computed end
  instant, and a later suppressed cycle (before that task has fired)
  computes a materially different end instant for the same or a different
  active suppression
- **THEN** the existing catch-up task is rescheduled to the new instant
  rather than a second task being created

#### Scenario: Scheduling failure does not abort the suppressed cycle
- **WHEN** reconciling the catch-up task raises an error (e.g. the scheduler
  is unavailable)
- **THEN** the delivery cycle still returns `skipped=True` with its
  suppressed-outcome ledger row intact, exactly as if catch-up reconciliation
  had not been attempted

### Requirement: Bounded Explicit Insight Feedback

ID: REQ-proactive-insight-engine-034

The broker SHALL expose useful, not-now, and never owner-feedback verbs without
adding another global verbosity control. Feedback attribution SHALL be derived by
the server and the persisted evidence SHALL remain content-blind.

#### Scenario: Useful reverses a family hold
- **WHEN** the owner marks an insight useful after snoozing or muting its family
- **THEN** the family cooldown SHALL be removed and its category weight SHALL be eligible to return to baseline

#### Scenario: Not-now is bounded
- **WHEN** the owner marks an insight not-now
- **THEN** a future `snooze_until` SHALL be required and the family SHALL resume after that instant

#### Scenario: Never remains reversible
- **WHEN** the owner marks an insight never
- **THEN** the family SHALL receive an indefinite cooldown
- **AND** a later useful verdict SHALL reverse it

#### Scenario: Bounded doors share one behavior
- **WHEN** feedback is invoked through Switchboard MCP, REST, delivered-message action metadata, or the dashboard insight row
- **THEN** every door SHALL call the same useful, not-now, or never behavior
- **AND** no door SHALL accept a caller-asserted actor

### Requirement: Per-Category Reversible Attention Shaping
The broker SHALL shape candidate ordering with per-category engagement weights
inside the existing global delivery cap. It SHALL publish a content-blind reason
for every reduced category weight.

#### Scenario: Uniform engagement preserves the prior budget
- **WHEN** every eligible category has the same engagement history
- **THEN** category weights SHALL be equal
- **AND** the effective global budget and candidate count SHALL equal the previous global-budget behavior

#### Scenario: One category does not quiet another
- **WHEN** nine of the last ten Health insights were ignored and another category remained engaged
- **THEN** Health SHALL receive a lower weight without reducing the other category's weight
- **AND** its reason SHALL read `hearing less from Health: 9 of last 10 ignored`

### Requirement: Expired-Unseen Attention Truth
Every pending candidate that expires unseen SHALL produce exactly one attention
ledger row with `outcome=expired` and a closed `blocked_by` reason from `budget`,
`cooldown`, `held_by`, or `dedup`.

#### Scenario: Expiry is visible per origin
- **WHEN** a pending candidate expires before delivery
- **THEN** one content-blind ledger row SHALL reference that candidate
- **AND** `GET /api/attention/ledger/summary` SHALL count it as `expired_unseen` for the originating butler

#### Scenario: Equal priority prefers the perishable candidate
- **WHEN** two eligible candidates have equal weighted priority and only one expires before the next regular cycle
- **THEN** the perishable candidate SHALL rank first

### Requirement: Candidate Cooldown Is Not the Only Standing-State Record

Owner condition ledger reconciliation (`owner-condition-ledger` capability) SHALL NOT change `insight_candidates`' cooldown/dedup/verbosity/budget
semantics, which remain the sole delivery-gating mechanism defined elsewhere
in this specification. A producer MAY additionally reconcile a category it
submits candidates for into the owner condition ledger as a state side
effect alongside candidate submission.

#### Scenario: Owner condition reconciliation does not alter candidate delivery

- **WHEN** a producer reconciles a category into the owner condition ledger
  on the same scheduled run it submits an insight candidate for that
  category
- **THEN** the candidate's dedup key, cooldown, expiry, and priority
  evaluation proceed exactly as they would without the reconciliation call
- **AND** a reconciliation failure never blocks, delays, or alters candidate
  submission for that run

### Requirement: Correlated-Candidate Clustering in Digest Formatting
When the delivery cycle composes a multi-candidate digest, it SHALL group
candidates that share a non-null `metadata.entity_id`, or whose event time
windows overlap (`metadata.event_window: {start, end}` as ISO 8601
timestamps, or `metadata.event_date` as an ISO date normalized to a half-open
full UTC-day window `[00:00, next 00:00)`), into one labeled sub-group within
the digest message. An explicit `event_window` is authoritative: `event_date`
is considered only when `event_window` is absent. An explicit `event_window`
SHALL have positive duration (`end > start`); malformed, partial, empty,
wrong-type, or reversed windows resolve no correlation data. Event-window
overlap uses half-open `[start, end)` semantics, so adjacent boundaries alone
do not correlate. Grouping is
transitive: if candidate A links to B and B links to C, all three render as
one group even if A and C share neither an entity nor an overlapping window
directly. This grouping is deterministic and computed without any LLM call.
A candidate with neither field, or with malformed values for either field,
resolves no correlation data and renders as its own singleton entry, in
exactly the same textual form as digest formatting produced before this
requirement existed.

#### Scenario: Candidates sharing an entity render as one correlated group
- **WHEN** the digest includes two candidates whose `metadata.entity_id`
  values are equal and non-null
- **THEN** the digest renders those two candidates under one
  `Correlated (2):` sub-entry instead of two separate flat bullets

#### Scenario: Candidates with overlapping event windows render as one correlated group
- **WHEN** the digest includes two candidates whose `metadata.event_window`
  (or `metadata.event_date`) time ranges overlap
- **THEN** the digest renders those two candidates under one correlated
  sub-entry

#### Scenario: Adjacent UTC event dates remain separate
- **WHEN** the digest includes one candidate with `metadata.event_date`
  `"2026-08-04"` and another with `metadata.event_date` `"2026-08-05"`
- **THEN** the digest renders them as separate entries because their normalized
  half-open UTC-day windows meet at a boundary but do not overlap

#### Scenario: Empty event window fails open to singleton
- **WHEN** a candidate has an explicit `metadata.event_window` whose `start`
  and `end` are equal, alongside a valid window that covers that instant
- **THEN** the empty window resolves no correlation data and both candidates
  render as separate singleton entries

#### Scenario: Invalid explicit event window does not fall back to event date
- **WHEN** a candidate carries a partial, empty, wrong-type, zero-length, or
  reversed explicit `metadata.event_window` together with a valid
  `metadata.event_date` that would overlap another candidate's valid window
- **THEN** the explicit window resolves no correlation data, the event date is
  not used as a fallback, and both candidates render as separate singleton
  entries

#### Scenario: No correlation metadata preserves prior flat-list formatting
- **WHEN** none of the digest's candidates carry `metadata.entity_id`,
  `metadata.event_window`, or `metadata.event_date`
- **THEN** the digest renders as a flat numbered list of
  `[Butler] message` lines, byte-identical in structure to digest formatting
  before this requirement existed

#### Scenario: Malformed correlation metadata fails open to singleton
- **WHEN** a candidate's `metadata.event_window` or `metadata.event_date`
  cannot be parsed as a valid date/timestamp
- **THEN** that candidate is treated as having no correlation data for
  clustering purposes — it does not raise, and does not silently link to an
  unrelated candidate

#### Scenario: Conflicting declared choices become one owner question
- **WHEN** a cluster holds two or more candidates whose `metadata.choice.key`
  is equal and whose `metadata.choice.option` values differ, and an owner
  confirm transport is wired to the delivery cycle
- **THEN** the cycle asks the owner one confirm question whose options are the
  distinct declared options (sorted, at most four), the members are removed
  from the digest and settle as delivered, and the question spends one
  delivery-budget slot
- **AND** an answer records `useful` feedback on every member via
  `record_insight_feedback`, while an unanswered expiry records none
- **AND** a re-detected identical tension (same sorted dedup keys) does not
  open a second question while the first is open
- **AND** a cluster without conflicting choices render exactly as before

#### Scenario: Unavailable question transport falls back to the digest
- **WHEN** no transport is wired, the transport errors, or the cluster's
  options cannot form a valid question
- **THEN** the cluster renders in the normal digest, never silently dropped

### Requirement: Held-By Signal Telemetry on Suppressed Ledger Rows
The delivery cycle SHALL record a `held_by` key in the `metadata` of any
`public.attention_ledger` row it writes with `outcome="suppressed"`, naming
the specific suppression signal — the context-bus signal type (`"dnd"`,
`"focused"`, `"meeting"`, `"sleeping"`, or `"traveling"`) or the literal string
`"quiet_hours"` — so the specific hold is queryable as structured data
without parsing the free-text `reason` field.

#### Scenario: Suppressed ledger row names the holding signal
- **WHEN** the delivery cycle is suppressed by an active `meeting` signal
- **THEN** the resulting `outcome="suppressed"` ledger row has
  `reason="context_bus:meeting"` and `metadata={"held_by": "meeting"}`

#### Scenario: Quiet-hours suppression names quiet_hours as the holding signal
- **WHEN** the delivery cycle is suppressed by the Owner Attention Policy
  quiet-hours window (not the context bus)
- **THEN** the resulting `outcome="suppressed"` ledger row has
  `reason="quiet_hours"` and `metadata={"held_by": "quiet_hours"}`

### Requirement: Best-Effort LLM Synthesis for Correlated Clusters
The delivery cycle SHALL attempt a best-effort one-sentence LLM synthesis for
each correlated cluster (see "Correlated-Candidate Clustering in Digest
Formatting") with more than one member when composing a multi-candidate
digest, rendering the synthesis inline with the cluster's `Correlated (N):`
label on success. Synthesis SHALL use only the "cheap"
model-catalog complexity tier resolved for the delivering butler via the
direct-API runtime lane (`runtime_type="api"`); when that tier resolves to
any other runtime, is unavailable, is over its token quota, times out, or
returns a blank response, synthesis SHALL fail open and the cluster renders
with its pre-existing plain bullet-list formatting. Synthesis SHALL NOT
introduce a new delivery budget knob — call volume is bounded by the
existing per-day candidate budget alone (at most one call per multi-candidate
cluster within an already-budgeted selection).

#### Scenario: Successful synthesis is rendered inline with the cluster label
- **WHEN** a correlated cluster resolves a non-blank one-sentence LLM
  synthesis
- **THEN** the digest renders `Correlated (N): <sentence>` for that cluster,
  followed by its member bullets unchanged

#### Scenario: Synthesis fails open to the plain cluster label
- **WHEN** the cheap tier resolves to a runtime other than the direct-API
  lane, is unavailable, is over quota, times out, or returns a blank response
- **THEN** the cluster renders as `Correlated (N):` with no inline sentence,
  identical to digest formatting before this requirement existed

#### Scenario: No new budget knob is introduced
- **WHEN** cluster synthesis is attempted
- **THEN** the number of synthesis calls in a cycle never exceeds the number
  of multi-candidate clusters within that cycle's already-computed
  `effective_budget` selection — no separate LLM-call budget setting exists

### Requirement: Hold-Until-First-Active Daily Digest Cadence
The daily (non-urgent) delivery cycle SHALL support a `daily_hold_mode` in
which a fully suppressed cycle with no pending urgent (priority >=
`URGENT_PRIORITY_THRESHOLD`) candidate does not unconditionally skip until
the next scheduled daily cron slot. Instead:
- if the active suppressing signal is `traveling`, the cycle SHALL defer the
  routine digest entirely for that tick (`reason="travel_day_defer"`),
  regardless of how long `traveling` has been active, and SHALL NOT
  force-deliver it via the hard fallback deadline below;
- otherwise (an active `dnd`, `focused`, `meeting`, `sleeping`, or quiet-hours
  suppression), the cycle SHALL bypass suppression for the full routine
  pending set once the delivery cycle's `now` reaches the hard fallback
  deadline (11:00 UTC), so a held digest is never silently skipped for an
  entire day.

`daily_hold_mode` has no effect on a cycle that is not suppressed, nor on the
`urgent_only` hourly sub-cycle (which already bypasses this suppression
consult unconditionally per RFC 0011 Amendment 1).

#### Scenario: A travel day defers the routine digest without a deadline override
- **WHEN** `daily_hold_mode=True`, the active suppressing signal is
  `traveling`, and no urgent candidate is pending
- **AND** the delivery cycle's `now` is past the hard fallback deadline
- **THEN** the cycle is still skipped with `reason="travel_day_defer"` — the
  hard fallback deadline does not force delivery on a travel day

#### Scenario: The hard fallback deadline force-delivers a held routine digest
- **WHEN** `daily_hold_mode=True`, the active suppressing signal is `dnd`,
  `focused`, `meeting`, `sleeping`, or quiet-hours, no urgent candidate is pending, and
  the delivery cycle's `now` has reached the hard fallback deadline
- **THEN** the cycle proceeds with the full routine pending candidate set as
  if unsuppressed

#### Scenario: Before the hard fallback deadline, a held digest keeps waiting
- **WHEN** `daily_hold_mode=True`, a non-traveling suppressing signal is
  active, no urgent candidate is pending, and `now` has not yet reached the
  hard fallback deadline
- **THEN** the cycle is skipped with the original suppression reason,
  identical to `daily_hold_mode=False` behavior

### Requirement: Premise-Bound Candidates
A candidate MAY carry a typed `premise` naming the fact its message asserts: `{"kind": "owner_condition", "source", "fingerprint"}` (the condition episode is still active) or `{"kind": "probe", "butler", "probe", "args"}` (a registered, deterministic, zero-LLM probe answers true). `propose_insight_candidate` and its MCP tool SHALL accept `premise`, validate it before any write, and persist it on `public.insight_candidates.premise`. A candidate with no premise SHALL behave exactly as before this requirement.

#### Scenario: A malformed premise is rejected before any write
- **WHEN** a candidate is proposed with an unknown `kind`, a missing required key, or non-object probe `args`
- **THEN** the call returns `status="error"` and no row is inserted

#### Scenario: A premise that is false at send is withdrawn, never sent
- **WHEN** a delivery cycle runs and a pending candidate's premise evaluates false (for example the bill it names is now paid)
- **THEN** before suppression, cooldown, dedup and budget are applied the candidate SHALL move `pending -> withdrawn`, the notify function SHALL NOT be called for it, and one attention-ledger row with `outcome="withdrawn"` and `reason="premise_false"` SHALL be recorded
- **AND** a replayed cycle SHALL NOT withdraw or record it again

#### Scenario: An unknown premise is delivered stamped, never claimed as rechecked
- **WHEN** a probe errors, is not registered, or finds no evidence row
- **THEN** the candidate is delivered with its text suffixed `(as of <created_at UTC>)` and SHALL NOT be described as rechecked
- **AND** the stored `insight_candidates.message` is unchanged

### Requirement: In-Place Amendment of Delivered Insights
When a delivered candidate's `owner_condition` premise resolves, the delivered message SHALL be corrected without a new notification. Both owner-condition resolution paths, the ledger's `reconcile_snapshot` `post_write` hook and the explicit `resolve_condition` facade, SHALL enqueue one `public.insight_amendments` row per delivered candidate whose premise names the resolved condition, inside the resolving transaction, idempotent on `(candidate_id, premise fingerprint + resolved_at)`. The delivery cycle SHALL apply pending amendments before any early return, independent of quiet hours, verbosity and budget.

#### Scenario: A standalone Telegram delivery is edited in place
- **WHEN** a pending amendment's candidate was delivered standalone with a stored chat id and provider message id
- **THEN** the cycle edits that message to a struck-through original plus `Resolved HH:MM UTC`, marks the amendment `applied`, and records one `outcome="amended"` ledger row

#### Scenario: A resolved digest line is struck inside the delivered Telegram digest
- **WHEN** pending amendments' candidates were delivered as lines of one Telegram digest with a stored chat id, provider message id and sent text
- **THEN** the cycle edits that one message once, striking every resolved line (earlier applied strikes kept) with its `Resolved HH:MM UTC` note and leaving other lines untouched, marks those amendments `applied`, and sends no new notification
- **AND** a replayed cycle issues no second edit

#### Scenario: An uneditable delivery folds into the next digest
- **WHEN** the delivery was a digest whose sent text was not recorded, was sent over email, has no provider reference, the edit is rejected (Telegram 400), or three transport attempts fail
- **THEN** the amendment becomes `fold` and the next delivery that happens anyway SHALL carry a `Since last digest: Resolved ...` line, after which it is `folded`
- **AND** a correction SHALL NEVER be sent as its own standalone message

#### Scenario: Repeated reconciles stay single
- **WHEN** the same resolved condition is reconciled again
- **THEN** exactly one amendment exists for the candidate and episode, and a second cycle performs no second edit

#### Scenario: An explicit resolution amends exactly like a snapshot resolution
- **WHEN** an owner condition that is the premise of a delivered candidate is resolved by the explicit `resolve_condition` facade
- **THEN** exactly one amendment is enqueued for that candidate in the same transaction as the resolution, and resolving again enqueues none
- **AND** a failed enqueue never rolls back the resolution

#### Scenario: A forged enqueue writes nothing
- **WHEN** a role granted EXECUTE on the SECURITY DEFINER `public.enqueue_premise_amendments` calls it for a condition with no `resolved` `owner_conditions` row, or with a `resolved_at` that differs from that row's
- **THEN** it returns 0 and writes nothing
- **AND** a genuine call keys the episode on the ledger row's own fingerprint and `resolved_at`, rendered identically from any session time zone or date style, and stores no caller-supplied summary

#### Scenario: Amendment evidence outlives candidate cleanup
- **WHEN** a candidate that has an amendment is deleted
- **THEN** the amendment row remains, and the delivery cycle skips it without error
- **AND** broker cleanup settles a `pending` or `fold` amendment whose candidate is gone to the terminal `orphaned` state; amendment rows are never deleted

### Requirement: Premise Amendment Migration Evidence

The premise-amendment migration lifecycle SHALL distinguish the ordinary migration login's privilege-filtered metadata inventory from table row visibility, ownership and SECURITY DEFINER execution authority. A controlled bounded core_255 rollback SHALL retain existing `public.insight_amendments` rows while their referenced candidates remain, preserve the existing runtime row policy, and remove the candidate premise and delivery-reference columns with their documented lossy folds. Retention SHALL NOT be treated as permission to broaden runtime grants or as proof that bootstrap-recreated functions have converged to the ordinary migration owner.

#### Scenario: Bootstrap installation preserves metadata visibility without widening row authority

- **WHEN** core_255 installs the amendment table under managed bootstrap authority after an ordinary migration to core_254
- **THEN** the existing targeted Switchboard table grant makes its columns visible to the ordinary migration login through its configured inherited membership
- **AND** actual runtime roles remain subject to the amendment table's current Switchboard row policy before and after a replay of the production bootstrap
- **AND** producer enqueue and the narrow finance probe use their existing fixed function interfaces rather than new direct peer-schema access

#### Scenario: A bounded rollback retains queued correction evidence

- **WHEN** an owning or managed-bootstrap migration bounds its upgrade at core_255 and rolls back to core_254
- **THEN** existing pending, applied, fold and folded amendment rows retain their ids and stored fields while their candidates remain
- **AND** candidate premise and delivery-reference data is removed, candidate withdrawn status folds to filtered, and the ledger's documented withdrawn and amended folds remain cumulative-CHECK safe
- **AND** the rollback does not claim that the surviving table means amendment delivery is available to the older code

#### Scenario: Metadata inventory loss is diagnosed with a positive object witness

- **WHEN** a disposable PostgreSQL round-trip comparison reports the amendment table only in the fresh database
- **THEN** the investigation compares a positive qualified administrative object witness with the ordinary login's metadata inventory and records login, object owner, database/schema ownership, effective inherited privileges and per-creator defaults before attributing the failure to teardown
- **AND** grant-only and retention-only controls are tested separately when the historical correction changed both
- **AND** missing function execution or ownership convergence is recorded independently of table inventory equality
- **AND** the actual ordinary core migration entrypoint is exercised while a bootstrap-created amendment table still has its bootstrap owner, before any ordinary DROP/recreate, with the reached revision, phase, SQLSTATE and separate before/after catalog and version witnesses recorded
- **AND** hypothetical destructive diagnostics and the exact current bootstrap-created replay are classified separately, and an existing replay failure is returned with a concrete scoped forward proposal rather than claimed repaired by metadata equality

### Requirement: Privileged Bootstrap Converges the Amendment Table Owner

The privileged managed bootstrap SHALL narrowly converge an existing ordinary `public.insight_amendments` table from the actual current bootstrap owner to the existing configured trusted ordinary migration identity before subsequent ordinary core replay. An absent table and an already-converged owner SHALL be no-ops. Unexpected relation kind, third ownership or unsafe/unknown target identity SHALL fail closed; no generic owner reassignment, role creation, new grant, destructive recreation, applied-revision rewrite or new caller interface SHALL be introduced. Read-only initial classification SHALL precede bootstrap side effects, and the transition SHALL revalidate qualified object/owner/target identity under a finite nonwaiting exclusive lock. Its atomic ownership block SHALL preserve complete amendment rows, logical definitions, FK, runtime effective privileges and grant options, RLS flags/policy bodies and function bodies. The same atomic block SHALL converge the two core_255 SECURITY DEFINER functions (`public.enqueue_premise_amendments`, `public.resolve_finance_bill_status`) under the same rule — absent or already-target is a no-op, only the bootstrap owner transfers, a third owner fails closed in the read-only preflight — preserving their bodies, `proconfig` and runtime EXECUTE rights. Expected PostgreSQL owner-OID ACL and dependent-index/TOAST/owned-sequence ownership effects SHALL be separately measured. The trusted migration owner's ordinary RLS bypass SHALL be explicit and SHALL NOT be conflated with runtime-role authority. Existing historical diagnostics, six causal variants, 45 role controls, two bootstrap replays, 43-row baseline, all amendment retention states and bounded cumulative CHECK/lossy-fold/q34 invariants SHALL remain enforced. Actual ordinary canonical replay SHALL reach the dynamic core head and durable per-schema version/data witnesses; metadata, a stamped head, mocks or expected-failure green SHALL NOT establish repair. Function/caller/FK/FORCE-RLS hardening remains a separate contract.

ID: REQ-proactive-insight-engine-033
Source: RFC0006; scripts/init-db.sql Important ownership note; bu-d55reo adopted complete canonical P0-P9; scripts/init-db.sql qualified owner convergence
Scope: v1-mandatory

#### Scenario: First absent table and already ordinary-owned replay remain no-ops
- **WHEN** the managed privileged bootstrap encounters no amendment table, or an actual ordinary-first table already owned by the configured trusted migration login, including a repeated convergence
- **THEN** the ownership block issues no ownership-changing DDL and separate readback confirms unchanged relation/data/catalog authority for each present-table companion
- **AND** the ordinary-first and repeated canonical migration paths retain their genuine dynamic-head and runtime-role controls

#### Scenario: Populated bootstrap-owned table permits real ordinary continuation
- **WHEN** the exact current privileged core_255 installation retains 43 amendment rows after its two baseline bootstrap replays, and the actual unmodified privileged bootstrap converges the qualified table to its configured trusted normal migration identity
- **THEN** the actual ordinary canonical entrypoint completes through the dynamic core head without stamping past255, and separate per-schema version and complete-row readbacks witness durable success
- **AND** a second-schema continuation and a repeated bootstrap preserve the same completed authority and data

#### Scenario: Unexpected owner, object or configured identity refuses before side effects
- **WHEN** initial read-only classification finds a planted third-owned relation, wrong relation kind, missing configured identity or a runtime/recovery identity instead of the trusted migration identity
- **THEN** bootstrap refuses before its first extension/role/schema/ACL side effect and separate planted catalog/data/version witnesses remain unchanged
- **AND** the corresponding genuine bootstrap-owned ordinary table and valid configured target are accepted without granting membership or appropriating another owner

#### Scenario: Transfer lock, race and transaction failures remain bounded and atomic
- **WHEN** another connection holds the qualified table's exclusive lock, or the actual OID/owner/target changes before transition, or a disposable failure aborts the ownership block
- **THEN** nonwaiting exclusion or identity revalidation refuses, the ownership block releases its resources on transaction exit, and independent readback proves no partial owner/data/ACL/version transition
- **AND** release of the held lock permits the same genuine operation to complete
- **AND** the receipt separately records any earlier committed legacy-bootstrap effects and never asserts rollback of the whole existing psql script

#### Scenario: Runtime matrix survives expected owner effects
- **WHEN** table ownership changes under the privileged bootstrap and the configured normal migration owner performs its real post-convergence DDL/row observation
- **THEN** its trusted-owner RLS bypass is explicit, while actual runtime SET ROLE acquisitions retain the existing Switchboard/peer/foreign-schema/write-refusal behavior and grant options
- **AND** raw table/column ACL observations show only the expected old-owner-to-new-owner grantor/grantee remapping or consolidation, dependent ownership follows the table, and logical index/FK/default definitions, RLS flags/policies and complete original rows remain unchanged
- **AND** no new DML grant, FORCE-RLS or function-authority convergence is inferred

#### Scenario: Exact historical failure remains a causal negative
- **WHEN** only the uniquely identified convergence block is neutralized in a full source-bound disposable bootstrap copy and the exact populated supported-current state is replayed through the ordinary entrypoint
- **THEN** actual core_255 CREATE INDEX again raises42501 before ALTER while qualified object/metadata positives and separate unchanged catalog/data/version witnesses remain
- **AND** all original 45 role controls, six separately labeled historical variants and two original bootstrap replays remain enforced, the fixture path is restored on normal and exceptional exit, and actual unmodified bootstrap supplies the success companion before any destructive diagnostic

#### Scenario: Independent lifecycle proof retains historical contracts and attribution
- **WHEN** the bounded repair is validated, reviewed and delivered through normal native/source/hosted/protected operations
- **THEN** all existing amendment states, candidate retention (core_312 replaced the cascade with indefinite amendment retention), documented core168/241/255 lossy folds, cumulative CHECK and q34 provenance assertions remain enforced with independent durable readback
- **AND** function ownership/caller/EXECUTE and FK/FORCE-RLS hardening are reported separately, source/mock/collection or historical diagnostic green is never called SQL repair, and full original delivery outcomes remain required for closure

### Requirement: Finance contribution protection survives durable insight processing

The insight broker MUST preserve a Finance contribution protection floor bound to the exact subject, display value, revision and message through persistence and every derived message. Only the trusted deterministic producer SHALL supply an owner-only proof; public JSON labels, current session context and derived text MUST NOT upgrade stored provenance.

ID: REQ-proactive-insight-engine-035
Source: bu-svqpzo.19 proposed persisted contribution contract; RFC 0038 D6; canonical Messenger bu-vbdug9.1
Scope: v1-mandatory

#### Scenario: R01 Extracted subscription names remain protected through the actual producer

- **WHEN** an extracted subscription service contains a bare host, an HTTPS URL or hostile markup
- **THEN** the real registered writer, stored row and Finance scan MUST preserve its extracted origin through candidate persistence to the actual final delivery consumer
- **AND** raw stored names MUST remain unchanged while text and metadata readback MUST NOT create an active extracted link or preview

#### Scenario: R02 Extracted payees use the same protection

- **WHEN** a bill due, reconciliation or predicted-bill candidate incorporates an extracted payee
- **THEN** the same origin and revision protection MUST survive the actual bill writer and name-bearing producer branch
- **AND** payment destination, bill settlement and reconciliation authority MUST remain unchanged

#### Scenario: R06 Unprovable contribution origin stays conservative

- **WHEN** a candidate is legacy, lacks a valid producer binding or carries forged, malformed or conflicting provenance
- **THEN** its Finance display contribution MUST require inert rendering
- **AND** public MCP JSON and a later owner session MUST NOT construct an owner-only proof, clear the protection floor or rebind it to different content

#### Scenario: R07 Broker delay and restart retain the protection floor

- **WHEN** a candidate is held for quiet hours, attention policy, day boundary or process restart
- **THEN** the persisted row and its later replay MUST retain protection with the original subject, value and revision bindings
- **AND** current quiet/context checks, expiry, priorities and budgets MUST still apply; re-reading current owner context MUST NOT upgrade the stored origin

#### Scenario: R08 Failed delivery and replay do not lose protection

- **WHEN** a protected delivery fails or is replayed by the existing broker retry path
- **THEN** all subsequent attempts MUST retain its protection and exact contribution bindings
- **AND** existing failure and attempt accounting, three-failure policy and unknown-outcome semantics MUST remain; no automatic duplicate-send or safe-retry claim is added

#### Scenario: R09 Derived summaries and amendments inherit all contributors

- **WHEN** synthesis, digest formatting, folded amendments or prepared-action doors derive text from protected contributions
- **THEN** the resulting text MUST require the union of every contributor protection floor
- **AND** paraphrase, ordering or a newly generated summary MUST NOT clear protection; separately bound server-created controls MUST keep their own authority without making extracted text active

#### Scenario: R15 Successful in-place amendments retain the complete protection floor

- **WHEN** a stored Finance insight is amended in place through `apply_pending_amendments`, the production `_build_switchboard_insight_amend_fn`, `amend_delivery` and the registered Telegram edit consumer
- **THEN** the complete replacement MUST inherit the union of the persisted original message's and every new contributor's protection, bound to their exact values and revisions; a current session, public flag or resolution note MUST NOT clear it
- **AND** a successful protected edit MUST use the same canonical rendering primitive for all replacement text, with every link inert and previews disabled, while preserving authenticated target/message identity and current edit permission
- **AND** if that trusted edit path cannot enforce protection, it MUST refuse before the provider call and truthfully use the existing rejected-edit/fold path with the full persisted protection union; it MUST NOT mark the raw edit applied or lose protection in the later digest
- **AND** owner-only independently unexposed edits MUST retain ordinary rendering, and existing amendment CAS, attempt limits, cancellation, ambiguous outcomes and replay accounting MUST remain; no unknown edit becomes a claimed success, duplicate send or invented safe retry

### Requirement: Owner-Declared Break-Through Hits Are Observed At Ingest

The system SHALL evaluate every accepted inbound message against the owner's current break-through clauses at ingest, independent of ingestion rules, and SHALL record each match once as a durable hit and announce it as a metadata-only `switchboard.break_through_hit` event. A clause is owner-authored only (the authenticated dashboard route), never created by a butler or a model tool. Each announced hit queues one urgent, content-free insight candidate that the broker delivers within seconds, except that hits past a clause's hourly cap (3) fold into one pending "and N more" candidate delivered by the next hourly urgent cycle; the owner's own current clause, not a model or a producer, is the authority to interrupt.

Source: bu-s11n0s.8 S1, S2 (owner-released intent bu-9zmre6)
Scope: v1-mandatory

#### Scenario: A matching inbound message yields one hit and one event

- **WHEN** an inbound message is accepted whose resolved sender entity, authenticated sender domain, channel or account-security kind matches a current, unrevoked, unexpired clause
- **THEN** exactly one row is recorded in `switchboard.break_through_hits` keyed by `(clause_id, source_request_id)` and exactly one `switchboard.break_through_hit` event is published
- **AND** one urgent insight candidate (priority 95, category `break_through`) is queued for it

#### Scenario: The event carries metadata only

- **WHEN** the event is published
- **THEN** its payload contains only the clause id, the channel, the source request id and, when the sender resolved to an entity, that entity's display name
- **AND** it never contains a message body, subject, snippet, sender address or link, and an unresolved sender is never replaced by its address

#### Scenario: A replay is silent

- **WHEN** the same `(clause_id, source_request_id)` is observed again, such as a connector replay
- **THEN** the insert conflicts, no second event is published and the first hit is unchanged, including under concurrent replays
- **AND** a replay never loses an announcement: a hit whose event and candidate were not completed (a timeout or crash after the insert) stays unpublished and is announced by the next replay or the hourly sweep once its lease lapses, while a published hit is never announced again

#### Scenario: The owner is told within seconds, without content

- **WHEN** a hit is announced
- **THEN** a delivery cycle scoped to that one candidate runs immediately with the production notify path, and the owner receives one line naming the sender's display name and the channel only
- **AND** the line never contains a body, subject, snippet, address or link, and the observation runs as a tracked background task so ingest never waits for it
- **AND** a failed send leaves the candidate pending for the hourly urgent cycle and never re-announces the hit

#### Scenario: The owner's current word decides at send time

- **WHEN** the clause is revoked after the hit, or the owner has replied in the same thread after the message arrived
- **THEN** nothing is sent: the broker re-evaluates the live clause, and the `switchboard`/`inbound_still_unanswered` probe withdraws the candidate unsent with `premise_false`
- **AND** a probe that cannot read its inputs is unknown, never a withdrawal, and the owner's own message is never a hit

#### Scenario: Auto-off does not mute the owner's declared sender, an explicit off does

- **WHEN** the total-disengagement ratchet has written `verbosity = 'auto_off'` (budget 0 like `off`)
- **THEN** routine speech stays muted but an owner-clause break-through candidate is still proposed and delivered by an urgent cycle, and no other category is
- **AND** an explicit `verbosity = 'off'` stops every candidate including break-through, and existing `off` rows remain explicit

#### Scenario: A flood from one clause folds into one line

- **WHEN** a clause records more than 3 hits within a rolling hour
- **THEN** the first 3 each get their own line and every further hit folds into a single pending "and N more from senders you declared (<channel>) - open" candidate per clause, updated in place and delivered by the next hourly urgent cycle
- **AND** the folded line names no sender and carries no text, a replayed hit counts once because rank is read from the unique hit rows, and every folded hit is closed (never retried)

#### Scenario: A promoted skip rule does not hide a hit

- **WHEN** an ingestion rule skips or blocks the same sender
- **THEN** the hit is still recorded and announced, because the evaluator reads only the sender, channel and account-security classification

#### Scenario: Unknown is routine and ingest never fails

- **WHEN** the evaluator is unavailable (the interface is deactivated, the function raises, or the observation exceeds its timeout)
- **THEN** the message is accepted as if no clause matched, no hit or event is recorded, and the fault is logged by error class at most once per interval rather than once per message
- **AND** the observation is bounded by a single timeout and never raises into ingest

#### Scenario: The owner can list their current clauses

- **WHEN** the owner's verified cookie session reads `GET /attention/break-through-clauses`
- **THEN** the unrevoked clauses are returned newest first (matcher ids, scope, expiry, creation time), from the same single clause store the create and revoke routes write
- **AND** the read needs the session but not the CSRF proof, is refused for any non-cookie authority, and never exposes message content

#### Scenario: The owner can list and revoke clauses from Telegram but never grant

- **WHEN** the primary owner's Telegram channel sends exactly `/reach`
- **THEN** the connector answers deterministically with the unrevoked clauses and a signed, chat-bound revoke button per clause, and the message never reaches ingest or any model
- **AND** a revoke tap is honoured only from the primary owner channel, verified at the connector and again at the API, through the connector-credential route and two narrow SQL functions (`dashboard_attention.owner_channel_list`, `dashboard_attention.owner_channel_revoke`), the second of which only sets `revoked_at` on one live clause
- **AND** no Telegram path can create a clause: `dashboard_attention.api` keeps the verified cookie session and CSRF proof for `clause_create` and `issue`, so a break-through clause is only ever granted from the dashboard

#### Scenario: Telegram proposes a clause and only the dashboard confirms it

- **WHEN** the primary owner sends `/reach add <matcher>` in a private chat
- **THEN** one pending row of matchers only (sender domain, channel, security kind, scope; never message text) is written to the owner-owned `dashboard_attention.reach_proposals` table (no runtime role can read or write it directly; only the migration role may SELECT it for backup) through the SECURITY DEFINER `dashboard_attention.owner_channel_propose(jsonb)`, which validates lengths and closed sets again, expires the proposal after 24 hours, treats an identical live proposal as the same proposal and refuses an eleventh pending proposal, and no clause exists
- **AND** the dashboard `/settings/reach` page lists pending, unexpired proposals, and Confirm (behind a confirm dialog, with no optimistic update) calls the cookie-session, CSRF-checked `dashboard_attention.api` action `proposal_confirm`, which creates the clause in the one clause store and marks the proposal consumed in one transaction; Dismiss calls `proposal_dismiss`
- **AND** an expired, dismissed or already consumed proposal cannot be confirmed, so a repeated confirm creates no second clause, and the Telegram connector credential can reach neither `clause_create` nor any proposal action

#### Scenario: A clause nobody opens is asked about once, then goes dormant

- **WHEN** the deterministic hourly Switchboard sweep finds a live clause at least 30 days old (or 30 days past the owner's last keep) whose break-through lines were delivered in the last 30 days and none was opened, where "opened" is the delivered line's `insight_engagement.engaged` flag
- **THEN** exactly one content-free "keep?" candidate (category `break_through_keep`, below the urgent threshold, no sender, address or message text) is queued through the ordinary insight broker, and the clause is marked `asked` in the owner-owned `dashboard_attention.clause_decay` table (no runtime role can read or write it directly; only the migration role may SELECT it for backup)
- **AND** a clause with no hit at all for 90 days is marked `dormant`: the fixed evaluator skips it, so it no longer breaks through, while it stays listed on `/settings/reach` and can be revived
- **AND** decay only narrows: the sweep reaches the clause store through two Switchboard-only SECURITY DEFINER functions (`decay_clauses` reads live clause ids and dates, `decay_apply` enforces the 30 and 90 day age thresholds itself), and can neither create, widen, revoke nor re-arm a clause; dormancy is a caller-asserted narrowing bounded by age, because the definer cannot verify "no hit in 90 days" (the Switchboard owns that evidence), so a hostile Switchboard could dormant an old clause early but never a clause under 90 days old, and the owner can revive it
- **AND** keeping an asked clause or reviving a dormant one is only the cookie-session, CSRF-checked `dashboard_attention.api` action `clause_keep` (`POST /api/butlers/attention/break-through-clauses/{id}/keep`), behind a confirm dialog for a revive; no Telegram path keeps or revives, because re-arming a clause is grant-adjacent

#### Scenario: Revoking a clause stops new hits and keeps old ones

- **WHEN** the owner revokes a clause
- **THEN** later messages no longer match it, and hits already recorded remain, because the hit record has no delete or truncate path and no update path beyond its announcement lease (`claimed_at`, and a one-way `published_at`)

### Requirement: Premise-Outcome Ledger

ID: REQ-proactive-insight-engine-037
Source: bu-s11n0s.15 adopted design (2026-10-16 regroom) and RFC 0011 as kept by RFC 0038; vision success markers (reduce frequency when the owner disengages)
Scope: v1-mandatory

Switchboard SHALL enroll every terminal premise-bound insight candidate, while its observation window is open, into `public.insight_outcomes` with exactly one exposure: `delivered` or `coalesced` (treated), `held_budget` or `held_context` (natural holdouts; nothing is withheld deliberately), or `withdrawn`, `shadowed`, `held_custody`, `held_unverified` or `failed` (excluded from both arms). A delivery refused because an owner endpoint was under a custody hold SHALL be `held_custody`, never a holdout. A daily deterministic sweep SHALL record the outcome once: `resolved` with the owner-condition episode's exact `resolved_at` and `resolution_reason` (`unspecified` when absent), or with the sweep time and precision `observed_by` for a probe premise seen to stop holding within the window; `persisted` when the premise still holds at window close; a probe flip first seen after the window closed SHALL never be `resolved`: it is `persisted` when a check at or after the window end saw the premise holding, otherwise `unmeasurable`; `unmeasurable` after three unknown reads, never "ineffective". A settled row SHALL never be reopened, enrollment and the sweep SHALL be idempotent, and the ledger SHALL be readable and writable only by the Switchboard runtime role. This slice SHALL NOT change what the broker delivers.

#### Scenario: Both arms resolve and a rerun changes nothing

- **WHEN** two premised bill candidates meet a budget of one, so one is delivered and the other expires held by budget, and both bills are then paid
- **THEN** the ledger holds one `delivered` and one `held_budget` row, the sweep records both `resolved` with precision `observed_by`, and a second enrollment and sweep change no row

#### Scenario: An owner-condition premise resolves exactly

- **WHEN** a delivered candidate's owner-condition episode resolves with a resolution reason
- **THEN** its outcome is `resolved` with the episode's own `resolved_at`, precision `exact` and that reason

#### Scenario: Custody and unknown reads are not attention signals

- **WHEN** a candidate's delivery is refused by an endpoint custody hold and its probe premise cannot be read
- **THEN** its exposure is `held_custody` and, after three unknown reads, its outcome is `unmeasurable`

### Requirement: Premise-Outcome Efficacy

ID: REQ-proactive-insight-engine-038
Source: bu-s11n0s.15 adopted design (2026-10-16 regroom), slice 2; RFC 0011 as kept by RFC 0038
Scope: v1-mandatory

After each sweep, Switchboard SHALL roll settled ledger rows up into `public.insight_class_efficacy`, one row per origin butler, category, priority band and day, comparing the treated arm (`delivered`, `coalesced`) with the natural holdout (`held_budget`, `held_context`) only within one priority band: `low` below 50, `normal` from 50, and `urgent` at or above the urgent threshold. Each row SHALL carry both arms' measured counts, resolved counts and median time to resolve from `proposed_at`; excluded exposures and `unmeasurable` outcomes SHALL count in neither arm. A class with fewer than five measured rows in either arm SHALL be `unmeasured`; otherwise its verdict SHALL be one of `effective`, `self_resolving` or `ignored`, and its evidence SHALL label it observational. A sweep that fails or yields to a concurrent run SHALL leave the previous rows in force. `GET /api/attention/efficacy` SHALL return the latest row per class and band with the degraded envelope: `source_available: false` when the Switchboard pool is unreachable, never an empty calm list. No verdict SHALL change what the broker delivers in this slice.

#### Scenario: A self-resolving class

- **WHEN** six delivered and five budget-held candidates of one class in one band all resolve within a day
- **THEN** the class's row reads `self_resolving` with 6 of 6 treated and 5 of 5 held resolved, and its evidence says it is observational

#### Scenario: Too few to judge

- **WHEN** a class has fewer than five measured rows in either arm
- **THEN** its verdict is `unmeasured`

#### Scenario: Efficacy source unreachable

- **WHEN** the dashboard API cannot reach the Switchboard pool
- **THEN** `GET /api/attention/efficacy` returns no rows with `source_available: false`

### Requirement: Premise-Outcome Shaping

ID: REQ-proactive-insight-engine-039
Source: bu-s11n0s.15 slices 3-5; owner decision 2026-11-21 (`insight-outcome-shaping` = A); RFC 0011 as kept by RFC 0038
Scope: v1-mandatory

`public.insight_settings.outcome_shaping` SHALL be `observe` (the default) or `shape`, SHALL be written by the owner alone (no agent, tool, route or job writes it), and under `observe` delivery SHALL be exactly what it would be without any verdict. Under `shape`, a routine delivery cycle SHALL read each pending candidate's latest class verdict within its priority band, ignoring a verdict computed more than 14 days ago, and SHALL: make a `self_resolving` class digest-only, so its candidates are never sent standalone, take no delivery slot, ride only a delivery already going out and otherwise stay pending; and replace the click-proxy weight of an `effective` class with the baseline weight. The `category_budget_reasons` of such a cycle SHALL cite the verdict's counts. A candidate whose priority is at or above the urgent threshold, the break-through category, and the urgent-only sub-cycle SHALL never be shaped. A `useful` verdict on the class decided after its current verdict began SHALL restore it, and a `never` verdict SHALL still mute it. Under `shape`, a delivery that carries a candidate of a class newly `self_resolving`, or newly `ignored` with no owner feedback on it in 30 days, SHALL carry one line citing the counts, with the existing useful and mute doors on one delivered candidate of the class, and SHALL NOT say it again about that class within 30 days; the line SHALL be recorded only after the delivery succeeded. Under `shape`, a delivery whose class has a fresh verdict other than `unmeasured` in the candidate's own priority band SHALL get no `insight_engagement` row, so the 60-minute any-message mark, the category weight and the 14-day disengagement rate never count it (an urgent-band delivery, and an unpremised or unmeasured class, keep the proxy). A candidate that rode a delivery SHALL NOT count against the daily send budget, including the timed lane's. No model SHALL be involved and nothing SHALL be withheld deliberately.

#### Scenario: Observe changes nothing

- **WHEN** a class is `self_resolving` and `outcome_shaping` is `observe`
- **THEN** its candidate is delivered standalone exactly as before and no class state is written

#### Scenario: A self-resolving class folds into the digest

- **WHEN** `outcome_shaping` is `shape`, a class is `self_resolving` and a bill candidate of the class is pending alone
- **THEN** it is not sent, stays pending, and `category_budget_reasons` cites the counts

#### Scenario: It rides a delivery already going out

- **WHEN** another candidate is selected in the same cycle
- **THEN** the class's candidate is a line of that digest, one line tells the owner once with keep and quiet doors, and a later cycle within 30 days does not repeat it

#### Scenario: The urgent band is never shaped

- **WHEN** a candidate has priority at or above the urgent threshold and its band's verdict is `self_resolving`
- **THEN** it is delivered as it would be unshaped

#### Scenario: Keep restores

- **WHEN** the owner replies useful on the class after it was demoted
- **THEN** its next candidate is delivered standalone again

### Requirement: Terminal Telegram notifier propagation

ID: REQ-proactive-insight-engine-036
Source: bu-z0b0ah.1 original acceptance and RFC 0038 D11/D12
Scope: v1-mandatory

The actual registered Insight notifier SHALL preserve fixed server known-prefix and uncertain-effect fields through its error result. Scheduled delivery SHALL NOT infer success from the presence of a transport reply or lose the terminal outcome while adapting notify and delivery-cycle result shapes. The existing owner attention, premise, currentness and OFF gates SHALL remain authoritative.

#### Scenario: Notifier to scheduled admission

- **WHEN** the actual delivery consumer returns a terminal Telegram result
- **THEN** the scheduled notifier retains its distinct no-replay metadata and the cycle records a failed tail rather than delivered success
