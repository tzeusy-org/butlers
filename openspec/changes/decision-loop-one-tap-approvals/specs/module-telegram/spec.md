# Telegram Module — Delta

## REMOVED Requirements

### Requirement: [TARGET-STATE] Inline Approval Buttons

**Reason**: Promoted from target-state to concrete requirements by the
decision-loop change (RFC 0021); replaced by "Inline Keyboard Support" and
"Inline Approval Buttons" below.

## ADDED Requirements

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

- **WHEN** the owner taps a button whose token is stale, expired or bound to an
  action that is already decided
- **THEN** the redemption is refused, no state transition occurs, and the
  tapped card's keyboard is removed
- **AND** a second tap on the button that won the decision is answered from
  the stored outcome without deciding or dispatching again, and the card is
  edited to that outcome

#### Scenario: Stored call changed after the card was sent

- **WHEN** the owner taps Approve and the stored call's digest differs from the
  digest the token was bound to
- **THEN** nothing is executed and the card is edited to say the call changed
  since it was shown and to open the dashboard
