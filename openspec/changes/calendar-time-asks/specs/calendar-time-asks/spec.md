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
`released`, `converted`, `lost`, `failed` or `unknown`) and a nullable `lost_reason` (`owner_deleted`,
`owner_moved`, `now_busy` or `expired`). No column SHALL hold third-party free text. The open-ask cap
(default 6) and the placed-hold cap (default 18) SHALL be values of the calendar module configuration
(`time_asks.open_cap`, `time_asks.hold_cap`), beside `time_asks.hold_hours` (default 72) and
`time_asks.min_notice_hours` (default 18) and `time_asks.orphan_grace_minutes` (default 15); they are not `runtime_config` values.
A `draft` SHALL expire 72 hours (`time_asks.hold_hours`) after its `created_at`, by the sweep of
REQ-calendar-time-asks-008, and an expired draft SHALL NOT count toward the open-ask cap even before the
sweep reaches it. Every state change SHALL be a compare-and-set on `version` and SHALL append a receipt.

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

The system SHALL pick the offered slots with a pure function `offer_slots(free, *, now, k=3,
min_notice, display_timezone, bucket)` beside the free-slot tiling in the calendar module, with no model and no provider call. It
SHALL return at most `k` slots, at most one per local day, preferring different parts of the day
(morning, afternoon, evening) over the same part twice, and SHALL honor the owner's scheduling
preferences (applied by the free-slot tiling it reads from) and the module's `time_asks.min_notice_hours`
(default 18) so that no slot starts sooner than that after the call. Ties SHALL break deterministically (earlier day first, then the part-of-day order,
then earlier start). The result SHALL carry a `slot_set_digest`, the SHA-256 of the slots and the
free/busy fetch bucket they were computed from. When the window holds fewer than `k` usable days, the
function SHALL return as many slots as it found, including none.

Every offered slot SHALL start on a 15-minute boundary with seconds and microseconds at zero, however
the window's start was given (a window starting at "now" carries fractional seconds, and a busy window
can end at any second): the free-slot tiling used for an offer rounds each gap start and each slot end
up to the next boundary, while the shared `calendar_find_free_slots` tool keeps its existing tiling.
Times the system stamps on a hold, or compares with what the provider reads back, SHALL be compared at
whole-second precision, because a provider returns whole seconds.

#### Scenario: Slots are aligned
- **WHEN** an offer is previewed from a window that starts at 10:23:17.483912
- **THEN** every slot starts on a 15-minute boundary with zero seconds, and the copy text shows times such as 10:30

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
never on the owner's primary calendar. A hold SHALL be tentative, SHALL keep the provider's default opaque transparency (so free/busy reports
it busy), SHALL have no attendees,
and SHALL carry a server-composed title `Held · <entity display name> (n/<m>)` where the name is the
owner-verified entity name, `m` is the number of slots offered (one to three) and nothing else comes
from the counterparty. A hold SHALL carry the private
properties `butler_generated=true`, `butlers_time_ask=<ask_id>` and
`butlers_time_ask_slot=<ask>:<revision>:<n>`. Hold creation SHALL be idempotent through three mechanisms.
First, before creating a hold the writer SHALL look the slot up on the Butlers calendar by that slot key
and SHALL adopt a matching event instead of creating one, so a provider timeout or 5xx after which the
provider created the event anyway never yields a duplicate; a create whose outcome is unknown SHALL mark
the slot `unknown`, not `failed`, and a lookup that fails SHALL create nothing. Second, placement SHALL be
serialized per ask, so two concurrent offers of one ask cannot both place holds. Third, the module's
mutation idempotency key (`_mutation_idempotency_key` over the ask, revision and slot number, recorded
in `calendar_action_log`): an applied record is reused and no second create is sent. Nothing SHALL be
passed to the provider as a caller-chosen event id or request id. A crash between the provider create
and the ledger write can still leave a hold the ledger does not record; the orphan sweep of
REQ-calendar-time-asks-008 finds and deletes it, so no hold stays on the calendar indefinitely. A hold SHALL live
for `time_asks.hold_hours` (default 72) from the offer and the ask's `hold_expires_at` SHALL record it.

#### Scenario: Offering places three private holds
- **WHEN** an owner offers an ask with three slots
- **THEN** three tentative opaque events exist on the Butlers subcalendar with the private properties
  above, none on the primary calendar and none with an attendee

#### Scenario: A create whose outcome is unknown is adopted
- **WHEN** a hold create times out after the provider created the event and the offer is retried
- **THEN** the retry finds the event by its slot key, adopts it and creates no second event

#### Scenario: Concurrent offers place one set of holds
- **WHEN** two offers of the same ask run at once
- **THEN** one places the holds and the other is refused as in progress

