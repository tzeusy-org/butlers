## 1. Spec

- [x] 1.1 This change reviewed before runtime code.

## 2. Slices

- [x] 2.1 S1 `switchboard.effect_attendees` and the effect-echo store (switchboard migration, grants, inventories; keyed ref and key version, attendee index for labels, closed-enum value and revision only; revision persisted in `effect_echoes`), the stateless calendar reader of explicit `response_status`, and the feed's pull of echoes through `Domains.effect_echoes`. Dark.
- [x] 2.2 S2 the `attendee_response` leaf in `conditions/predicate.py`, `scripts/init-db.sql` and a new core migration that replaces the `core_322` validator function, with a contract test that Python and SQL accept and refuse the same predicates; the registration checks and refusals in `goal__wait_until`, including the `settle_reply_effect_id` marker; the feed mapping in `own_conditions`.
- [x] 2.3 S3 the settle resolve on accept with no model launch, the exposed wake on decline, tentative-by-predicate, deadline and cancelled, and the owner-visible condition when an accepted response later flips. S3 also owns storing the revision a wait was armed against in the instance cursor (REQ-calendar-invite-await-004, 008), which flip detection needs; S2 does not store it. S3 stores it as the registration floor and the generation's registration cursor, detects a flip after settle (`settled_flips`), and raises the owner condition `calendar:invite_answer_changed` from a post-settle pass (`GoalRunner.raise_answer_changes`, ids and the closed value only, one per flip, resolved at event end or by the owner, never reopening the goal). The pass is dark: only calling it from the sweep waits for the feed's go-live (2.5).
- [x] 2.3a RFC 0038 S4 conforming amendment and decision-log row (this change).
- [ ] 2.4 S4 (optional, not specified) runner-up holds through `calendar_time_ask_slots`. Not pursued in this change: it is unspecified and outside the hardening stop; it would need its own spec delta first.
- [ ] 2.4a Wiring prerequisites, owned by the goal-runner go-live (bu-dhloi1.305 PR5): `INVITE_ATTENDEE_REF_KEY` must be provisioned in the shared credential store, and one `InviteKey` must be passed to both `Broker(invite_key=)` and `ApprovalsParking(invite_key=)` at the wiring site. Until then the feature fails closed.
- [x] 2.5 The feed and post-settle pass hooks in the sweep (`GoalRunner._feed_condition_waits`, `_raise_invite_answer_changes`, gated on `wait_feed_live`, default `tools.WAIT_UNTIL_LIVE`, bu-dhloi1.305.5). Not here: the live flip of `WAIT_UNTIL_LIVE` itself, owner-gated.
