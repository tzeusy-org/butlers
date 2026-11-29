## ADDED Requirements

### Requirement: Time-Ask Ledger

ID: REQ-calendar-time-asks-001
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The system SHALL record every scheduling ask as one row of `calendar_time_asks` in the calendar
schema of the butler that owns people scheduling, with its offered slots in
`calendar_time_ask_slots`. An ask row SHALL carry: `id`; `origin` (`owner_dashboard`, `owner_chat`
or `inbound_message`); a nullable `origin_ingestion_event_id` that is unique where not null;
`channel` (`email`, `telegram`, `whatsapp` or `other`); a nullable `thread_ref_digest` (an HMAC of the
channel and external thread id, never the raw id); a non-null `counterparty_entity_id` referencing
`public.entities`; a nullable `counterparty_channel_ref` that names an identity-projection row, never
a raw address; `duration_minutes` in `15, 20, 30, 45, 60, 90, 120`; `window_start` and `window_end`
with `window_end > window_start` and a span of at most 30 days; `mode` (`call`, `in_person` or
`unspecified`); `constraints` as JSON closed to `part_of_day` and `avoid_weekdays`; `state` (`draft`,
`offered`, `picked`, `countered`, `booked`, `booked_elsewhere`, `declined`, `expired`, `withdrawn` or
`refused`); `offer_revision`; `slot_set_digest`; `hold_expires_at`; nullable `picked_slot_no`,
`counter_start_at` and `booked_event_ref`; `content_authority` (`owner` or `third_party`); a nullable
`goal_id`; a `version` for compare-and-set; and `created_at` and `updated_at`. A slot row SHALL be
keyed by `(ask_id, offer_revision, slot_no)` with `slot_no` in 1 to 3 and carry `start_at`, `end_at`,
`timezone`, `hold_calendar_id`, `hold_provider_event_id`, `hold_state` (`pending`, `placed`,
`released`, `converted`, `lost` or `failed`) and a nullable `lost_reason` (`owner_deleted`,
`owner_moved`, `now_busy` or `expired`). No column SHALL hold third-party free text. The open-ask cap
(default 6) and the placed-hold cap (default 18) SHALL be `runtime_config` values of that butler.
Every state change SHALL be a compare-and-set on `version` and SHALL append a receipt.

The migration SHALL follow the per-schema core-migration rules: it replays once per butler schema, so
both directions take an advisory lock, upgrade is idempotent, and downgrade removes shared objects
only when the last schema at or past the revision leaves.

#### Scenario: An ask is one row and its slots belong to a revision
- **WHEN** an owner opens an ask and offers it
- **THEN** exactly one `calendar_time_asks` row exists for it, with `state="offered"` and three slot
  rows for the current `offer_revision`

#### Scenario: A free-text column is refused
- **WHEN** the schema is inspected by a contract test
- **THEN** no column of either table accepts free text from a counterparty, and `constraints` rejects
  any key other than `part_of_day` and `avoid_weekdays`

#### Scenario: A duplicate ingestion event opens one ask
- **WHEN** two opens carry the same `origin_ingestion_event_id`
- **THEN** the second is refused by the unique index and no second row or hold exists

#### Scenario: A stale write is refused
- **WHEN** a transition names a `version` that is no longer current
- **THEN** it changes nothing and reports the conflict

### Requirement: Deterministic Slot Offer

ID: REQ-calendar-time-asks-002
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The system SHALL pick the offered slots with a pure function `offer_slots(free, k=3, min_notice,
spread)` beside the free-slot tiling in the calendar module, with no model and no provider call. It
SHALL return at most `k` slots, at most one per local day, preferring different parts of the day
(morning, afternoon, evening) over the same part twice, and SHALL honor the owner's scheduling
preferences and a `min_notice_hours` preference (default 18) so that no slot starts sooner than that
after the call. Ties SHALL break deterministically (earlier day first, then the part-of-day order,
then earlier start). The result SHALL carry a `slot_set_digest`, the SHA-256 of the slots and the
free/busy fetch bucket they were computed from. When the window holds fewer than `k` usable days, the
function SHALL return as many slots as it found, including none.

#### Scenario: Three slots on three days
- **WHEN** the window holds free time on five local days
- **THEN** three slots are returned on three distinct local days, not all in the same part of the day

#### Scenario: Minimum notice is honored
- **WHEN** the earliest free slot starts sooner than `min_notice_hours` from now
- **THEN** that slot is not offered

#### Scenario: A fully busy window offers nothing
- **WHEN** the window holds no gap long enough for `duration_minutes`
- **THEN** the preview returns `slots=[]` with `available=true`

#### Scenario: Same inputs give the same digest
- **WHEN** the function runs twice on the same free/busy bucket and the same preferences
- **THEN** both runs return the same slots and the same `slot_set_digest`

### Requirement: Private Holds on the Butlers Calendar