#### Scenario: Repeating an offer creates no new event
- **WHEN** the same offer revision is submitted twice
- **THEN** the provider holds the same three events and the second call sends no create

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

The workspace list SHALL NOT draw an untouched hold a second time (the strip and the hatched block
draw it), and SHALL NOT hide anything else. A projected event is left out of the list only when it
carries the hold's `time_ask_id`, sits on a calendar with the Butlers role, is `tentative`, has no
attendee and still starts and ends at the original times stamped on it as private properties
(`butlers_time_ask_start`, `butlers_time_ask_end`; the test reads the event alone, so every butler
schema that projects the same event judges it alike, whichever schema holds the ledger); a hold the owner moved to another calendar, confirmed, or turned into a meeting is the
owner's event and SHALL appear like any other.

#### Scenario: A touched hold still shows
- **WHEN** a hold is moved to the primary calendar, dragged to another time, gains an attendee, or is confirmed
- **THEN** the workspace list shows it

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
`POST .../time-asks/{id}/offer` (naming `slot_set_digest`, the ask `version` and `delivery="copy"`) and
`POST .../time-asks/{id}/withdraw`. Posting an `ask_id` to the open route refreshes that draft's
preview; a re-offer of an offered ask is a later slice. The routes SHALL reach the ledger and the
provider through three owner-authority butler tools (`calendar_time_ask_preview`,
`calendar_time_ask_offer`, `calendar_time_ask_withdraw`), declared `administer` with owner authority so
no model context holds them, as the accept-proposal route does. An offer, including a retry that resumes a draft, SHALL check the ask `version` and the hold cap. A
refresh of a draft (the open route with an `ask_id`) that names a different counterparty SHALL be refused
with `counterparty_changed`. An offer SHALL recompute the slots, and when the digest differs from the
one shown SHALL answer 409, place nothing and return the new slots. Any `delivery` other than `copy`
(including `send`) SHALL be refused with 422 until a later slice enables it. An ask SHALL be refused, with a typed reason, when
the counterparty is unresolved, when person posture is `no_contact` or `deceased`, or when a cap would be
exceeded (the refusal then lists the oldest open asks). The open-ask cap is exceeded by an ask that
would make the open count greater than the cap; the hold cap by an offer that would make the placed
count greater than the cap. An offer with no slot to place SHALL be refused with `no_slots` and place
nothing.

#### Scenario: A non-owner caller is refused
- **WHEN** a request without owner authority calls any time-ask route
- **THEN** it is refused and no row or hold changes

#### Scenario: A stale digest places nothing
- **WHEN** the owner offers after the calendar changed and the recomputed digest differs
- **THEN** the route answers 409, no provider write happens, and the response carries the new slots

#### Scenario: Posture and caps refuse with a reason
- **WHEN** the counterparty is marked `no_contact`, or six asks are already open and a seventh is opened
- **THEN** the route refuses with a typed reason and holds nothing

#### Scenario: The hold cap refuses the offer that would exceed it
- **WHEN** eighteen holds are placed and an offer would place one more
- **THEN** the offer is refused with `hold_cap` and nothing is placed

#### Scenario: Nothing to offer
- **WHEN** an offer finds no slot (the window is full)
- **THEN** it is refused with `no_slots`, no hold is placed and no provider create is sent

#### Scenario: A missing table reads as unavailable
- **WHEN** the time-ask table does not exist
- **THEN** `GET /api/calendar/workspace/time-asks` answers 200 with `available=false`, no items and `sources_degraded`, never a 500

#### Scenario: Withdraw releases the holds
- **WHEN** the owner withdraws an offered ask
- **THEN** its state becomes `withdrawn` and its placed holds are deleted

### Requirement: Template-Rendered Copy Text

ID: REQ-calendar-time-asks-006
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The reply text the owner copies SHALL be rendered by the server from the `time_offer` template, with
typed slots only: `first_name` from the verified entity, `slots` (the one to three offered slots as dates
and times with a timezone label) and `duration`. `duration` renders whole hours as `1 hour` or
`<n> hours` and anything else as `<n> minutes` (`30 minutes`, `90 minutes`). No model text and no third-party text SHALL enter the body. The
default template SHALL read:

```
Hi {first_name}, I could do {duration} on {slots}. Let me know which suits you.
```

where `{slots}` joins the slots as `A, B or C` for three, `A or B` for two. With one slot the text
SHALL read `Hi {first_name}, I could do {duration} on {slot_1}. Does that work for you?`. No slot is
rendered for zero slots; that offer is refused (REQ-calendar-time-asks-005). A slot SHALL render like `Tue 3 Feb, 14:30 CET`.
Replacing the default with an owner-authored `time_offer` template from the standing-reply template
store is deferred to a later slice; this change renders the default only.

