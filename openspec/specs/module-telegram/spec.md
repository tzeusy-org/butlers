# Telegram Module

## Purpose

The Telegram module provides MCP tools for sending and replying to Telegram messages, with webhook setup for production deployments and lifecycle reaction emoji support for ingest pipeline integration.

## Requirements

### Requirement: Telegram Send/Reply Tools

The module SHALL register MCP tools for send and reply operations.

#### Scenario: Tool registration

- **WHEN** the Telegram module registers tools
- **THEN** the following tools are available:
  - `telegram_send_message` (send a message to a chat)
  - `telegram_reply_to_message` (reply to a specific message in a chat)
  - `telegram_react_to_message` (set an emoji reaction on a specific message via `chat_id`, `message_id`, `emoji`)
  - `telegram_edit_message_text` (edit the text of a message the bot already sent via `chat_id`, `message_id`, `text`)

### Requirement: Output-Only Module Design

Ingestion SHALL be handled by the `TelegramBotConnector` via the canonical ingest API. The module does not register input tools.

#### Scenario: No input tools registered

- **WHEN** the Telegram module starts
- **THEN** no inbound polling or input tools are registered
- **AND** all inbound messages flow through the connector → switchboard pipeline

### Requirement: TelegramConfig with Credential Scoping

Configuration SHALL support independent enable/disable per identity scope.

#### Scenario: Config structure

- **WHEN** `[modules.telegram]` is configured
- **THEN** it includes optional `webhook_url`
- **AND** `[modules.telegram.user]` with `enabled` (default false) and `token_env` (default "USER_TELEGRAM_TOKEN")
- **AND** `[modules.telegram.bot]` with `enabled` (default true) and `token_env` (default "BUTLER_TELEGRAM_TOKEN")

#### Scenario: Token env var validation

- **WHEN** `token_env` is configured
- **THEN** it must match the pattern `^[A-Za-z_][A-Za-z0-9_]*$`

### Requirement: Credential Resolution

Bot tokens SHALL be resolved at startup via CredentialStore (DB-first, then env) and cached.

#### Scenario: Startup credential resolution

- **WHEN** `on_startup` is called with a credential store
- **THEN** all configured token keys are resolved and cached in `_resolved_credentials`

#### Scenario: Bot token resolution at runtime

- **WHEN** `_get_bot_token()` is called
- **THEN** the cached credential is used first, falling back to `os.environ`
- **AND** if the bot scope is disabled, a `RuntimeError` is raised
- **AND** if no token is found, a `RuntimeError` is raised with the expected env var name

### Requirement: Telegram API Integration

The implementation SHALL provide the behavior described by this requirement.
The module uses httpx to call Telegram Bot API endpoints. Telegram send and
reply operations SHALL report success only after an HTTP success response
contains a JSON object with `ok` exactly `true`, a result object, and a positive
integer `result.message_id`. Boolean, zero, negative, missing, string, float, or
otherwise malformed message identifiers are invalid. HTTP success alone is not
provider acceptance. An invalid response SHALL record error rather than success
and SHALL NOT return a successful adapter result.

#### Scenario: Send message
- **WHEN** a send_message tool is invoked with `chat_id` and `text`
- **THEN** a POST to `https://api.telegram.org/bot{token}/sendMessage` is made
- **AND** the response JSON is returned
- **AND** success returns the validated response containing the positive integer `result.message_id`

#### Scenario: Reply to message
- **WHEN** a reply_to_message tool is invoked with `chat_id`, `message_id`, and `text`
- **THEN** a sendMessage call is made with `reply_to_message_id` set
- **AND** success requires the same validated provider receipt as an ordinary send

#### Scenario: Set webhook
- **WHEN** `webhook_url` is configured and `on_startup` runs
- **THEN** a POST to `setWebhook` API is made with the configured URL

#### Scenario: Telegram application error on HTTP success
- **WHEN** Telegram returns HTTP success with invalid JSON, a non-object body, `ok` other than exactly `true`, or no valid positive integer `result.message_id`
- **THEN** the operation fails as a provider-delivery error
- **AND** no successful Telegram audit or delivery receipt is emitted

### Requirement: Lifecycle Reaction Emoji Support

The module SHALL support setting Telegram reactions for ingest pipeline lifecycle events.

#### Scenario: React for ingest events

- **WHEN** `react_for_ingest` is called with `external_thread_id` (format: `<chat_id>:<message_id>`) and a reaction key
- **THEN** the reaction emoji is mapped via `REACTION_TO_EMOJI`:
  - `:eye` -> eyes emoji (in-progress)
  - `:thumbsup` -> thumbs-up emoji (success)
  - `:space invader` -> alien emoji (failure)
- **AND** a `setMessageReaction` API call is made

#### Scenario: Unparseable thread identity

