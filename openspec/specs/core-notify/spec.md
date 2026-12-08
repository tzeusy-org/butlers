# Notify Contract

## Purpose
Defines the `notify` MCP tool and its versioned envelope contract (`notify.v1`) for outbound user interaction requests from non-messenger butlers, routed through Switchboard to the Messenger butler for delivery.

The approval-recovery protocol is owned by [approval-delivery-intent-recovery](../approval-delivery-intent-recovery/spec.md); this spec binds its integration seam to that canonical contract.

## Requirements

### Requirement: Notify Tool Registration
Every butler daemon SHALL register a `notify(channel?, message, entity_id?, recipient?, subject?, intent?, emoji?, request_context?, priority?)` MCP tool during startup. Runtime instances MUST be able to call this tool to send outbound notifications. The tool MUST be available in every butler's MCP tool surface regardless of which modules are enabled.

Note: target resolution is keyed on `entity_id` (a `public.entities` UUID), resolved against `relationship.entity_facts`. An earlier design used a `contact_id` keyed on `public.contacts` / `public.contact_info`; that identity path was retired in favor of the entity graph. The requirements below reflect the entity-graph reality.

The `priority` parameter (enum: `high`, `medium`, `low`, default `medium`) is added to support time-aware delivery. Priority determines quiet-hours behavior: high-priority notifications always deliver immediately; medium and low-priority notifications are subject to quiet-hours deferral when delivery preferences are configured.

`channel` is OPTIONAL. When the caller omits it, the notify tool resolves it
before any channel-dependent validation runs (see the **Preferred-Channel
Resolution on Omitted Channel** requirement): an `entity_id`-targeted call
honours the entity's `prefers-channel` fact when deliverable, else falls back
to telegram → email; a call with no `entity_id` defaults to telegram. A
caller-forced `channel` is never overridden by preference resolution.

#### Scenario: Tool available to runtime instance
- **WHEN** a runtime instance spawned by a butler lists available MCP tools
- **THEN** the `notify` tool MUST appear in the tool list with parameters `channel` (optional string; resolved when omitted), `message` (required string), `entity_id` (optional UUID string), `recipient` (optional string), `subject` (optional string), `intent` (optional string), `emoji` (optional string), `request_context` (optional object), and `priority` (optional string, default `medium`)

#### Scenario: Tool registered at startup
- **WHEN** a butler daemon starts up
- **THEN** the `notify` tool MUST be registered as a core MCP tool before the butler accepts any triggers

### Requirement: Quiet Hours Delivery Gate
Before constructing the notification envelope, the `notify()` tool SHALL check the butler's `delivery_preferences` for quiet hours enforcement. If the current time (in the user's configured timezone) falls within quiet hours and the notification's priority is not `high`, the notification SHALL be deferred to the `deferred_notifications` table instead of being delivered immediately.

#### Scenario: Notification deferred during quiet hours
- **WHEN** `notify(channel="telegram", message="Weekly report", priority="medium")` is called
- **AND** delivery preferences have `quiet_hours_start="22:00"`, `quiet_hours_end="07:00"`, `timezone="America/New_York"`
- **AND** the current time in America/New_York is 23:15
- **THEN** the notification is stored in `deferred_notifications` with `deliver_at` set to the next 07:00 America/New_York
- **AND** the tool returns `{"status": "deferred", "deliver_at": "<ISO timestamp>", "notification_id": "<uuid>"}`

#### Scenario: High-priority bypasses quiet hours
- **WHEN** `notify(channel="telegram", message="Critical alert", priority="high")` is called during quiet hours
- **THEN** the notification is delivered immediately via the standard envelope pipeline
- **AND** quiet hours are NOT applied

#### Scenario: No delivery preferences configured
- **WHEN** `notify()` is called and no `delivery_preferences` row exists for this butler
- **THEN** the notification is delivered immediately regardless of time or priority (backward compatible)

#### Scenario: Quiet hours with channel override
- **WHEN** `notify(channel="email", message="Report", priority="medium")` is called
- **AND** delivery preferences have `override_channels={"email": {quiet_hours_start: "20:00", quiet_hours_end: "09:00"}}`
- **AND** the current time is 21:00 local
- **THEN** the email-specific quiet hours apply and the notification is deferred

### Requirement: Owner-Default-Page Deferred Delivery
After the earlier `delivery_preferences` gate, `notify()` SHALL durably defer
an eligible routine owner-default notification when the global Owner Attention
Policy (`public.approvals_policy`) quiet window or an active suppressing context
applies. Eligibility is exactly: no `entity_id`, no explicit `recipient`,
intent `send` or `insight`, priority other than `high`, and an available
notification pool. The originating butler's `deferred_notifications` table
SHALL store the full resolved `notify.v1` envelope; message content SHALL NOT
be copied into `public.attention_ledger`.

The Owner Attention Policy SHALL be evaluated in its stored IANA timezone as
the end-exclusive interval `[quiet_start_hour, quiet_end_hour)`. A policy hold
uses the exact configured local end as its UTC `deliver_at`; a local instant at
the end is not quiet. A context-only hold uses the latest expiry among all
active `dnd`/`sleeping` suppressors as its UTC `deliver_at`. When both holds
apply, the later anchor SHALL win so the envelope cannot flush while either
hold remains active. A queued result SHALL return `status="deferred"` with its
`notification_id`, `deliver_at`, `channel`, and `priority`.

The earlier `delivery_preferences` mechanism SHALL remain first and unchanged.
High-priority, explicitly targeted, and other-intent notifications SHALL retain
their existing behavior. Missing, incomplete, invalid, or unreadable Owner
Attention Policy data SHALL retain the existing fail-open immediate path.

#### Scenario: Owner Attention Policy quiet hours parks the full envelope
- **WHEN** `notify(message="Heads up", priority="medium")` is called with no
  `entity_id` and no `recipient`
- **AND** the current local time falls inside the Owner Attention Policy
  quiet-hours window
- **THEN** the fully resolved `notify.v1` envelope is inserted into the
  originating butler's `deferred_notifications` table with `status="pending"`
  and the exact local policy end converted to UTC as `deliver_at`
- **AND** the tool returns `{"status": "deferred", "notification_id": "<uuid>",
  "deliver_at": "<ISO timestamp>", ...}` without calling Switchboard

#### Scenario: Exact policy end resumes immediate delivery
- **WHEN** an eligible routine owner-default `notify()` call occurs at exactly
  `quiet_end_hour` in the policy timezone
- **THEN** the call is outside the end-exclusive policy interval
- **AND** no policy-derived durable hold is created

#### Scenario: Context hold parks until every active suppressor expires
- **WHEN** an eligible `notify()` call is outside Owner Attention Policy quiet
  hours
- **AND** both a DND signal and a sleeping signal are active with different
  expiry times
- **THEN** the tool stores the full envelope with `deliver_at` equal to the
  later expiry and a deterministic `context_bus:dnd` reason
- **AND** the tool returns `status="deferred"` without immediate delivery

#### Scenario: Concurrent policy and context holds use the later anchor
- **WHEN** Owner Attention Policy quiet hours and an active DND/sleeping signal
  both select a durable hold
- **THEN** the context bus is consulted after the policy check
- **AND** the row's `deliver_at` is the later of the policy and context anchors
- **AND** the ledger reason records both active hold reasons

#### Scenario: High priority and targeted notifications are exempt
- **WHEN** `notify(..., priority="high")` is called, OR `entity_id` or
  `recipient` is provided, OR intent is neither `send` nor `insight`
- **THEN** this requirement does not apply and the existing delivery path is
  preserved

#### Scenario: Deferred persistence failure is retryable and never sends
- **WHEN** an eligible policy or context hold is selected but inserting the
  deferred row fails
- **THEN** `notify()` returns `status="error"` with `retryable=true`
- **AND** it does not call Switchboard or return a suppressed status

#### Scenario: Ledger failure after queueing preserves the hold
- **WHEN** the deferred row is inserted successfully but its ledger write fails
- **THEN** the queued row remains pending and `notify()` still returns the
  deferred result

### Requirement: Attention Ledger Recording at the notify() Boundary
Every terminal decision the `notify()` owner-default quiet-hours gate makes SHALL be recorded to `public.attention_ledger` with a closed outcome vocabulary (`delivered`, `coalesced`, `deferred`, `suppressed`, `failed`) and a machine-readable `reason`. A ledger-write failure MUST NOT block or fail the notification it describes (best-effort, fail-open).

