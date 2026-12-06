## Why

"Find a time with Sarah" ends in an invite the owner approved, and then nothing closes the loop:
the goal that sent it has no way to wait for Sarah's answer, so the owner checks the calendar by
hand or the goal polls with a model session. The goal runtime can already wait on its own
decisions, effects and prompts (`goal__wait_until`, RFC 0038 S2.2 and S4, dark). This change lets
it also wait on the response to **its own invite**: an `accepted` settles the goal with no model
launch, and a `declined` or a deletion wakes one exposed lead, and a missed deadline ends the wait as every wait's does.

bu-5ii4gj.8.1 (calendar pursuit run 26, the outbound half of move 8). It is the spec for slices
S0 to S3. The owner decision it needs is recorded below.

## Owner decision (2026-11-29)

Recorded verbatim from the bead notes of bu-5ii4gj.8.1:

> [owner-decision 2026-11-29] Owner, in the live coordinator session, asked 'can an RSVP to the
> goal's own invite wake or settle the goal?', answered: yes. Recorded as option wake+settle: a
> closed-enum RSVP on the goal's own invite may wake the goal (exposed) and settle it
> deterministically on accept. S0 is resolved; S1-S4 are buildable.

A third-party value that can wake or settle a goal is therefore allowed only through the closed
enumeration, with the narrowings in the capability spec (one effect, one attendee, explicit
responses only, no text).

## Dependency: nothing is live before bu-dhloi1.305 PR5

The producer, the record, the leaf and the feed mapping ship **dark**. `goal__wait_until` is not
offered while `WAIT_UNTIL_LIVE` is off, and `supervise_once` does not call
`GoalRunner.feed_conditions`. Both flip together after bu-dhloi1.305 PR5 (its live-flip gates:
labels on wake leads, bu-jv1moa.27 and .9). Until then S1 to S3 are tested at the runner seam, by
calling `feed_conditions` directly. Nothing here depends on the RFC 0038 switch (bu-enbrs2).

## What changes

- **An effect echo.** The calendar domain reports a typed `effect_echo` for an attendee's
  *explicit* response to the invite a goal sent: an enum value, never an attendee comment or any
  text, keyed by `(effect_id, attendee_ref, revision)`.
- **An effect-attendee record**, `switchboard.effect_attendees`, in the switchboard migration
  chain. A committed calendar create or update effect records its attendees by position
  (`attendee_index`, for labels) and a keyed HMAC ref under its own key `INVITE_ATTENDEE_REF_KEY`
  (the `owner_outbound_events` precedent, bu-szrvwu), with the key version,, and
  the provider event reference from the receipt. No address, name or entity id is stored, the broker
  resolves no third party, and a room is never recorded. Today `switchboard.effects` keeps only an
  argument digest, a receipt reference and one recipient.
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
  and `core_322`: all three change together (a new core migration replaces the function as
  `core_322` defined it), with a contract test that each accepts and refuses what the others do for
  the new leaf.
- The attendee response is projected in the calendar butler's schema and the goal ledger is in
  `switchboard`. The established cross-domain read for a waiting goal is the broker's `Domains`
  protocol: `sync_parked` calls `Domains.action_states(domain, goal_id, refs)`, which
  `ApprovalsParking` serves from a pool on the domain's schema (`capability_broker/domains.py`,
  `service.py` `sync_parked`). The feed pulls echoes the same way, through a new
  `Domains.effect_echoes(domain, goal_id, effect_ids)`, and keeps the current value, not a log, so a
  redelivered echo is the same event. The calendar side is an owner-internal read that returns ids
  and enum values only.

## Out of scope

No new reasoning agent and no message to anyone. No auto-reopen of a settled goal. No ICS parsing.
No attendee comment text anywhere. Hold-and-release of runner-up slots (the optional S4) is not
specified here and, if built, reuses `calendar_time_ask_slots` rather than a second mechanism. The
live flip of `WAIT_UNTIL_LIVE` and the feed in the sweep is bu-dhloi1.305 PR5, not this change.
