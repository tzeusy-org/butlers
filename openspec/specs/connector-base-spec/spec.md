# Connectors — Shared Interface Contract

## Purpose
Defines the shared interface contract that ALL connectors must implement. Connectors are standalone, transport-only adapter processes that poll or subscribe to external messaging systems, normalize events into the canonical `ingest.v1` envelope, and submit them to the Switchboard's ingestion API via MCP. They are the sole ingestion pathway into the butler ecosystem — no message reaches a butler without first passing through a connector and the Switchboard. Individual connector profiles live in `connector-{name}/spec.md`.

## Requirements

### Requirement: Connector as Ingestion Primitive
A connector SHALL be a long-running process (separate from any butler daemon) that bridges an external messaging system into the butler ecosystem. It SHALL be transport-only: read, normalize, filter, submit, checkpoint.

#### Scenario: Connector responsibilities boundary
- **WHEN** a connector processes external events
- **THEN** it reads source events from the external system, normalizes each to an `ingest.v1` envelope, evaluates active source filters (dropping messages that fail the filter gate before any Switchboard call), submits passing envelopes to the Switchboard's canonical ingest API via MCP, persists a crash-safe resume checkpoint, enforces rate limiting against both source API and Switchboard, sends periodic heartbeats for liveness tracking, exports Prometheus metrics, persists filtered/errored events to `connectors.filtered_events` via batch flush, and drains the replay queue for pending re-ingestion requests
- **AND** the connector does NOT classify messages, route to specialist butlers, mint canonical `request_id` values (Switchboard does this), or bypass the Switchboard ingestion path
- **AND** a connector with no active source filters MUST pass all messages (opt-in model; the filter gate is a no-op when no filters are configured)

#### Scenario: Connector as standalone process
- **WHEN** a connector runs
- **THEN** it is a separate OS process from any butler daemon (not an in-daemon module)
- **AND** it communicates with the Switchboard exclusively via MCP tool calls over SSE
- **AND** it has direct database access to the `connectors` schema (for filtered event persistence and replay queue) and read access to the `public` schema (for credential and contact resolution)

#### Scenario: At-least-once delivery guarantee
- **WHEN** a connector submits events
- **THEN** it guarantees at-least-once delivery via checkpoint-after-acceptance semantics
- **AND** the Switchboard's deduplication layer (advisory lock + dedupe key) makes replays idempotent and harmless
- **AND** duplicate submissions return the same canonical `request_id` (not a new request)
- **AND** messages blocked by source filters are intentionally dropped and their checkpoints advanced; they are NOT retried
- **AND** filtered/errored messages are persisted to `connectors.filtered_events` for operator visibility and optional replay

### Requirement: Filtered Event Batch Flush Obligation
All connectors SHALL persist filtered and errored events to `connectors.filtered_events` via a batch flush at the end of each poll cycle.

#### Scenario: Connector records filtered events
- **WHEN** a connector filters a message (label exclusion, connector-scope rule, global-scope rule skip)
- **THEN** it SHALL record the event in an in-memory buffer with: connector_type, endpoint_identity, external_message_id, source_channel, sender_identity, subject_or_preview, filter_reason, status='filtered', and full_payload

#### Scenario: Connector records error events
- **WHEN** a connector encounters a processing error for a message (validation failure, submission error)
- **THEN** it SHALL record the event in the buffer with status='error', error_detail containing the exception message, and full_payload containing whatever envelope fields were available

#### Scenario: Flush after poll cycle
- **WHEN** a connector's poll cycle completes
- **THEN** the buffer SHALL be flushed to `connectors.filtered_events` in a single batch INSERT
- **AND** the buffer SHALL be cleared after successful flush
- **AND** flush failure SHALL be logged as a warning but SHALL NOT prevent cursor advancement

### Requirement: Replay Queue Drain Loop
All connectors SHALL check for pending replay requests after each poll cycle and process them through the standard ingestion pipeline.

#### Scenario: Drain loop executes after poll cycle
- **WHEN** a connector completes a poll cycle (including filtered event flush)
- **THEN** it SHALL query `connectors.filtered_events` for rows with `status = 'replay_pending'` matching its `connector_type` and `endpoint_identity`
- **AND** it SHALL process up to 10 replay items per cycle using `FOR UPDATE SKIP LOCKED`

#### Scenario: Replay uses standard ingestion path
- **WHEN** a connector processes a replay item
- **THEN** it SHALL deserialize `full_payload` from the row
- **AND** it SHALL construct a complete `ingest.v1` envelope from the stored payload
- **AND** it SHALL submit the envelope to the Switchboard's `ingest_v1` MCP tool using the same code path as normal ingestion
- **AND** it SHALL NOT re-evaluate connector-side filter rules (the operator explicitly requested replay)

#### Scenario: Replay status update on success
- **WHEN** a replay submission succeeds
- **THEN** the connector SHALL update the row's status to `replay_complete` and set `replay_completed_at`

#### Scenario: Replay status update on failure
- **WHEN** a replay submission fails
- **THEN** the connector SHALL update the row's status to `replay_failed` and set `error_detail` with the failure reason
- **AND** it SHALL continue processing remaining replay items

### Requirement: Source Filter Gate (Base Contract)

All connectors MUST implement the ingestion policy gate as a mandatory pipeline step. After normalizing an event and before submitting to the Switchboard, each connector evaluates the message against its active connector-scoped ingestion rules via `IngestionPolicyEvaluator`. Messages that receive a `block` action are dropped at the connector and never reach the Switchboard.

The evaluator is instantiated with `scope = 'connector:<connector_type>:<endpoint_identity>'` and loads only rules matching that scope from the unified `ingestion_rules` table.

#### Scenario: Filter gate position in the connector pipeline
- **WHEN** a connector processes an incoming message
- **THEN** the connector evaluates the message against its `IngestionPolicyEvaluator` AFTER normalization and BEFORE submitting to the Switchboard

#### Scenario: Blocked message handling
- **WHEN** the evaluator returns `PolicyDecision(action='block')`
- **THEN** the message is NOT submitted to the Switchboard, the Prometheus counter is incremented, and the connector advances its checkpoint

#### Scenario: Filter state at startup
- **WHEN** a connector starts its ingestion loop
- **THEN** it MUST call `evaluator.ensure_loaded()` before processing the first message

#### Scenario: DB error fail-open behavior
- **WHEN** the evaluator cannot reach the database during a cache refresh
- **THEN** it retains its previous cache and logs a warning; ingestion is NOT blocked

#### Scenario: IngestionPolicyEvaluator contract
- **WHEN** a connector instantiates its evaluator
- **THEN** it passes `scope = 'connector:<connector_type>:<endpoint_identity>'` and a shared DB pool; the evaluator loads only connector-scoped rules for that scope

### Requirement: ingest.v1 Envelope Contract
The `ingest.v1` envelope SHALL be the canonical format for all messages entering the butler ecosystem. It SHALL conform to the IngestEnvelopeV1 schema with five required sub-sections validated at the point of entry.

#### Scenario: Top-level envelope structure
- **WHEN** a connector constructs an ingest envelope
- **THEN** it contains: `schema_version` (must be `"ingest.v1"`), `source` (IngestSourceV1), `event` (IngestEventV1), `sender` (IngestSenderV1), `payload` (IngestPayloadV1), `control` (IngestControlV1)

#### Scenario: Source identity (IngestSourceV1)
- **WHEN** `source` is populated
- **THEN** `channel` is a `SourceChannel` enum value (`telegram`, `slack`, `email`, `api`, `mcp`, `voice`, `google_calendar`, `dashboard`, `owntracks`, `home_assistant`, `google_drive`), `provider` is a `SourceProvider` enum value (`telegram`, `slack`, `gmail`, `imap`, `internal`, `live-listener`, `google_calendar`, `owntracks`, `home_assistant`, `google_drive`), and `endpoint_identity` is a non-empty string uniquely identifying the connector instance (e.g., `"gmail:user:alice@gmail.com"`, `"telegram:bot:mybot"`, `"live-listener:mic:kitchen"`, `"google_calendar:user:work@gmail.com"`, `"dashboard:web:{conversation_id}"`, `"owntracks:ab"`, `"home_assistant:ha-host:8123"`, `"google_drive:user:alice@gmail.com"`)

#### Scenario: Channel-provider pair validation
- **WHEN** `source.channel` and `source.provider` are set
- **THEN** valid pairings are enforced: `telegram`/`telegram`, `email`/`gmail`, `email`/`imap`, `api`/`internal`, `mcp`/`internal`, `voice`/`live-listener`, `google_calendar`/`google_calendar`, `dashboard`/`internal`, `owntracks`/`owntracks`, `home_assistant`/`home_assistant`, `google_drive`/`google_drive`
- **AND** invalid pairings fail Pydantic validation