- **WHEN** `react_for_ingest` is called with `None` or an unparseable `external_thread_id`
- **THEN** the call is a silent no-op

#### Scenario: Reaction API failure

- **WHEN** the Telegram API rejects a reaction (e.g., unsupported chat type)
- **THEN** processing continues and a debug log is emitted (non-fatal)

### Requirement: Edit Message Text Tool
`telegram_edit_message_text` SHALL call Telegram `editMessageText` with the supplied `chat_id` and `message_id`, rendering `text` through the same Markdown-to-HTML conversion as sends (so `~~text~~` renders struck through). It SHALL be permission-gated by the same `notify` capability as sends. A Telegram HTTP 400 (message too old, unchanged, or not editable) SHALL be returned as `{"edited": false, "error_code": 400, "description": <Telegram description>}` and SHALL NOT raise; success returns `{"edited": true, ...}`; every other failure SHALL raise so the caller may retry.

#### Scenario: Edit uses the stored message id
- **WHEN** the tool is called with a stored `chat_id` and `message_id`
- **THEN** one `editMessageText` request is sent carrying exactly those identifiers and the converted text

#### Scenario: A 400 falls back instead of failing
- **WHEN** Telegram answers HTTP 400
- **THEN** the tool returns `edited=false` with `error_code=400` so the caller can fold the correction into a later digest

### Requirement: Telegram Effect Permission Availability

Existing `notify`-guarded send, reply, edit-text and inline-keyboard-removal paths SHALL read valid permission state before Telegram HTTP traffic. This requirement refines Telegram Send/Reply Tools and Edit Message Text Tool without changing recipient approval rules or introducing gates on unrelated operations.

#### Scenario: Readable permission state
- **WHEN** the lookup succeeds with no permission row or `granted=true`
- **THEN** the operation MAY proceed through existing independent approvals
- **AND** an explicit `granted=false` row SHALL continue to refuse the operation

#### Scenario: Unavailable permission state
- **WHEN** the permission pool is missing, the lookup fails, or its row is malformed
- **THEN** the guarded operation SHALL raise a typed transient permission-unavailable error before HTTP traffic
- **AND** the error and gate logs/audit category SHALL exclude recipient, message content, credential URLs, row reasons and raw database exception text
- **AND** fresh retries and existing deferred native callbacks SHALL re-read permission state rather than reuse a cached grant

#### Scenario: Messenger refusal is proven not attempted
- **WHEN** a Messenger native Telegram command is refused because permission state is unavailable
- **THEN** it SHALL report a retryable unavailable error with existing `not_attempted` pre-transport policy evidence
- **AND** provider effects with uncertain delivery SHALL retain their existing terminal no-replay semantics

### Requirement: Ordered safe Telegram logical sends

ID: REQ-module-telegram-002
Source: bu-z0b0ah.1 original acceptance and RFC 0038 D11/D12
Scope: v1-mandatory

Telegram sends and replies SHALL split source losslessly into ordered chunks of at most 4000 visible UTF-16 units, preferring paragraphs, lines, sentences and words. Fenced code SHALL be reopened in balanced pre elements; only a single code line larger than the bound may be split mid-line. One safe renderer SHALL emit only balanced b/i/s/code/pre/a tags, bold headings and HTTP(S) anchors, escaping unknown markup. Inert delivery SHALL bypass rendering, retain raw source with one correctly measured pre entity per chunk and disable previews. Ordinary preview behavior SHALL remain unchanged.

Permission SHALL be checked once before the logical send and splitting SHALL occur after approval without changing the pinned text or argument digest. Each chunk SHALL require exact true ok and a positive exact-integer message_id. Reply threading SHALL appear only on the first chunk and reply markup only on the last. The returned last receipt and audit SHALL retain all accepted chunk IDs for a multi-chunk send. Per-chat locking SHALL prevent interleaving and release on exit.

An explicit parse-entities HTTP 400 SHALL permit one ordered plain-text fallback sequence of the chunk's exact original raw source, with every request bounded to at most 4000 UTF-16 units; source that fits SHALL use one request. The sequence SHALL retain the same chat lock, original deadline, shared rate-retry budget, first accepted reply reference, final keyboard and strict positive receipts. Plain requests SHALL NOT fall back again, accepted prefixes SHALL NOT be replayed, and other 400s SHALL NOT permit fallback. A rejected 429 SHALL permit at most two retries from finite numeric retry_after within a shared thirty-second logical retry budget. Timeout or uncertain receipt SHALL NOT authorize replay. A confirmed prefix SHALL raise a typed partial error containing only accepted IDs. Edits SHALL conservatively clamp to at most 4000 UTF-16 units including the truncation marker, SHALL NOT append messages, and explicit parse rejection SHALL permit only one bounded plain edit fallback.

