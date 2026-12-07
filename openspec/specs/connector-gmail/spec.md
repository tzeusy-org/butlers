# Gmail Connector

## Purpose
The Gmail connector ingests emails from a user's Gmail inbox in near real-time, keeping butlers current with inbox-driven life events, tasks, and facts without manual forwarding. It supports both polling mode (history delta, default for v1) and Pub/Sub push mode (production, near real-time). The connector implements a sophisticated policy pipeline: label filtering gates ingestion, triage rules assign ingestion tiers (full, metadata-only, skip), priority tiers order the queue, and per-MIME attachment policies control fetch behavior. Backfill mode supports dashboard-triggered historical email processing.

## Requirements

### Requirement: Gmail Connector Identity and Authentication

The Gmail connector SHALL run as a single process that discovers and manages all connected Google accounts. It authenticates each account independently via Google OAuth, resolving per-account credentials from the butler database.

#### Scenario: Multi-account discovery at startup
- **WHEN** the Gmail connector starts
- **THEN** it SHALL query `public.google_accounts` for all rows with `status = 'active'` and `gmail.modify` or `gmail.readonly` in `granted_scopes`
- **AND** for each qualifying account, it SHALL resolve credentials (`client_id`, `client_secret` from `butler_secrets`; `refresh_token` from the account's companion entity in `entity_info`)
- **AND** it SHALL spawn an independent watch/poll loop per account
- **AND** startup SHALL succeed even if some accounts fail credential resolution (degraded mode — failed accounts are logged and skipped)

#### Scenario: OAuth bootstrap requirement
- **WHEN** deploying the Gmail connector
- **THEN** the dashboard OAuth bootstrap flow must be completed first for at least one Google account with Gmail scopes
- **AND** the connector has no env-var-based OAuth credential fallback — DB-only

#### Scenario: Per-account connector identity
- **WHEN** a watch/poll loop runs for account `work@gmail.com`
- **THEN** `source.channel="email"`, `source.provider="gmail"`, and `source.endpoint_identity = "gmail:user:work@gmail.com"`
- **AND** the endpoint identity is auto-resolved per-account from the authenticated email, not from an env var

#### Scenario: Per-account scope validation
- **WHEN** the connector evaluates a Google account for loop creation
- **THEN** it SHALL verify that the account's `granted_scopes` include `gmail.modify` (or `gmail.readonly` at minimum)
- **AND** accounts missing required scopes SHALL be skipped with a warning log (not fatal to the process)

#### Scenario: No qualifying accounts
- **WHEN** the connector starts and no active Google accounts have Gmail scopes
- **THEN** the connector SHALL start in idle mode (health = `degraded`, no active loops)
- **AND** it SHALL periodically re-scan for new accounts (see dynamic account discovery)

### Requirement: Ingestion Modes

The connector SHALL support two ingestion modes with different latency/complexity trade-offs.

#### Scenario: Polling mode (default for v1)
- **WHEN** `GMAIL_PUBSUB_ENABLED` is false (default)
- **THEN** the connector polls Gmail `users.history.list` at `GMAIL_POLL_INTERVAL_S` (default 60 seconds) interval
- **AND** fetches changed message IDs from history, then full message payload/metadata for each, normalizes to `ingest.v1`, and submits to Switchboard
- **AND** trade-off: simpler setup (no Pub/Sub topic or webhook), higher latency (~60s), sufficient for most v1 use cases

#### Scenario: Pub/Sub push mode (production)
- **WHEN** `GMAIL_PUBSUB_ENABLED=true` with a configured `GMAIL_PUBSUB_TOPIC`
- **THEN** the connector:
  1. Creates a Gmail watch subscription via `users.watch` pointing to the Pub/Sub topic
  2. Starts an HTTP webhook server on `GMAIL_PUBSUB_WEBHOOK_PORT` (default 40083)
  3. On push notification, immediately fetches history changes via `users.history.list`
  4. Fetches message payload/metadata, normalizes, and submits
  5. Auto-renews watch subscription before expiration (`GMAIL_WATCH_RENEW_INTERVAL_S`, default 86400 = 1 day)
- **AND** safety-net polling runs alongside Pub/Sub (minimum every 5 minutes) to catch missed notifications

#### Scenario: Webhook token authentication
- **WHEN** `GMAIL_PUBSUB_WEBHOOK_TOKEN` is configured
- **THEN** the webhook endpoint verifies `Authorization: Bearer <token>` header on incoming requests
- **AND** requests without valid tokens are rejected with `{"status": "unauthorized"}`

#### Scenario: Watch lifecycle
- **WHEN** the watch subscription is active
- **THEN** it is created on connector startup, auto-renewed when approaching expiration (configurable), and expires after ~7 days if not renewed
- **AND** the connector logs watch expiration timestamps for monitoring

### Requirement: ingest.v1 Field Mapping

The Gmail connector SHALL normalize every ingested Gmail message to the
`ingest.v1` envelope using exactly the field mapping defined below.

#### Scenario: Gmail field mapping
- **WHEN** a Gmail email is normalized to `ingest.v1`
- **THEN** the mapping is:
  - `source.channel` = `"email"`
  - `source.provider` = `"gmail"` (must be `gmail`, not `imap`)
  - `source.endpoint_identity` = `"gmail:user:<email_address>"`
  - `event.external_event_id` = the RFC822 `Message-ID` header value (falls back to the Gmail message ID when the header is absent)
  - `event.external_conversation_id` = Gmail `threadId`
  - `event.reply_target_ref` = Gmail `threadId`
  - `event.observed_at` = connector-observed timestamp (RFC3339)
  - `sender.identity` = normalized sender address from `From` header
  - `sender.display_name` = the raw display-name part of the `From` header (e.g. `"John Doe"` from `"John Doe <john@example.com>"`), or `null` when the header carried no display name; stored verbatim (not normalized) so identity enrichment can use the real name instead of guessing one from the address local-part
  - `payload.raw` = full Gmail API message payload (Tier 1) or `null` (Tier 2)
  - `payload.normalized_text` = normalized subject + body text (Tier 1) or subject only (Tier 2)
  - `control.idempotency_key` = `"gmail:<endpoint_identity>:<message_id>"`

### Requirement: History ID Cursor Persistence

The connector SHALL track its position in Gmail's history stream via a persistent cursor.

#### Scenario: Cursor model
- **WHEN** the Gmail connector processes messages
- **THEN** it persists a `GmailCursor` containing `history_id` (Gmail's sequential history ID) and `last_updated_at` (ISO 8601 timestamp) to the DB via `cursor_store`

#### Scenario: Checkpoint-after-acceptance
- **WHEN** messages are ingested
- **THEN** the cursor advances only after successful ingest acceptance from Switchboard
- **AND** on restart, it replays from the last safe history ID (harmless due to dedup)

### Requirement: Label Filtering

Gmail label include/exclude policy SHALL gate ingestion before tier evaluation.

#### Scenario: Label filter precedence
- **WHEN** a Gmail message has labels
- **THEN** exclude takes precedence over include
- **AND** empty include list means all labels allowed except explicitly excluded ones

#### Scenario: Default label exclusions
- **WHEN** no explicit label config is set
- **THEN** `SPAM` and `TRASH` are excluded by default
- **AND** label comparisons are case-insensitive (normalized to uppercase)

#### Scenario: Label filter implementation
- **WHEN** a message's labels match an exclude rule
- **THEN** `LabelFilterPolicy.evaluate()` returns `(False, "label_excluded:<label>")` and `butlers_connector_gmail_label_filter_total` counter is incremented with `filter_action=excluded`

#### Scenario: Label filter configuration
- **WHEN** `GMAIL_LABEL_INCLUDE` and `GMAIL_LABEL_EXCLUDE` are configured
- **THEN** they accept comma-separated label strings
- **AND** multiple connectors for the same account may use different label filters (e.g., one for INBOX, one for finance labels)

#### Scenario: Label filters have no dashboard UI

- **WHEN** an operator needs to change Gmail label include/exclude filters
- **THEN** they change connector env config (`GMAIL_LABEL_INCLUDE` / `GMAIL_LABEL_EXCLUDE`) or the per-account `metadata.gmail` overrides
- **AND** no dashboard label-filter UI exists or is required; any earlier dashboard label-filter surface is retired

### Requirement: Tiered Email Ingestion Policy

ID: REQ-connector-gmail-005
Source: RFC 0038 D1, D5; RFC 0003 disposition
Scope: v1-mandatory

The connector SHALL implement a three-tier ingestion policy to process emails in proportion to value.

#### Scenario: Tier 1 — full pipeline
- **WHEN** a message's triage action is `route_to`, `low_priority_queue`, `pass_through`, or unknown, and it is not an automated reply or bounce (see "Automated replies and bounces are metadata-only")
- **THEN** the full `ingest.v1` envelope with complete `payload.raw` is submitted for LLM classification, routing, and butler processing

#### Scenario: Tier 2 — metadata-only pipeline
- **WHEN** a message's triage action is `metadata_only`
- **THEN** a slim envelope with `payload.raw=null`, `payload.normalized_text=<subject only>`, and `control.ingestion_tier="metadata"` is submitted
- **AND** Switchboard bypasses LLM classification and persists a metadata reference only

#### Scenario: Automated replies and bounces are metadata-only
- **WHEN** a message's headers mark it as a bounce (`Content-Type: multipart/report` with `report-type=delivery-status`, or a `mailer-daemon`/`postmaster` sender with a `message/delivery-status` part) or as an automated reply (`Auto-Submitted: auto-replied`, `X-Autoreply`, `X-Autorespond`, or `Precedence: auto_reply`)
- **THEN** the connector assigns Tier 2 with reason `bounce` or `auto_reply` on `butlers_connector_gmail_tier_assigned_total`, and the slim envelope carries `control.automated_kind` with the same value
- **AND** a global rule resolving to `skip` still skips the message, while `route_to`, `low_priority_queue` and `pass_through` do not raise it to Tier 1
- **AND** `Auto-Submitted: auto-generated` or `no`, `Precedence: bulk` or `list`, list mail, and missing or malformed headers are ordinary mail, so detection never drops a message

#### Scenario: Automated replies and bounces carry bound, typed evidence
- **WHEN** the connector submits an envelope with `control.automated_kind`
- **THEN** it also carries `control.automated_evidence` with `original_sent`, `sender_was_recipient`, `sender_authenticated`, `away_until` and `failed_recipients`, and no other field
- **AND** `original_sent` is true only when a Message-ID the message names (a bounce's attached original, `In-Reply-To` or `References`) is found by a live lookup in the owner's SENT mailbox; a lookup error or no match leaves it false
- **AND** `sender_authenticated` reads only the topmost `Authentication-Results` header, only when its authserv-id is `mx.google.com`, and is true for a `dmarc=pass` whose own `header.from` is the From domain or a `dkim=pass` whose own `header.d` is the From domain or a parent of it, read per RFC 8601 (comments and quoted strings never carry a verdict) and never when DMARC failed or the header does not parse
- **AND** an auto-reply's `away_until` is the one calendar date its subject or plain body states after a return cue (`until`, `back on`, `returning`…), set only when the sender was a recipient of the sent original and is authenticated, and only within 180 days after receipt; an ambiguous numeric date or two different dates yield none
- **AND** a bounce's `failed_recipients` lists only `Final-Recipient` addresses with `Action: failed` and a `5.x.x` status that the sent original was addressed to; delays, `4.x.x` statuses and DSNs for mail the owner never sent (backscatter) list nobody
- **AND** no subject, body or diagnostic text of the automated message leaves the connector in the evidence, and the envelope stays metadata-only

#### Scenario: Tier 3 — skip
- **WHEN** a message's triage action is `skip` or label exclusion matched
- **THEN** the connector does not submit to Switchboard
- **AND** skip counters are incremented for auditability — no silent drops

#### Scenario: Default tier is always Tier 1
- **WHEN** no triage rule matches a message that is not an automated reply or bounce
- **THEN** the default action is `pass_through` which maps to Tier 1 (safety: never silently drop potentially important mail)

#### Scenario: Policy pipeline order
- **WHEN** the policy pipeline runs for a message
- **THEN** the order is: (1) label include/exclude filter → (2) source filter gate → (3) triage rule evaluation for ingestion tier → (4) policy tier assignment for queue ordering → (5) Switchboard submission

### Requirement: Source Filter Integration (Gmail)

The Gmail connector SHALL implement the ingestion policy gate using `IngestionPolicyEvaluator` with `scope = 'connector:gmail:<endpoint_identity>'`. It builds an `IngestionEnvelope` from the Gmail message's `From` header. Compatible rule types for Gmail connector scope: `sender_domain`, `sender_address`, `substring`.

#### Scenario: IngestionPolicyEvaluator instantiation
- **WHEN** the Gmail connector initializes
- **THEN** it creates an `IngestionPolicyEvaluator` with `scope = 'connector:gmail:<endpoint_identity>'` and the shared switchboard DB pool

#### Scenario: Filter gate position in Gmail pipeline
- **WHEN** the Gmail connector processes an incoming message
- **THEN** it evaluates the message via `IngestionPolicyEvaluator` AFTER label filtering and BEFORE Switchboard submission

#### Scenario: Valid rule types for Gmail connector scope
- **WHEN** the API validates a rule for `scope = 'connector:gmail:...'`
- **THEN** only `sender_domain`, `sender_address`, and `substring` rule types are accepted

#### Scenario: Envelope construction from Gmail message
- **WHEN** the Gmail connector builds an `IngestionEnvelope`
- **THEN** `sender_address` is the normalized From address (lowercase, no brackets), `source_channel = "email"`, `headers` contains the message headers, `raw_key` is the raw From header value

#### Scenario: Blocked message in live ingestion
- **WHEN** the evaluator returns `PolicyDecision(action='block')` for a live Gmail message
- **THEN** the message is skipped, not submitted to Switchboard, and the connector advances its cursor

#### Scenario: Blocked message in backfill
- **WHEN** the evaluator returns `PolicyDecision(action='block')` during a backfill job
- **THEN** the message is counted as skipped and the backfill continues to the next message

### Requirement: Policy Tier Assignment

The implementation SHALL provide the behavior described by this requirement.
The connector assigns policy tiers for Switchboard queue ordering using a `PolicyTierAssigner` with first-match-wins rules.

The known-contact set consumed by the `known_contact` rule is resolved by `GmailPolicyEvaluator`, which owns the read path onto `public.priority_contacts`. The evaluator SHALL load the set with a single query joining `public.priority_contacts` to `relationship.entity_facts` on `ef.subject = pc.entity_id`, restricted to `predicate = 'has-email'`, `object_kind = 'literal'`, `validity = 'active'`, and non-NULL `object` and `entity_id`. It SHALL NOT join through `public.contacts`, which has been dropped, and SHALL NOT read any flat file. Addresses SHALL be normalized on both load and lookup so membership is case- and whitespace-insensitive.

The evaluator SHALL cache that set in-process with a 15-minute TTL measured on a monotonic clock, refreshed lazily when an expired cache is read. The initial load timestamp SHALL be a sentinel that is unconditionally expired rather than zero, so that a process started on a host whose uptime is shorter than the TTL still performs its first refresh. Refresh SHALL fail open: when the query raises, the evaluator SHALL log a warning and retain its previous cache rather than emptying it, so a database blip cannot silently demote every priority contact. Before the first successful load, the set SHALL be empty and no sender SHALL be treated as a known contact.

#### Scenario: Known contact → high priority
- **WHEN** the sender address is in the known-contact set (loaded from `public.priority_contacts` joined to `relationship.entity_facts`, cached in-process with a 15 minute TTL)
- **THEN** `policy_tier="high_priority"` with rule `"known_contact"`

#### Scenario: Reply to outbound mail → high priority
- **WHEN** the `In-Reply-To` header references a message ID from the user's sent items
- **THEN** `policy_tier="high_priority"` with rule `"reply_to_outbound"`

#### Scenario: Direct correspondence → high priority
- **WHEN** the user's address (`GMAIL_USER_EMAIL`) is in `To` or `Cc`, there is no `List-Unsubscribe` header, and no bulk `Precedence` header
- **THEN** `policy_tier="high_priority"` with rule `"direct_correspondence"` (the `interactive` tier is reserved for live chat channels, not asynchronous email)

#### Scenario: Fallback → default
- **WHEN** no priority rule matches
- **THEN** `policy_tier="default"` with rule `"fallback_default"`

#### Scenario: Policy tier telemetry
- **WHEN** a policy tier is assigned
- **THEN** `butlers_connector_gmail_priority_tier_assigned_total` counter is incremented with labels `endpoint_identity`, `policy_tier`, `assignment_rule`

#### Scenario: Evaluator loads priority contacts from the database
- **WHEN** the evaluator refreshes its known-contact set
- **THEN** it issues one query joining `public.priority_contacts` to `relationship.entity_facts` via `entity_id` on the `has-email` predicate
- **AND** it reads no flat file and does not join `public.contacts`

#### Scenario: Cache TTL is 15 minutes
- **WHEN** the known-contact set is read less than 15 minutes after a successful load
- **THEN** the cached set is returned and no query is issued
- **WHEN** it is read 15 minutes or more after that load
- **THEN** the evaluator refreshes from the database first

#### Scenario: First read always refreshes
- **WHEN** the known-contact set is read for the first time in a freshly started process, on a host whose uptime is shorter than the TTL
- **THEN** the cache is treated as expired and a refresh is attempted

#### Scenario: Fail-open on DB error
- **WHEN** the refresh query raises
- **THEN** a warning is logged and the previously loaded set is retained unchanged
- **AND** the load timestamp is not advanced, so the next read retries the refresh

#### Scenario: Empty set before the first successful load
- **WHEN** the very first refresh fails, or no database pool is configured
- **THEN** the known-contact set is empty and the `known_contact` rule matches nothing
- **AND** tier assignment falls through to the remaining rules rather than erroring

### Requirement: Triage Rules

Connector-side triage rules SHALL be evaluated before ingest to determine ingestion tier.

#### Scenario: Sender domain rule
- **WHEN** a triage rule has `rule_type=sender_domain`
- **THEN** the sender's domain is compared with exact or suffix match against the condition domain

#### Scenario: Sender address rule
- **WHEN** a triage rule has `rule_type=sender_address`
- **THEN** the normalized sender address is compared for exact match

#### Scenario: Header condition rule
- **WHEN** a triage rule has `rule_type=header_condition`
- **THEN** the specified header is checked with operation `present`, `equals`, or `contains`

#### Scenario: Label match rule
- **WHEN** a triage rule has `rule_type=label_match`
- **THEN** the message's Gmail label IDs (uppercase) are checked for the specified label

#### Scenario: Rule priority and default
- **WHEN** multiple triage rules are defined
- **THEN** rules are evaluated in priority order (first match wins)
- **AND** if no rule matches, the default action is `pass_through` (Tier 1)

### Requirement: Attachment Handling

The connector SHALL implement metadata-first lazy fetching with per-MIME-type size limits and fetch mode policies. Fetched attachments are stored in the S3-compatible blob store; blob refs use the `s3://` scheme.

#### Scenario: Attachment policy map (ATTACHMENT_POLICY)
- **WHEN** the connector processes attachments
- **THEN** it uses the `ATTACHMENT_POLICY` dict keyed by MIME type:
  - Images (`image/jpeg`, `image/png`, `image/gif`, `image/webp`): 5 MB max, **lazy** fetch
  - PDF (`application/pdf`): 15 MB max, **lazy** fetch
  - Spreadsheets (`.xlsx`, `.xls`, `.csv`): 10 MB max, **lazy** fetch
  - Documents (`.docx`, `message/rfc822`): 10 MB max, **lazy** fetch
  - Calendar (`text/calendar`): 1 MB max, **eager** fetch (downloaded immediately)
- **AND** unsupported MIME types (not in `SUPPORTED_ATTACHMENT_TYPES`) are silently skipped

#### Scenario: Global attachment size cap
- **WHEN** an attachment exceeds `GLOBAL_MAX_ATTACHMENT_SIZE_BYTES` (25 MB — Gmail's hard ceiling)
- **THEN** it is skipped regardless of per-type limit
- **AND** `connector_attachment_skipped_oversized_total` metric is incremented

#### Scenario: Lazy fetch — metadata only at ingest time
- **WHEN** a supported non-calendar attachment is within size limits
- **THEN** only metadata (reference, size, MIME type, filename) is recorded at ingest time — no payload download
- **AND** on-demand fetch occurs when a butler actually needs the content, with idempotent re-fetch semantics

#### Scenario: Eager fetch — calendar attachments stored in S3
- **WHEN** a `text/calendar` attachment is within the 1 MB limit
- **THEN** it is downloaded immediately at ingest time and stored in the S3-compatible BlobStore
- **AND** the `blob_ref` column SHALL contain an `s3://` URI
- **AND** `.ics` attachments bypass LLM routing classification and route directly to the calendar module

#### Scenario: Attachment reference persistence
- **WHEN** attachment metadata is collected at ingest time
- **THEN** a row is written to `switchboard.attachment_refs` with `message_id`, `attachment_id`, `filename`, `media_type`, `size_bytes`, `fetched` (boolean), `blob_ref` (nullable, `s3://` scheme when populated)

#### Scenario: Attachment metrics
- **WHEN** attachments are processed
- **THEN** counters track: `connector_attachment_fetched_eager_total`, `connector_attachment_fetched_lazy_total`, `connector_attachment_skipped_oversized_total`, `connector_attachment_type_distribution_total`

### Requirement: Backfill Mode

The connector SHALL implement the optional backfill polling protocol for dashboard-triggered historical email processing.

#### Scenario: Backfill poll loop
- **WHEN** `CONNECTOR_BACKFILL_ENABLED=true` (default)
- **THEN** every `CONNECTOR_BACKFILL_POLL_INTERVAL_S` (default 60) seconds, the connector calls `backfill.poll(connector_type, endpoint_identity)` on Switchboard
- **AND** backfill uses a dedicated semaphore with at most `CONNECTOR_MAX_INFLIGHT - 1` concurrent slots, reserving at least one for live ingestion

#### Scenario: Backfill job model
- **WHEN** `backfill.poll` returns a pending job
- **THEN** the job contains: `job_id`, `date_from`/`date_to` (YYYY-MM-DD bounds), `rate_limit_per_hour` (default 100), `daily_cost_cap_cents` (default 500), `cursor` (server-side resume state), `target_categories` (optional filter)

#### Scenario: Gmail history traversal for backfill
- **WHEN** the connector processes a backfill job
- **THEN** it uses `users.messages.list` with date-bounded queries (`after:YYYY/MM/DD before:YYYY/MM/DD`)
- **AND** each message is normalized using the same tiered ingestion rules as live mode
- **AND** backfill does not process drafts, sent mail, or trash (inbox/label-scoped only)

#### Scenario: Backfill rate limiting
- **WHEN** backfill is active
- **THEN** `rate_limit_per_hour` is enforced via a token bucket with refill rate `rate_limit_per_hour / 3600` tokens/second
- **AND** Gmail API quota (250 quota units/second per user) is also enforced; whichever limit is more restrictive applies

#### Scenario: Backfill progress reporting and stop conditions
- **WHEN** backfill processes messages
- **THEN** progress is reported via `backfill.progress(...)` every `CONNECTOR_BACKFILL_PROGRESS_INTERVAL` messages (default 50)
- **AND** server-side cursor is persisted via the progress call
- **AND** if `backfill.progress` returns `paused`, `cancelled`, or `cost_capped`, the connector stops backfill immediately

#### Scenario: Backfill calls survive reconnect-retry
- **WHEN** the connector's Switchboard MCP client resends a `backfill.progress` or `backfill.poll` call after a transport drop, though Switchboard already applied the first
- **THEN** each progress report carries only the counters since the previous report plus a fresh `progress_token`, and Switchboard applies a report whose token equals the job's last applied token at most once, answering the job's current status
- **AND** `backfill.poll` hands the connector its already-`active` job (with its cursor) before claiming another `pending` job, so a lost poll response does not orphan the claimed job

#### Scenario: Backfill cost tracking
- **WHEN** backfill messages are submitted
- **THEN** estimated LLM cost per message is tracked from payload size and per-token cost estimate
- **AND** `cost_spent_cents` is reported on each progress call (connector estimates only; Switchboard enforces cap)

#### Scenario: Backfill capability advertisement
- **WHEN** the connector sends heartbeats with backfill enabled
- **THEN** `capabilities.backfill=true` is included in heartbeat metadata
- **AND** the dashboard uses this to enable/disable backfill controls for this connector

#### Scenario: Backfill non-interference with live cursor
- **WHEN** backfill traverses historical messages
- **THEN** the live ingestion cursor checkpoint is not modified
- **AND** backfill cursor is maintained server-side in `backfill_jobs.cursor` via MCP

### Requirement: [TARGET-STATE] Selective Email Backfill Strategy

The connector SHALL provide dashboard-triggered, cost-aware historical email processing with recommended category windows.

#### Scenario: MCP-mediated orchestration
- **WHEN** a backfill job is created from the dashboard
- **THEN** the flow is: dashboard API → Switchboard MCP `create_backfill_job` → `backfill_jobs` row → connector polls → connector traverses history → connector submits via `ingest.v1` → connector reports progress via MCP

#### Scenario: Recommended category windows
- **WHEN** selective batch backfill is configured
- **THEN** recommended windows are: finance (7 years), health (all available), relationship/direct (2-3 years), travel (2 years), newsletters/marketing (skip)

#### Scenario: [TARGET-STATE] On-demand backfill
- **WHEN** a user question triggers historical search (e.g., "When did I last visit Dr. Smith?")
- **THEN** `email_search_and_ingest(query, max_results?)` MCP tool is invoked
- **AND** default/maximum `max_results` is 50; results are ingested immediately

#### Scenario: Backfill audit and consent
- **WHEN** a backfill job is initiated
- **THEN** explicit opt-in confirmation is required in dashboard UX
- **AND** lifecycle actions (create, pause, resume, cancel, complete, error, cost cap) are audit logged

### Requirement: Email Metadata Storage for Tier 2

Tier 2 (metadata-only) emails SHALL be persisted in the canonical `switchboard.message_inbox` lifecycle table, tagged with `ingestion_tier='metadata'`. There is no
separate Tier 2 metadata table; `message_inbox` is the single source of
truth for accepted ingestion records across all tiers.

#### Scenario: Tier 2 metadata persistence
- **WHEN** a Tier 2 email is accepted
- **THEN** the connector submits a slim `ingest.v1` envelope with `payload.raw=null`,
  `payload.normalized_text=<subject only>`, and `control.ingestion_tier="metadata"`
- **AND** Switchboard persists a `message_inbox` row with `ingestion_tier='metadata'`,
  bypassing LLM classification; `raw_payload` retains the source endpoint identity,
  `external_event_id` (Gmail message ID), `external_conversation_id`,
  `reply_target_ref`, and sender identity

#### Scenario: Tier 2 metadata is queryable by tier
- **WHEN** Tier 2 records are queried
- **THEN** they are retrievable via the `ix_message_inbox_ingestion_tier_received_at`
  index on `(ingestion_tier, received_at DESC)`

#### Scenario: On-demand body retrieval
- **WHEN** a butler needs the full body of a Tier 2 email
- **THEN** it is fetched on demand from Gmail API by message ID
- **AND** fetching does not auto-promote to Tier 1

### Requirement: Multi-Account Connector Architecture

A single Gmail connector process SHALL manage concurrent watch/poll loops for all connected Google accounts.

#### Scenario: Independent per-account loops
- **WHEN** the connector manages accounts `personal@gmail.com` and `work@gmail.com`
- **THEN** each account SHALL have its own:
  - Credential set (independent refresh token and access token cache)
  - History cursor (persisted independently, keyed by endpoint identity)
  - Label filter configuration (from account metadata or process-level defaults)
  - Watch subscription (if Pub/Sub enabled for that account)
  - Backfill state (independent backfill jobs per account)
- **AND** the loops SHALL run as concurrent asyncio tasks within the single process

#### Scenario: Per-account error isolation
- **WHEN** account `work@gmail.com` encounters a token refresh failure or API error
- **THEN** only that account's loop SHALL enter backoff/retry
- **AND** account `personal@gmail.com` SHALL continue processing unaffected
- **AND** the failed account's error SHALL be recorded in per-account health status

#### Scenario: Per-account configuration via metadata
- **WHEN** a `google_accounts` row has `metadata.gmail` containing override fields
- **THEN** the account's loop SHALL use those overrides instead of process-level defaults
- **AND** supported override fields are: `label_include`, `label_exclude`, `poll_interval_s`, `pubsub_enabled`, `pubsub_topic`
- **AND** fields not present in metadata fall back to process-level env var defaults

#### Scenario: Process-level defaults
- **WHEN** an account's `metadata.gmail` does not specify a config field
- **THEN** the process-level env vars SHALL apply: `GMAIL_POLL_INTERVAL_S`, `GMAIL_LABEL_INCLUDE`, `GMAIL_LABEL_EXCLUDE`, `GMAIL_PUBSUB_ENABLED`, etc.

### Requirement: Dynamic Account Discovery
The connector SHALL support discovering new or removed accounts without a full process restart.

#### Scenario: Periodic re-scan
- **WHEN** the connector is running
- **THEN** it SHALL re-query `public.google_accounts` at a configurable interval (`GMAIL_ACCOUNT_RESCAN_INTERVAL_S`, default 300)
- **AND** newly active accounts with Gmail scopes SHALL have loops spawned
- **AND** accounts that are no longer active (revoked, deleted) SHALL have their loops gracefully stopped

#### Scenario: MCP-triggered reload
- **WHEN** a `connector_reload_accounts` MCP tool call is received (or SIGHUP signal)
- **THEN** an immediate re-scan SHALL be triggered outside the periodic schedule
- **AND** the response SHALL report: accounts added, accounts removed, accounts unchanged

#### Scenario: Graceful loop shutdown on account removal
- **WHEN** an account is removed during a re-scan
- **THEN** the account's loop SHALL complete any in-flight ingest operations
- **AND** the cursor SHALL be checkpointed
- **AND** the loop SHALL be stopped without affecting other account loops

### Requirement: Multiple Concurrent Connectors

Multiple Gmail connector processes SHALL be able to run concurrently for horizontal scaling or policy isolation.

#### Scenario: Per-account isolation across processes
- **WHEN** multiple Gmail connector processes run
- **THEN** each process discovers its own set of accounts from `public.google_accounts`
- **AND** if two processes discover the same account, they share the same endpoint identity and cursor — explicit coordination/lease ownership is required to avoid duplicate processing

#### Scenario: Uniqueness boundary
- **WHEN** deduplication is evaluated
- **THEN** the boundary is `(CONNECTOR_PROVIDER, CONNECTOR_CHANNEL, endpoint_identity, external_event_id)`

#### Scenario: Horizontal replicas
- **WHEN** multiple process instances share the same endpoint identity for the same account
- **THEN** explicit coordination/lease ownership for the cursor is required
- **AND** duplicate accepted ingest responses are treated as success

### Requirement: Aggregated Health Status

The Gmail connector SHALL expose a single aggregated health status covering
every account loop, reporting the worst-case status across accounts together
with per-account detail.
The source-failure classifier SHALL report OAuth reauthorization only when the actual HTTP response is bound to a POST request to exactly `https://oauth2.googleapis.com/token` and its parsed top-level `error` is the literal `invalid_grant` or `unauthorized_client`. Gmail data-API failures, unavailable request provenance, wrong methods/origins, nested error codes and diagnostic text SHALL NOT supply reauthorization authority. Their existing failure remains visible as degraded source health. This does not authorize mutating shared account status, credential fallback, a new token retry, altered backoff or changed payload/privacy fields. A successful source call SHALL retain the existing healthy reset.

ID: REQ-connector-gmail-001
Source: https://github.com/tzeusy-org/butlers/blob/5eb4b330ec56c3e1c2d6db8cb7cdfeb547caefd7/openspec/changes/gmail-token-origin-health/design.md#governing-authority-and-provenance ; https://github.com/tzeusy-org/butlers/blob/5eb4b330ec56c3e1c2d6db8cb7cdfeb547caefd7/openspec/changes/gmail-token-origin-health/design.md#minimal-implementation ; existing canonical connector-gmail Aggregated Health Status
Scope: v1-mandatory

#### Scenario: Exact token revocation remains actionable
- **WHEN** the actual Gmail token POST returns a literal top-level revocation code
- **THEN** only that account's source health reports the existing actionable error
- **AND** sibling account loops and shared credential/account state are unchanged by classification

#### Scenario: Data-origin and ambiguous failures remain visible without revocation authority
- **WHEN** a data-API response, unknown request provenance or a wrong token request method/origin contains the same literal error code
- **THEN** its source failure remains visible as degraded rather than an OAuth reauthorization error
- **AND** the original failed-call metrics, diagnostic format, cursor/cache retention and request exception remain intact

#### Scenario: Ordinary nested errors and source success preserve existing health
- **WHEN** a source fails with an ordinary nested data error and later succeeds
- **THEN** the original degraded state and failure diagnostics remain visible until the successful call
- **AND** success clears the existing failure/auth flags and returns the account's original healthy payload

#### Scenario: Health model (multi-account)
- **WHEN** the Gmail connector's health is queried
- **THEN** it returns: `status` (worst-case across all account loops), `uptime_seconds`, `active_accounts` (count), `account_health` (array of per-account status objects)
- **AND** each per-account status includes: `email`, `endpoint_identity`, `status` (`healthy`/`degraded`/`error`), `last_checkpoint_save_at`, `last_ingest_submit_at`, `source_api_connectivity`, `error` (if any)

### Requirement: Environment Variables

The Gmail connector SHALL take its configuration from environment variables.
The variables identified below as required MUST be set for the connector to
run; the remainder are optional process-level defaults, which per-account
metadata MAY override.

#### Scenario: Required variables
- **WHEN** the Gmail connector starts
- **THEN** `SWITCHBOARD_MCP_URL`, `CONNECTOR_PROVIDER=gmail`, `CONNECTOR_CHANNEL=email` must be set
- **AND** `endpoint_identity` is auto-resolved per-account at startup from the authenticated email (not set via env var)
- **AND** database connectivity (`DATABASE_URL` or `POSTGRES_HOST`/`POSTGRES_PORT`/`POSTGRES_USER`/`POSTGRES_PASSWORD`) must be configured for account discovery and credential resolution

#### Scenario: Process-level default variables (optional)
- **WHEN** the connector starts
- **THEN** `GMAIL_POLL_INTERVAL_S` (default 60), `GMAIL_WATCH_RENEW_INTERVAL_S` (default 86400), `GMAIL_LABEL_INCLUDE`, `GMAIL_LABEL_EXCLUDE`, `GMAIL_PUBSUB_ENABLED` (default false), `GMAIL_PUBSUB_TOPIC`, `CONNECTOR_MAX_INFLIGHT` (default 8), `CONNECTOR_HEALTH_PORT` (default 40082), `GMAIL_ACCOUNT_RESCAN_INTERVAL_S` (default 300) are optionally configurable as process-level defaults
- **AND** per-account overrides in `google_accounts.metadata.gmail` take precedence

#### Scenario: Backfill variables
- **WHEN** backfill is configured
- **THEN** `CONNECTOR_BACKFILL_ENABLED` (default true), `CONNECTOR_BACKFILL_POLL_INTERVAL_S` (default 60), `CONNECTOR_BACKFILL_PROGRESS_INTERVAL` (default 50) are optionally configurable

### Requirement: Bearer material never persists

Connectors and the Switchboard ingest boundary SHALL withhold bearer material (one-time codes,
password-reset links, magic links, and Telegram login codes) from every persisted payload. Only the
fact that an auth artifact arrived SHALL be kept, as a typed placeholder recording the artifact kind,
the provider domain, and the observation time.

#### Scenario: One-time code is replaced by a placeholder
- **WHEN** an `ingest.v1` envelope whose text contains a one-time code (for example "Your code is 482913") reaches the ingest boundary
- **THEN** `message_inbox.raw_payload` and `message_inbox.normalized_text` SHALL NOT contain the code
- **AND** they SHALL contain a placeholder of the form `[auth-code withheld: <provider-domain>]`
- **AND** `raw_payload.control.bearer_scrubbed` SHALL be `true` and `raw_payload.bearer_artifacts` SHALL list `{kind, provider_domain, observed_at}` records
- **AND** the message SHALL still be routed by the unchanged policy decision

#### Scenario: Ordinary numbers survive
- **WHEN** a message contains order numbers, dates, or amounts that are not adjacent to code wording and not part of a reset or magic link
- **THEN** the text SHALL be persisted unchanged

#### Scenario: Scrubbing is idempotent
- **WHEN** already-scrubbed text is scrubbed again
- **THEN** no further change SHALL occur

#### Scenario: Detector failure fails closed
- **WHEN** the scrubber raises while processing an envelope
- **THEN** the ingest boundary SHALL persist the message as metadata-only with `payload.raw` null and SHALL NOT persist the unscrubbed text

#### Scenario: Gmail body and metadata tiers are scrubbed
- **WHEN** the Gmail connector builds a Tier 1 or Tier 2 envelope
- **THEN** codes and reset or magic links SHALL be withheld from the subject-derived text, the normalized body, and the decoded `body.data` blobs inside `payload.raw`

### Requirement: On-demand fetch of lazy attachment refs

ID: REQ-connector-gmail-004
Source: bu-jv1moa.48, bu-jv1moa.59, bu-jv1moa.64; connector-gmail Attachment Handling (lazy fetch); RFC 0016; RFC 0038 D4, D6 and the dark build
Scope: v1-mandatory

Switchboard SHALL provide `attachment_materialize(message_id, attachment_id)`, which marks the matching `switchboard.attachment_refs` row requested and waits a bounded time for it to be fetched. Only the Gmail connector account that recorded the row (or any account, for a row with no recorded account) SHALL fetch it, by claiming requested unfetched rows without blocking other claimers, downloading through the Gmail API, storing the bytes under the connector blob prefix and setting `fetched` and `blob_ref`; a failed download, or a failure to record the stored blob on the row, SHALL be recorded on the row, and stored bytes SHALL be deleted only when the row is known not to name them; claims an interrupted batch did not finish SHALL be released for the next poll, and a runtime SHALL NOT release or fail a claim another runtime has since taken. Switchboard SHALL NOT call the Gmail API itself. The tool SHALL return `status = "ready"` with the blob ref, media type, filename, size and `content_trust = "untrusted"`; `status = "refused"` with reason `attachment_not_in_request`, `attachment_not_found`, `attachment_too_large`, `fetch_failed` or `invalid_reference`; or `status = "pending"` when the wait ends first. A fetched row SHALL return its existing blob ref without a download, a request after `fetch_failed` SHALL retry, and re-recording a lazy ref on ingest replay SHALL NOT clear a fetched blob ref. A row whose declared size exceeds the global attachment cap SHALL be refused as `attachment_too_large` without a download, and a downloaded body larger than the cap SHALL still fail. Except for a broker call (below), the tool SHALL accept a ref only when its `(message_id, attachment_id)` pair is the `source_message_id` and `source_attachment_id` of an attachment in the routing context the daemon recorded for the runtime session bound to the call; a call with no bound session, or whose session's routed request has no such attachment, SHALL be refused as `attachment_not_in_request` before `attachment_refs` is read or written. A call forwarded by the RFC 0038 capability broker (dark until the cutover) has no bound session and SHALL instead be accepted only when its verified goal lineage covers exactly `attachment_materialize` with exactly these two arguments; any other lineage, including the dashboard principal, SHALL be refused the same way and SHALL NOT fall back to a session. Its resource parameters SHALL NOT be D7 selection-bound, since the binding is to the routed request (or, for a broker call, to the grant's attachment pair), not an owner selection. The tool SHALL declare D4 metadata with effect class `read`, untrusted sensitive output and no recipient parameters, and until the RFC 0038 cutover it SHALL be in Switchboard's tool catalog but disabled on its FastMCP server. Until then the routed ATTACHMENTS section SHALL list a lazy ref as `status=not_fetched`, distinct from a failed fetch, and say it cannot be retrieved in that session.

#### Scenario: A lazy PDF is fetched once

- **WHEN** `attachment_materialize` is called, in a session handling the routed message, for that message's lazy ref recorded by a running connector account
- **THEN** the connector downloads and stores it and the tool returns `status = "ready"` with an `s3://` ref under the connector prefix
- **AND** a second call returns the same ref with no second download

#### Scenario: A ref outside the routed request

- **WHEN** a session calls `attachment_materialize` for a ref that is not an attachment of the message it is handling, or a call carries no bound runtime session
- **THEN** the tool returns `status = "refused"` with reason `attachment_not_in_request`
- **AND** `attachment_refs` is neither read nor marked requested

#### Scenario: Another account's ref

- **WHEN** a ref was recorded by account A and only account B's runtime is polling
- **THEN** B does not claim it and the tool returns `status = "pending"`

#### Scenario: A failed fetch

- **WHEN** the Gmail download fails
- **THEN** the tool returns `status = "refused"` with reason `fetch_failed`
- **AND** a later call requests the fetch again

#### Scenario: A ref declared over the cap

- **WHEN** the row's declared size exceeds the global attachment cap
- **THEN** the connector records the refusal without downloading and the tool returns `status = "refused"` with reason `attachment_too_large`

#### Scenario: Dark before the cutover

- **WHEN** Switchboard finalizes its tool catalog
- **THEN** the catalog contains `attachment_materialize` with its D4 metadata and the FastMCP tool listing does not