#### Scenario: The body equals the template render
- **WHEN** the preview renders the copy text for three slots
- **THEN** the body equals the template render byte for byte, each slot carries a timezone label, and
  no text from any counterparty message appears

#### Scenario: One slot uses the one-slot form
- **WHEN** the offer holds a single 30-minute slot
- **THEN** the body is `Hi Priya, I could do 30 minutes on Tue 8 Dec, 14:30 UTC. Does that work for you?`

### Requirement: A Failed Hold Leaves a Draft, Not a Half Offer

ID: REQ-calendar-time-asks-007
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

When any hold create fails, the ask SHALL move to `draft` with the failed slots marked `failed`,
nothing SHALL be copied or reported as offered, already placed holds SHALL stay with their expiry
set, and a retry SHALL be idempotent per mutation idempotency key and complete the missing holds once. A retry
SHALL first re-read free/busy and confirm every unplaced slot is still free (the ask's own placed holds
excluded); when one is not, it SHALL answer 409 with the new slots and place nothing, never placing
recorded slots blindly. An ask SHALL
NOT be marked `offered` before every hold is `placed`. When free/busy cannot be read, the preview SHALL
return `available=false`, no slots and no claim that the owner is busy.

#### Scenario: Second hold fails
- **WHEN** the second of three hold creates fails
- **THEN** the ask is `draft`, the first hold is placed, the second is `failed`, nothing is offered,
  and a retry places the second and third and marks the ask `offered`

#### Scenario: A retry after the calendar changed
- **WHEN** a retry follows a partial failure and an unplaced slot is no longer free
- **THEN** the route answers 409 with the new slots and places no hold

#### Scenario: Free/busy outage
- **WHEN** the free/busy lookup raises an authentication or request error
- **THEN** the preview returns `available=false` and no slots

### Requirement: Expiry and Release

ID: REQ-calendar-time-asks-008
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

A deterministic, zero-model job `calendar_time_asks` SHALL release every placed hold whose ask has
reached `hold_expires_at`, and set the ask to `expired`; the same pass SHALL expire a `draft` 72 hours after its `created_at`. The one quiet digest line for expiry is deferred to the slice that
wires time asks to the delivery ledger; until then the job returns and logs the counts. A hold that
fails to delete SHALL be retried on the next tick, SHALL stay visible as "release pending", and SHALL
never be reported as released. The job SHALL release every hold of an ask that reaches `declined`,
`withdrawn`, `booked` or `booked_elsewhere` without owner action.

Nothing SHALL delete an event the owner touched. Before any delete (release, lost or orphan) the
event SHALL be read back from the provider and deleted only while it is still an untouched hold:
`tentative`, no attendee, the slot's own start and end, and a server-composed hold title. An event that
is not (an attendee was added, it was moved, retitled or confirmed) SHALL be left in place and its slot
set to `converted`. An event the provider no longer has counts as released. A hold the owner deleted or
moved SHALL never be deleted for that reason: `lost(owner_deleted)` has nothing to delete and
`lost(owner_moved)` is the owner's own placement.

The job SHALL also find and delete an orphaned hold: an untouched event on the Butlers calendar that carries the
private property `butlers_time_ask` (an id, never third-party text) and that nothing keeps. Kept are:
the event id recorded on any slot of an ask that is not closed, or on a `placed`, `converted` or
`lost(owner_moved)` slot; and the slot key (`butlers_time_ask_slot`) of every slot of an open ask that
records no event id, including `pending`, `failed` and `unknown` slots, whose create outcome may not be
known yet. It SHALL delete one only when it is older than
`time_asks.orphan_grace_minutes` by the provider's created time (an event of unknown age is kept, so a
hold whose ledger write is in flight is never deleted) and only after a complete listing of the
open-ask horizon (one day back to 31 days ahead, in week-sized requests, each followed through every
`pageToken` page to the last). A listing that failed, cannot page, or never reaches its last page SHALL
delete nothing and SHALL mark the orphan pass incomplete. That incompleteness SHALL NOT stop the stale-ask
condition of REQ-calendar-time-asks-010 from reconciling, because that condition does not read the
listing. A 404 or 410 on delete counts as gone; a refused delete is retried on the next tick.

#### Scenario: A duplicate left by a crash is deleted
- **WHEN** a crash between a provider create and its ledger write was followed by a retry, leaving an
  event the ledger does not record, and the event is older than the grace window
- **THEN** the tick deletes that event and keeps the recorded hold

#### Scenario: A young hold is kept
- **WHEN** an unrecorded hold is younger than the grace window
- **THEN** it is not deleted