`deferred` and `failed` are distinct and MUST NOT be conflated: `deferred` is a benign, chosen hold that resolves on its own (a quiet-hours window ending, a coalescing flush tick) with no caller action required. `failed` is a genuine terminal failure at this attempt — no recipient configured, a transport/delivery error, an unexpected exception — that nothing automatically retries unless the caller explicitly enqueues a retry envelope (e.g. via `insert_deferred_notification`) and records the resulting row id as `notification_ref`. This distinction applies identically to every caller that composes the same gating/dispatch primitives `notify()` uses from outside a butler daemon's own MCP closure (e.g. `butlers.jobs.secrets_lifecycle`, `butlers.jobs.home._send_notify`) — see those modules' docstrings for why each is a process-boundary-forced consumer rather than a direct `notify()` caller.

The shared owner-notify implementation SHALL classify the single Switchboard attempt consistently
for daemon and deterministic callers, without taking over caller permission, quiet/sleep, durable
claim, defer or retry policy. A missing or malformed delivery acknowledgement SHALL NOT be recorded
as delivered. Telegram partial and uncertain effects SHALL remain terminal and SHALL NOT advance a
complete-delivery marker. Failure logs SHALL contain only exception types and safe classifications,
never exception text or owner/message/recipient payload. Structured public delivery errors retain
their existing vocabulary and response shape. RFC 0023 approval delivery remains separate.

#### Scenario: A genuine delivery failure is recorded as failed, not deferred
- **WHEN** any notify-boundary caller (the `notify()` tool itself, or a process-boundary-forced consumer composing the same primitives) cannot resolve a recipient, or the underlying `deliver()` dispatch returns `status="failed"`, or an unexpected exception occurs mid-dispatch
- **THEN** a `public.attention_ledger` row is written with `outcome="failed"` and a `reason` identifying the failure class (e.g. `"no_recipient_configured"`, `"delivery_error:<detail>"`, `"unexpected_error:<ExceptionType>"`)
- **AND** this row is NEVER written with `outcome="deferred"` — that value is reserved for a benign hold the system will retry on its own

#### Scenario: A retried failed delivery records its retry envelope
- **WHEN** a caller enqueues a retry envelope for a transport-failed delivery (e.g. via `insert_deferred_notification` on a `deferred_notifications` table that a scheduler tick will flush)
- **THEN** the corresponding `outcome="failed"` ledger row's `notification_ref` is set to the enqueued row's id, so the failure is traceable to its retry attempt rather than a dead end

#### Scenario: An unexpected exception retries only when enough state is resolved
- **WHEN** a process-boundary consumer's per-credential dispatch raises an unexpected exception AFTER the message AND recipient have been resolved (e.g. `deliver()` itself raises instead of returning `status="failed"`, or a ledger write faults post-resolution)
- **THEN** the failure is treated as retryable: a retry envelope is enqueued on the SAME single deferral path the transport-failed case uses (`_enqueue_deferred_envelope` / `insert_deferred_notification`, with supersede-at-enqueue dedup), and the `outcome="failed"` ledger row records `reason="unexpected_error_retry:<ExceptionType>"` with `notification_ref` set to the enqueued row's id
- **AND WHEN** the exception raises BEFORE the message/recipient are resolvable (e.g. inside the last-notified-state or suppression lookups)
- **THEN** there is nothing safe to enqueue, so the row is stamped honestly as `reason="unexpected_error:<ExceptionType>"` with `notification_ref` null — never a half-built or mis-addressed envelope
- **AND** the retry's `deliver_at` honors any resolved quiet-hours deferral so the retry is not redelivered inside quiet hours (the flush path gates purely on `deliver_at`), and the debounce marker is NOT advanced on the retry path (only a confirmed direct delivery advances it)

#### Scenario: Owner-default policy deferral is linked in the ledger
- **WHEN** `notify()` parks an eligible owner-default call because of
  `public.approvals_policy` quiet hours
- **THEN** it writes `outcome="deferred"`, `reason="policy_quiet_hours"`, and
  the inserted deferred row id as `notification_ref`

#### Scenario: Owner-default context deferral is linked in the ledger
- **WHEN** `notify()` parks an eligible owner-default call because of an active
  suppressing context signal
- **THEN** it writes `outcome="deferred"`,
  `reason="context_bus:<signal_type>"`, and the inserted deferred row id as
  `notification_ref`

#### Scenario: Deferred persistence failure is recorded as failed
- **WHEN** policy or context parking is selected but the deferred-row INSERT
  fails
- **THEN** the tool makes a best-effort `outcome="failed"` ledger record with a
  `deferred_persistence_error:<ExceptionType>` reason
- **AND** the ledger attempt cannot convert the result into immediate delivery

#### Scenario: Delivery-preferences defer is recorded
- **WHEN** any notify-boundary caller (the `notify()` tool itself, or a process-boundary-forced consumer composing the same primitives) defers a notification via the per-butler `delivery_preferences` quiet-hours mechanism
- **THEN** a `public.attention_ledger` row is written with `outcome="deferred"` and `reason="delivery_preferences_quiet_hours"`, and `notification_ref` set to the enqueued `deferred_notifications` row id
- **AND** the `delivery_preferences` gate is checked FIRST, ahead of the approvals-policy and context-bus gates, mirroring `notify()`'s own gate ordering
- **AND** a process-boundary consumer that has no butler identity of its own (e.g. `butlers.jobs.secrets_lifecycle`) keys the `delivery_preferences` lookup on the identity it already delivers under (`"switchboard"`) — `delivery_preferences` is a per-schema table, so the lookup uses that identity's own pool

#### Scenario: Successful delivery is recorded
- **WHEN** `notify()` successfully delivers a notification (either via direct Switchboard self-delivery or via the switchboard client)
- **THEN** a `public.attention_ledger` row is written with `outcome="delivered"`, and `notification_ref` set to the delivery's `notification_id` when the delivery result provides one

#### Scenario: Ledger write failure never blocks delivery
- **WHEN** the `public.attention_ledger` table is unavailable (e.g. an unmigrated database) or the INSERT otherwise fails
- **THEN** `notify()` proceeds exactly as it would without this requirement — the ledger write is logged at WARNING and swallowed, never raised

### Requirement: Attention Ledger Recording at the Deferred-Notification Flush
Every successful flush-time delivery SHALL be recorded to `public.attention_ledger` with `source="notify"`: `outcome="delivered"` for a solo-row send, `outcome="coalesced"` (one ledger row per underlying notification) for a composed digest send (see the **Same-Window Coalescing of Deferred Notifications** requirement below). A ledger-write failure MUST NOT block or fail the notification it describes (best-effort, fail-open — same contract as every other ledger-recording call site).

#### Scenario: Composed digest records one coalesced row per underlying notification
- **WHEN** the flush pass delivers a composed digest of 3 due notifications
- **THEN** 3 `public.attention_ledger` rows are written, each with
  `source="notify"`, `outcome="coalesced"`, and its own row's
  `notification_ref`

### Requirement: Same-Window Coalescing of Deferred Notifications
When the deferred-notification flush pass (`_tick_deferred_notification_pass`) finds more than one due (`status='pending' AND deliver_at <= now`) row targeting the same delivery target (channel + recipient), it SHALL compose them into ONE message and deliver them via a single `notify_fn` call instead of one send per row. A delivery target with exactly one due row SHALL be delivered unchanged (its stored envelope, verbatim).

#### Scenario: Multiple same-target due notifications compose into one send
- **WHEN** the flush pass runs and finds 3 due notifications all addressed to
  the same (channel, recipient) pair
- **THEN** exactly one `notify_fn` call is made, carrying a composed message
  that includes all 3 underlying messages
- **AND** all 3 underlying rows are marked `status='delivered'` with the same
  `delivered_at`

#### Scenario: A solo due notification is delivered unchanged
- **WHEN** the flush pass finds exactly one due notification for a given
  delivery target
- **THEN** `notify_fn` is called with that row's stored envelope, unmodified
- **AND** the row is marked `delivered` with no coalescing applied

#### Scenario: Different recipients are never coalesced
- **WHEN** two due notifications target different explicit recipients (or one
  targets an explicit recipient and the other targets none, i.e. the owner's
  default channel)
- **THEN** each is delivered via its own `notify_fn` call — never folded into
  one composed message together

#### Scenario: A failed composed send leaves the whole group pending
- **WHEN** `notify_fn` raises for a composed multi-row digest
- **THEN** every row in that group remains `status='pending'` for retry on
  the next tick — no row in the group is marked `delivered` while others are
  not

### Requirement: Priority Normalization for Ledger Comparability
`notify()`'s 3-level `priority` enum (`high`/`medium`/`low`) SHALL be normalized onto the same 1-100 `priority_score` scale the insight pipeline uses (RFC 0011 Priority Scoring Convention), so `public.attention_ledger` rows from both boundaries are comparable. `"high"` MUST normalize to a score at or above `URGENT_PRIORITY_THRESHOLD` (90).

