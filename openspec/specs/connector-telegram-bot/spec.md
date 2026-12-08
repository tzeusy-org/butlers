# Telegram Bot Connector

## Purpose
The Telegram Bot connector is the butler ecosystem's primary user-facing chat interface. It receives Telegram updates from a bot account, normalizes them into `ingest.v1` envelopes for Switchboard ingestion, and provides the bidirectional channel through which butlers communicate with the user. The bot account is the "face" of the butler system on Telegram — users message the bot, and butlers reply through the Messenger butler's channel tools. This connector handles the inbound half of that loop.

## Requirements

### Requirement: Telegram Bot Identity and Role
The Telegram bot connector SHALL bridge a Telegram bot account into the butler ecosystem as the primary interactive chat channel.

#### Scenario: Bot as user-facing interface
- **WHEN** the Telegram bot connector runs
- **THEN** it ingests messages sent TO the butler's Telegram bot (user → bot direction)
- **AND** the same bot token is used by the Messenger butler's `telegram_send_message` and `telegram_reply_to_message` tools for outbound delivery (bot → user direction)
- **AND** the connector owns the inbound half; the Messenger butler owns the outbound half

#### Scenario: Connector identity
- **WHEN** the Telegram bot connector starts
- **THEN** `source.channel="telegram_bot"`, `source.provider="telegram"`, and `source.endpoint_identity` identifies the receiving bot (e.g., bot username or configured bot ID)

### Requirement: Update Retrieval Modes
The connector SHALL support two modes: polling for development and webhook for production.

#### Scenario: Polling mode (development)
- **WHEN** no webhook URL is configured
- **THEN** the connector calls Telegram `getUpdates` in a loop at `CONNECTOR_POLL_INTERVAL_S` (default 1.0 second for Telegram)
- **AND** checkpoint (`last_update_id`) is loaded from and persisted to the DB via `cursor_store`
- **AND** no public URL or HTTPS is required

#### Scenario: Webhook mode (production)
- **WHEN** `CONNECTOR_WEBHOOK_URL` is configured (e.g., `https://<public-domain>/<telegram-webhook-path>`)
- **THEN** the connector calls Telegram `setWebhook` on startup with the configured URL
- **AND** the daemon must be reachable on that public HTTPS URL
- **AND** incoming webhook updates are processed individually via `process_webhook_update()`

### Requirement: ingest.v1 Field Mapping
Each Telegram update SHALL be normalized to the canonical `ingest.v1` envelope.

#### Scenario: Field mapping
- **WHEN** a Telegram update is normalized
- **THEN** the mapping is:
  - `source.channel` = `"telegram_bot"`
  - `source.provider` = `"telegram"`
  - `source.endpoint_identity` = receiving bot identity
  - `event.external_event_id` = Telegram `update_id`
  - `event.external_conversation_id` = `telegram:<chat_id>`, suffixed `:topic:<message_thread_id>` only when Telegram marks the message `is_topic_message`
  - `event.reply_target_ref` = `<chat_id>:<message_id>` (bare `<chat_id>` when the message ID is absent)
  - `event.observed_at` = connector-observed timestamp (RFC3339)
  - `sender.identity` = `message.from.id` (Telegram sender user ID)
  - `payload.raw` = full Telegram update JSON
  - `payload.normalized_text` = extracted text (see tiered extraction)
  - `control.idempotency_key` = `"tg:<chat_id>:<message_id>"` (canonical across the bot and user-client connectors so the same Telegram message dedupes identically; falls back to `"telegram:<endpoint_identity>:<update_id>"` only when chat_id or message_id is unavailable)
  - `control.policy_tier` = `"interactive"` (bot messages are direct user-to-bot interactions)
- **AND** the envelope SHALL NOT carry `event.external_thread_id`

#### Scenario: Conversation identity and reply targets remain distinct
- **WHEN** two Telegram updates carry different messages from the same chat, or from the same forum topic
- **THEN** both envelopes SHALL have the same `event.external_conversation_id`
- **AND** each envelope SHALL have a distinct `event.reply_target_ref`
- **AND** a message in a reply thread that Telegram does not mark `is_topic_message` SHALL keep its chat's conversation identity
- **AND** a `telegram_bot` envelope missing either field SHALL be rejected at the `ingest.v1` boundary