ID: REQ-calendar-time-asks-003
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The system SHALL place one hold per offered slot as a calendar event on the Butlers subcalendar only,
never on the owner's primary calendar. A hold SHALL be tentative and opaque, SHALL have no attendees,
and SHALL carry a server-composed title `Held · <entity display name> (n/3)` where the name is the
owner-verified entity name and nothing else comes from the counterparty. A hold SHALL carry the private
properties `butler_generated=true`, `butlers_time_ask=<ask_id>` and
`butlers_time_ask_slot=<revision>:<n>`, and its provider request id SHALL be
`timeask:<ask>:<revision>:<n>`, so a retried offer never duplicates a provider event. A hold SHALL live
for `time_asks.hold_hours` (default 72) from the offer and the ask's `hold_expires_at` SHALL record it.

#### Scenario: Offering places three private holds
- **WHEN** an owner offers an ask with three slots
- **THEN** three tentative opaque events exist on the Butlers subcalendar with the private properties
  above, none on the primary calendar and none with an attendee

#### Scenario: Repeating an offer creates no new event
- **WHEN** the same offer revision is submitted twice
- **THEN** the provider holds the same three events and the second call writes none

#### Scenario: The title carries only the verified name
- **WHEN** the counterparty's message or display text differs from the owner-verified entity name
- **THEN** the hold title uses the entity name and no third-party text appears in it

#### Scenario: A second ask never re-offers a held slot
- **WHEN** a second ask previews the same window while three holds exist
- **THEN** none of its slots overlaps a held slot, because free/busy reports the holds busy

### Requirement: Holds Do Not Count as Load

ID: REQ-calendar-time-asks-004
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

A hold SHALL NOT inflate the owner's day load or the overlap radar: it is butler-generated, and the
existing analysis-candidate rule excludes butler-generated rows. The provider's free/busy SHALL still
report a hold busy, so no other offer returns its slot.

#### Scenario: Conflict scan is unchanged by holds
- **WHEN** the conflict scan and the day load are computed before and after three holds are placed
- **THEN** their results are identical

### Requirement: Owner-Only Time-Ask Routes

ID: REQ-calendar-time-asks-005
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The dashboard SHALL expose time asks only through owner-authenticated routes beside the proposal
routes in the calendar workspace: `GET /api/calendar/workspace/time-asks` (asks, holds, `available`
and `sources_degraded`, with cursor pagination), `POST /api/calendar/workspace/time-asks` (an owner
origin: entity, duration, window, mode; returns a preview and persists a `draft`),
`POST .../time-asks/{id}/offer` (naming `offer_revision`, `slot_set_digest` and `delivery="copy"`),
`POST .../time-asks/{id}/reoffer` and `POST .../time-asks/{id}/withdraw`. No MCP tool SHALL expose
these writes in this change. An offer SHALL recompute the slots, and when the digest differs from the
one shown SHALL answer 409, place nothing and return the new slots. `delivery="send"` SHALL be refused
with a typed reason until a later slice enables it. An ask SHALL be refused, with a typed reason, when
the counterparty is unresolved, when person posture is `no_contact` or `deceased`, or when a cap is
exceeded (the refusal then lists the oldest open asks).

#### Scenario: A non-owner caller is refused
- **WHEN** a request without owner authority calls any time-ask route
- **THEN** it is refused and no row or hold changes

#### Scenario: A stale digest places nothing
- **WHEN** the owner offers after the calendar changed and the recomputed digest differs
- **THEN** the route answers 409, no provider write happens, and the response carries the new slots

#### Scenario: Posture and caps refuse with a reason
- **WHEN** the counterparty is marked `no_contact`, or seven asks are already open
- **THEN** the route refuses with a typed reason and holds nothing

#### Scenario: Withdraw releases the holds
- **WHEN** the owner withdraws an offered ask
- **THEN** its state becomes `withdrawn` and its placed holds are deleted

### Requirement: Template-Rendered Copy Text

ID: REQ-calendar-time-asks-006
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The reply text the owner copies SHALL be rendered by the server from the `time_offer` template, with
typed slots only: `first_name` from the verified entity, `slot_1` to `slot_3` as dates and times with
a timezone label, and `duration`. No model text and no third-party text SHALL enter the body. The
default template SHALL read:

```
Hi {first_name}, I could do {duration} on {slot_1}, {slot_2} or {slot_3}. Let me know which suits you.
```

with two slots, `{slot_3}` and the preceding "or" dropped. A slot SHALL render like `Tue 3 Feb, 14:30 CET`.
An owner-authored `time_offer` template from the standing-reply template store SHALL replace the
default when one is active.

#### Scenario: The body equals the template render
- **WHEN** the preview renders the copy text for three slots
- **THEN** the body equals the template render byte for byte, each slot carries a timezone label, and
  no text from any counterparty message appears

### Requirement: A Failed Hold Leaves a Draft, Not a Half Offer

ID: REQ-calendar-time-asks-007
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

When any hold create fails, the ask SHALL move to `draft` with the failed slots marked `failed`,
nothing SHALL be copied or reported as offered, already placed holds SHALL stay with their expiry
set, and a retry SHALL be idempotent per request id and complete the missing holds once. An ask SHALL
NOT be marked `offered` before every hold is `placed`. When free/busy cannot be read, the preview SHALL
return `available=false`, no slots and no claim that the owner is busy.