#### Scenario: high/medium/low map to comparable scores
- **WHEN** a ledger row is recorded for `notify(priority="high")`, `notify(priority="medium")`, and `notify(priority="low")`
- **THEN** the recorded `priority_score` values are 90, 50, and 20 respectively, and `priority_label` preserves the original string

### Requirement: Attention Ledger Reader
The dashboard API SHALL expose a windowed, filterable reader over `public.attention_ledger` and a per-source delivery-vs-suppression summary, so that a source silently failing at either choke point (`notify()` or `delivery_cycle()`) is observable instead of requiring direct DB access.

`GET /api/attention/ledger` SHALL return a paginated, newest-first list of ledger rows, filterable by `intent`, `source` (the ledger's own choke-point column — `notify`/`insight` for proactive egress, plus `discretion` for the connector discretion layer's failover-exhausted inbound suppression, see connector-base-spec), `outcome`, and `origin_butler`, and windowed by `since`/`until` (`occurred_at` bounds). `GET /api/attention/ledger/summary` SHALL return, for a `since`/`until` window (defaulting to the last 7 days when `since` is omitted), one row per distinct `origin_butler` with `delivered`/`coalesced`/`deferred`/`suppressed`/`failed`/`total` counts and a `suppressed_never_delivered` boolean: `true` when that `origin_butler` has `suppressed > 0` and `delivered == 0` in the window. Both endpoints MUST follow the repo's degraded-envelope convention (`butlers/CLAUDE.md` API Conventions): a genuinely unreachable ledger pool renders `source_available=false` on an otherwise-empty/zero payload, never a truthful "no suppression" or "no rows".

The Trust Console panel that renders this summary (`AttentionLedgerPanel`) MUST render a non-zero `failed` count in a visually distinct, red/alerting tone — never the same neutral tone as `coalesced`/`deferred`/`total` — since a `failed` count represents genuine, un-retried delivery breakage in the exact surface built to prove silence is chosen.

Naming note: the summary's "per source" grouping is `origin_butler` (which butler/job attempted the egress — e.g. `secrets_lifecycle`, `home`), a distinct dimension from the ledger's own `source` column (the `notify`/`insight`/`discretion` choke-point literal). Both are independently exposed: `origin_butler` as the summary's grouping key and an optional list-endpoint filter, `source` as a list/summary filter on the choke-point column.

#### Scenario: Suppressed-but-never-delivered source is flagged
- **WHEN** `GET /api/attention/ledger/summary` is called for a window in which `origin_butler="secrets_lifecycle"` has 120 rows with `outcome="suppressed"` and 0 rows with `outcome="delivered"`
- **THEN** the response's `by_source` includes an entry for `secrets_lifecycle` with `suppressed=120`, `delivered=0`, and `suppressed_never_delivered=true`
- **AND** `"secrets_lifecycle"` appears in the response's `flagged_sources` list

#### Scenario: A healthy source is not flagged
- **WHEN** an `origin_butler` has both `delivered > 0` and `suppressed > 0` rows in the window
- **THEN** its `suppressed_never_delivered` is `false`

#### Scenario: Failed deliveries are counted separately from deferred
- **WHEN** `GET /api/attention/ledger/summary` is called for a window in which `origin_butler="secrets_lifecycle"` has 21 rows with `outcome="failed"` and 0 rows with `outcome="deferred"`
- **THEN** the response's `by_source` entry for `secrets_lifecycle` has `failed=21` and `deferred=0` — the two counts are never merged into one bucket

#### Scenario: List endpoint is windowed and filterable
- **WHEN** `GET /api/attention/ledger?since=<t1>&until=<t2>&outcome=suppressed&origin_butler=secrets_lifecycle` is called
- **THEN** only rows with `occurred_at` between `t1` and `t2`, `outcome="suppressed"`, and `origin_butler="secrets_lifecycle"` are returned, newest-first, paginated

#### Scenario: Unreachable ledger pool degrades honestly
- **WHEN** the ledger's DB pool is unreachable
- **THEN** both endpoints return HTTP 200 with an empty/zero payload and `source_available=false` — never a truthful-looking "no suppression happened" or "no rows match"

#### Scenario: Unmigrated table is a true empty result, not a degraded one
- **WHEN** `public.attention_ledger` does not exist yet (pre-migration database)
- **THEN** both endpoints return an empty/zero payload with `source_available=true` — this is a genuinely-empty state, not a source failure

### Requirement: notify.v1 Envelope Schema

ID: REQ-core-notify-034

The notify envelope SHALL include `schema_version` ("notify.v1"), `origin_butler` (requesting butler's name), `delivery` (intent, channel, message, optional recipient/subject/emoji), and optional `request_context` for reply/react targeting.

#### Scenario: Send intent envelope
- **WHEN** `notify(channel="telegram", message="Hello", intent="send")` is called
- **THEN** a `notify.v1` envelope is constructed with `delivery.intent="send"`, `delivery.channel="telegram"`, and `delivery.message="Hello"`
- **AND** `origin_butler` matches the calling butler's name

### Requirement: Delivery Intent Validation

Four delivery intents SHALL be supported: `send`, `reply`, `react`, and `insight`. Each has specific field requirements.

#### Scenario: Send intent
- **WHEN** `intent="send"` is used
- **THEN** `message` is required and must be non-empty
- **AND** `request_context` is optional

#### Scenario: Reply intent requires request_context
- **WHEN** `intent="reply"` is used
- **THEN** `message` is required
- **AND** `request_context` must include `request_id`, `source_channel`, `source_endpoint_identity`, and `source_sender_identity`
- **AND** for telegram, `source_thread_identity` is required for reply targeting

#### Scenario: React intent requires emoji and thread identity
- **WHEN** `intent="react"` is used
- **THEN** `emoji` is required
- **AND** `request_context` must include `source_thread_identity` (for telegram: `<chat_id>:<message_id>`)
- **AND** `message` is not required

#### Scenario: Insight intent
- **WHEN** `intent="insight"` is used
- **THEN** `message` is required and must be non-empty
- **AND** `request_context` is optional
- **AND** the Messenger butler SHALL treat this as functionally equivalent to `intent="send"` for delivery mechanics
- **AND** the Messenger MAY apply visual differentiation for insight messages (e.g., formatting, labels)

#### Scenario: Missing message for send/reply/insight
- **WHEN** `intent` is `"send"`, `"reply"`, or `"insight"` and `message` is `None` or empty
- **THEN** the tool returns `{"status": "error", "error": "Missing required 'message' parameter..."}`

#### Scenario: Unsupported intent
- **WHEN** `intent` is not one of `send`, `reply`, `react`, `insight`
- **THEN** the tool returns an error response

### Requirement: Channel Validation

The implementation SHALL provide the behavior described by this requirement.
Only `telegram` and `email` channels are currently supported. Unsupported channels produce an immediate error response.

The public `notify()` envelope-construction surface MUST accept only `telegram` and
`email`. Messenger `route.execute` termination MUST accept routed `notify.v1`
delivery through `telegram`, `email`, and `whatsapp`. Each surface MUST reject
channels outside its supported set immediately.

#### Scenario: Supported notify channel

- **WHEN** `channel="telegram"` or `channel="email"` is passed to `notify()`
- **THEN** the notify tool proceeds with envelope construction

#### Scenario: Supported routed-delivery channel

- **WHEN** Messenger `route.execute` receives a valid routed `notify.v1` envelope with `channel="telegram"`, `channel="email"`, or `channel="whatsapp"`
- **THEN** it proceeds with channel-specific delivery validation

#### Scenario: Unsupported channel

- **WHEN** `channel="sms"` is passed to `notify()`
- **THEN** the tool returns `{"status": "error", "error": "Unsupported channel 'sms'..."}`

#### Scenario: Supported channel
- **WHEN** `channel="telegram"` or `channel="email"` is passed
- **THEN** the notify tool proceeds with envelope construction

### Requirement: Preferred-Channel Resolution on Omitted Channel
When the caller omits `channel`, the notify tool SHALL resolve it before any
channel-dependent validation runs, and a caller-forced `channel` SHALL never be
overridden by this resolution:
- if `entity_id` is provided, resolve via `resolve_outbound_channel()` against
  the entity's active `prefers-channel` fact (see the `relationship-facts`
  spec), constrained to the deliverable set (`telegram`, `email`); if the
  preferred channel is not deliverable, or no preference exists, or the entity
  or database is unavailable, fall back to telegram, then email (first
  deliverable and reachable);
- if `entity_id` is not provided, default to `telegram` (the historical
  owner-page channel), preserving behavior for callers that relied on a
  channel always being present.

