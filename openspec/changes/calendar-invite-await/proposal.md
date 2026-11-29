## Why

"Find a time with Sarah" ends in an invite the owner approved, and then nothing closes the loop:
the goal that sent it has no way to wait for Sarah's answer, so the owner checks the calendar by
hand or the goal polls with a model session. The goal runtime can already wait on its own
decisions, effects and prompts (`goal__wait_until`, RFC 0038 S2.2 and S4, dark). This change lets
it also wait on the response to **its own invite**: an `accepted` settles the goal with no model
launch, and a `declined` or a missed deadline wakes one exposed lead.

bu-5ii4gj.8.1 (calendar pursuit run 26, the outbound half of move 8). It is the spec for slices
S0 to S3. The owner decision it needs is recorded below.

## Owner decision (2026-11-29)

The owner, in the live coordinator session, asked "can an RSVP to the goal's own invite wake or
settle the goal?" and answered yes. Recorded as option **wake plus settle**: a closed-enum RSVP on
the goal's own invite may wake the goal, exposed, and may settle it deterministically on accept. A
third-party value that can wake or settle a goal is therefore allowed only through the closed
enumeration, with the narrowings in the capability spec (one effect, one attendee, explicit
responses only, no text).

## What changes

- **An effect echo.** The calendar domain reports a typed `effect_echo` for an attendee's
  *explicit* response to the invite a goal sent: an enum value, never an attendee comment or any
  text, keyed by `(effect_id, attendee_ref, revision)`.
- **An effect-attendee record.** A committed calendar create or update effect records the
  attendees it resolved and the provider event it produced. Today `switchboard.effects` keeps only
  an argument digest, a receipt reference and one recipient, so an effect cannot be tied to an
  attendee or an event.
- **An `attendee_response` leaf** in the closed predicate language, with registration checks (this
  goal's own effect, one of that effect's own attendees, no resource attendee) and a matching
  change to the two other validators that mirror the language.
- **Wake and settle.** The feed turns an echo into the leaf's event. An accept-only wait settles
  the goal through the deterministic resolve with no model launch; a decline, a deadline or a
  cancelled event wakes one lead whose label is exposed to that attendee, so any follow-up message
  parks.
- **Dark.** The producer, record and feed mapping ship behind the same flag as `goal__wait_until`
  (`WAIT_UNTIL_LIVE`); nothing is live before bu-dhloi1.305 PR5.

## Gaps in the design field, resolved here

- `switchboard.effects` has no attendee list or event id: the effect-attendee record above.
- The predicate language is mirrored in `scripts/init-db.sql` (`perception_private.valid_predicate`)
  and `core_322`: all three change together, or a predicate accepted here is refused by the store.
- The attendee response is projected in the calendar butler's schema and the goal ledger is in
  `switchboard`: the feed pulls echoes by effect id (as it pulls parked decisions) and keeps the
  current value, not a log, so a redelivered echo is the same event.

## Out of scope

No new reasoning agent and no message to anyone. No auto-reopen of a settled goal. No ICS parsing.
No attendee comment text anywhere. Hold-and-release of runner-up slots (the optional S4) is not
specified here and, if built, reuses `calendar_time_ask_slots` rather than a second mechanism. The
live flip of `WAIT_UNTIL_LIVE` and the feed in the sweep is bu-dhloi1.305 PR5, not this change.