### Requirement: Tiered Text Extraction
The connector SHALL extract human-readable text from Telegram messages using a four-tier fallback strategy.

ID: REQ-connector-telegram-bot-005
Source: bu-r0dsz; [Observed] `src/butlers/connectors/telegram_bot.py` `_extract_normalized_text`
Scope: v1-mandatory

#### Scenario: Tier 1 — text field
- **WHEN** a Telegram message has a `text` field
- **THEN** it is used as `payload.normalized_text`

#### Scenario: Tier 2 — caption field
- **WHEN** a message has no `text` but has a `caption` (media with caption)
- **THEN** the caption is used as `payload.normalized_text`

#### Scenario: Tier 3 — media type descriptor
- **WHEN** a message has neither text nor caption but contains media
- **THEN** a synthesized descriptor is generated from `_MEDIA_TYPE_LABELS`:
  - `[Photo]`, `[Video]`, `[Document]`, `[Audio]`, `[GIF]`, `[Location]`, `[Dice]`
  - `[Voice message]`, `[Video message]`
  - `[Sticker: <emoji>]` (includes the sticker's emoji)
  - `[Contact: <name>]` (includes the contact's display name)
  - `[Poll: <question>]` (includes the poll question text)

#### Scenario: Tier 3 supersession — voice-note transcription
- **WHEN** a message's only extractable content is a `voice` field, and the
  `telegram-voice-transcription` capability's eligibility gate, media bounds, and STT call all
  succeed with acceptable confidence for that note
- **THEN** the transcript text supersedes the `[Voice message]` descriptor as `payload.normalized_text`
  (per that capability's Successful Transcript requirement)
- **AND** every other case — an ineligible or forwarded note, a disabled feature, an oversize or overlong note,
  a download/transcode/STT failure, or an empty/low-confidence result — leaves this Tier 3 scenario's
  `[Voice message]` descriptor exactly as specified above, unconditional and unchanged

#### Scenario: Tier 4 — service messages (skipped)
- **WHEN** a message has no extractable content (service messages, non-message updates)
- **THEN** the update is silently skipped — no ingest submission

### Requirement: Update Type Handling
The connector SHALL process a defined subset of Telegram update types. A
`callback_query` SHALL be handled only when a requirement assigns its
`callback_data` prefix a handler: `cgi:` (the gap-interview scenario below,
routed to the chronicler gap-interview resolve path), `rch1:` (Owner Reach
Command), and `od1:` and `apr1:` (Approval Callback Ingestion). Every
`callback_query` whose data no handler recognizes SHALL be acknowledged and
dropped.

ID: REQ-connector-telegram-bot-006
Source: RFC-0021,RFC-0023; RFC 0038 S6; bu-jv1moa.2 S1; bu-dhloi1.13
Scope: v1-mandatory

#### Scenario: Processed update types
- **WHEN** a Telegram update arrives
- **THEN** the connector processes: `message`, `edited_message`, `channel_post`,
  and `callback_query` whose `callback_data` prefix a requirement assigns a
  handler (`cgi:`, `rch1:`, `od1:`, `apr1:`)

#### Scenario: Skipped update types
- **WHEN** a non-message update arrives (`callback_query`, `inline_query`, `chosen_inline_result`, etc.)
- **THEN** it is silently skipped — no ingest submission — UNLESS it is a
  `callback_query` whose `callback_data` prefix a requirement assigns a
  handler: `cgi:` per the gap-interview scenario, `rch1:` per Owner Reach
  Command, and `od1:` and `apr1:` per Approval Callback Ingestion

#### Scenario: Unrecognized callback queries are acknowledged and dropped
- **WHEN** a `callback_query` arrives whose data no callback handler recognizes
- **THEN** the callback is answered with an empty acknowledgement (no error
  toast loop) and no further processing occurs

#### Scenario: Gap-interview one-tap callback routed
- **WHEN** a `callback_query` arrives whose `callback_data` begins with the
  `cgi:` prefix (`cgi:<interview_id>:<answer>`)
- **THEN** the connector SHALL route it to the chronicler gap-interview resolve
  path (`POST /api/chronicler/gap-interview/resolve`) instead of dropping it,
  and SHALL acknowledge the tap via `answerCallbackQuery` with an owner-facing
  toast
- **AND** this routing SHALL be strictly additive — any `callback_query` whose
  `callback_data` does not carry the `cgi:` prefix retains its existing drop
  behavior
- **AND** when the internal API URL is unconfigured or unreachable, the tap
  SHALL still be acknowledged with a graceful toast rather than left with a
  loading spinner

### Requirement: Owner Reach Command
The connector SHALL answer an exact `/reach` from the primary owner in a private chat with the revocable break-through clauses, and SHALL let the owner revoke but never create or grant a clause. `/reach add <matcher>` SHALL only record a pending proposal; confirmation happens on the dashboard.

#### Scenario: Owner /reach lists and revokes break-through clauses
- **WHEN** a message whose text is exactly `/reach` arrives in a private chat
  (`chat.id` equals `from.id`) from the primary owner
- **THEN** the connector SHALL answer deterministically, without ingesting the
  message or invoking a model, with the unrevoked break-through clauses and one
  inline button per clause whose `callback_data` is a signed `rch1:` token
  bound to the chat
- **AND** a tap on an `rch1:` button from the primary owner SHALL revoke that
  clause via `POST /api/attention/reach/telegram` and SHALL always be
  acknowledged via `answerCallbackQuery`, including when the owner lookup fails
- **AND** the surface SHALL be narrowing-only: no Telegram path creates or
  grants a clause
- **AND** `/reach` from a non-owner or from a group chat SHALL fall through
  unanswered as an ordinary message

#### Scenario: Owner /reach add records a pending proposal only
- **WHEN** a message `/reach add <matcher>` arrives in a private chat from the
  primary owner, where the matcher words are `domain:`/a bare domain,
  `channel:`, `kind:` and `scope:` drawn from the closed clause sets
- **THEN** the connector SHALL NOT ingest the message or invoke a model, SHALL
  forward only the parsed matchers (never message text) to
  `POST /api/attention/reach/telegram`, and SHALL reply "Proposed; confirm on
  the dashboard at /settings/reach" with no confirm button
- **AND** an unparseable command (no matcher, an unknown or repeated field, an
  out-of-set value, free text) SHALL be answered with usage and SHALL propose
  nothing
- **AND** from a non-owner, a non-primary sender or a group chat the command
  SHALL fall through as an ordinary message
- **AND** no Telegram path SHALL create a clause

### Requirement: Lifecycle Reactions
Lifecycle reactions SHALL be applied downstream by the pipeline (via `core/channel_reactions.py` and the Messenger butler's telegram tools), not by this transport-only connector. The connector SHALL neither send nor track reactions. The emoji mapping below documents the cross-component behavior for reference.

#### Scenario: Reaction emoji mapping
- **WHEN** an ingested message progresses through the pipeline
- **THEN** reactions are applied:
  - In-progress: eyes emoji (`:eye:`)
  - Success: checkmark emoji (`:done:`)
  - Failure: alien emoji (`:space invader:`)

#### Scenario: Reaction API failure
- **WHEN** Telegram rejects a reaction (e.g., unsupported chat type, expected 400 error)
- **THEN** processing continues and a debug log is emitted (non-fatal — reactions are best-effort)

### Requirement: Error Handling and Backoff
The connector SHALL handle Telegram API errors with rate limit awareness and exponential backoff.

#### Scenario: Rate limit handling (HTTP 429)
- **WHEN** Telegram returns HTTP 429
- **THEN** the connector reads `Retry-After` from headers or response body `parameters.retry_after`
- **AND** sleeps for the specified duration before the next poll

#### Scenario: Conflict handling (HTTP 409)
- **WHEN** Telegram returns HTTP 409 on `getUpdates`
- **THEN** the connector skips the poll cycle with a descriptive warning
- **AND** the warning suggests checking for webhook conflicts or duplicate polling processes

#### Scenario: Exponential backoff on consecutive failures
- **WHEN** consecutive polling failures occur
- **THEN** backoff is exponential (`poll_interval * 2^failures`) with +/-10% jitter, capped at 60 seconds
- **AND** the backoff counter resets on the first successful poll

### Requirement: Credential Resolution
Bot token credentials SHALL be resolved via the layered credential store.

#### Scenario: DB-first credential resolution
- **WHEN** the connector starts with database configuration available (`DATABASE_URL` or `POSTGRES_HOST`)
- **THEN** it attempts to resolve `BUTLER_TELEGRAM_TOKEN` from DB via `CredentialStore` (layered: connector-local DB, then shared DB)
- **AND** falls back to environment variable `BUTLER_TELEGRAM_TOKEN` if DB resolution fails or is not configured

#### Scenario: Token env var from module config
- **WHEN** the butler's `butler.toml` configures `modules.telegram.bot.token_env`
- **THEN** that env var name (default `BUTLER_TELEGRAM_TOKEN`) is the lookup key for credential resolution

### Requirement: Health State Derivation
The connector SHALL report health state based on source API connectivity and recent failure history.

#### Scenario: Health states
- **WHEN** the connector's health is queried
- **THEN** `error` only when Telegram rejects the configured bot token with HTTP 401
- **AND** `degraded` when the source API is unavailable or returns a recoverable API failure (including HTTP 403, 409, or 429), or when `_consecutive_failures > 0` (recent failures but recovering)
- **AND** `healthy` otherwise

#### Scenario: Health and metrics server
- **WHEN** the connector is running
- **THEN** it exposes a FastAPI health server on `CONNECTOR_HEALTH_PORT` (default 40081) with `/health` (JSON status) and `/metrics` (Prometheus text format) endpoints

### Requirement: Environment Variables
The connector SHALL be configured via environment variables, with base connector variables plus Telegram-specific variables.

#### Scenario: Required variables
- **WHEN** the Telegram bot connector starts
- **THEN** `SWITCHBOARD_MCP_URL`, `CONNECTOR_PROVIDER=telegram`, `CONNECTOR_CHANNEL=telegram_bot` must be set
- **AND** `endpoint_identity` is auto-resolved at startup via the Telegram Bot API `getMe()` call (e.g., `"telegram:bot:<bot_username>"`)
- **AND** `CONNECTOR_POLL_INTERVAL_S` is required for polling mode

#### Scenario: Telegram credential variables
- **WHEN** the bot scope is enabled
- **THEN** `BUTLER_TELEGRAM_TOKEN` (or the custom name from `modules.telegram.bot.token_env`) must be resolvable

#### Scenario: Optional variables
- **WHEN** the connector starts
- **THEN** `CONNECTOR_MAX_INFLIGHT` (default 8), `CONNECTOR_HEALTH_PORT` (default 40081), and `CONNECTOR_WEBHOOK_URL` (enables webhook mode) are optionally configurable

### Requirement: Source Filter Integration (Telegram Bot)

The Telegram bot connector SHALL implement the ingestion policy gate using `IngestionPolicyEvaluator` with `scope = 'connector:telegram-bot:<endpoint_identity>'`. It SHALL build an `IngestionEnvelope` from the Telegram update's chat ID. Only the `chat_id` rule type SHALL be valid for Telegram bot connector scope.

#### Scenario: IngestionPolicyEvaluator instantiation
- **WHEN** the Telegram bot connector initializes
- **THEN** it creates an `IngestionPolicyEvaluator` with `scope = 'connector:telegram-bot:<endpoint_identity>'` and the shared switchboard DB pool

#### Scenario: Filter gate position in Telegram pipeline
- **WHEN** the Telegram bot connector processes an incoming update
- **THEN** it evaluates the message via `IngestionPolicyEvaluator` AFTER update normalization and BEFORE Switchboard submission

#### Scenario: Valid rule types for Telegram bot connector scope
- **WHEN** the API validates a rule for `scope = 'connector:telegram-bot:...'`
- **THEN** only the `chat_id` rule type is accepted

#### Scenario: Envelope construction from Telegram update
- **WHEN** the Telegram bot connector builds an `IngestionEnvelope`
- **THEN** `sender_address` is empty, `source_channel = "telegram"`, `raw_key` is `str(chat.id)` extracted from message/edited_message/channel_post, `headers` and `mime_parts` are empty

#### Scenario: Chat ID extraction from various update types
- **WHEN** the update contains a `message`, `edited_message`, or `channel_post` with a `chat.id`
- **THEN** the `raw_key` is set to the stringified chat ID (e.g., `"987654321"` or `"-100987654321"`)

### Requirement: Idempotency and Safety
The connector SHALL guarantee at-least-once delivery with crash-safe resume.

#### Scenario: Dedup identity
- **WHEN** a Telegram update is submitted
- **THEN** the dedupe key is based on `chat_id` + `message_id` (canonical key shared with the user-client connector), falling back to `update_id` + `endpoint_identity` when those are unavailable
- **AND** duplicate accepted ingest responses are treated as success, not failures

#### Scenario: Checkpoint semantics
- **WHEN** the connector processes updates
- **THEN** it persists the polling cursor/high-water mark to the DB via `cursor_store`
- **AND** the checkpoint advances only after ingest acceptance
- **AND** messages blocked by source filters also have their `update_id` acknowledged (checkpoint advanced) so they are not re-delivered
- **AND** on restart, it replays from the last safe checkpoint (harmless due to Switchboard dedup)

### Requirement: Approval Callback Ingestion

The connector SHALL handle a `callback_query` whose `callback_data` begins with
`od1:` as a deterministic control-plane event, not as an `ingest.v1` message.
The token is opaque to the connector and is never logged. The connector MUST
(1) verify that the tapping sender resolves to the primary verified owner
channel for `telegram_bot`, (2) answer the callback query promptly, (3) submit
the token to the single owner-delivery action route
(`POST /api/owner-delivery/actions`) with its connector credential and the
decision actor `owner@telegram`, and (4) edit the tapped card to the returned
terminal status. The route, not the connector, validates the token: it derives
the `telegram` surface from the connector credential, refuses a token that is
malformed, unknown, expired, already superseded, bound to another owner,
surface, verb or subject, or whose stored-call digest has changed, and
otherwise consumes the token and runs the standard approve or reject
transition, audit logging (actor `human:owner@telegram`) and dispatch in one
transaction. Among decision routes, the connector credential reaches only the
owner-delivery action and retraction routes, the only routes on which it
carries the owner principal; it does not reach `/api/approvals`. The same
credential also authenticates, without an owner principal, exactly three
non-decision routes: `POST /api/confirms/callback`,
`POST /api/chronicler/gap-interview/resolve` and
`POST /api/attention/reach/telegram`. No LLM session is involved at any step,
and a refused tap MUST NOT mutate any state other than an append-only refusal
receipt.

A `callback_query` whose data begins with `apr1:` decides nothing, whoever
sends it; no card carries an `apr1` token. The callback is answered "This
approval card has expired." and the card's keyboard is removed.

ID: REQ-connector-telegram-bot-007
Source: RFC-0021,RFC-0023; RFC 0038 S6; bu-dhloi1.13; bu-dhloi1.36
Scope: v1-mandatory

#### Scenario: Owner tap approves the action

- **WHEN** a `callback_query` carrying a current Approve token arrives from the
  primary verified owner channel
- **THEN** the callback is acknowledged, the token is submitted to the
  owner-delivery action route with actor `owner@telegram`, and the pending
  action transitions and dispatches through the standard approve path
- **AND** the decision is audit-logged with the telegram actor identity
- **AND** the tapped card is edited to the resolved status and the connector
  wakes its retraction sweep for the other stale cards

#### Scenario: Non-owner tap is ignored

- **WHEN** a `callback_query` carrying an `od1:` token arrives from a sender
  that does not resolve to the primary verified owner channel
- **THEN** the callback is answered with an empty acknowledgement, the event is
  logged, the action route is not called, and no state changes occur

#### Scenario: Refused token

- **WHEN** the action route refuses the token (malformed, unknown, expired,
  stale generation, already-resolved subject, or wrong owner, surface, verb or
  subject)
- **THEN** nothing is decided and the connector removes the tapped card's
  keyboard

#### Scenario: Stored call changed since the card was shown

- **WHEN** the action route refuses an Approve token because the stored call's
  digest no longer matches the token's binding
- **THEN** nothing is executed and the card is edited to the "changed since
  shown" text

#### Scenario: Replay of the winning token

- **WHEN** the token that already won the decision is submitted again
- **THEN** the route answers with the action's current status without deciding
  or dispatching again, and the card is edited to that status

#### Scenario: An apr1 button decides nothing

- **WHEN** a `callback_query` arrives whose data begins with `apr1:`, from any
  sender
- **THEN** the callback is answered as an expired card, the card's keyboard is
  removed, and the tap neither decides anything nor enters ingestion
