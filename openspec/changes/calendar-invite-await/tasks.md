## 1. Spec

- [ ] 1.1 This change reviewed before runtime code.

## 2. Slices

- [ ] 2.1 S1 `switchboard.effect_attendees` and the effect-echo store (switchboard migration, grants, inventories; entity ids, closed-enum response and revision only), the calendar producer from explicit `response_status` keyed by `(effect_id, attendee_ref, revision)`, and the feed's pull of echoes through `Domains.effect_echoes`. Dark.
- [ ] 2.2 S2 the `attendee_response` leaf in `conditions/predicate.py`, `scripts/init-db.sql` and a new core migration that replaces the `core_322` validator function, with a contract test that Python and SQL accept and refuse the same predicates; the registration checks and refusals in `goal__wait_until`; the feed mapping in `own_conditions`.
- [ ] 2.3 S3 the settle resolve on accept with no model launch, the exposed wake on decline, tentative-by-predicate, deadline and cancelled, and the owner-visible condition when an accepted response later flips.
- [ ] 2.4 S4 (optional, not specified) runner-up holds through `calendar_time_ask_slots`.
- [ ] 2.5 Not here: the live flip of `WAIT_UNTIL_LIVE` and the feed in the sweep (bu-dhloi1.305 PR5).
