## MODIFIED Requirements

### Requirement: Find Free Slots Tool

ID: REQ-module-calendar-063
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The module SHALL register an MCP tool `calendar_find_free_slots` that turns free/busy data into ranked open time slots. It is a read-only availability tool: it proposes slots and never creates, updates, or deletes an event. The module SHALL also provide a pure function `offer_slots` beside the free-slot tiling that picks a small, spread-out offer from the same free gaps (see the `calendar-time-asks` capability); `calendar_find_free_slots` itself keeps its earliest-first ranking.

#### Scenario: Rank open slots over a search window

- **WHEN** `calendar_find_free_slots` is called with a `duration_minutes`, a `search_start`/`search_end` window, optional `calendar_ids`, and optional structured `constraints`
- **THEN** it queries `get_free_busy` over the window, subtracts the busy windows to obtain free gaps, splits each gap into `duration_minutes`-sized candidate slots, and returns them ranked earliest-first (constraint-matching slots preferred)
- **AND** at most `limit` slots are returned
- **AND** no event is created, updated, or deleted as a side effect

#### Scenario: Slots respect owner scheduling preferences

- **WHEN** `calendar_find_free_slots` runs and owner scheduling-availability preferences are configured
- **THEN** returned slots lie within the owner's allowed meeting hours and days and do not overlap any no-meeting block
- **AND** when no owner preferences row exists, only busy-window subtraction and the search window constrain the results

#### Scenario: Slots respect the minimum notice preference

- **WHEN** the calendar module config carries `time_asks.min_notice_hours` (default 18)
- **THEN** `offer_slots` returns no slot that starts sooner than that many hours after the call
- **AND** `calendar_find_free_slots` is unaffected by `min_notice_hours`

#### Scenario: An offer is spread across days and parts of the day

- **WHEN** `offer_slots` is called with `k=3` over free gaps on several local days
- **THEN** it returns at most one slot per local day, preferring different parts of the day, with deterministic tie-breaks
- **AND** it returns a `slot_set_digest` that changes when the slots or the free/busy fetch bucket change
- **AND** it performs no provider call and no LLM call

#### Scenario: Natural-language constraints are pre-parsed into structured form

- **WHEN** a caller wants constraints like "mornings only" or "avoid Fridays"
- **THEN** the caller passes them as structured `constraints` (e.g. part-of-day, avoided weekdays) and the deterministic finder applies them
- **AND** the finder itself performs no LLM call

#### Scenario: Fully busy window returns no slots

- **WHEN** `calendar_find_free_slots` is called and the search window contains no gap long enough for `duration_minutes`
- **THEN** an empty slots list is returned (fail-open, not an error)

#### Scenario: Provider failure returns a structured module error

- **WHEN** the provider free/busy lookup fails with an authentication or request error
- **THEN** the tool returns its structured error dictionary with `status="error"`, an empty `slots` list, the requested `duration_minutes`, and the resolved `calendar_ids`
- **AND** the tool does not create, update, or delete a calendar event
- **AND** any diagnostic error text remains subject to the module's existing credential-redaction contract

## ADDED Requirements

### Requirement: Time-Ask Hold Writer

ID: REQ-module-calendar-064
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The module SHALL provide a deterministic hold writer, used by the time-ask ledger and reached only through the owner-authority time-ask tools in this change, that creates one private hold per offered slot on the Butlers subcalendar only. A hold SHALL be created with status `tentative`, opaque transparency and no attendees; its title SHALL be composed by the server from the owner-verified entity name and the offered slot count (`n/<m>`); and it SHALL carry the private properties `butler_generated`, `butlers_time_ask`, `butlers_time_ask_slot` and the slot's original `butlers_time_ask_start` and `butlers_time_ask_end` (ids and timestamps only). Creation SHALL be idempotent through the module's mutation idempotency key over the ask, revision and slot number: an applied record is reused and a retry sends no second create. Nothing SHALL be passed to the provider as a caller-chosen event id or request id. A hold SHALL keep the provider's default opaque transparency. A hold's provider event exposes the ask id and slot marker (ids only) so an orphaned hold can be found. The writer SHALL delete a hold by the provider event id it recorded, but only after reading the event back and finding it an untouched hold (tentative, no attendee, the slot's own start and end, a server-composed hold title); an event the owner touched is left alone and its slot becomes `converted`. It SHALL treat a hold already absent as released. The provider's event listing SHALL be followable through the provider's page token so that a caller can read a window to its last page.

#### Scenario: A hold lands on the Butlers subcalendar

- **WHEN** the writer creates a hold for slot 2 of revision 1 of an ask
- **THEN** the provider receives one tentative, opaque, attendee-less event on the Butlers subcalendar carrying the three private properties, created once under the idempotency key for ask, revision 1, slot 2
- **AND** no event is written to the primary calendar

#### Scenario: A retried create returns the same event

- **WHEN** the writer is called twice with the same request id
- **THEN** one provider event exists and both calls report its id

#### Scenario: An owner-edited hold is not deleted

- **WHEN** the writer is asked to release a hold that now has an attendee
- **THEN** the event is left in place and the slot is reported `converted`

#### Scenario: Deleting an absent hold is not an error

- **WHEN** the writer is asked to delete a hold the provider no longer has
- **THEN** the call reports it released and raises no error
