## ADDED Requirements

### Requirement: Effect-Attendee Record

ID: REQ-calendar-invite-await-001
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

A committed calendar create or update effect of a goal SHALL record, beside the effect row, the
attendees the call named after recipient resolution and the provider event it produced. A record row
SHALL carry the effect id, the `attendee_ref` (the resolved entity id, never an address), a
`resource` flag for a room or equipment calendar, and the provider event reference from the effect's
receipt. An attendee that resolves to no entity SHALL NOT be recorded and SHALL NOT be waitable. The
event reference is an internal column: no tool result, label, prompt or owner card SHALL expose it. A row SHALL be written once, in the
transaction that commits the effect, and SHALL never change. No column SHALL hold an address, a
display name, an attendee comment or any other third-party text. An effect that is not a calendar
create or update, or that named no attendee, SHALL record nothing.

#### Scenario: A committed invite records its attendee

- **WHEN** a goal's calendar create with one attendee commits
- **THEN** one record row names the effect, that attendee's opaque ref and the created event
- **AND** it holds no address or name

#### Scenario: A resource attendee is flagged

- **WHEN** the attendee is a room or equipment calendar
- **THEN** its row carries the `resource` flag

### Requirement: Effect Echo From Explicit Responses

ID: REQ-calendar-invite-await-002
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The calendar domain SHALL report a typed `effect_echo` for each recorded attendee of a goal's
effect, derived from the projection's attendee `response_status` only when that status is
**explicit**: the provider sent it as a response, as the existing explicit-versus-default flag
distinguishes. A default `needsAction` SHALL never produce an echo. An echo SHALL carry the
`effect_id`, the `attendee_ref`, a `revision`, and one value of the closed set `accepted`,
`declined`, `tentative` or `cancelled` (the event was deleted or the attendee removed). The
`revision` SHALL increase by one each time the explicit value for that `(effect_id, attendee_ref)`
changes, and an echo SHALL be keyed by `(effect_id, attendee_ref, revision)`, so a redelivery is the
same echo. An echo SHALL carry no comment, no address and no other text. A `resource` attendee
SHALL never produce an echo. The goal ledger SHALL keep the current echo per
`(effect_id, attendee_ref)`, not a log.

#### Scenario: An explicit accept is echoed once

- **WHEN** the projection shows the attendee's explicit `accepted`
- **THEN** one echo `accepted` at revision 1 exists for the effect and attendee
- **AND** projecting the same value again changes nothing

#### Scenario: A default needs-action is never echoed

- **WHEN** the attendee's status is the provider's default `needsAction`
- **THEN** no echo exists

#### Scenario: A flipped response is a new revision

- **WHEN** an explicit `accepted` later becomes an explicit `declined`
- **THEN** the echo for that attendee is `declined` at revision 2

#### Scenario: A deleted event is cancelled

- **WHEN** the owner deletes the event the effect created
- **THEN** the echo for each attendee is `cancelled`

### Requirement: Attendee-Response Leaf

ID: REQ-calendar-invite-await-003
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The closed predicate language SHALL gain the leaf `attendee_response {effect_id, attendee_ref,
response_in}`, where `effect_id` is a canonical UUID, `attendee_ref` is an opaque ref as recorded,
and `response_in` is a non-empty subset of `accepted`, `declined`, `tentative` and `cancelled` without
repeats. The leaf SHALL count toward the existing depth, leaf and size bounds. It SHALL be a
goal-own leaf, needing no approval, and its source SHALL be a new goal source for effect echoes. The
three validators of the language (`conditions/predicate.py`, `perception_private.valid_predicate` in
`scripts/init-db.sql`, and the core migration that replaces the `core_322` function) SHALL accept and
refuse the same predicates, proven by a contract test over one shared case table that runs each
case through the Python and the SQL validator in both directions.

#### Scenario: A well-formed leaf is accepted

- **WHEN** a predicate holds one `attendee_response` leaf with `response_in = [accepted]`
- **THEN** all three validators accept it

#### Scenario: An unknown value is refused

- **WHEN** `response_in` holds a value outside the four
- **THEN** all three validators refuse it

### Requirement: Registration Checks Name Only The Goal's Own Invite

ID: REQ-calendar-invite-await-004
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

`goal__wait_until` SHALL refuse with reason `resource`, recording nothing, a predicate with an
`attendee_response` leaf whose `effect_id` is not a committed calendar create or update effect of
this goal, whose `attendee_ref` is not one of that effect's recorded attendees, or whose attendee is a
`resource` attendee. A child SHALL be refused `capability`, as for every wait. The grant and the
registration snapshot SHALL be derived from the goal's ledger rows, never from the model: the leaves
a wait may name are the goal's own recorded invites and attendees. A response already echoed when the
wait is registered SHALL count in the registration snapshot, so an accept that arrived first fires at
registration.

#### Scenario: A foreign effect is refused

- **WHEN** a leaf names another goal's invite effect
- **THEN** the call is refused `resource` and nothing is recorded

#### Scenario: A foreign attendee is refused

- **WHEN** a leaf names an attendee the effect did not invite
- **THEN** the call is refused `resource`

#### Scenario: A resource attendee is refused

- **WHEN** a leaf names a room attendee
- **THEN** the call is refused `resource`

