# Telegram Bot Connector

> **Purpose:** Profile the Telegram bot connector -- how it polls or receives webhook updates, normalizes them, and submits to Switchboard ingest.
> **Audience:** Developers deploying or operating the Telegram bot connector.
> **Prerequisites:** [Connector Architecture Overview](overview.md), [Connector Interface Contract](../api_and_protocols/ingestion-envelope.md).

## Overview

The Telegram bot connector (`src/butlers/connectors/telegram_bot.py`) is a transport-only adapter that ingests Telegram updates via bot API polling or webhooks. It normalizes updates into `ingest.v1` envelopes and submits them to the Switchboard. It does not classify or route messages.

The connector is implemented by the `TelegramBotConnector` class, which handles polling, normalization, checkpoint persistence, health reporting, heartbeat, and ingestion policy evaluation.

## Approval Callbacks

Owner approval buttons use a deterministic dashboard round trip, not Switchboard,
LLM, or MCP routing. The connector verifies the owner channel and callback HMAC,
then uses the shared-public Tier-1 credential `APPROVAL_CALLBACK_CONNECTOR_TOKEN`
in `X-Butlers-Approval-Callback-Token` for only the approval-detail and
approve/deny API routes. Store it, along with `APPROVAL_CALLBACK_SECRET`, through
the Dashboard Secrets page; neither credential is read from connector environment
variables. A failed callback authentication leaves the action pending and never
claims the decision succeeded.

## Retired engineering decision buttons

Engineering decision routing and its callback API are retired. Old decision
buttons receive only the generic unsupported-callback acknowledgement; they
cannot choose an option, send a new prompt or enter ingestion. Approval buttons
retain their existing verified-owner, HMAC, credential and route boundaries.

## Request Context Mapping

Telegram updates are mapped to the `ingest.v1` envelope as follows:

| Envelope field | Telegram source |
|---|---|
| `source.channel` | `telegram` |
| `source.provider` | `telegram` |
| `source.endpoint_identity` | Auto-resolved via `getMe()` (e.g., `telegram:bot:@mybot`) |
| `event.external_event_id` | `update_id` |
| `event.external_conversation_id` | `telegram:<chat.id>`, plus `:topic:<message_thread_id>` when Telegram marks the message `is_topic_message` |
| `event.reply_target_ref` | `<chat.id>:<message_id>` |
| `event.observed_at` | Connector-observed timestamp (RFC 3339) |
| `sender.identity` | `message.from.id` |
| `payload.raw` | Full Telegram update JSON |
| `payload.normalized_text` | Extracted text (see text extraction below) |
| `control.idempotency_key` | `telegram:<endpoint_identity>:<update_id>` |

## Text Extraction

The connector extracts normalized text from Telegram messages using a tiered strategy:

1. **Text** -- `message.text` for standard text messages.
2. **Caption** -- `message.caption` for media messages with captions.
3. **Media descriptor** -- Synthesized tags for media-only messages:
   - `[Photo]`, `[Sticker: emoji]`, `[Voice message]`, `[Video]`, `[GIF]`, `[Document]`, `[Audio]`, `[Location]`, `[Contact: Name]`, `[Poll: Question]`, `[Dice]`
4. **None** -- Service messages with no user content (e.g., `new_chat_members`).

## Voice-Note Transcription

Off by default. With `CONNECTOR_TELEGRAM_VOICE_TRANSCRIPTION_ENABLED=true`, a caption-less voice
note from the verified owner becomes its transcript in `payload.normalized_text` instead of
`[Voice message]` (spec: `openspec/specs/telegram-voice-transcription/spec.md`).

- **Pipeline.** Owner check (`resolve_owner_channel_via_definer`) and forward check, then the size
  (20 MB) and duration (`CONNECTOR_TELEGRAM_VOICE_MAX_DURATION_S`) bounds, all before any Telegram
  file call. Then `getFile` plus a capped download (one retry), an `ffmpeg` transcode to 16 kHz mono
  PCM (`src/butlers/connectors/telegram_voice.py`), and one call on the shared
  `TranscriptionClient` from `connectors/live_listener/transcription.py`.