#### Scenario: Long approved reply

- **WHEN** a pinned 10000-character reply is approved
- **THEN** three bounded ordered requests preserve the text and digest, first reply reference, last keyboard and all validated IDs

#### Scenario: Malformed markup and edit

- **WHEN** markup overlaps or an edit exceeds the single-message bound
- **THEN** HTML stays balanced or literal, only explicit parse rejection permits the ordered exact-source bounded send fallback, and edits retain the truncation marker with at most one bounded plain edit fallback

#### Scenario: Known prefix versus unknown receipt

- **WHEN** a later chunk fails after a receipt, or the first attempt times out without a receipt
- **THEN** known prefix IDs are retained only for the former and neither outcome authorizes an automatic replay

### Requirement: Inline Keyboard Support

The module's send and reply tools SHALL support an optional `reply_markup`
inline keyboard payload (buttons with `text` and `callback_data`), passed
through to the Telegram Bot API. The module SHALL also support editing a
previously sent message's text and removing its inline keyboard
(`editMessageText` / `editMessageReplyMarkup`), addressed by
`chat_id` + `message_id`.

#### Scenario: Send with inline keyboard

- **WHEN** `telegram_send_message` is invoked with `chat_id`, `text`, and a
  `reply_markup` inline keyboard
- **THEN** the `sendMessage` API call includes the `reply_markup` payload and
  the delivered message renders the buttons

#### Scenario: Edit message and remove keyboard

- **WHEN** the message-edit helper is invoked with `chat_id`, `message_id`,
  new text, and keyboard removal
- **THEN** the message text is updated and the inline keyboard is removed

#### Scenario: Callback data length is enforced

- **WHEN** a button's `callback_data` exceeds Telegram's 64-byte limit
- **THEN** the tool returns a structured validation error before any API call

### Requirement: Inline Approval Buttons

ID: REQ-module-telegram-001
Source: RFC-0021,RFC-0023; RFC 0038 S6; bu-jv1moa.2 S1; bu-dhloi1.13; bu-dhloi1.36
Scope: v1-mandatory

The module SHALL support sending an approval-request message with an inline
keyboard so the owner can approve or reject a pending action directly from the
notification. Approve and Reject buttons carry owner-delivery action tokens as
their `callback_data`: each token is `od1:` followed by the unpadded base64url
encoding of a random 256-bit nonce (47 bytes, inside Telegram's 64-byte
callback limit), carries no action id, verb or signature, and is single use.
Only the token's SHA-256 verifier is stored, bound to the pending action's
owner-delivery subject, one verb (`approve` or `reject`), the digest of the
stored call, the owner, the `telegram` surface, the subject generation and an
expiry (the action's expiry, or 72 hours when the action has none). The tokens
are minted when the approval-delivery worker prepares the card, and a card
whose tokens cannot be minted is retried before any send rather than sent with
other buttons; no other token format mints an approval decision button.
Approve and Reject are attached only when the message shows the whole stored
call and the card holds a token for both verbs; otherwise only the Open link
is attached. A press whose stored call no longer matches the call the card
showed executes nothing. The Open link is a URL button that deep-links the
dashboard action detail for edit-then-approve.

#### Scenario: Approval message carries inline buttons

- **WHEN** the Messenger delivers an approval-request notification to the owner
  over telegram
- **THEN** when the card shows the whole stored call, the message includes
  Approve and Reject inline buttons whose `callback_data` are the card's two
  `od1` tokens, plus an Open link to the dashboard action detail
- **AND** when the card cannot show the whole call, only the Open link is
  attached

#### Scenario: Button press resolves the pending action

- **WHEN** the owner taps Approve on the inline keyboard of a current card
- **THEN** the token is redeemed once, the corresponding pending action
  transitions to `approved` and executes via the standard approved-action
  executor
- **AND** the originating message is edited to the resolved state, which
  removes the keyboard

#### Scenario: Any decision makes every other token stale

- **WHEN** a token wins a decision, on Telegram or on the dashboard
- **THEN** the subject generation advances in the same transaction, so every
  other token minted for that action is refused
- **AND** the other cards for that action are listed for retraction

#### Scenario: Tap on an already-decided or expired action

- **WHEN** the owner taps a button whose token is stale, expired, or a token
  other than the winning one on an action that is already decided
- **THEN** the redemption is refused, no state transition occurs, and the
  tapped card's keyboard is removed
- **AND** a second tap on the button that won the decision is answered with
  the action's current status without deciding or dispatching again, and the
  card is edited to that status

#### Scenario: Stored call changed after the card was sent

- **WHEN** the owner taps Approve and the stored call's digest differs from the
  digest the token was bound to
- **THEN** nothing is executed and the card is edited to say the call changed
  since it was shown and to open the dashboard