This requirement adds no new deliverable channels; the deliverable set remains
as defined by the Channel Validation requirement above.

#### Scenario: Preference honored when deliverable
- **WHEN** a notification targets an `entity_id` whose entity has an active
  `prefers-channel="telegram"` fact, the entity has a telegram handle, and the
  caller did not force a different channel
- **THEN** the notification is sent on telegram

#### Scenario: Preference skipped when not deliverable
- **WHEN** a notification targets an `entity_id` whose entity prefers a channel
  not in the deliverable set (e.g. `prefers-channel="discord"`)
- **THEN** the preference is ignored without error
- **AND** channel selection falls back to telegram, then email

#### Scenario: No preference falls back unchanged
- **WHEN** a notification targets an `entity_id` whose entity has no active
  `prefers-channel` fact
- **THEN** channel selection falls back to telegram, then email, exactly as
  before the `prefers-channel` fact existed

#### Scenario: Explicit channel still wins
- **WHEN** the caller forces a specific deliverable channel and the entity has a
  different `prefers-channel` preference
- **THEN** the forced channel is used and the preference is not consulted

#### Scenario: No entity_id defaults to telegram
- **WHEN** `notify(message="Alert")` is called with no `channel` and no
  `entity_id`
- **THEN** `channel` resolves to `telegram`

### Requirement: Request Context Propagation

For `reply` and `react` intents, the `request_context` MUST carry lineage from the originating inbound request. This enables the Messenger butler to route the delivery to the correct conversation thread.

#### Scenario: Request context forwarded to envelope
- **WHEN** `notify(intent="reply", request_context={...})` is called with valid context
- **THEN** the `request_context` is included in the `notify.v1` envelope as-is

#### Scenario: Request context from runtime session
- **WHEN** a notify call happens during a routed session
- **THEN** the runtime can pass the `request_context` from its session's routing lineage

### Requirement: NotifyRequestContextInput Schema

The `request_context` parameter SHALL follow the `NotifyRequestContextInput` TypedDict with required fields (`request_id`, `source_channel`, `source_endpoint_identity`, `source_sender_identity`) and optional fields (`source_thread_identity`, `received_at`).

#### Scenario: Valid request context
- **WHEN** `request_context` includes all required fields
- **THEN** the notify tool proceeds with envelope construction

#### Scenario: Missing required context field for reply
- **WHEN** `intent="reply"` and `request_context` is missing `request_id`
- **THEN** the tool returns a validation error

### Requirement: Default Recipient Resolution
The `notify` tool accepts `entity_id` (UUID) and `recipient` (string) as optional parameters for specifying the target. Resolution priority SHALL be: (1) if `entity_id` is provided, resolve the target's channel identifier from `relationship.entity_facts` (active triple preferred) for the channel predicate (e.g. a `telegram:<id>` fact for the telegram channel); (2) if `recipient` string is provided, use it as-is; (3) if neither is provided, default to the owner and the channel's default order (telegram, then email).

#### Scenario: Entity-based recipient resolution
- **WHEN** a runtime instance calls `notify(channel='telegram', message='Your dental appointment is tomorrow', entity_id='abc-123')`
- **AND** entity `abc-123` has an active `relationship.entity_facts` triple for the telegram channel with value `12345`
- **THEN** the butler daemon MUST resolve the Telegram chat ID to `12345` and deliver to that recipient

#### Scenario: Entity-based resolution prefers the active triple
- **WHEN** an entity has multiple `relationship.entity_facts` triples for the email channel
- **AND** `notify(channel='email', message='...', entity_id=...)` is called
- **THEN** the daemon MUST use the active triple's value
- **AND** if no active triple exists for the channel, the notify call MUST follow the Missing Channel Identifier Fallback below

#### Scenario: Omitted entity_id and recipient defaults to system owner
- **WHEN** a runtime instance calls `notify(channel='telegram', message='Alert')` without `entity_id` or `recipient`
- **THEN** the butler daemon MUST resolve the owner's channel identifier from the owner entity's `relationship.entity_facts`
- **AND** MUST deliver to that resolved identifier

#### Scenario: Explicit recipient string provided
- **WHEN** a runtime instance calls `notify(channel='email', message='Report', recipient='user@example.com')`
- **THEN** the butler daemon MUST forward the call to the Switchboard with `recipient='user@example.com'`
- **AND** `entity_id`-based resolution MUST NOT be attempted

#### Scenario: Telegram @username recipient resolves to a numeric chat id before the gate
- **WHEN** a runtime instance calls `notify(channel='telegram', message='Hi', recipient='@alice')` with a `send`, `insight` or `confirm` intent
- **THEN** the daemon MUST resolve `@alice` to a known contact's numeric chat id (the owner through the owner definer and the owner's chat id, any other contact through `relationship.entity_facts`) before recipient approval gating
- **AND** the approval gate, any parked action's preview and arguments, and the executed delivery MUST all name that numeric chat id
- **AND** if the username matches no unique contact or the contact has no numeric chat id, the call MUST return `status='error'` before any action is parked, because the Telegram Bot API cannot message a private user by username

### Requirement: Missing Channel Identifier Fallback
When `entity_id` is provided but the entity has no `relationship.entity_facts` triple for the requested channel, the `notify` tool MUST NOT silently fail.
If approval parking is available for the calling butler's own database pool, it
MUST park the notification as a `pending_action` in that approval system and
notify the owner to provide the missing channel identifier. If parking is
unavailable, the tool MUST fail closed as described below rather than fabricate
a pending action or owner notification.

#### Scenario: Entity missing Telegram identifier
- **WHEN** a runtime instance calls `notify(channel='telegram', message='Reminder', entity_id='abc-123')`
- **AND** entity `abc-123` has no `relationship.entity_facts` triple for the telegram channel
- **AND** approval parking is available for the calling butler's own database pool
- **THEN** the notify tool MUST create a `pending_action` with `tool_name='notify'`, `status='pending'`, and `agent_summary` explaining that the entity has no Telegram identifier on file
- **AND** the tool MUST return `{"status": "pending_missing_identifier", "action_id": "...", "message": "Cannot deliver telegram notification -- no telegram identifier on file."}`

#### Scenario: Owner notified of missing identifier
- **WHEN** a notification is parked due to a missing channel identifier
- **THEN** the owner MUST be notified via their preferred channel with the missing identifier details and a link to the contact's page

#### Scenario: Entity missing identifier when approval parking is unavailable
- **WHEN** a runtime instance calls `notify()` with an `entity_id` that has no `relationship.entity_facts` triple for the requested channel
- **AND** normal input validation and any required non-owner decision-dossier validation have succeeded
- **AND** approval parking is unavailable for the calling butler's own database pool
- **THEN** the tool MUST return `status="error"` with `retryable=false`
- **AND** it MUST NOT create a `pending_actions` row, report a pending action as created, or attempt an owner-facing approval push
- **AND** it MUST best-effort record an attention-ledger event with `outcome="failed"` and `reason="approval_parking_unavailable"`
- **AND** that ledger event's metadata MUST NOT contain the notification message content

### Requirement: Role-Based Approval Gating for Notify
The `notify` tool SHALL apply approval gating based on whether the target
identifier resolves uniquely to the owner. An outbound communication MUST
bypass approval exactly when its normalized candidate identifier set resolves
through active literal facts to one distinct live, non-merged, non-deleted
entity with the `owner` role. Channel primacy MUST NOT affect this authorization
decision. Non-owner, unknown, ambiguous, inactive, merged, deleted, malformed,
or lookup-error targets MUST NOT receive the owner bypass and MUST continue
through standing-rule or pending-approval handling.

#### Scenario: Notification to owner bypasses approval
- **WHEN** `notify(channel='telegram', message='Alert')` is called with no entity_id (defaults to owner)
- **THEN** the notification MUST be delivered without requiring approval

#### Scenario: Primary and secondary owner identifiers bypass approval
- **WHEN** `notify()` targets a primary or secondary email, Telegram identity, WhatsApp identity, or future communication identifier
- **AND** the normalized candidate set resolves uniquely through an active literal fact to one live owner entity
- **THEN** the notification MUST be delivered without requiring approval
- **AND** the fact's `primary` value MUST NOT affect the authorization decision

#### Scenario: Notification to non-owner requires approval
- **WHEN** `notify(channel='telegram', message='Reminder', entity_id='abc-123')` is called
- **AND** entity `abc-123` is not the owner
- **THEN** the notification MUST be checked against standing approval rules
- **AND** if no rule matches, it MUST be parked as a pending action

#### Scenario: Standing rule auto-approves non-owner notification
- **WHEN** a standing approval rule exists matching `tool_name='notify'` with constraint `entity_id='abc-123'`
- **AND** `notify(channel='telegram', message='Hi', entity_id='abc-123')` is called
- **THEN** the notification MUST be auto-approved and delivered immediately