#### Scenario: Event metadata (IngestEventV1)
- **WHEN** `event` is populated
- **THEN** `external_event_id` is a non-empty string (the provider's stable event ID, required for deduplication), `external_conversation_id` is an optional non-empty, channel-namespaced conversation key (for example `telegram:<chat_id>`, `whatsapp:<chat_jid>`, or a Gmail `threadId`), `reply_target_ref` is an optional non-empty per-message reply or reaction target (for example `<chat_id>:<message_id>`), `external_thread_id` is an optional non-empty string for producers that have not split conversation identity from reply targeting, and `observed_at` is a timezone-aware datetime (RFC3339, when the connector observed the event)
- **AND** for a producer that sends only `external_thread_id`, that value SHALL serve as both its conversation key and its reply target; a split field SHALL always take precedence over it
- **AND** a `telegram_bot` envelope SHALL carry both `external_conversation_id` and `reply_target_ref`, or fail validation

#### Scenario: Sender identity (IngestSenderV1)
- **WHEN** `sender` is populated
- **THEN** `identity` is a non-empty string representing the sender (email address, Telegram user ID, etc.)

#### Scenario: Payload with tiered content (IngestPayloadV1)
- **WHEN** `payload` is populated
- **THEN** `raw` is the full provider payload dict (required non-None for Tier 1 "full", must be None for Tier 2 "metadata"), `normalized_text` is the best available human-readable text and is non-empty whenever the message carries text, a caption, or any other author-supplied text content, and `attachments` is an optional tuple of `IngestAttachment` records
- **AND** `normalized_text` MAY be the empty string only for a captionless media message, per the Media Normalization Obligation below

#### Scenario: Attachment metadata (IngestAttachment)
- **WHEN** an attachment is included
- **THEN** it contains: `media_type` (MIME type string), `storage_ref` (storage reference for lazy fetch, `None` when materialization failed or has not yet occurred), `size_bytes` (uncompressed size; `0` when `storage_ref` is `None`, never `None` itself — the field is non-nullable), `filename` (optional), `width` and `height` (optional, for images)

#### Scenario: Control directives (IngestControlV1)
- **WHEN** `control` is populated
- **THEN** `idempotency_key` is an optional explicit dedup key (overrides default computation), `trace_context` is a dict of tracing metadata, `policy_tier` is a `PolicyTier` enum (`default`, `interactive`, `high_priority`) for queue ordering, `ingestion_tier` is an `IngestionTier` enum (`full` for Tier 1, `metadata` for Tier 2), and `pinned_target` is an optional non-empty string naming the butler this envelope SHALL be routed to

#### Scenario: Tier-dependent payload validation
- **WHEN** `control.ingestion_tier` is `"full"` (Tier 1)
- **THEN** `payload.raw` must be a non-None dict containing the complete provider payload
- **WHEN** `control.ingestion_tier` is `"metadata"` (Tier 2)
- **THEN** `payload.raw` must be None and `payload.normalized_text` contains only the subject line or summary

#### Scenario: Dashboard channel exemption from discretion
- **WHEN** a message is ingested with `source.channel = "dashboard"`
- **THEN** the message SHALL bypass discretion evaluation entirely (operator messages are always intentional)
- **AND** the message proceeds directly to Switchboard classification/routing

### Requirement: Media Normalization Obligation

A connector that receives a message carrying non-text content (an image, document, or other media attachment, as opposed to plain text) MUST materialize an `IngestAttachment` for that content and MUST NOT synthesize a media-type descriptor (e.g. `"Photo"`, `"[Photo]"`, `"[Document]"`) into `normalized_text` as a substitute for the real content. `normalized_text` for such a message is the message's caption verbatim, or the empty string when there is no caption — never a fabricated placeholder that would let an uncaptioned attachment masquerade as text content a downstream consumer already understood.

#### Scenario: Non-text content is materialized, not described
- **WHEN** a connector receives a message whose content is non-text (e.g. a Telegram photo or document)
- **THEN** the connector fetches the media bytes and stores them via BlobStore, producing an `IngestAttachment` with a real `storage_ref` on success
- **AND** `payload.normalized_text` is set to the message's caption (or `""` when the message has no caption) — never a synthesized descriptor string

#### Scenario: Materialization failure preserves the message
- **WHEN** a connector's attempt to fetch or store the media bytes fails (source API error, expired reference, blob store unavailable)
- **THEN** the connector still submits the envelope with `payload.normalized_text` set to the caption (or `""`), and an `IngestAttachment` whose `storage_ref` is `None` and `size_bytes` is `0`
- **AND** the connector records the failure in `connectors.filtered_events` with `status='error'` for operator visibility
- **AND** the message is NOT dropped solely because attachment materialization failed — a fetch failure degrades the attachment, it does not withhold the message

#### Scenario: Idempotent materialization across replay
- **WHEN** the same source message is processed more than once (retry, at-least-once redelivery, or an operator-triggered replay)
- **THEN** the connector puts at most one blob per media id — a prior successful materialization for the same `(endpoint_identity, external_message_id, media_id)` is detected and its existing `storage_ref` is reused rather than re-fetching and re-storing the bytes

### Requirement: Deduplication Strategy
The Switchboard SHALL compute a stable deduplication key for each ingest submission using a priority-based strategy. Concurrency control SHALL be enforced to prevent race conditions on concurrent submissions with the same key.

#### Scenario: Priority 1 — Explicit idempotency key
- **WHEN** `control.idempotency_key` is provided
- **THEN** the dedupe key is `"idem:{channel}:{endpoint_identity}:{idempotency_key}"`

#### Scenario: Priority 2 — External event ID
- **WHEN** no explicit idempotency key is provided and `event.external_event_id` is non-placeholder (not `"placeholder"`, `"unknown"`, `"none"`, or empty)
- **THEN** the dedupe key is `"event:{channel}:{provider}:{endpoint_identity}:{external_event_id}"`

#### Scenario: Priority 3 — Content hash fallback
- **WHEN** neither explicit key nor usable event ID is available
- **THEN** the dedupe key is `"hash:{channel}:{endpoint_identity}:{sender}:{hour_bucket}:{content_hash[:16]}"` where `content_hash` is SHA256 of `bearer_scrubbed_normalized_text:sender_identity` and `hour_bucket` is the hourly time window (`YYYYMMDDHH`)
- **AND** text containing no bearer material hashes exactly as its `normalized_text`

#### Scenario: Keys never derive from withheld bearer material
- **WHEN** the submitted text contains bearer material (one-time codes, reset or magic links) that ingest withholds from the stored text
- **THEN** every stored dedupe or content-hash key (`request_context.dedupe_key`, `request_context.content_hash_key`, `public.ingestion_events.dedupe_key`) is derived from the scrubbed text and never from the raw text
- **AND** two submissions differing only in the withheld material derive the same content-hash key
- **AND** the Switchboard MUST NOT store any value from which the withheld material can be recovered by hashing candidate values

#### Scenario: Secondary content-hash lookup skips withheld bearer text
- **WHEN** a submission has a Priority 1 or 2 key and bearer material was withheld from any centrally scrubbed content subtree (including `payload.raw` even when `normalized_text` is benign), whether by ingest or by a connector that scrubbed before submitting (the envelope's `control.bearer_scrubbed` flag, or a canonical withheld-artifact placeholder in the text)
- **THEN** the Switchboard omits `request_context.content_hash_key` and skips the secondary cross-connector content-hash lookup, inside and outside the advisory lock
- **AND** primary-key deduplication still applies, so a second code with its own event ID is not dropped as a duplicate

#### Scenario: Scrub failure fails closed
- **WHEN** scrubbing for key derivation raises
- **THEN** the content hash is derived from a constant withheld-text marker and `content_hash_key` is omitted
- **AND** no key is derived from the raw text

#### Scenario: Pipeline ingress dedupe key
- **WHEN** the in-process pipeline records an ingress without a stable event id or idempotency key
- **THEN** its payload-hash dedupe key is derived from the bearer-scrubbed message text, scrubbed before the key is built

#### Scenario: Advisory lock serialization
- **WHEN** the Switchboard processes an ingest submission
- **THEN** it acquires `pg_advisory_xact_lock(hashtext(dedupe_key))` within a transaction
- **AND** inside the lock: re-checks for an existing record with the same dedupe key, and either returns the existing `request_id` with `duplicate=true` or inserts a new row into both `message_inbox` and `public.ingestion_events` atomically within the same transaction

#### Scenario: Ingest accepted response
- **WHEN** the Switchboard accepts an ingest submission
- **THEN** it returns `IngestAcceptedResponse` with: `request_id` (UUID7, canonical reference), `status` (`"accepted"`), `duplicate` (bool), `triage_decision` (string or None), `triage_target` (butler name or None)

#### Scenario: Ingest refusals distinguish validation from transient failure
- **WHEN** the Switchboard `ingest` tool cannot accept a submission
- **THEN** an envelope validation refusal SHALL return `status` `"error"` with `retryable` `false` and a content-free `error`; resubmitting the same envelope cannot succeed
- **AND** a transport-class persistence failure for a valid envelope (connection loss, timeout, serialization failure, deadlock, resource exhaustion, or operator shutdown; SQLSTATE classes 08, 40, 53, 57P, and 57014) SHALL return `status` `"transient_error"` with `retryable` `true` and fixed error text that quotes no driver message or envelope value, instead of raising a string-only tool error (bu-u5euwb.33)
- **AND** any other persistence failure for a valid envelope, including deterministic SQLSTATE class 22, 23, and 42 errors, SHALL return `status` `"error"` with `retryable` `false` and fixed, content-free error text, so a connector that holds its checkpoint on a transient reply never holds it forever on a poison envelope
- **AND** any other raised tool error is unexpected and SHALL NOT be read as either refusal kind

### Requirement: Request Context Construction
The Switchboard SHALL build an immutable request context from each accepted ingest envelope. This context SHALL travel with the message through classification, routing, and butler processing. The `request_id` SHALL be a UUID7 identifier.

#### Scenario: Request context fields
- **WHEN** a message is accepted for processing
- **THEN** the Switchboard assigns: `request_id` (UUID7, equals `public.ingestion_events.id`), `received_at` (server timestamp), `source_channel`, `source_endpoint_identity`, `source_sender_identity`, `external_conversation_id` (the resolved conversation key), `reply_target_ref` (the resolved reply target), `source_thread_identity` (the notify-facing name for the same reply target, never the conversation key), `idempotency_key`, `trace_context`, `ingestion_tier`, `dedupe_key`, `dedupe_strategy` (`"connector_api"`)
- **AND** if triage was evaluated: `triage_decision`, `triage_target`, `triage_rule_id`, `triage_rule_type`
- **AND** if the envelope carries group-chat metadata: `participant_count`, `chat_type`, and `interaction_eligible` (only when `false`)
- **AND** if the envelope is a batch covering several senders: `source_sender_identities` (a JSON array built from `sender.participants`) and, when the connector reports one, `owner_sender_identity` (from `sender.owner_sender_id`)
- **AND** both batch keys are omitted for single-sender envelopes, whose `source_sender_identity` already names the sender
- **AND** the `request_id` is passed through to the spawned butler session as both `session.request_id` and `session.ingestion_event_id`

#### Scenario: Batch envelopes preserve per-sender identity
- **WHEN** a connector flushes a buffered batch spanning several senders
- **THEN** `sender.identity` remains the collapsed sentinel `"multiple"`
- **AND** the per-sender identities MUST still reach `request_context` via `source_sender_identities`, because downstream consumers (notably passive interaction sync) resolve contacts from them and cannot resolve the sentinel

### Requirement: Triage Integration

Connector-side and server-side ingestion rules SHALL gate ingestion and early routing decisions before LLM classification. Connector-scoped rules (`block` action) SHALL be evaluated at the connector. Global rules (all other actions) SHALL be evaluated post-ingest by the Switchboard.

An envelope's `control.pinned_target`, when present, SHALL take precedence over thread-affinity lookup and global ingestion-rule evaluation: the Switchboard SHALL produce a deterministic `route_to` triage decision to that butler without evaluating rules or invoking LLM classification. The pinned target SHALL be validated against the live, routable butler registry (the same candidate set used for LLM-classification routing: registered, `butler`-typed, `eligibility_state = 'active'`). An envelope naming an unknown, non-butler, or non-routable target SHALL be rejected at the ingest boundary (the envelope is not accepted) rather than silently falling through to classification or being misrouted.

#### Scenario: Pinned target routes deterministically
- **WHEN** an envelope is ingested with `control.pinned_target` set to a registered, routable butler name
- **THEN** the Switchboard produces a `route_to` triage decision targeting that butler
- **AND** thread-affinity lookup and global ingestion-rule evaluation are not performed
- **AND** the message is routed without LLM classification

#### Scenario: Unknown pinned target is rejected
- **WHEN** an envelope is ingested with `control.pinned_target` set to a name that is not a registered, routable butler (including a staffer such as the Switchboard itself)
- **THEN** the ingest submission is rejected with a validation error
- **AND** no `message_inbox` or `public.ingestion_events` row is created for the submission

#### Scenario: Absent pinned target preserves existing behavior
- **WHEN** an envelope is ingested without `control.pinned_target` (or with it unset)
- **THEN** routing proceeds through the unpinned pipeline: thread-affinity lookup (email only), then global ingestion-rule evaluation, then LLM classification fallback

#### Scenario: Thread affinity lookup (email only)
- **WHEN** an email message is ingested with a thread_id and no `pinned_target`
- **THEN** Switchboard checks thread affinity BEFORE evaluating global ingestion rules

#### Scenario: Thread-affinity settings are API-only

- **WHEN** an operator needs to tune thread affinity (enable/disable, TTL) or manage per-thread overrides
- **THEN** they use the Switchboard thread-affinity settings and overrides API routes (`roster/switchboard/api/router.py`); the dashboard has no thread-affinity settings surface and none is required
- **AND** this is a deliberate direction, not an omission (operational tuning lives in the DB per vision rule 5, which does not require a dashboard control for every knob)

#### Scenario: Deterministic rule evaluation
- **WHEN** a message passes connector-scoped evaluation and is accepted by the Switchboard, and no `pinned_target` was set
- **THEN** global ingestion rules are evaluated in priority order; the first match determines routing/action

#### Scenario: Ingestion tier classification
- **WHEN** no global ingestion rule matches (pass_through) and no `pinned_target` was set
- **THEN** the message proceeds to LLM classification

### Requirement: CachedMCPClient Transport
All connector-to-Switchboard communication SHALL use a lazy, reconnecting MCP client over SSE.

#### Scenario: Lazy connection management
- **WHEN** a connector calls an MCP tool for the first time
- **THEN** the `CachedMCPClient` establishes an SSE connection to `SWITCHBOARD_MCP_URL`
- **AND** the connection is cached for subsequent calls within the same process

#### Scenario: Single-retry reconnect on failure
- **WHEN** an MCP call fails due to a connection error
- **THEN** the client reconnects once and retries the call
- **AND** if the retry also fails, a `ConnectionError` is raised
- **AND** application-level MCP errors (`is_error=True` on the result) are NOT retried — they propagate immediately

#### Scenario: Result parsing
- **WHEN** an MCP tool returns a result
- **THEN** the client extracts structured data: FastMCP 2.x `.data` attribute first, then falls back to parsing JSON from text content blocks
- **AND** error results raise `RuntimeError` with the tool name and error content
- **AND** a tool reply with `status` `"transient_error"` raises `TransientToolError`, a `ConnectionError` subclass that is not retried by the client, so callers that ignore results stay fail-closed and callers that bound poison retries can tell it from a `RuntimeError` tool error without string matching

#### Scenario: MCP tool surface for connectors
- **WHEN** a connector interacts with Switchboard
- **THEN** it uses three MCP tools: `ingest` (submit ingest.v1 envelope), `connector.heartbeat` (submit heartbeat.v1 envelope), and `backfill.poll` / `backfill.progress` (backfill orchestration)

### Requirement: Safe Resuming
Connectors SHALL be crash-safe and restart-safe via checkpoint-after-acceptance semantics.

#### Scenario: Checkpoint persistence pattern
- **WHEN** a connector processes a batch of events
- **THEN** it persists a resume cursor/checkpoint to the DB via `cursor_store`
- **AND** the checkpoint is advanced only after successful ingest acceptance (or accepted duplicate)

#### Scenario: Checkpoint persistence
- **WHEN** a connector saves a checkpoint
- **THEN** it writes the cursor to the DB (keyed by provider + endpoint identity)
- **AND** on restart, it replays from the last safe checkpoint (replays are harmless due to ingest dedup)

### Requirement: Per-event secondary channel emission
A connector that emits a single source event on more than one channel SHALL satisfy all of the obligations below. Multi-channel emission is permitted when deterministic per-event classification warrants it (e.g. domain-channel archival plus semantic-channel promotion):

- each `(channel, provider)` pair SHALL be a registered canonical pairing;
- each emission SHALL be an independent Switchboard ingest submission, deduplicated by the existing channel-inclusive dedup key (`event:{channel}:{provider}:{endpoint_identity}:{external_event_id}`);
- the connector checkpoint SHALL remain keyed by `(provider, endpoint_identity)` only and SHALL advance once per source event, after all of that event's emissions have been submitted;
- heartbeat, health-state derivation, and transport metrics SHALL remain connector-level (one transport, one health state — not per-channel).

#### Scenario: Dual emission deduplicates independently per channel
- **WHEN** a connector emits one source event on two channels and later replays it
- **THEN** the Switchboard SHALL deduplicate each channel's re-submission against that channel's prior dedup key
- **AND** neither channel SHALL record a duplicate ingestion event

#### Scenario: Secondary-channel failure does not corrupt the checkpoint
- **WHEN** the primary-channel submission succeeds but the secondary-channel submission fails transiently
- **THEN** the connector SHALL NOT advance the checkpoint past that event
- **AND** the eventual replay SHALL re-submit both channels, with the already-accepted channel deduplicated

### Requirement: Rate Limiting and Backpressure
Connectors SHALL implement two independent rate-limiting controls: source API protection and Switchboard ingest protection.

#### Scenario: Source API limit handling
- **WHEN** a source provider returns rate-limit signals (HTTP 429)
- **THEN** the connector honors `Retry-After` when present, uses exponential backoff with jitter, and respects provider quotas

#### Scenario: Switchboard ingest protection
- **WHEN** submitting events to Switchboard
- **THEN** the connector caps concurrent ingest submissions via `CONNECTOR_MAX_INFLIGHT` semaphore (default 8)
- **AND** overload outcomes are surfaced in logs and metrics — no silent drops

### Requirement: Connector Prometheus Metrics
All connectors SHALL export standardized Prometheus metrics via a `ConnectorMetrics` class and expose them on a `/metrics` HTTP endpoint.

#### Scenario: Ingest submission metrics
- **WHEN** a connector submits to Switchboard
- **THEN** `connector_ingest_submissions_total` (Counter, labels: `connector_type`, `endpoint_identity`, `status` = `success`/`error`/`duplicate`) is incremented
- **AND** `connector_ingest_latency_seconds` (Histogram, buckets: 5ms to 10s) records end-to-end submission latency

#### Scenario: Source API call metrics
- **WHEN** a connector calls the source provider API
- **THEN** `connector_source_api_calls_total` (Counter, labels: `connector_type`, `endpoint_identity`, `api_method`, `status`) is incremented

#### Scenario: Checkpoint and error metrics
- **WHEN** checkpoint operations or errors occur
- **THEN** `connector_checkpoint_saves_total` and `connector_errors_total` are incremented
- **AND** `error_type` is semantically extracted from exceptions: `http_error`, `timeout`, `connection_error`, etc.

#### Scenario: Auto-timing context manager
- **WHEN** connector code submits an ingest envelope
- **THEN** it can use `ConnectorMetrics.track_ingest_submission()` context manager which automatically times the operation and records both the counter and histogram

#### Scenario: Health and metrics HTTP server
- **WHEN** a connector is running
- **THEN** it exposes a FastAPI health server on `CONNECTOR_HEALTH_PORT` with `/health` (JSON status) and `/metrics` (Prometheus text format) endpoints

### Requirement: Environment Variables (Base)
All connectors SHALL share a common set of environment variables defining identity, transport, and operational parameters.

#### Scenario: Required base environment variables
- **WHEN** a connector starts
- **THEN** `SWITCHBOARD_MCP_URL` (Switchboard SSE endpoint), `CONNECTOR_PROVIDER` (e.g., `gmail`, `telegram`), and `CONNECTOR_CHANNEL` (e.g., `email`, `telegram`) must be set
- **AND** each connector auto-resolves its `endpoint_identity` at startup (e.g., by calling the provider's "get me" API) rather than requiring it as an env var
- **AND** checkpoint persistence is DB-backed via `cursor_store` (no file path env var needed)

#### Scenario: Optional environment variables
- **WHEN** a connector starts
- **THEN** `CONNECTOR_MAX_INFLIGHT` (default 8), `CONNECTOR_HEALTH_PORT`, `CONNECTOR_POLL_INTERVAL_S`, `CONNECTOR_HEARTBEAT_INTERVAL_S` (default 120), and `CONNECTOR_HEARTBEAT_ENABLED` (default true) are optionally configurable

---

### Requirement: Heartbeat Protocol
All connectors SHALL send periodic heartbeats to the Switchboard for liveness tracking, operational statistics collection, and capability advertisement. Heartbeats SHALL be the sole mechanism for connector self-registration — no manual pre-configuration is needed.

#### Scenario: Heartbeat envelope structure (connector.heartbeat.v1)
- **WHEN** a connector sends a heartbeat
- **THEN** the envelope contains: `schema_version` (`"connector.heartbeat.v1"`), `connector` (identity block), `status` (health block), `counters` (operational metrics), `checkpoint` (optional resume cursor), `capabilities` (optional feature flags), `sent_at` (RFC3339 timestamp)

#### Scenario: Connector identity block
- **WHEN** the `connector` section is populated
- **THEN** it contains: `connector_type` (e.g., `"gmail"`, `"telegram_bot"`, `"telegram_user_client"`), `endpoint_identity` (auto-resolved at startup), `instance_id` (UUID4, stable per process lifetime — a new ID indicates restart), `version` (optional software version)

#### Scenario: Health status block
- **WHEN** the `status` section is populated
- **THEN** `state` is one of `healthy` (normal operation), `degraded` (issues but still ingesting), or `error` (unable to ingest)
- **AND** `error_message` is present when state is `degraded` or `error`
- **AND** `uptime_s` is seconds since process start

#### Scenario: Operational counters block
- **WHEN** the `counters` section is populated
- **THEN** it contains monotonically increasing counters since process start: `messages_ingested`, `messages_failed`, `source_api_calls`, `checkpoint_saves`, `dedupe_accepted`
- **AND** counters are read from the Prometheus registry at heartbeat assembly time

#### Scenario: Checkpoint and capabilities advertisement
- **WHEN** the connector has a resume cursor
- **THEN** `checkpoint` contains: `cursor` (opaque string), `updated_at` (last checkpoint save time)
- **AND** optional `capabilities` dict advertises features (e.g., `{"backfill": true}`)

#### Scenario: Heartbeat interval and bounds
- **WHEN** the heartbeat task runs
- **THEN** it fires every `CONNECTOR_HEARTBEAT_INTERVAL_S` (default 120 seconds)
- **AND** the interval is bounded between 30 seconds (minimum) and 300 seconds (maximum)
- **AND** `CONNECTOR_HEARTBEAT_ENABLED=false` disables the task entirely (development only)

#### Scenario: Non-blocking heartbeat failures
- **WHEN** a heartbeat submission fails
- **THEN** the failure is logged as a warning but never crashes or blocks the ingestion loop

#### Scenario: Self-registration on first heartbeat
- **WHEN** the Switchboard receives a heartbeat from an unknown connector
- **THEN** it auto-creates a `connector_registry` row (no manual pre-configuration needed)

#### Scenario: Instance restart detection and counter deltas
- **WHEN** a heartbeat arrives with a different `instance_id` than the previous one from the same connector
- **THEN** the Switchboard detects a restart; counter deltas are computed against zero (not the previous snapshot)
- **WHEN** the `instance_id` matches
- **THEN** deltas = current - previous

### Requirement: Connector Liveness and Eligibility

The Switchboard SHALL derive connector liveness exclusively from
`last_heartbeat_at` through `derive_liveness` and manage eligibility state
transitions separately from the connector's stored operational health state.
The stored `state` value (`healthy`, `degraded`, or `error`) SHALL remain
source-health evidence and SHALL NOT override heartbeat-derived liveness.

ID: REQ-connector-base-spec-016
Source: Non-Negotiable Rule 7, RFC 0001 with RFC 0003 for connector heartbeats, and the adopted infrastructure-reliability lifecycle contract
Scope: v1-mandatory

#### Scenario: Liveness thresholds
- **WHEN** a connector's liveness is evaluated
- **THEN** `derive_liveness(last_heartbeat_at)` reports `online` when last
  heartbeat age is under 5 minutes, `stale` when it is 5-15 minutes, and
  `offline` when it is over 15 minutes or no heartbeat was ever received
- **AND** a heartbeat more than the permitted future clock-skew tolerance
  ahead of server time is `offline`, never a false-healthy result

#### Scenario: Stored health state does not override liveness
- **WHEN** a connector's heartbeat recency and stored `state` match a row below
- **THEN** its liveness and stored health are presented as specified in that row

| Heartbeat and stored state | Liveness and stored health |
| --- | --- |
| Recent heartbeat with `state = error` | Liveness is `online` and the independent state remains `error`. |
| Stale or offline heartbeat with `state = healthy` | Liveness remains `stale` or `offline` from heartbeat recency, and the stored state does not make it appear live. |

#### Scenario: Eligibility states
- **WHEN** a connector's eligibility is evaluated
- **THEN** it is one of: `active` (heartbeat within liveness TTL), `stale`
  (no heartbeat within TTL), `quarantined` (explicitly flagged), or an
  explicit operator-paused exclusion where supported
- **AND** quarantine and paused operator suppression take precedence over
  ordinary eligibility use but do not manufacture heartbeat liveness

#### Scenario: Eligibility transition auditing
- **WHEN** a connector's eligibility state changes
- **THEN** an audit log entry is written with: connector name, previous state,
  new state, reason, timestamps

#### Scenario: No automatic deregistration
- **WHEN** a connector goes offline
- **THEN** the record persists in `connector_registry` for historical
  visibility — cleanup is operator-only

### Requirement: Statistics Pipeline (OTel/Prometheus)
Connector statistics SHALL be exported via the OTel/Prometheus metrics pipeline. The pre-aggregated SQL rollup tables (`connector_stats_hourly`, `connector_stats_daily`, `connector_fanout_daily`) were dropped by migration sw_025 (butlers-ufzc).

#### Scenario: Volume metrics
- **WHEN** connectors emit OTel metrics
- **THEN** per-connector volume metrics (messages_ingested, messages_failed, source_api_calls, dedupe_accepted) are available in Prometheus for dashboard time-series queries

#### Scenario: Fanout metrics
- **WHEN** connector messages are routed by Switchboard
- **THEN** per-connector per-target-butler fanout metrics are available in Prometheus for dashboard distribution queries

---

### Requirement: Pydantic Response Models

The system SHALL define explicit Pydantic response models for the connector
dashboard API. The wire contract SHALL be owned by the canonical
`/api/ingestion/connectors` routes; frontend display models MAY project that
wire data but SHALL NOT be presented as a second backend response contract.
Liveness fields in connector summaries SHALL be derived from
`last_heartbeat_at`, while stored state retains independent operational-health
meaning.

#### Scenario: ConnectorSummary model
- **WHEN** a connector list response is serialized
- **THEN** each entry includes: `connector_type`, `endpoint_identity`,
  `liveness`, `state`, `error_message`, `version`, `uptime_s`,
  `last_heartbeat_at`, `first_seen_at`, and optional `today` summary
- **AND** `liveness` is the result of `derive_liveness(last_heartbeat_at)`
  rather than a projection of `state`

#### Scenario: Connector detail wire model
- **WHEN** `GET /api/ingestion/connectors/{type}/{identity}` serializes a
  connector detail response
- **THEN** it returns one flat detail record with registry identity/health
  fields, registration metadata, lifetime/today counters, checkpoint fields,
  settings, and the content-blind `auth` and `scopes` blocks
- **AND** `settings` is an optional JSONB dict containing runtime-configurable
  connector settings (e.g. discretion thresholds)
- **AND** no token, refresh credential, or secret is present in the response

#### Scenario: Connector statistics wire model
- **WHEN** `GET /api/ingestion/connectors/{type}/{identity}/stats` serializes
  a statistics response
- **THEN** it returns flat hourly or daily rows with connector identity, bucket,
  ingested/failed/filtered counts, and health counters
- **AND** the response metadata reports whether the durable history query was
  available instead of fabricating a quiet series

### Requirement: Shared Discretion Layer
Connectors that need noise filtering before Switchboard ingestion SHALL use the shared LLM-based filter (`butlers.connectors.discretion`) that evaluates messages in context and decides whether they warrant butler attention (FORWARD) or should be silently discarded (IGNORE).

The discretion layer uses the project's RuntimeAdapter interface via a dedicated `DiscretionDispatcher` (`butlers.core.discretion_dispatcher`), which resolves models from the shared model catalog at the `specialty` complexity tier. This unifies all LLM interaction within the repository under explicit adapter resolution — the same Settings UI and model catalog that manages butler session models also manages discretion models.

ID: REQ-connector-base-spec-007
Source: bu-1wwjrb; [Observed] `src/butlers/connectors/discretion.py` evaluator log sites
Scope: v1-mandatory

#### Scenario: Discretion module location
- **WHEN** a connector integrates the discretion layer
- **THEN** it imports `DiscretionEvaluator` from `butlers.connectors.discretion` (shared module, not connector-specific)
- **AND** it imports `DiscretionDispatcher` from `butlers.core.discretion_dispatcher`
- **AND** it creates a `DiscretionDispatcher(pool=db_pool)` and injects it into each `DiscretionEvaluator`

#### Scenario: Discretion model resolution via catalog
- **WHEN** a discretion evaluation requires an LLM call
- **THEN** the `DiscretionDispatcher` resolves the model from `public.model_catalog` using `complexity_tier='specialty'`
- **AND** the resolved `(runtime_type, model_id, extra_args)` tuple is passed to the appropriate `RuntimeAdapter` via the standard adapter registry
- **AND** the default seed entry is `discretion-qwen3.5-9b` (runtime_type=`opencode`, model_id=`ollama/qwen3.5:9b`) — a local Ollama model accessed via the OpenCode adapter
- **AND** operators can change the discretion model at any time via the Settings UI at `/butlers/settings` without code changes or restarts

#### Scenario: Discretion dispatcher concurrency
- **WHEN** a `DiscretionDispatcher` is instantiated
- **THEN** it maintains its own `asyncio.Semaphore` (default 4 concurrent calls), independent from any butler's spawner semaphore
- **AND** the concurrency limit is configurable per dispatcher instance

#### Scenario: Discretion configuration
- **WHEN** a connector uses the discretion layer
- **THEN** the `DiscretionEvaluator` accepts configuration for: `window_size` (default: 10), `window_seconds` (default: 300), `weight_bypass` (default: 1.0), `weight_fail_open` (default: 0.5), `group_size_bypass_max` (default: `None`, disabled), and `system_prompt`
- **AND** model selection is handled entirely by the model catalog

#### Scenario: Fail-open by default
- **WHEN** the discretion LLM call fails (timeout, connection error, malformed response)
- **THEN** the default behaviour depends on the sender's weight: weight >= `weight_fail_open` threshold → FORWARD (fail-open), weight < threshold → IGNORE (fail-closed)

#### Scenario: Primary personal channel fails open on discretion infra failure
- **WHEN** a primary personal 1:1 messaging channel (e.g. WhatsApp) configures `weight_fail_open` at or below the `unknown` tier weight (0.3) — every sender resolves to at least `unknown`, so every sender fails open
- **THEN** when the discretion LLM cannot render a verdict (e.g. same-tier failover exhaustion, timeout, provider error) the message FORWARDs rather than being silently dropped, so the owner's private-chat messages are not lost while the discretion model is degraded
- **AND** a genuine model-judged IGNORE still drops (fail-open governs only the error path, never the LLM's own verdict)
- **AND** because no sender on that channel is below the threshold, the failover-exhausted suppression ledger row (below) is not produced for it — the message is forwarded, not suppressed

#### Scenario: Per-channel discretion-drop visibility
- **WHEN** a connector records a discretion IGNORE to `connectors.filtered_events`
- **THEN** it increments a low-cardinality `discretion_ignore_total{channel, kind}` Prometheus counter, where `kind` is the `classify_ignore_kind` result (`llm_verdict` for a genuine model-judged noise drop vs a fail-closed default such as `failover_exhausted`)
- **AND** this makes per-channel over-filtering — and specifically the split between genuine noise and fabricated infra drops — observable per channel without re-sampling private payloads or a schema change

### Requirement: Group-Size Discretion Bypass
The discretion layer SHALL support a participant-count-based bypass, independent of sender weight, so that small/family-sized group chats are not subject to LLM content filtering while large/mass-membership groups remain filtered for token-cost control.

The default discretion system prompt instructs the LLM to IGNORE "background conversation... group banter". For a small group (e.g. immediate/extended family, a close-friends chat), that banter is exactly the low-content-but-frequent signal passive interaction sync needs to see for Dunbar tier scoring — filtering it on content grounds silently starves Dunbar scoring for those chats. For a mass group (potentially hundreds of members), the same per-flush LLM call is a real, unbounded token cost that content-based filtering is worth paying to control. Group size is the discriminator between the two cases, not message content.

#### Scenario: Group-size bypass
- **WHEN** `participant_count` is known (non-`None`) and `<= group_size_bypass_max` (a threshold configured at construction; `None` means the bypass is disabled), AND `chat_type` is in the allow-list `{"group", "supergroup"}`
- **THEN** the discretion LLM is skipped entirely and the message always FORWARDs, regardless of sender weight
- **AND** the message is still appended to the context window for future evaluations

#### Scenario: Unknown participant count never bypasses
- **WHEN** `participant_count` is `None` (unknown), even with a `group_size_bypass_max` threshold configured
- **THEN** the group-size bypass does NOT apply and normal weight/LLM evaluation proceeds
- **AND** this is deliberate fail-safe behaviour: a connector that cannot yet resolve a group's real size (e.g. before its participant-count cache is warm, or a WhatsApp history-sync backfill message — see below) must never have every unsized group silently bypass filtering, which would defeat the token-cost control the threshold exists for

#### Scenario: A non-group chat_type never bypasses, regardless of participant_count
- **WHEN** `chat_type` is `"private"` (a 1:1 DM), `"channel"` (a broadcast/newsletter channel), or omitted (`None`) — i.e. not in the `{"group", "supergroup"}` allow-list — even if `participant_count` is within the threshold
- **THEN** the group-size bypass does NOT apply and normal weight/LLM evaluation proceeds
- **AND** this is deliberately an allow-list, not a `!= "private"` deny-list: a DM conventionally reports `participant_count=2` for unrelated Dunbar-eligibility bookkeeping (a DM is always interaction-eligible), and a small niche broadcast channel can genuinely have a low subscriber count while still being one-to-many announcement content, not organic group chatter — both are the same class of mismatch (a small `participant_count` that doesn't mean "small group banter"), and without this guard every DM or small channel would silently skip discretion regardless of sender trust

#### Scenario: WhatsApp group participant count via whatsmeow (RFC 0013 D3)
- **WHEN** the whatsapp-bridge Go process receives a message event where `Info.IsGroup` is true
- **THEN** it resolves the group's live participant count via `whatsmeow.Client.GetGroupInfo`, cached per chat JID for 1 hour on success (`internal/events.GroupInfoCache`) so an active group does not trigger a network round trip to WhatsApp's servers on every message
- **AND** the resolved count is emitted as a top-level `participant_count` field on the `BridgeEvent` (omitted from the JSON payload when 0/unknown, via `omitempty`) — the same top-level field the Python connector's `_extract_wa_participant_count` already anticipated ("future bridge support")
- **AND** the cache lookup never blocks message delivery: whatsmeow dispatches events serially on one goroutine, so a synchronous fetch would stall every subsequent WhatsApp event, not just this group's. A cache miss or expired entry returns the best available value immediately (the stale count if one exists, else 0/unknown) and refreshes in a background goroutine, deduplicated per JID so a burst of messages in one group triggers at most one in-flight fetch
- **AND** a `GetGroupInfo` failure is negative-cached for a short, fixed TTL (independent of the success TTL) so a persistently-broken group (e.g. the bot was removed) doesn't spawn a fetch goroutine on every message, while a real recovery is still picked up promptly rather than staying wedged at "unknown" for the full success TTL
- **AND** DMs, channels, and history-sync backfill messages (a bounded startup replay window, processed before a live client event loop is available) are NOT resolved and pass `participantCount=0` — they fall through to the non-group `chat_type` handling already documented above, not a regression from prior behaviour

#### Scenario: Group-size bypass composes with existing bypasses
- **WHEN** a message qualifies for the channel bypass (`DISCRETION_BYPASS_CHANNELS`) or the weight bypass (`weight >= weight_bypass`)
- **THEN** that bypass takes effect and is reported as the result reason (`"channel-bypass"` or `"weight-bypass"`) — the group-size bypass is evaluated only after those checks, and reports `"group-size-bypass"` when it is the deciding factor

### Requirement: Discretion Failover-Exhausted Suppression Ledger Recording
When a discretion evaluation is forced to the weight-default IGNORE verdict because the `DiscretionDispatcher`'s same-tier model failover exhausted (a degraded, fabricated suppression rather than a model-judged decision), the evaluator SHALL record one durable row to `public.attention_ledger` with `source="discretion"` and `outcome="suppressed"`, so that a message the owner would otherwise have received but was silently dropped by pipeline degradation is observable on the fleet's honesty surface instead of only via an ERROR log and the `discretion_evaluations_total` metric.

This is the single inbound honesty gap the attention ledger records; every other ledger source (`notify`, `insight`) is proactive owner egress. The ledger write MUST be best-effort/fail-open: a ledger failure MUST NOT alter or break the discretion verdict the evaluator returns (mirrors the notify() boundary's fail-open ledger contract).

Recording is scoped by classify-before-flagging: ONLY the failover-exhausted weight-default IGNORE is recorded. A genuine model-evaluated IGNORE verdict, a weight-default FORWARD (fail-open, which still reaches the pipeline), and any other failure class (auth failure, provider unavailable, timeout, unparseable response) MUST NOT be recorded to the ledger — they are legitimate decisions or out-of-scope failures, not this honesty gap.

#### Scenario: Failover-exhausted low-trust IGNORE is recorded
- **WHEN** a sender's weight is below the `weight_fail_open` threshold (fail-closed) and the discretion LLM call raises the dispatcher's `same_tier_failover_exhausted` error
- **THEN** the evaluator returns the weight-default IGNORE verdict
- **AND** one `public.attention_ledger` row is written with `source="discretion"`, `outcome="suppressed"`, `reason="failover_exhausted"`, and metadata including `weight_default=true`, the per-source identity, and the terminal error detail (carrying the tier and attempt count)

#### Scenario: Genuine and out-of-scope outcomes are not recorded
- **WHEN** the discretion LLM returns a model-judged IGNORE verdict, OR a weight-default FORWARD (fail-open) results, OR the failure classifies as anything other than failover exhaustion (auth failure, provider unavailable, timeout, parse error)
- **THEN** no `source="discretion"` attention-ledger row is written

#### Scenario: Ledger write is fail-open
- **WHEN** the `public.attention_ledger` table is unavailable (unmigrated DB), the evaluator has no DB pool, or the INSERT otherwise fails
- **THEN** the discretion verdict returned to the caller is unchanged and the failure is swallowed (logged, not raised)

### Requirement: Identity-Based Discretion Weight
The discretion layer SHALL support sender-relationship weighting that controls bypass and fail behaviour.

#### Scenario: Weight tiers
- **WHEN** a sender's identity is resolved via `public.contact_info → public.contacts → public.entities`
- **THEN** the weight is determined by the entity's roles: `owner` → 1.0, `family` or `close-friends` → 0.9, known contact (any role) → 0.7, unknown sender (no contact match) → 0.3

#### Scenario: Weight bypass
- **WHEN** the sender's weight >= `weight_bypass` threshold (default 1.0)
- **THEN** the discretion LLM is skipped entirely and the message always FORWARDs
- **AND** the message is still appended to the context window for future evaluations

#### Scenario: Weight fail behaviour
- **WHEN** the sender's weight >= `weight_fail_open` threshold (default 0.5)
- **THEN** LLM errors default to FORWARD (fail-open)
- **WHEN** the sender's weight < `weight_fail_open` threshold
- **THEN** LLM errors default to IGNORE (fail-closed)

#### Scenario: ContactWeightResolver
- **WHEN** a connector has database access
- **THEN** it uses `ContactWeightResolver(db_pool)` to resolve sender identity to a weight
- **AND** results are cached in-memory with a configurable TTL (default 5 minutes)
- **AND** DB errors return the `unknown` tier weight (fail-safe)
- **AND** for a WhatsApp sender with no direct handle match, the resolver cross-references the E.164 phone extracted from the individual JID against a `has-phone` fact — so a contact known only by phone (e.g. a Google Contacts import, with no `has-handle=<JID>` triple) still resolves to its true weight rather than `unknown`; a group or non-phone JID yields no phone candidate and no cross-reference query

#### Scenario: Voice connectors without identity
- **WHEN** a connector has no sender identity (e.g. live-listener with ambient audio)
- **THEN** all messages use weight=1.0 (owner-equivalent, preserving fail-open behaviour)

### Requirement: Authentication and Token Management
Connector authentication with the Switchboard SHALL use bearer tokens with scope enforcement.

#### Scenario: [TARGET-STATE] Token scope enforcement
- **WHEN** a connector authenticates with `SWITCHBOARD_API_TOKEN`
- **THEN** the token scope must match the connector's source identity

#### Scenario: [TARGET-STATE] Token security requirements
- **WHEN** connector tokens are managed
- **THEN** tokens are stored in secret managers, rotated every 90 days (production) or 7 days (development), and revoked immediately if compromised

### Requirement: [TARGET-STATE] Horizontal Scaling Patterns
The architecture SHALL support scaling connectors beyond single-instance deployment.

#### Scenario: Lease-based coordination (HA)
- **WHEN** active-standby HA is needed
- **THEN** a lease-based coordination pattern provides exactly-one-active semantics with automatic failover

#### Scenario: Partition-based scaling
- **WHEN** high-throughput parallel ingestion is needed
- **THEN** source-native partitioning (e.g., Gmail label sharding, Telegram chat ID ranges) allows multiple instances to process non-overlapping subsets

#### Scenario: Checkpoint storage backends
- **WHEN** scaling beyond single-instance DB-backed checkpoints
- **THEN** supported backends include: PostgreSQL via `cursor_store` (v1 default), Redis, etcd, with CAS-based conflict resolution

### Requirement: Persisted operational role on connector_registry

`connector_registry` SHALL record each row's operational role explicitly, in a
column, rather than leaving it to be inferred by readers.

The role SHALL be one of:

- `runtime_instance` — an executable connector process. The only role that
  carries runtime-health authority.
- `checkpoint` — persisted cursor state for one stream of a parent runtime
  instance. It has no process, therefore no liveness and no health.
- `unknown` — the role has not been established.

A `checkpoint` row SHALL additionally record `parent_endpoint_identity`: the
`endpoint_identity` of the runtime instance it belongs to, within the same
`connector_type`.

#### Scenario: Role column present and constrained

- **WHEN** `connector_registry` is at the most recent migration head
- **THEN** the table SHALL include `operational_role`, `NOT NULL`, defaulting to
  `unknown`
- **AND** the table SHALL include a nullable `parent_endpoint_identity`
- **AND** a value outside `runtime_instance | checkpoint | unknown` SHALL be
  rejected by a CHECK constraint
- **AND** every existing column SHALL be unchanged in type, default, and
  constraint

#### Scenario: A new row is unclassified, not live

- **WHEN** a row is inserted without an explicit `operational_role`
- **THEN** its role SHALL be `unknown`
- **AND** it SHALL NOT be counted as a runtime instance by any read path

### Requirement: Producers write their own operational role

The role SHALL be written from the provenance of the write — which producer
created or claimed the row — and SHALL NOT be derived from the content or shape
of the opaque `endpoint_identity` string.

#### Scenario: A heartbeat claims the row

- **WHEN** the `connector.heartbeat` tool persists a heartbeat for
  `(connector_type, endpoint_identity)`
- **THEN** that row's `operational_role` SHALL be set to `runtime_instance`,
  whether the row is newly registered or already existed

#### Scenario: A checkpoint save declares what kind of row it is creating

`save_cursor` SHALL require its caller to declare the cursor's ownership; the
declaration has no default, so a connector cannot create a row without saying
which kind it is.

- **WHEN** `save_cursor` inserts a row that did not exist, and the caller names
  a `parent_endpoint_identity`
- **THEN** that row's `operational_role` SHALL be `checkpoint`
- **AND** its `parent_endpoint_identity` SHALL be that identity

- **WHEN** `save_cursor` inserts a row that did not exist, and the caller
  declares that the cursor key IS the connector's own runtime identity
- **THEN** that row's `operational_role` SHALL be `unknown` — unclaimed until a
  heartbeat proves a process owns it
- **AND** it SHALL NOT be `checkpoint`, because it is not storage state
  belonging to a parent

- **AND** `save_cursor` SHALL NOT write `runtime_instance` in either case:
  persisting a cursor is not evidence that a process is running

A row created by `save_cursor` therefore SHALL NOT be a `checkpoint` with a NULL
`parent_endpoint_identity`. A NULL parent on a `checkpoint` row means the row is a
legacy orphan, and never that its writer omitted a value.

#### Scenario: A checkpoint save never demotes a runtime instance

- **WHEN** `save_cursor` writes to a row that already exists
- **THEN** the row's `operational_role` SHALL be left unchanged
- **AND** a previously recorded `parent_endpoint_identity` SHALL NOT be cleared

Most connectors checkpoint under the same identity they heartbeat with. Were the
conflict branch to re-stamp the role, a live connector would demote itself out of
the fleet roster on its next cursor save. Role ownership is therefore one-way: a
heartbeat promotes, and nothing demotes.

#### Scenario: A connector with multi-dimensional cursor keys names its parent

- **WHEN** a connector persists cursors under a key that carries dimensions
  beyond its heartbeat identity — for example one cursor per account and per
  resource
- **THEN** it SHALL pass its canonical heartbeat identity as the cursor's
  `parent_endpoint_identity`

#### Scenario: A heartbeat written by SQL claims the role like any other

- **WHEN** a connector keeps a registry row's `last_heartbeat_at` current by
  writing the column directly rather than through the `connector.heartbeat` tool
- **THEN** that write SHALL also set `operational_role` to `runtime_instance`

Writing a heartbeat is what claims a row, regardless of which code path writes
it. A producer that refreshes liveness but leaves the role alone strands its own
identities in whatever state something else happened to create them in.

### Requirement: Backfill classifies existing rows from persisted evidence

The migration that introduces the role SHALL classify pre-existing rows from
evidence already stored on them, deterministically and idempotently.

#### Scenario: Evidence of a process means runtime instance

- **WHEN** an existing row carries a process identity or any heartbeat
  timestamp
- **THEN** the backfill SHALL classify it `runtime_instance`

Both facts can only be written by the heartbeat producer.

#### Scenario: A cursor with no process is storage

- **WHEN** an existing row has no process identity, no heartbeat, and a
  persisted cursor
- **THEN** the backfill SHALL classify it `checkpoint`

#### Scenario: No evidence stays unknown

- **WHEN** an existing row has no process identity, no heartbeat, and no cursor
- **THEN** it SHALL remain `unknown`
- **AND** the backfill SHALL NOT guess a role for it

#### Scenario: Parent attachment reads the registry's own runtime rows

- **WHEN** the backfill attaches a checkpoint to a parent
- **THEN** it SHALL select the longest `runtime_instance` identity of the same
  `connector_type` that the checkpoint's identity extends by a `:`-delimited
  suffix
- **AND** a checkpoint with no such runtime instance SHALL be left with a NULL
  parent rather than attached to an approximate one

This is connector-agnostic: it matches against identities the registry already
holds instead of pattern-matching one connector's key shape.

### Requirement: Canonical Connector Settings API

Runtime-configurable connector settings SHALL be stored in
`connector_registry.settings` (JSONB) and managed through
`PATCH /api/ingestion/connectors/{connector_type}/{endpoint_identity}/settings`.

#### Scenario: Settings storage

- **WHEN** a connector has runtime-configurable settings
- **THEN** they are stored in the `settings` JSONB column of
  `connector_registry`
- **AND** NULL means no settings overrides; non-NULL holds a JSON object
- **AND** settings are shallow-merged on update (top-level keys replaced, not
  deep-merged)

#### Scenario: Settings update API

- **WHEN** a PATCH request is sent to
  `/api/ingestion/connectors/{connector_type}/{endpoint_identity}/settings`
- **THEN** the body `{"settings": {...}}` is shallow-merged into the existing
  settings
- **AND** the updated `ConnectorDetailEntry` is returned
- **AND** each setting takes effect at its documented connector reload boundary
- **AND** `flush_interval_s` takes effect on the next flush scanner cycle
  without a connector restart

#### Scenario: Discretion settings schema

- **WHEN** a connector uses the shared discretion layer
- **THEN** its `settings.discretion` object may contain: `weight_bypass` (float,
  default 1.0), `weight_fail_open` (float, default 0.5)
- **AND** these thresholds are editable from the connector detail page in the
  dashboard

### Requirement: Available connector discovery catalog

`GET /api/ingestion/connectors/available` SHALL return the connector types the
framework can deploy independently of `connector_registry` rows.  Each profile
is a deployability descriptor, not an orchestration-capability advertisement.

#### Scenario: Profile has the exact discovery shape

- **WHEN** a client successfully requests
  `GET /api/ingestion/connectors/available`
- **THEN** every item in the response `data` array SHALL contain exactly
  `connector_type`, `channel`, `provider`, and `display_name`
- **AND** every item SHALL contain no additional fields
- **AND** the response model and dashboard API type SHALL represent that same
  four-field shape

#### Scenario: Catalog does not depend on deployed instances

- **WHEN** no connector instance is registered in `connector_registry`
- **THEN** `GET /api/ingestion/connectors/available` SHALL still return the
  framework's deployable connector catalog
- **AND** the request SHALL not require a connector-registry database read

#### Scenario: Backfill orchestration remains an internal protocol

- **WHEN** a connector participates in backfill orchestration
- **THEN** it SHALL use the Switchboard-owned `backfill.poll` and
  `backfill.progress` MCP tools defined by the connector protocol
- **AND** the available-connector discovery response SHALL not advertise
  backfill support or infer backfill behavior for any connector type

### Requirement: Bearer material never persists

Connectors and the Switchboard ingest boundary SHALL withhold bearer material (one-time codes,
password-reset links, magic links, and Telegram login codes) from every persisted payload. Only the
fact that an auth artifact arrived SHALL be kept, as a typed placeholder recording the artifact kind,
the provider domain, and the observation time.

FilteredEventBuffer.record SHALL also apply the shared detector to subject_or_preview before appending it for persistence, deriving provider domain and service-sender aggressive behavior from its existing source metadata. Detector failure SHALL withhold that preview without changing the drop decision or retaining its original text.

The preview seam SHALL treat provider and sender-domain labels as untrusted hints. It SHALL validate every emitted placeholder label, including historical unsafe placeholders, and use a fixed connector fallback or unknown rather than reflect URLs, paths, code-bearing numeric labels or a detected link secret. Genuine safe provider domains SHALL remain visible. This preview-only label policy SHALL NOT rewrite the shared detector's other callers or alter source metadata and replay payloads.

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

#### Scenario: Connectors scrub before submit
- **WHEN** a connector builds an `ingest.v1` envelope
- **THEN** it SHOULD withhold bearer material from `payload.raw` and `payload.normalized_text` and set `control.bearer_scrubbed` to `true` when it did so
- **AND** the Switchboard SHALL scrub again at ingest, so a connector that omits scrubbing does not cause persistence

#### Scenario: Dropped Gmail subject is scrubbed at the shared record seam
- **WHEN** a blocked Gmail subject contains an auth code and is recorded for the filtered-event buffer
- **THEN** the actual persisted subject_or_preview SHALL contain the typed provider-domain placeholder and SHALL NOT contain the code
- **AND** the filtered row's metadata, status, reason and existing payload tier SHALL remain intact

#### Scenario: Telegram service sender preview receives aggressive scrubbing
- **WHEN** a preview from actual numeric-string sender 777000 contains a 4–8-digit login code without auth wording
- **THEN** the shared record seam SHALL apply the detector's service-sender aggressive mode before persistence
- **AND** the typed placeholder SHALL persist and the original code SHALL be absent

#### Scenario: Central preview scrubbing preserves benign text and idempotence
- **WHEN** an ordinary non-service preview contains benign numbers/dates, is null, or is already scrubbed
- **THEN** the current detector's benign-number/date and placeholder rules SHALL remain in force and null SHALL remain null
- **AND** a planted benign row SHALL still persist, so an empty query cannot satisfy the privacy assertion

#### Scenario: Central preview detector failure withholds only the preview
- **WHEN** source hint extraction or the detector raises while preparing subject_or_preview
- **THEN** the record seam SHALL withhold the preview and SHALL NOT enqueue, persist or log its original text
- **AND** the metadata row and unchanged filter decision SHALL remain available

#### Scenario: Untrusted labels cannot reintroduce withheld bearer material
- **WHEN** current or legacy source/provider or sender hints contain a code-bearing path or DNS label, a URL with a bearer token, or a detected link secret, or an old placeholder already contains such an unsafe label
- **THEN** the current record seam and historical preview command SHALL persist a typed placeholder with a fixed safe fallback label and SHALL NOT retain the code or token in that preview
- **AND** genuine safe domains, nonstring-hint fallback, benign text, metadata and payloads SHALL retain their defined behavior
- **AND** detector failure SHALL withhold the preview without logging the raw hint, preview or error message

#### Scenario: One-shot historical preview scrub is bounded and honestly reported
- **WHEN** the separately released one-shot maintenance command processes a fixed historical cutoff
- **THEN** it SHALL reuse the shared preview detector, update only subject_or_preview in locked keyset batches, preserve other columns and report content-free complete/incomplete counts
- **AND** a complete rerun SHALL change zero rows; rollback/restart/unknown acknowledgements SHALL not skip a row or fabricate completion
- **AND** source-only implementation SHALL NOT imply live execution or reversal of already redacted bearer material

### Requirement: Auth-state columns on connector_registry

The `public.connector_registry` table SHALL include four additive columns to
expose auth and scope state. All columns are nullable; no data backfill is
required.

#### Scenario: Additive columns present

- **WHEN** the `public.connector_registry` schema is the most recent
  migration head
- **THEN** the table SHALL include the columns:
  - `observed_scopes TEXT[] NULL`
  - `observed_scopes_fetched_at TIMESTAMPTZ NULL`
  - `required_scopes_version SMALLINT NULL`
  - `auth_status VARCHAR(32) NULL`
- **AND** existing columns SHALL be unchanged in type, default, or
  constraint
- **AND** existing inserts, queries, and rollups SHALL continue to function
  without modification

#### Scenario: NULL values are well-defined

- **WHEN** any of the four columns is NULL
- **THEN** the meaning SHALL be as specified in
  `connector-oauth-scope-surface/spec` (§Observed-scope storage on
  connector_registry §Scenario: NULL semantics on read)
- **AND** dashboard surfaces SHALL NOT treat NULL as a database error — NULL
  is the documented absence-of-observation state

### Requirement: ConnectorDetailEntry Pydantic auth and scopes blocks

The flat `ConnectorDetailEntry` Pydantic response model SHALL be extended
additively to include an `auth` block and a `scopes` block, populated per
`connector-oauth-scope-surface/spec` §Dashboard API response shape. The model
is defined by `connector-base-spec`.

#### Scenario: ConnectorDetailEntry includes auth block

- **WHEN** `GET /api/ingestion/connectors/{type}/{identity}` returns a
  `ConnectorDetailEntry` payload
- **THEN** the payload SHALL include an `auth` field whose shape conforms to
  `connector-oauth-scope-surface/spec` §Dashboard API response shape
- **AND** the `auth.status` field SHALL be a non-null enum value drawn from
  `{ok, degraded, needs_reauth, unsupported, unconfigured}`
- **AND** the API SHALL apply the documented
  `expired | rotation-needed` → `needs_reauth` normalization before the
  typed recovery resolver consumes the response
- **AND** `auth.recovery_reason` SHALL preserve `expired` or
  `rotation-needed` when normalization occurred, and otherwise be null

#### Scenario: ConnectorDetailEntry includes scopes block

- **WHEN** the same endpoint returns a `ConnectorDetailEntry` payload
- **THEN** the payload SHALL include a `scopes` array
- **AND** for connectors with `auth.status = unsupported`, the array SHALL
  be the empty list `[]`
- **AND** for OAuth-bound connectors, the array entries SHALL conform to
  the per-scope shape in `connector-oauth-scope-surface/spec`

#### Scenario: Backward compatibility for ConnectorSummary

- **WHEN** a `ConnectorSummary` list entry (per
  `connector-base-spec/spec.md:431-443`) is serialized
- **THEN** the model SHALL NOT be extended with the `auth` or `scopes`
  blocks (those are detail-only to keep list-page payloads small)
- **AND** the list endpoint MAY include a single `auth_status` enum field on
  each summary entry for the connector-attention strip; despite the legacy
  field name, this public value SHALL use
  `{ok, degraded, needs_reauth, unsupported, unconfigured}` and SHALL apply
  the same stored-cause normalization as `ConnectorDetailEntry.auth.status`
- **AND** full scope state is reserved for the detail endpoint

### Requirement: OAuth connector observation responsibility

OAuth-bound connectors SHALL maintain `observed_scopes` and `observed_scopes_fetched_at` on their `connector_registry` row per the re-introspection cadence defined in `connector-oauth-scope-surface/spec` §Re-introspection cadence and triggers. The applicability matrix in `connector-oauth-scope-surface/spec` determines which connectors are OAuth-bound. This is an additive responsibility; it does not modify the existing heartbeat protocol.

#### Scenario: OAuth connector updates observed scopes

- **WHEN** an OAuth-bound connector successfully refreshes its access token
  OR completes a fallback-cadence introspection
- **THEN** the connector SHALL update its row's `observed_scopes` and
  `observed_scopes_fetched_at` per the contract in
  `connector-oauth-scope-surface/spec`
- **AND** the connector SHALL recompute and persist `auth_status` per the
  parent spec's §Auth status computation requirement

#### Scenario: Non-OAuth connectors do not observe scopes

- **WHEN** a non-OAuth connector (Telegram bot, OwnTracks, etc.) starts
- **THEN** it SHALL NOT attempt to populate `observed_scopes` (the column
  remains NULL)
- **AND** the dashboard API SHALL compute `auth_status = unsupported` for
  the row based on the per-connector applicability matrix in
  `connector-oauth-scope-surface/spec`

### Requirement: Transcription Outcome Payload Field

The `ingest.v1` envelope's `payload` SHALL support an optional `transcription` object that a
transcription-capable connector populates to record the outcome of its own speech-to-text attempt.
This field is independent of, and never derived from, a provider's own raw payload — it exists only
for outcome metadata the provider itself does not report. This requirement is additive: the existing
`ingest.v1 Envelope Schema` requirement and its scenarios (including `payload.raw`, `payload.
normalized_text`, and `payload.attachments`) are unchanged, and `payload.transcription` is absent for
every message no connector-side transcription attempt was made against. Switchboard validates the
field (`IngestTranscriptionV1`) and stores it with the accepted message's payload so the responding
session can see why a voice message carries no transcript. It is outcome metadata, never
authorization (RFC 0038 D18).

ID: REQ-connector-base-spec-012
Source: bu-r0dsz; [Observed] `roster/switchboard/tools/contracts.py` `IngestTranscriptionV1`
Scope: v1-mandatory

#### Scenario: Field absent by default

- **WHEN** an `ingest.v1` envelope is constructed for a message no connector-side transcription
  attempt was evaluated against
- **THEN** `payload.transcription` is absent (or `None`), and existing consumers reading only
  `payload.raw`, `payload.normalized_text`, and `payload.attachments` are unaffected

#### Scenario: Field populated for an evaluated transcription attempt

- **WHEN** a connector evaluates a message for its own transcription capability (for example, the
  `telegram-voice-transcription` capability evaluating a Telegram `voice` message)
- **THEN** `payload.transcription` is populated with `source_media` (a string naming the media kind,
  e.g. `"voice"`), `status` (a connector-defined outcome string), `confidence` (float in `[0, 1]` or
  `null`), `language` (BCP-47 string or `null`), and `stt_backend` (string or `null`)

#### Scenario: Field never carries audio bytes

- **WHEN** `payload.transcription` is populated
- **THEN** it contains only text/numeric/string outcome metadata — never raw or encoded audio bytes,
  and never a reference (storage or otherwise) to the original audio

### Requirement: Evidence Before Acknowledgement

A connector SHALL commit a durable, connector-owned evidence row for an event before it
acknowledges that event, advances its checkpoint or cursor, or submits it to Switchboard.
`switchboard.message_inbox` is a routing buffer, never an evidence surface: no connector
SHALL rely on it as the verbatim copy of what arrived. A source with no evidence table of its
own SHALL write `connectors.evidence_journal`; a source with a dedicated evidence table
(`connectors.owntracks_points`, the Spotify and Steam tables) keeps that table as its surface.
A row in `connectors.evidence_journal` SHALL hold no more than the envelope's
`message_inbox.raw_payload` would hold at the envelope's ingestion tier, after bearer
scrubbing. That ceiling applies to the generic journal only: a dedicated evidence table keeps
its own documented retention (for OwnTracks, `connectors.owntracks_points.raw_payload` and the
Chronicler location-retention contract in `docs/connectors/owntracks.md`). A tier-3 or
policy-blocked event that is never submitted SHALL write no row, and the filtered row it
leaves SHALL NOT be replayable as evidence. An explicit owner replay bypasses filter
re-evaluation (the Replay Queue Drain Loop requirement): the policy gate applies to first
delivery only, and evidence validation applies to both. Before a replay submits, the stored
envelope SHALL be verified: it SHALL carry its original idempotency key, and evidence for it
SHALL already exist or be rebuildable from the item's own dedicated table. A replay SHALL NOT
create a broader copy of a row that a dedicated table already holds. The one exception: OwnTracks
transition and waypoint replay MAY commit the stored envelope to the generic journal
idempotently before it submits, at the envelope's own tier, because a legacy row parked before
evidence-first has no other evidence; every other replay writes none. Anything that fails the
check is not replayable: it sends nothing and writes no evidence.

ID: REQ-connector-base-spec-015
Source: owner decision run24-inbox-not-archive (bu-uhbhzq.4, 2026-11-22); RFC 0014 D2; REQ-connector-owntracks-001
Scope: v1-mandatory

#### Scenario: A failed evidence write acknowledges nothing

- **WHEN** the evidence write for an event fails
- **THEN** the connector SHALL NOT submit the event, advance its checkpoint or cursor, or acknowledge it to the provider
- **AND** the event SHALL be held and retried; it SHALL NOT be parked, counted as skipped, or charged against a retry budget, because the park path is for submit failures only
- **AND** a connector with no database pool SHALL refuse to start rather than acknowledge without evidence

#### Scenario: A failed submit keeps the evidence

- **WHEN** the evidence row is committed and the Switchboard submit then fails
- **THEN** the evidence row SHALL remain
- **AND** the existing park and replay path SHALL deliver the event, with no second replay queue

#### Scenario: Every Spotify envelope takes one submit path

- **WHEN** the Spotify connector first sends a closed session, spoken start, context start, listening digest or gap-fill digest
- **THEN** it SHALL pass the ingestion-policy gate, write that envelope's evidence, and only then submit
- **AND** a failed write, or a failed submit whose park is not durable, SHALL retain the item for the next poll
- **AND** when the retained items reach a fixed cap the connector SHALL stop consuming new one-shot events (pause its playback poll), report health `degraded` with reason `held_backpressure`, and keep retrying; it SHALL NOT evict a retained item
- **AND** an event the source shows only while polling is paused is a source limit, not an event the connector consumed and skipped
- **AND** once a digest is delivered its batch is fixed: its track-play rows SHALL be written in one transaction, a failed write SHALL retry only that transaction on the next poll (no resend), and the cursor SHALL advance when it commits; tracks that arrive meanwhile SHALL go into a later digest that excludes the delivered batch
- **AND** that pending batch is held in memory, so a connector restart between delivery and the row commit can send the batch's digest once more (Switchboard deduplicates by idempotency key where the batch is rebuilt unchanged)
- **AND** a policy-denied gap-fill digest SHALL write no track-play rows and no evidence, and the recently-played cursor SHALL still advance past its tracks; only the content-minimized filtered preview remains
- **AND** a pending row write that keeps failing SHALL be logged at error with the failure class only, and its age SHALL be reported by `connector_spotify_held_oldest_age_seconds`

#### Scenario: A replay verifies evidence and never re-runs policy

- **WHEN** an owner replays a parked Spotify, Google Health or OwnTracks item
- **THEN** the connector SHALL NOT re-evaluate policy, and SHALL submit only after confirming the item's committed evidence (a dedicated row or a journal row, found by idempotency key; a replay writes none, except the OwnTracks transition/waypoint scenario below)
- **AND** a preview with no original idempotency key, or an OwnTracks location whose `owntracks_points` row is missing, SHALL be refused with nothing sent

#### Scenario: A legacy OwnTracks transition or waypoint replay journals its stored envelope

- **WHEN** an owner replays an OwnTracks transition or waypoint row parked before evidence-first, which has no journal row
- **THEN** the connector MAY commit the stored envelope to `connectors.evidence_journal` idempotently, at the envelope's own tier, before it submits
- **AND** the write SHALL be a no-op when the row exists and SHALL NOT widen the envelope; a location replay and every other connector's replay write nothing

#### Scenario: Duplicates collapse and revisions append

- **WHEN** the same `(source, endpoint_identity, provider_id, provider_revision)` is delivered again
- **THEN** exactly one journal row SHALL exist for it
- **AND** a new `provider_revision` SHALL append a second row

#### Scenario: The journal is append-only

- **WHEN** a statement updates, deletes or truncates `connectors.evidence_journal`
- **THEN** the database SHALL refuse it until a per-source retention contract provides a sanctioned deleter