- **Fallback.** Disabled, non-owner, forwarded, oversize, overlong, download, transcode, STT or
  empty/low-confidence outcomes keep `[Voice message]`; the message is still ingested.
- **Outcome.** Every caption-less voice note carries `payload.transcription`
  (`source_media`, `status`, `confidence`, `language`, `stt_backend`), which Switchboard stores with
  the message so the responding session can tell the owner a note was not transcribed. The counter
  `connector_telegram_voice_transcription_total{status}` counts outcomes.
- **Authorship.** A successful owner transcript also carries `payload.audio_authorship`, an
  HMAC-SHA256 binding (`src/butlers/audio_authorship.py`) of the channel, endpoint, original
  idempotency key and event id, sender, the voice note's `file_unique_id` and audio SHA-256, the
  declared transform for the configured protocol and the transcript's SHA-256. It is keyed by the
  Tier-1 `AUDIO_AUTHORSHIP_KEY` and omitted when that credential is absent. Goal admission keeps the
  transcript as owner input only when the binding verifies against the accepted row; without it,
  the transcript is fenced as third-party data and the goal starts exposed
  (`docs/architecture/goal-ledger-and-admission.md`, Owner audio). Audio files (`[Audio]`) are not
  transcribed by this transport.
- **Privacy.** Audio stays in memory for one note and is never written to disk, attached, logged or
  put in a metric label. Logs never carry transcript text. The binding carries digests only.
- **Deployment.** No STT service is deployed today. Enabling needs a reachable Wyoming, WebSocket
  or HTTP endpoint in `CONNECTOR_TELEGRAM_VOICE_TRANSCRIPTION_URL`; the runtime image ships `ffmpeg`.

## Update Retrieval Modes

### Polling (Development)

Use polling for local development. The connector calls Telegram `getUpdates` in a loop. No public URL is required.

```toml
[modules.telegram]
mode = "polling"
poll_interval = 1.0

[modules.telegram.bot]
enabled = true
token_env = "BUTLER_TELEGRAM_TOKEN"
```

The polling loop implements exponential backoff with jitter (capped at 60 seconds) on consecutive failures.

### Webhook (Production)

Use webhook mode for production. On startup, the connector calls `setWebhook` with the configured URL.

```toml
[modules.telegram]
mode = "webhook"
webhook_url = "https://<public-domain>/<telegram-webhook-path>"

[modules.telegram.bot]
enabled = true
token_env = "BUTLER_TELEGRAM_TOKEN"
```

The daemon must be reachable at the public HTTPS URL. Incoming webhook updates use the same normalization path as polling.

## Ingestion Policy

The connector evaluates two ingestion policy scopes in order before submitting events:

1. **Connector scope** (`connector:telegram-bot:<endpoint>`) -- pre-ingest block/pass-through rules.
2. **Global scope** (`global`) -- post-ingest skip/metadata-only/route-to/low-priority-queue rules.

Policy rules are DB-backed with TTL refresh. On DB error, evaluation fails open (events pass through).

## Interactivity Surface

The connector only ingests. Replies and reactions are MCP tools of the
[Telegram module](../modules/telegram.md) (`TelegramModule.register_tools` in
`src/butlers/modules/telegram.py`), which send, reply to, and react to messages.

Lifecycle reactions on inbound messages (in progress, success, failure) are set best-effort by the
Switchboard through the module's `react_for_ingest()`; the emoji constants live in
`src/butlers/core/channel_reactions.py`. A rejected reaction is logged and never blocks processing.

## Dashboard links in Telegram messages

Every dashboard link the bot puts in a message is built from `DASHBOARD_URL` by one helper,
`butlers.core.dashboard_links` (`dashboard_base_url()`, `dashboard_link()`). With `DASHBOARD_URL`
unset the message is sent **without** a link and one warning is logged: a `localhost` URL is dead on
a phone. Approval buttons are resolved separately by
`roster/switchboard/tools/notification/self_links.py`, which is https-only.