#### Scenario: Unresolvable target requires approval
- **WHEN** `notify(channel='telegram', message='Hi', recipient='unknown@example.com')` is called
- **AND** reverse-lookup of `('email', 'unknown@example.com')` returns no contact
- **THEN** the notification MUST require approval (conservative default)

#### Scenario: Unsafe owner association receives no bypass
- **WHEN** a target identifier is external, unknown, ambiguous across entities, inactive, attached to a merged or deleted entity, malformed, or cannot be resolved because the lookup fails
- **THEN** the notification MUST NOT receive the owner bypass
- **AND** it MUST continue through standing-rule or pending-approval handling

### Requirement: [TARGET-STATE] Messenger Routing via Switchboard

The `notify.v1` envelope SHALL be carried inside a Switchboard-routed `route.v1` payload and executed by the Messenger butler's `route.execute`. The Messenger returns `route_response.v1` with a `notify_response.v1` nested result.

#### Scenario: Notify routed through Switchboard
- **WHEN** a butler calls `notify()`
- **THEN** the daemon routes the `notify.v1` envelope through the Switchboard MCP client to the Messenger butler

### Requirement: Messenger route.execute Approval Gate (Defense-in-Depth)
The Messenger's `route.execute` handler calls channel module methods directly (`_send_email()`, `_send_message()`, `_reply_to_message()`), bypassing MCP tool wrappers. Because the MCP-level approval gate is not in this code path, `route.execute` MUST independently re-enforce role-based approval gating before invoking any outbound channel adapter.

This requirement exists because the delivery architecture has two layers: `notify()` MCP tool → Switchboard `deliver()` → Messenger `route.execute` → direct module call. If only the first layer gates, any bypass of the MCP tool layer (e.g., direct `route.execute` invocation) would allow ungated delivery.

#### Scenario: Messenger route.execute blocks non-owner email without rule
- **WHEN** the Messenger's `route.execute` processes a `notify.v1` envelope with `channel="email"`
- **AND** the email target resolves to a non-owner contact (or is unknown)
- **AND** no standing approval rule matches `email_send_message` or `email_reply_to_thread` for that target
- **THEN** delivery MUST be blocked and a descriptive error returned

#### Scenario: Messenger route.execute blocks non-owner telegram without rule
- **WHEN** the Messenger's `route.execute` processes a `notify.v1` envelope with `channel="telegram"` and `intent` in `("send", "reply")`
- **AND** the telegram target resolves to a non-owner contact (or is unknown)
- **AND** no standing approval rule matches `telegram_send_message` or `telegram_reply_to_message` for that target
- **THEN** delivery MUST be blocked and a descriptive error returned

#### Scenario: Messenger route.execute permits owner delivery without rule
- **WHEN** the Messenger's `route.execute` processes a `notify.v1` envelope
- **AND** the exact target resolves through an active literal identifier to one distinct live contact with the `owner` role
- **THEN** delivery proceeds immediately without checking standing rules
- **AND** the identifier's `primary` value does not affect the authorization decision

#### Scenario: Messenger route.execute refuses unsafe owner association
- **WHEN** the Messenger's `route.execute` processes a `notify.v1` envelope
- **AND** the channel identifier is external, unknown, ambiguous across entities, inactive, attached to a merged or deleted entity, malformed, or fails lookup
- **THEN** the target MUST NOT receive the owner bypass
- **AND** delivery MUST follow the standing-rule or pending-approval path

#### Scenario: Messenger route.execute honours a verified owner-approved notify
- **WHEN** an owner-approved `notify` reaches the Messenger's `route.execute` from its owning butler's approval executor
- **AND** the request arrived on the kernel-admitted Switchboard approval hop carrying a Switchboard attestation that the owning butler verified and consumed its single-use proof for this action
- **AND** the attestation names the routed sender and `origin_butler`, carries no recovery correlation, and its digest equals the digest of the exact routed `notify_request`
- **THEN** the shared approval matcher MUST treat the delivery as approved and send it once without parking a second pending action (RFC 0038 D13)

#### Scenario: Messenger route.execute ignores an unverified approved-notify claim
- **WHEN** the Messenger's `route.execute` receives a delivery whose input carries an approved-notify attestation field, a caller origin, or an action id
- **AND** the request did not arrive on the kernel-admitted Switchboard approval hop, or the attestation is malformed, names another source, or does not cover the exact routed `notify_request`
- **THEN** the field MUST grant no approval
- **AND** delivery MUST follow the standing-rule or pending-approval path

### Requirement: [TARGET-STATE] Notify Response Envelope

The implementation SHALL provide the behavior described by this requirement.
Successful delivery returns `notify_response.v1` with `status="ok"` and delivery
metadata. Failed delivery returns `status="error"` with canonical error class and message.
An end-to-end notification SHALL be considered successfully delivered
only when the routed response is successful and contains a nested
`notify_response.v1` whose status is `ok`, whose delivery channel matches the
resolved request channel, and whose non-empty `delivery_id` is supplied by the
channel's adopted confirmation contract. Telegram message sends require the
provider's message id; provider-confirmed operations that return no native id,
and existing channels whose provider exposes no receipt id, MAY use their
established stable correlation reference. A Telegram message-send request id
or generated UUID SHALL NOT substitute for its provider message receipt.
Missing, malformed, mismatched, or error
responses SHALL never be persisted or returned as sent or delivered.

#### Scenario: Successful delivery response
- **WHEN** the Messenger successfully delivers the message
- **THEN** the notify tool returns a response with `status="ok"` and `delivery.channel` and `delivery.delivery_id`
- **AND** the routed response contains nested `notify_response.v1`, the requested channel, and a non-empty confirmed `delivery_id`
- **AND** only then may notification and attention evidence be recorded as sent or delivered

#### Scenario: Failed delivery response
- **WHEN** the Messenger fails to deliver
- **THEN** the notify tool returns a response with `status="error"`, `error.class`, and `error.message`, or the existing explicit uncertain-transport classification when provider start cannot be excluded
- **AND** no notification, ledger, or conversation-history record claims sent or delivered

#### Scenario: Nested route failure is not delivery
- **WHEN** the outer route call completes but `route_response.v1` or its nested `notify_response.v1` reports an error
- **THEN** the notify boundary propagates the nested failure
- **AND** it does not infer success from the absence of a top-level transport exception

#### Scenario: Missing or malformed receipt is not delivery
- **WHEN** the nested response is absent, malformed, names a different channel, or has an empty delivery id
- **THEN** the result is not classified, persisted, or returned as sent or delivered

### Requirement: Origin Butler Identity

Every outbound interaction MUST include the originating butler's identity as `origin_butler` in the envelope. This is set automatically from the daemon's configuration.

#### Scenario: Origin butler set automatically
- **WHEN** the `health` butler calls `notify()`
- **THEN** the envelope's `origin_butler` field is `"health"`

### Requirement: [TARGET-STATE] Idempotency and Replay Tolerance

Because fanout is at-least-once, butlers MUST tolerate duplicate routed subrequests where request lineage matches.

#### Scenario: Duplicate notify tolerated
- **WHEN** the same `notify.v1` envelope is delivered twice with the same `request_context.request_id`
- **THEN** the Messenger applies deduplication or the butler tolerates the duplicate response

### Requirement: [TARGET-STATE] Notify Media Attachments
The `notify` tool SHALL accept an optional `delivery.attachments` list so butlers can deliver files and images alongside or instead of text. Each attachment references a blob already persisted in the S3-compatible blob store (`s3-blob-storage`) by `storage_ref`, and the Messenger uploads it to the target channel using channel-native media transport.

#### Scenario: Attachment delivered with message
- **WHEN** `notify(channel="telegram", message="Your report", attachments=[{type:"document", storage_ref:"s3://bucket/key.pdf", filename:"report.pdf", mime_type:"application/pdf"}])` is called
- **THEN** the `notify.v1` envelope includes `delivery.attachments` with each entry's `type`, `storage_ref`, `filename`, and `mime_type`
- **AND** the Messenger fetches each blob by `storage_ref` and uploads it to the channel as native media (Telegram document/photo, email MIME attachment)
- **AND** the text `message`, when present, accompanies the attachment as a caption or body

#### Scenario: Attachment-only delivery
- **WHEN** `notify(channel="email", attachments=[...])` is called with no `message`
- **THEN** delivery proceeds with the attachment(s) and an empty or default body

#### Scenario: Missing blob fails closed
- **WHEN** an attachment `storage_ref` cannot be resolved in the blob store at delivery time
- **THEN** the notify response returns `status="error"` with an error identifying the unresolved `storage_ref`
- **AND** no partial message is delivered without its referenced attachment

