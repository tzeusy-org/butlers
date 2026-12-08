# Telegram Bot Connector — Delta

## MODIFIED Requirements

### Requirement: Update Type Handling
The connector SHALL process a defined subset of Telegram update types. It SHALL
also recognize one strictly additive `callback_query` exception: a
`callback_data` carrying the `cgi:` gap-interview prefix SHALL be routed to the
chronicler gap-interview resolve path instead of being dropped, while every
other `callback_query` SHALL retain its existing drop behavior unless it carries
an owner-delivery card token (see Approval Callback Ingestion).

ID: REQ-connector-telegram-bot-006
Source: RFC-0021,RFC-0023; RFC 0038 S6; bu-jv1moa.2 S1; bu-dhloi1.13
Scope: v1-mandatory

#### Scenario: Processed update types
- **WHEN** a Telegram update arrives
- **THEN** the connector processes: `message`, `edited_message`, `channel_post`,
  and `callback_query` (owner-delivery card tokens; see Approval Callback
  Ingestion)

#### Scenario: Skipped update types
- **WHEN** a non-message update arrives (`callback_query`, `inline_query`, `chosen_inline_result`, etc.)
- **THEN** it is silently skipped — no ingest submission — UNLESS it is a
  `callback_query` whose `callback_data` carries the `cgi:` gap-interview
  prefix, which is handled per the gap-interview scenario, or an owner-delivery
  card token, which is handled per Approval Callback Ingestion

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
## ADDED Requirements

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
transaction. The connector credential reaches only the owner-delivery action
and retraction routes. No LLM session is involved at any step, and a refused
tap MUST NOT mutate any state other than an append-only refusal receipt.

A `callback_query` whose data begins with the retired `apr1:` prefix decides
nothing, whoever sends it: the callback is answered "This approval card has
expired." and the card's keyboard is removed.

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

#### Scenario: Retired apr1 button

- **WHEN** a `callback_query` arrives whose data begins with `apr1:`, from any
  sender
- **THEN** the callback is answered as an expired card, the card's keyboard is
  removed, and the tap neither decides anything nor enters ingestion