The routes a message may link to are listed in `frontend/tests/e2e/telegram-minted-routes.json`
(approvals queue and dossier, secrets passport, `/system`, the two `/spend` doors, and
`/settings/models?highlight=`). Rule: **a new Telegram link needs a registry entry** naming the
payload that must be visible first. `tests/core/test_dashboard_links.py` fails when a seeded door,
an approval self route or a secrets link is not registered, and when code outside the helper reads
`DASHBOARD_URL` (non-Telegram redirect builders are on a frozen allowlist in that test). Entries with
`phone_walk: "pending"` still need a Playwright phone walk in `phone-entry-routes.ts`.

## Environment Variables

The canonical descriptor supplies provider `telegram` and channel `telegram_bot`;
identity environment variables cannot relabel emitted envelopes.

| Variable | Required | Description |
|---|---|---|
| `SWITCHBOARD_MCP_URL` | Yes | SSE endpoint for Switchboard MCP server |
| `BUTLER_TELEGRAM_TOKEN` | Yes | Bot token (resolved from DB first, then env) |
| `CONNECTOR_POLL_INTERVAL_S` | For polling | Poll interval in seconds (default: 1.0) |
| `CONNECTOR_OWNER_DELIVERY_SWEEP_INTERVAL_S` | No | Seconds between stale owner-card retraction sweeps (default: `60`; must be positive and finite) |
| `CONNECTOR_OWNER_DELIVERY_SWEEP_ENABLED` | No | Whether this connector retracts stale owner cards (default: `true`). Set `false` on any connector for a bot other than the one that sends owner cards. |
| `CONNECTOR_WEBHOOK_URL` | For webhook | Public webhook URL |
| `CONNECTOR_MAX_INFLIGHT` | No (default: 8) | Max concurrent ingest submissions |
| `CONNECTOR_HEALTH_PORT` | No (default: 40081) | HTTP port for health endpoint |
| `CONNECTOR_BUTLER_DB_NAME` | No | Local butler DB for per-butler secret overrides |
| `BUTLER_SHARED_DB_NAME` | No (default: `butlers`) | Shared credential DB name |
| `CONNECTOR_TELEGRAM_VOICE_TRANSCRIPTION_ENABLED` | No (default: false) | Transcribe owner voice notes |
| `CONNECTOR_TELEGRAM_VOICE_TRANSCRIPTION_URL` | When enabled | STT service URL (no default) |
| `CONNECTOR_TELEGRAM_VOICE_TRANSCRIPTION_PROTOCOL` | No (default: `wyoming`) | `wyoming`, `websocket` or `http` |
| `CONNECTOR_TELEGRAM_VOICE_MAX_DURATION_S` | No (default: 120) | Longest voice note transcribed, in seconds |

## Health Endpoint

The connector exposes a FastAPI health server on `CONNECTOR_HEALTH_PORT` (default 40081) with:

- `GET /health` -- Returns status (`healthy`/`unhealthy`), uptime, last checkpoint save, last ingest submit, and source API connectivity.
- `GET /metrics` -- Prometheus metrics endpoint.

## Capture manifest