#### Scenario: A partial listing deletes nothing
- **WHEN** the Butlers-calendar listing fails or never reaches its last page
- **THEN** no orphan is deleted and the tick is marked incomplete
- **AND** the stale-ask condition still reconciles from the rest of the pass

#### Scenario: A long listing is read to the end
- **WHEN** the Butlers calendar holds more events in a week than one page returns
- **THEN** every page is read before any orphan is chosen

#### Scenario: An orphan the owner touched is kept
- **WHEN** an unrecorded hold has gained an attendee
- **THEN** it is not deleted

#### Scenario: An unknown slot's hold is kept
- **WHEN** a slot of an open ask is `unknown` and records no event id
- **THEN** an event carrying that slot key is not deleted as an orphan

#### Scenario: Expiry deletes the holds
- **WHEN** the tick runs after `hold_expires_at`
- **THEN** the three holds are deleted and the ask is `expired`

#### Scenario: An owner-edited hold survives expiry
- **WHEN** the owner added an attendee to a hold and the ask then expires
- **THEN** that event is not deleted and its slot becomes `converted`, and the other holds are deleted

#### Scenario: A failed delete stays pending
- **WHEN** the provider refuses a hold deletion at expiry
- **THEN** the slot shows "release pending" and the next tick retries it

### Requirement: Lost Detection and Booked Elsewhere

ID: REQ-calendar-time-asks-009
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The job SHALL mark a placed slot `lost` with reason `now_busy` when a busy window from another owner calendar's
projection (never the hold's own event) now overlaps it, and SHALL delete its hold first, as
REQ-calendar-time-asks-008 allows, leaving the slot `placed` for a retry when the delete fails and
marking it `converted` instead of `lost` when the owner touched the hold. It SHALL mark a slot `lost` with reason `owner_deleted` or
`owner_moved` only when the calendar sync is fresh and complete under the calendar sync freshness
gate; a stale or partial sync SHALL conclude nothing. Neither of those reasons deletes anything. It SHALL set the ask to `booked_elsewhere` and
release its holds when a projected event in the window lists the counterparty's email (from `public.entity_info`,
type `email`) and is not a quarantined invitation.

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
owner condition for that ask through the owner-conditions reconciler, and SHALL resolve it on the first complete tick
where the ask is no longer all-lost (a re-offer placed holds, or the ask was withdrawn, expired, booked
or closed). The pass runs in the butler that owns the ledger (the tool `calendar_time_ask_sweep`); the
dashboard-api job calls it and owns the condition and the tick health. The job SHALL reconcile only after a complete scan, SHALL report each
tick through `record_tick` and SHALL call `mark_tick_incomplete` when a scan did not finish, so health
never reads a partial tick as clean.

#### Scenario: All slots lost
- **WHEN** every slot of an offered ask is lost
- **THEN** one owner condition exists for it, and the first complete tick that finds the ask not
  all-lost resolves it

#### Scenario: An incomplete scan reconciles nothing
- **WHEN** a tick's scan does not complete
- **THEN** no condition is raised or resolved and the tick is marked incomplete

### Requirement: The Asked-for-Your-Time Strip and Held Blocks

ID: REQ-calendar-time-asks-011
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The calendar opener SHALL show an "Asked for your time" strip listing each open ask with the
counterparty name, how many slots are held (n/<offered count>), the expiry countdown and the offer composer. The
time grid SHALL draw each placed hold as a hatched tentative block labelled "Held for <first name> n/<offered count>". When
the time-ask read reports `available=false`, the strip SHALL read "Asks unavailable" and SHALL NOT show
the empty sentence. Every action on the strip SHALL be reachable from the keyboard.

#### Scenario: The strip names the open asks
- **WHEN** two asks are open with three and two placed holds
- **THEN** the strip lists both with "3/3" and "2/3" and their countdowns

#### Scenario: Fewer than three slots
- **WHEN** an ask offered two slots and both are held
- **THEN** the strip reads "2/2" and the grid blocks read "n/2", never "n/3"

#### Scenario: A failed read is not an empty strip
- **WHEN** the time-ask table is unavailable
- **THEN** the strip shows "Asks unavailable", never "nothing waiting"

### Requirement: No Outbound Effect

ID: REQ-calendar-time-asks-012
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

This capability SHALL NOT send any message, create a calendar event with an attendee, parse a
counterparty's reply or bind an answer to an ask in this change. The owner copies the rendered text
and sends it themselves. `delivery="send"`, `calendar_time_ask_answer`, `calendar_time_ask_for_origin`, invite-and-await
(bu-5ii4gj.8.1) and booking are later slices that wait on the goal-runtime switch.

#### Scenario: No attendee write exists
- **WHEN** the ask flow runs end to end in tests
- **THEN** no provider write carries an attendee and no outbound message is attempted