### Requirement: [TARGET-STATE] Draft Delivery Intent
A fifth delivery intent `draft` SHALL be supported. Instead of delivering a message, `intent="draft"` creates a reviewable draft in the target channel (e.g. Gmail Drafts) or presents the proposed message to the owner for explicit confirmation before any send. Drafts are non-destructive by design and never reach an external recipient without a subsequent approved send.

#### Scenario: Email draft created, not sent
- **WHEN** `notify(channel="email", intent="draft", recipient="alice@example.com", subject="Re: lunch", message="Sounds good")` is called
- **THEN** a draft is created in the owner's Gmail Drafts and no email is sent to the recipient
- **AND** the notify response returns `status="ok"` with a `draft_ref` identifying the created draft

#### Scenario: Draft never auto-sends
- **WHEN** a draft is created via `intent="draft"`
- **THEN** the message is NOT delivered to any external recipient until a separate, approval-gated send is invoked

### Requirement: [TARGET-STATE] Multi-Channel Delivery
The `notify` tool SHALL accept a list of channels in a single call so one message is delivered to multiple destinations (e.g. telegram and email) with per-channel formatting. A single approval covers all named channels. Delivery status is reported per channel; partial failure does not silently drop the message on other channels.

#### Scenario: Single call fans out to multiple channels
- **WHEN** `notify(channels=["telegram","email"], message="Trip confirmed", subject="Itinerary")` is called
- **THEN** the message is delivered to both telegram and email, each with channel-appropriate formatting (Markdown/Telegram-HTML for telegram, HTML/plain for email)
- **AND** the response reports per-channel outcome (`{telegram:"ok", email:"ok"}`)

#### Scenario: Partial delivery surfaced
- **WHEN** a multi-channel notify succeeds on email but fails on telegram
- **THEN** the response reports `{email:"ok", telegram:"error"}` rather than a single aggregate status
- **AND** the successful channel's delivery is not rolled back

#### Scenario: Single approval covers all channels
- **WHEN** a multi-channel notify to a non-owner requires approval
- **THEN** one pending action is created that names all target channels, and approving it permits delivery to all of them

### Requirement: Notification Delivery Metadata Object Persistence

The Switchboard production notification-delivery writer SHALL normalize optional
metadata to a JSON-safe mapping and bind that mapping directly through the
registered asyncpg JSONB codec. It SHALL NOT pre-serialize the mapping to JSON
text before binding it. Every newly written `switchboard.notifications.metadata`
value SHALL therefore be a JSONB object. This requirement does not repair or
reinterpret pre-existing string-shaped metadata rows.

#### Scenario: Structured metadata is written as an object

- **WHEN** a normal notification delivery write includes representative
  structured metadata
- **THEN** `jsonb_typeof(notifications.metadata)` is `object`
- **AND** the stored metadata preserves the mapping's JSON-safe content

### Requirement: Routed Delivery Uses a Canonical Native Command

Messenger `route.execute` MUST materialize a canonical native delivery command before
standing-rule evaluation, inline approval parking, or immediate delivery. Email,
Telegram, and WhatsApp commands MUST name a registered Messenger tool and carry the
exact arguments accepted by that tool's handler.

#### Scenario: Routed email send

- **WHEN** Messenger processes an email `send`
- **THEN** its native command is `email_send_message` with `to`, `subject`, and `body`

#### Scenario: Routed email reply with authoritative thread identity

- **WHEN** Messenger processes an email `reply` whose request context contains `source_thread_identity`
- **THEN** its native command is `email_reply_to_thread` with `to`, `thread_id`, `body`, and optional `subject`

#### Scenario: Routed email reply lacks authoritative thread identity

- **WHEN** Messenger processes an email `reply` without `request_context.source_thread_identity`
- **THEN** it MUST fail before parking or delivery
- **AND** it MUST NOT substitute `request_id` or another internal identifier as `thread_id`

#### Scenario: Routed Telegram delivery

- **WHEN** Messenger processes a Telegram `send` or `reply`
- **THEN** its native command is respectively `telegram_send_message` or `telegram_reply_to_message`
- **AND** its arguments exactly match the registered handler signature

#### Scenario: Routed WhatsApp delivery

- **WHEN** Messenger processes a WhatsApp `send` or the currently supported routed-reply behavior
- **THEN** its native command is `whatsapp_send_message` with `recipient` and `text`

### Requirement: Runtime Session Correlation for notify() Ledger Rows

Every `public.attention_ledger` row written at the `notify()` boundary with `source="notify"` SHALL carry the runtime session id of the session that made the call, under the `session_id` key of the row's `metadata`, when a runtime session id is bound.

The session id SHALL be read once at the top of the `notify()` call, so every terminal outcome the same call can reach names the same session. Recording it SHALL remain best-effort and fail-open like the rest of the ledger write: an unbound session id SHALL leave the metadata otherwise unchanged rather than failing the notification.

This exists so that a caller holding a session id (for example, the id returned by a `trigger` result) can ask the notification path what became of that session's notification, instead of guessing from the originating butler and a time window and risking crediting an unrelated notification.

A reader SHALL be provided that returns the terminal notify dispatch recorded for one `(origin_butler, session_id)` pair, preferring a `delivered` row over any other outcome and the most recent row within an outcome, and returning nothing when the ledger holds no such row.

That reader SHALL NOT fail open. A ledger that cannot be read SHALL surface as an error to its caller rather than as an empty result, because "no row" and "could not look" are different answers and a caller may only claim absence of evidence for the former.

#### Scenario: A notify ledger row names its runtime session

- **WHEN** `notify()` is called inside a runtime session and reaches any terminal outcome
- **THEN** the `public.attention_ledger` row it writes SHALL carry that runtime session id under `metadata.session_id`
- **AND** any metadata the call site already supplied SHALL be preserved alongside it

#### Scenario: An unbound session leaves the row unchanged

- **WHEN** `notify()` is called with no runtime session id bound
- **THEN** the ledger row SHALL be written exactly as it would be without this requirement, with no `session_id` key

#### Scenario: The reader returns the dispatch recorded for a session

- **WHEN** the ledger holds a `source="notify"` row for a given origin butler and session id
- **THEN** the reader SHALL return that row's `outcome`, `occurred_at`, `channel`, `reason` and `notification_ref`

#### Scenario: The reader distinguishes no row from no answer

- **WHEN** the ledger holds no `source="notify"` row for that origin butler and session id
- **THEN** the reader SHALL return nothing
- **AND WHEN** the ledger cannot be read at all
- **THEN** the reader SHALL raise rather than return nothing, so a caller cannot mistake an unreadable ledger for a confirmed absence

### Requirement: Attention Ledger Outcomes for Premise-Bound Speech
The `public.attention_ledger` outcome vocabulary SHALL additionally contain `withdrawn` (a proactive insight was held back before sending because the fact it asserted stopped being true) and `amended` (an already-delivered insight was edited in place for the same reason). Both are written only by the `insight` source with `intent="insight"`, are corrections rather than failures or chosen quiet-hours holds, and MUST NOT be conflated with `suppressed`, `deferred` or `failed`. `GET /api/attention/ledger` SHALL accept both as `outcome` filters, and the zero-filled outcome counts SHALL include both keys. This requirement does not introduce a `notify.v1` `amend` intent; insight amendments use the Switchboard `amend_delivery` channel operation (see the insight-delivery capability).

#### Scenario: Withdrawn and amended rows are distinguishable from failures
- **WHEN** a premise-false candidate is withdrawn, or a delivered insight is amended in place
- **THEN** the ledger row carries `outcome="withdrawn"` or `outcome="amended"` respectively, never `failed` or `suppressed`

### Requirement: Authenticated recovery presentation envelope
The `notify.v1` contract SHALL carry an immutable recovery subject (a direct
action key or a cohort key) plus a generation-specific presentation key only in
a recovery-only approval-request shape. Recovery mode SHALL be selected only
when the serialized `recovery` member is non-null. An absent or null member
SHALL have ordinary notification semantics, and producers SHALL omit it when
unset. A present, non-null value that does not satisfy the complete recovery
shape SHALL fail closed before recovery persistence or provider egress.
Switchboard SHALL derive the issuer and
owning schema from the authenticated daemon transport, validate the claimed
subject/schema/mode against that trusted identity and a non-caller-serializable
source-schema subject/presentation attestation, and forward trusted context to
Messenger without placing recovery work in the generic deferred-notification
queue or granting cross-schema reads.

ID: REQ-core-notify-028
Source: RFC-0023
Scope: v1-mandatory