### Requirement: Echo Feed And Wake Label

ID: REQ-calendar-invite-await-005
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The goal-event feed SHALL pull the current echoes of a waiting goal's recorded effects from the
calendar domain through the broker's domain protocol, as `sync_parked` pulls the domain's decisions
(a new `Domains.effect_echoes(domain, goal_id, effect_ids)`, answering ids and enum values only),
store them, and map each to a condition event for the leaf, with an event id derived
from the source, effect, attendee, value and revision and a position from the echo's last change. A
feed-triggered wake from an echo SHALL carry an **exposed** label whose principal is that attendee, so
the woken lead's first call is already under exposure and any message to a person parks. A fire whose
event holds no label SHALL join `unknown` as for any unlabelled producer. The feed and the leaf SHALL
ship dark behind `WAIT_UNTIL_LIVE`: until bu-dhloi1.305 PR5 sets that flag and calls the feed in the
sweep, no echo wakes or settles any goal.

#### Scenario: An echo is one event

- **WHEN** the same echo is fed twice
- **THEN** the leaf sees one event and fires at most once

#### Scenario: A decline wakes an exposed lead

- **WHEN** a goal waits on `declined` and the attendee declines
- **THEN** exactly one lead launches and its label is exposed to that attendee
- **AND** a message it tries to send parks

#### Scenario: Dark means inert

- **WHEN** `WAIT_UNTIL_LIVE` is off
- **THEN** no echo is fed and `goal__wait_until` is not offered

### Requirement: Settle On Accept With No Model Launch

ID: REQ-calendar-invite-await-006
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

A wait whose predicate names an accept-only `attendee_response` leaf as its settle leaf SHALL, when
that leaf is the only true leaf of the fire, complete the goal deterministically through the settle
resolve and SHALL launch no model session. The recorded outcome SHALL be `completed` from a fixed
template carrying identifiers only, and its evidence SHALL cite the create effect and the echo
revision. A fire in which any other leaf is true SHALL wake a lead as an ordinary conditions wait
does. The settle path SHALL record the echo it relied on, so a later reader can tell which revision
closed the goal.

#### Scenario: Accept settles the goal

- **WHEN** a goal waits on its invite's `accepted` and the attendee explicitly accepts
- **THEN** the goal completes with no lead launched
- **AND** its outcome cites the effect and the echo revision

#### Scenario: Another true leaf wakes a lead

- **WHEN** the accept and a deadline leaf are both true in one fire
- **THEN** a lead is woken rather than the goal being settled silently

### Requirement: Decline, Tentative, Deadline And Cancellation

ID: REQ-calendar-invite-await-007
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

A `declined` echo SHALL wake one exposed lead when the wait names it; that lead may read free time,
and any move that names an attendee parks for the owner. A `tentative` echo SHALL fire only a wait
that names it, and by default a wait keeps waiting through it. A wait with no response by its
deadline SHALL expire and wake the lead once, as every wait does. A `cancelled` echo (the owner
deleted the event) SHALL be reported to the goal as a fire when the wait names it and otherwise
SHALL end the goal honestly rather than leave it waiting on an event that no longer exists.

#### Scenario: Tentative keeps waiting by default

- **WHEN** a wait names only `accepted` and the attendee answers `tentative`
- **THEN** nothing fires and the goal keeps waiting

#### Scenario: The deadline wakes the lead once

- **WHEN** the deadline passes with no explicit response
- **THEN** the envelope expires and the lead wakes once

#### Scenario: A deleted event ends the goal honestly

- **WHEN** the owner deletes the invited event while the goal waits and no leaf names `cancelled`
- **THEN** the goal ends with a recorded reason and does not wait forever

### Requirement: A Response Can Flip

ID: REQ-calendar-invite-await-008
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

Unlike a decision or a settled effect, an RSVP can change. The leaf SHALL bind the echo **revision**
it was registered against, and `goal__wait_again` SHALL arm the next generation against the next
revision, so an old value fed again never fires a new wake. When an `accepted` response flips to
`declined` after the goal settled on it, the system SHALL raise a new owner-visible condition
naming the goal and the effect (ids only) and SHALL NOT reopen the goal or send anything.

#### Scenario: An old revision cannot wake the next generation

- **WHEN** a generation fired on revision 1 and the next generation registers
- **THEN** feeding revision 1 again does not fire

#### Scenario: A flip after settle is shown, not acted on

- **WHEN** an accepted response becomes declined after the goal completed
- **THEN** the owner sees one new condition and the goal stays completed

### Requirement: Stop And Content Boundary

ID: REQ-calendar-invite-await-009
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

Stop SHALL cancel the wait envelope and the goal's condition instance in one transaction, as it
does for every wait, and a stopped goal SHALL ignore a later echo. No echo, record row, label, log
line, outcome or owner condition of this capability SHALL contain an attendee's address, display
name, comment or any other third-party text; they carry ids, enum values and revisions only.

#### Scenario: Stop leaves nothing to fire

- **WHEN** the owner stops a goal waiting on its invite and the attendee then accepts
- **THEN** no wake and no settle occurs

#### Scenario: No third-party text is stored

- **WHEN** the attendee's response carries a comment
- **THEN** the comment is stored nowhere by this capability