#### Scenario: Second hold fails
- **WHEN** the second of three hold creates fails
- **THEN** the ask is `draft`, the first hold is placed, the second is `failed`, nothing is offered,
  and a retry places the second and third and marks the ask `offered`

#### Scenario: Free/busy outage
- **WHEN** the free/busy lookup raises an authentication or request error
- **THEN** the preview returns `available=false` and no slots

### Requirement: Expiry and Release

ID: REQ-calendar-time-asks-008
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

A deterministic, zero-model job `calendar_time_asks` SHALL delete every placed hold whose ask has
reached `hold_expires_at`, set the ask to `expired`, and record one quiet digest line. A hold that
fails to delete SHALL be retried on the next tick, SHALL stay visible as "release pending", and SHALL
never be reported as released. The job SHALL release every hold of an ask that reaches `declined`,
`withdrawn`, `booked` or `booked_elsewhere` without owner action.

#### Scenario: Expiry deletes the holds
- **WHEN** the tick runs after `hold_expires_at`
- **THEN** the three holds are deleted, the ask is `expired` and one digest line is recorded

#### Scenario: A failed delete stays pending
- **WHEN** the provider refuses a hold deletion at expiry
- **THEN** the slot shows "release pending" and the next tick retries it

### Requirement: Lost Detection and Booked Elsewhere

ID: REQ-calendar-time-asks-009
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The job SHALL mark a placed slot `lost` with reason `now_busy` when a busy window other than the
hold's own event now overlaps it. It SHALL mark a slot `lost` with reason `owner_deleted` or
`owner_moved` only when the calendar sync is fresh and complete under the calendar sync freshness
gate; a stale or partial sync SHALL conclude nothing. It SHALL set the ask to `booked_elsewhere` and
release its holds when a projected event in the window lists the counterparty's address.

#### Scenario: A new event over a held slot
- **WHEN** the owner adds an event overlapping a held slot
- **THEN** the slot becomes `lost(now_busy)`

#### Scenario: A deleted hold on a stale sync
- **WHEN** a hold is missing from the projection but the sync is stale
- **THEN** no slot changes state

#### Scenario: A deleted hold on a fresh sync
- **WHEN** a hold is missing from a fresh complete sync
- **THEN** the slot becomes `lost(owner_deleted)`

#### Scenario: The owner booked it themselves
- **WHEN** a projected event in the window lists the counterparty
- **THEN** the ask becomes `booked_elsewhere` and its holds are released

### Requirement: Stale Ask Owner Condition and Tick Health

ID: REQ-calendar-time-asks-010
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

When every offered slot of an ask is lost, the job SHALL raise exactly one `calendar:time_ask_stale`
owner condition for that ask through the owner-conditions reconciler, and SHALL resolve it on the next
tick that finds the ask changed. The job SHALL reconcile only after a complete scan, SHALL report each
tick through `record_tick` and SHALL call `mark_tick_incomplete` when a scan did not finish, so health
never reads a partial tick as clean.

#### Scenario: All slots lost
- **WHEN** every slot of an offered ask is lost
- **THEN** one owner condition exists for it, and the next tick that finds it resolved clears it

#### Scenario: An incomplete scan reconciles nothing
- **WHEN** a tick's scan does not complete
- **THEN** no condition is raised or resolved and the tick is marked incomplete

### Requirement: The Asked-for-Your-Time Strip and Held Blocks

ID: REQ-calendar-time-asks-011
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The calendar opener SHALL show an "Asked for your time" strip listing each open ask with the
counterparty name, how many slots are held (n/3), the expiry countdown and the offer composer. The
time grid SHALL draw each placed hold as a hatched tentative block labelled "Held for <name> n/3". When
the time-ask read reports `available=false`, the strip SHALL read "Asks unavailable" and SHALL NOT show
the empty sentence. Every action on the strip SHALL be reachable from the keyboard.

#### Scenario: The strip names the open asks
- **WHEN** two asks are open with three and two placed holds
- **THEN** the strip lists both with "3/3" and "2/3" and their countdowns

#### Scenario: A failed read is not an empty strip
- **WHEN** the time-ask table is unavailable
- **THEN** the strip shows "Asks unavailable", never "nothing waiting"

### Requirement: No Outbound Effect

ID: REQ-calendar-time-asks-012
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

This capability SHALL NOT send any message, create a calendar event with an attendee, parse a
counterparty's reply or bind an answer to an ask in this change. The owner copies the rendered text
and sends it themselves. `delivery="send"`, `calendar_time_ask_open`, `calendar_time_ask_answer`,
`calendar_time_ask_for_origin` and booking are later slices that wait on the goal-runtime switch.

#### Scenario: No attendee write exists
- **WHEN** the ask flow runs end to end in tests
- **THEN** no provider write carries an attendee and no outbound message is attempted