#### Scenario: Approval worker dispatches a stable presentation key
- **WHEN** an approval-delivery worker renders a due `single` action presentation or cohort `burst_digest` presentation
- **THEN** its recovery request contains the stable direct-action or cohort subject key and its immutable current presentation key
- **AND** retries, restarts, and reconciliation requests retain exactly that presentation key rather than minting another one

#### Scenario: Dashboard defer advances only the presentation generation
- **WHEN** authenticated dashboard defer atomically schedules an action's next presentation
- **THEN** its later recovery request retains the same logical action key and carries the next deterministic presentation key
- **AND** no ordinary retry, worker, or generic notification control can advance that generation

#### Scenario: Ordinary notify behavior remains compatible
- **WHEN** an ordinary non-recovery `notify.v1` caller omits `recovery` or serializes `"recovery": null`
- **THEN** the request follows the ordinary generic-notification validation and delivery path
- **AND** it does not enter recovery authentication, handoff-ledger, or approval-presentation handling
- **AND** serializers omit the unset member from newly emitted envelopes

#### Scenario: Malformed material recovery fails closed
- **WHEN** `recovery` is present and non-null but is not a complete valid recovery object
- **THEN** the request is rejected before generic delivery logging, recovery-ledger persistence, or a Messenger/provider call
- **AND** it is neither treated as ordinary notification traffic nor granted recovery authority

#### Scenario: Claimed recovery identity is not authority
- **WHEN** a caller supplies an action/cohort subject or presentation key, origin, owning schema, or mode that differs from the transport-authenticated issuer and registered owning schema
- **THEN** Switchboard rejects it before generic delivery logging, recovery-ledger persistence, or a Messenger/provider call
- **AND** an ordinary caller that adds recovery-shaped fields is rejected rather than treated as a recovery worker

### Requirement: Safe provider-handoff classification
The notify delivery boundary SHALL return a normalized `confirmed`, `safe_retry`, or `ambiguous` handoff classification with only safe reason/reference fields for a trusted recovery presentation, and SHALL not collapse an unknown post-start provider outcome into a generic retryable failure.

ID: REQ-core-notify-029
Source: RFC-0023
Scope: v1-mandatory

#### Scenario: Source receives confirmed handoff truth
- **WHEN** Messenger confirms provider acceptance or a duplicate-safe reconciliation for an approval presentation key
- **THEN** Switchboard and the source receive `confirmed` for that same presentation key
- **AND** the result does not assert that the owner read or decided the action

#### Scenario: Timeout after possible provider start is ambiguous
- **WHEN** the boundary loses a result after Messenger may have started a provider call and cannot prove duplicate safety
- **THEN** it returns `ambiguous` with a closed safe reason code
- **AND** the source worker cannot treat that response as `safe_retry` or issue a fresh presentation key

### Requirement: Approval-recovery isolation from generic defer
The notify subsystem SHALL keep approval-delivery presentations outside `deferred_notifications`, generic quiet-hours flush coalescing, and generic wake-recovery cohorts while preserving their stored RFC 0021 admission or authenticated-defer time at the approval boundary.

ID: REQ-core-notify-030
Source: RFC-0021,RFC-0023
Scope: v1-mandatory

#### Scenario: Quiet-hours approval recovery is local to its presentation
- **WHEN** an approval action parks during RFC 0021 quiet hours
- **THEN** its approval presentation stores and later honors the exact admission release time
- **AND** no generic deferred-notification row, flush claim, or wake cohort is created for that action

### Requirement: Recovery isolation from generic notification controls and history
The generic Switchboard notification table SHALL exclude recovery-keyed
approval presentations. `switchboard.message_inbox` SHALL exclude them from
persistence and history. Their history/list/read models, aggregate counts,
acknowledgement, retry, escalation, and stored-envelope reconstruction SHALL do
the same. The recovery-only `notify.v1` branch MUST NOT call
`_write_outbound_message_inbox()` and MUST NOT insert an outbound
`switchboard.message_inbox` row, including a redacted substitute. It SHALL
bypass generic notification persistence as well. The protected recovery path
SHALL expose only the approvals read model's safe projection and SHALL never
persist rendered message text, recipient-derived thread identity, callback
material, or a full recovery envelope in generic notification metadata. All
generic conversation/LLM-history readers SHALL be unable to retrieve recovery
presentation data, including any current or successor pipeline history loader.

ID: REQ-core-notify-031
Source: RFC-0023
Scope: v1-mandatory

#### Scenario: Generic retry and escalation cannot bypass the fence
- **WHEN** a generic notification retry, escalation, acknowledgement, or envelope-reconstruction path is given a recovery-keyed row or identifier
- **THEN** it returns an uninformative no-control result before reconstructing an envelope or calling delivery
- **AND** only the fenced approval-delivery worker can reconcile that presentation through the trusted recovery path

#### Scenario: Generic history cannot leak a recovery envelope
- **WHEN** a generic notification list, butler-scoped history, detail/read projection, or stats query encounters recovery delivery evidence
- **THEN** the recovery record is excluded from that generic surface and aggregate
- **AND** no response includes its recipient, message, action/cohort subject or presentation key, callback token, callback secret, raw provider response, or stored recovery envelope

#### Scenario: Recovery delivery bypasses outbound conversation persistence
- **WHEN** a trusted recovery-mode `notify.v1` approval presentation reaches a
  confirmed, safe-retry, or ambiguous handoff outcome
- **THEN** Switchboard does not call `_write_outbound_message_inbox()` and no
  outbound `switchboard.message_inbox` row exists for that presentation
- **AND** neither a rendered message, recipient-derived thread identity, nor
  callback material is persisted in a generic notification or conversation
  record

#### Scenario: Generic conversation-history and LLM-history readers cannot read recovery data
- **WHEN** a generic conversation-history or LLM-history reader loads outbound
  history for a recovery presentation's explicit or recipient-derived thread
  identity
- **THEN** the result contains no recovery presentation data
- **AND** only the approval safe projection and the protected handoff ledger
  remain available to their authorized readers

### Requirement: Committed notification parks retain a bounded review reference
A Messenger-routed notification blocked by a successful recipient-gate park SHALL retain a bounded, server-derived same-action review reference through its typed refusal and the existing Switchboard failed-notification persistence. The reference SHALL contain only the canonical action UUID and actual registered owning Messenger source, SHALL be separate from caller metadata and exception text, and SHALL be admitted only after the owning park commit and same-request routed response validation. Failed, rolled-back, absent, malformed, wrong-source or uncertain park evidence MUST NOT fabricate a reference. The notification SHALL remain blocked with all existing role, actor, privacy, authorization, delivery and recovery boundaries intact.

ID: REQ-core-notify-032
Source: Closed owner release bu-3b6goa; run13 dossier ranked move5 S4; parked-notification-approval-review-door/design.md
Scope: v1-mandatory

#### Scenario: A real committed park retains the same action
- **WHEN** Messenger's pool-scoped recipient gate commits a pending action and blocks the routed notification
- **THEN** its validated same-request refusal carries that admitted action UUID and registered Messenger source
- **AND** the ordinary Switchboard failed row stores the same reference through its dedicated writer-owned correlation field
- **AND** no channel adapter executes and the existing blocked delivery/error and permission boundaries remain intact

#### Scenario: Park failure or rollback cannot fabricate a door
- **WHEN** the recipient park fails, rolls back, returns no durable action or loses its response before a validated refusal is received
- **THEN** no notification review reference is admitted
- **AND** the failure or uncertainty remains truthful without fabricating a pending action, successful delivery or review door

#### Scenario: Caller metadata and error text are not correlation authority
- **WHEN** a notify input, ordinary metadata, legacy stored metadata or error text contains an apparent action ID, source or review URL
- **THEN** that input SHALL NOT populate the dedicated review reference
- **AND** malformed, foreign-source, mismatched-request or mismatched-channel response references are refused

#### Scenario: Logging failure cannot undo or repeat the committed park
- **WHEN** the park committed but the subsequent owning failed-notification insert fails
- **THEN** the pending action remains under its existing lifecycle and the logging failure supplies no fabricated persisted reference
- **AND** this correlation performs no rollback of the committed action, provider delivery or automatic re-park/retry

#### Scenario: Replay preserves the actual admission rather than a borrowed action
- **WHEN** the existing park lifecycle returns a duplicate admission or concurrent attempts produce distinct admissions
- **THEN** each admitted reference names only the actual action returned for that request
- **AND** this contract adds no deduplication or inference from another request's action, error or metadata

#### Scenario: Ordinary notify and recovery boundaries survive
- **WHEN** the notification is owner-allowed, rule-allowed, an ordinary failed delivery, a local pending_action_id park or an approval-control/recovery envelope
- **THEN** its existing delivery, tool response, ledger, privacy and recovery-isolation contracts remain intact
- **AND** this routed review correlation adds no action permission, recursive park, synthesized local ledger row or recovery capability