- **Provider offers:** Bot API updates (`getUpdates` or webhook), retained by Telegram for about 24 hours and not re-readable once the offset moves past them.
- **We keep:** one `connectors.evidence_journal` row per submitted update (`source = telegram_bot`, `provider_id` = the update's external event id), committed before the Switchboard submit and the offset advance. `raw` is the envelope's inbox-equivalent at its tier after the bearer scrub. Policy-blocked updates are never journaled.
- **If the journal write fails:** nothing is submitted and the polling offset (or a webhook's 2xx) is not confirmed, so Telegram redelivers. A failed submit keeps the row; the park and replay path is unchanged.
- **Provider retention and backfill:** there is no backfill door after the 24-hour window, so this row is the verbatim copy.

## Idempotency and Resume

- Primary dedupe identity: `update_id` + endpoint identity.
- Retries reuse the same identity fields; Switchboard dedupe makes retries safe.
- Polling cursor (`last_update_id`) is persisted in the database via `cursor_store`.
- Checkpoint advances only after successful ingest acceptance.

## Verification

To confirm the Telegram bot connector is operating as described:

```bash
# 1. Connector health endpoint reports healthy
curl -s http://localhost:40081/health | python3 -m json.tool
# Expected: {"status": "healthy", "uptime": ..., "last_ingest_submit": "<recent ISO time>"}

# 2. Polling cursor (last_update_id) is persisted in the database
psql -h localhost -U butlers -d butlers -c \
  "SELECT connector_type, endpoint_identity, cursor_value, updated_at
   FROM switchboard.connector_registry WHERE connector_type='telegram_bot';"
# Expected: cursor_value is the most recent processed update_id; advances with each batch

# 3. Telegram messages land in ingestion_events with correct channel/provider
psql -h localhost -U butlers -d butlers -c \
  "SELECT source_channel, source_provider, source_endpoint_identity, received_at
   FROM switchboard.ingestion_events
   WHERE source_channel='telegram'
   ORDER BY received_at DESC LIMIT 5;"
# Expected: rows with source_channel='telegram', source_provider='telegram',
#           endpoint_identity='telegram:bot:@<botname>'

# 4. Duplicate update_id submissions are deduplicated (idempotency)
# Send the same update_id twice via a direct ingest call; only one row appears in ingestion_events
psql -h localhost -U butlers -d butlers -c \
  "SELECT external_event_id, COUNT(*) FROM switchboard.ingestion_events
   WHERE source_channel='telegram'
   GROUP BY external_event_id HAVING COUNT(*) > 1;"
# Expected: zero rows (no duplicate event IDs)

# 5. Bot endpoint identity is auto-resolved (not manually configured)
grep "endpoint_identity\|getMe" /var/log/butlers/telegram-bot-connector.log 2>/dev/null | head -5
# Expected: log shows getMe() call on startup; endpoint_identity set to telegram:bot:@<username>
```

## Implementation Notes

- `TelegramBotConnector._get_updates` (`src/butlers/connectors/telegram_bot.py`) treats
  `HTTP 409 Conflict` (another poller or a webhook) as recoverable: it
  records source status `conflict`, logs the parsed Telegram description at warning level, and
  returns `[]`.
- `event.reply_target_ref` (and its request-context alias `source_thread_identity`) is the
  per-message `<chat_id>:<message_id>` used for replies and reactions only. Conversation anchors,
  provider-session resume, and `_load_realtime_history` key on `external_conversation_id`, so
  consecutive messages in one chat share one anchor and one history. The shared derivation lives in
  `src/butlers/conversation_identity.py`.
- The bot and user-client connectors start from DB credentials when credential env vars are
  missing; only `SWITCHBOARD_MCP_URL` is a required non-credential env var, and endpoint identity is
  resolved from the Telegram API at startup.
- `TelegramBotConnector._get_updates` treats `HTTP 429` as recoverable: it records `rate_limited`
  metrics, honours
  `Retry-After` (header, then `result.parameters.retry_after`) and returns `[]` instead of raising.

## Related Pages

- [Connector Architecture Overview](overview.md)
- [Connector Interface Contract](../api_and_protocols/ingestion-envelope.md) -- Full `ingest.v1` envelope spec
- [Heartbeat Protocol](heartbeat.md) -- Liveness reporting
- [Metrics](metrics.md) -- Prometheus instrumentation

## Owner-delivery card taps (`od1`)

Approval cards carry `od1:` single-use tokens. A retired `apr1:` button is answered "This approval
card has expired." and loses its keyboard; it decides nothing. For an `od1:` tap only the primary
owner channel is accepted; the token goes unchanged to `POST /api/owner-delivery/actions` with the callback
credential; the tapped card is edited to its outcome (a refused tap only loses its buttons,
and a changed call says nothing ran); then it drains `GET /api/owner-delivery/retractions`,
editing each stale card and receipting `retracted` true or false per card. Tokens are never
logged. See [Owner delivery](../api_and_protocols/owner-delivery.md).
