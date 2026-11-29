## 1. Spec

- [ ] 1.1 This change reviewed before runtime code.
- [ ] 1.2 The Relationship manifesto amendment lands with the spec (conforming text, owner release 2026-11-22).

## 2. Slices

- [ ] 2.1 S1 migration for `calendar_time_asks` and `calendar_time_ask_slots` (per-schema core-migration rules: advisory lock, idempotent DDL, last-schema downgrade, two-schema test), the grants manifest and inventories; `offer_slots` with `min_notice_hours` and spread in `conflicts.py`; the hold writer; owner-only routes (list, open and preview, offer as copy, withdraw); the "Asked for your time" strip and hatched holds on the time grid; the template-rendered copy text. No model and no send. Live dev canary: Google freeBusy must report tentative, opaque Butlers-calendar events busy, so a second ask never re-offers a held slot (acceptance c).
- [ ] 2.2 S2 `jobs/calendar_time_asks.py`: expiry and release, lost detection (`now_busy`, and `owner_deleted` or `owner_moved` only on a fresh complete sync), `booked_elsewhere`, the `calendar:time_ask_stale` owner condition, tick health through `record_tick` and `mark_tick_incomplete`.
- [ ] 2.3 Not built here: S3 inbound detection and the offer card through the delivery ledger, S4 answer binding and booking, S5 in-thread send, S6 the standing-rule decision. These wait on the RFC 0038 switch, bu-kqme7f.6 and bu-jv1moa.28.