### Requirement: Fixed dashboard self references in owner controls
Approval notification producers SHALL emit an `open_dashboard` action with
`reference: {kind: "self", route_key, params}` instead of a raw `dashboard_url`.
The fixed Python route registry SHALL contain `approval_detail` with exactly one
canonical UUID `action_id` parameter, `approvals_queue` with no parameters and
`decision_set` with exactly one canonical UUID `set_id` parameter and no other (no
version, selection, digest or call content).
Self references SHALL NOT expire. Callback actions (Approve and Reject) SHALL
each carry a single-use owner-delivery callback token and SHALL NOT carry link
URLs or self references.

Switchboard delivery SHALL resolve admitted references using only the server's
configured HTTPS `DASHBOARD_URL` origin and the fixed route registry. A valid
reference SHALL produce server-only `open_link {label, url, host, provenance}`
output, retaining its reference for independent receiver resolution. The label
SHALL display the resolved host and `dashboard` provenance. These presentation
fields SHALL NOT authenticate the caller or grant delivery authority.

Public `notify.v1` tool input SHALL reject `open_link`, raw `dashboard_url`, and
caller claims of URL, host, provenance or server construction. The internal
Messenger receiver SHALL reconstruct the reference and independently resolve it
against its current server configuration. It SHALL NOT trust the output URL or
label supplied on the wire. Existing owner lookup, recipient admission,
owner-delivery callback tokens, exact stored replay and authenticated recovery checks SHALL remain
required on both normal and recovery delivery paths.

Live URLs SHALL be at most 300 characters, use HTTPS without user information,
IP literals, internationalized or punycode hosts, or a non-default port. The
configured origin MAY carry one fixed path prefix (for example `/butlers-dev`)
under which the registry routes are joined. A prefix SHALL be at most 64
characters of plain ASCII segments, each starting with a letter or digit and
using only letters, digits, `.`, `_` and `-`; a trailing slash is normalised
away. Empty, `.`/`..`, percent-encoded or otherwise special segments, and any
query or fragment, SHALL make the origin unsafe. This requirement does not
authorize general model-supplied URLs, research links or login actions.

#### Scenario: Decision set card opens its set page by id alone
- **WHEN** an admitted owner notification carries `decision_set` with its canonical UUID `set_id`
- **THEN** delivery constructs `/decision-sets/<set_id>` at the configured origin and Messenger independently reconstructs it
- **AND** a reference with a missing, non-canonical or extra parameter, or a `set_id` under another route key, resolves to no link

#### Scenario: Approval detail becomes a fixed dashboard button
- **WHEN** an admitted owner approval notification carries `approval_detail`
  with its canonical UUID `action_id` and a valid configured HTTPS origin
- **THEN** delivery constructs `/approvals/<action_id>` at that origin, under
  its fixed path prefix when one is configured (`https://host/butlers-dev`
  yields `https://host/butlers-dev/approvals/<action_id>`)
- **AND** Messenger independently reconstructs that URL before rendering the
  host-labelled dashboard button, retaining the Approve and Reject controls and
  their owner-delivery callback tokens

#### Scenario: An unverifiable self reference preserves the notification
- **WHEN** the route key is unknown, parameters are invalid, the configured
  origin is absent or unsafe (including a path with `..`, empty or
  percent-encoded segments, or a query or fragment), or the resulting URL exceeds 300 characters
- **THEN** the message is still delivered through the existing admission path
- **AND** it contains `[link not verified]` and no URL button for that reference
- **AND** unresolved links do not disable otherwise valid Approve and Reject
  callback buttons

#### Scenario: Caller link claims cannot create a live control
- **WHEN** a caller submits a raw URL or `open_link` through the notify tool
- **THEN** the public contract refuses that request
- **AND WHEN** the internal delivery output's URL or label is altered
- **THEN** Messenger uses only the independently resolved reference, never the
  altered URL, and existing recovery and owner authority remain required

#### Scenario: Registry paths remain actual phone entry routes
- **WHEN** the server self route registry changes
- **THEN** an automated source guard verifies every template against
  `frontend/tests/e2e/phone-entry-routes.ts`, normalizing only its typed UUID
  placeholder notation
- **AND** a missing phone entry path fails that guard

### Requirement: Terminal Telegram notification retry fence

ID: REQ-core-notify-039
Source: bu-z0b0ah.1 original acceptance and RFC 0038 D11/D12
Scope: v1-mandatory

The actual deferred notifier and credential-transition caller SHALL NOT turn a known-prefix or server-derived uncertain Telegram effect into a retryable ordinary failure. Deferred rows SHALL settle cancelled with failed attention outcome and no delivered timestamp. Credential transitions SHALL supersede pending retry envelopes and write their existing debounce record without claiming complete delivery. An incomplete bookkeeping write SHALL fence subsequent automatic admission in the same process until the exact old work settles. A fresh unrelated notification SHALL remain eligible. No new durable chunk outbox or crash-atomic provider/database claim is introduced.

#### Scenario: Bookkeeping failure

- **WHEN** a terminal Telegram effect occurs and its first terminal-store write fails
- **THEN** later admissions settle the same old work without sending it again and do not cancel a new same-recipient row without an attempt

### Requirement: Approval-Request Delivery Intent

ID: REQ-core-notify-035
Source: RFC-0021,RFC-0023; bu-jv1moa.2 S1
Scope: v1-mandatory

The `notify.v1` envelope SHALL support `intent = "approval_request"` for
owner-targeted approval notifications originated by daemon infrastructure (the
approvals gate park path). The envelope carries an `actions` payload listing
decision affordances (verb, single-use owner-delivery callback token,
dashboard deep link);
Approve and Reject affordances are present only when the rendered message shows
the whole stored call, otherwise the payload carries the Open affordance only.
`approval_request` envelopes MUST target the owner only — envelopes targeting
any non-owner recipient are rejected at validation. Channel rendering is the
delivery plane's responsibility: telegram renders inline buttons; channels
without interactive affordances deliver the same summary text with a dashboard
deep link. Approval-request delivery MUST NOT consume the proactive-insight
budget.

#### Scenario: Approval request renders buttons on telegram

- **WHEN** an `approval_request` envelope with an `actions` payload is
  delivered to the owner's telegram channel
- **THEN** the Messenger sends the message with the payload's affordances: when
  the payload carries Approve and Reject, inline buttons bound to their
  callback tokens, and always an Open dashboard link

#### Scenario: Non-interactive channel falls back to a deep link

- **WHEN** an `approval_request` envelope is delivered over a channel without
  interactive button support (e.g. email)
- **THEN** the message contains the dossier summary and the dashboard deep
  link, and no interactive affordance is required for the owner to decide

#### Scenario: Non-owner target is rejected

- **WHEN** an `approval_request` envelope targets a recipient that does not
  resolve to the owner
- **THEN** envelope validation fails with a structured error and nothing is
  delivered

#### Scenario: Insight budget is unaffected

- **WHEN** approval-request notifications are delivered on a day the insight
  budget is exhausted
- **THEN** they deliver normally and do not decrement the insight budget

### Requirement: Notify Decision-Dossier Boundary

The core `notify()` tool SHALL accept `_why`, `_evidence`, `_blast_radius`, and
`_reversibility` as a strict decision dossier when it executes through the
approvals recipient guard. After recipient owner resolution, a non-owner or
unresolvable target MUST return the structured retryable dossier error for a
missing or malformed `why` before standing-rule matching or any
`pending_actions` persistence. Owner-directed notifications remain exempt from
the required `why` field, while supplied dossier values are still validated
strictly. A valid typed dossier MUST be persisted on every `notify()` park
path, including a missing entity-channel identifier.

#### Scenario: Non-owner notify rejects a missing or malformed why without parking

- **WHEN** `notify()` resolves an explicit recipient as non-owner or
  unresolvable and `_why` is absent, blank, or otherwise malformed
- **THEN** it returns the retryable structured dossier error before querying
  standing rules or creating a pending action

#### Scenario: Owner notify remains exempt

- **WHEN** `notify()` resolves its recipient as the owner and no dossier is
  supplied
- **THEN** it continues through the owner-approved path without requiring
  `_why`

#### Scenario: Valid notify dossier persists on recipient and identifier parks

- **WHEN** a non-owner `notify()` invocation with a valid typed dossier is
  parked by recipient approval gating or because its target entity lacks a
  channel identifier
- **THEN** the resulting `pending_actions` row stores `why`, `evidence`,
  `blast_radius`, and `reversibility`
