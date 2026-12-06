## ADDED Requirements

### Requirement: Effect-Attendee Record

ID: REQ-calendar-invite-await-001
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

A committed calendar create or update effect of a goal SHALL record, beside the effect row, one row
per waitable attendee the call named, and the provider event it produced. A row SHALL carry the
effect id, the `attendee_index` (the zero-based position in the attendee list the lead passed, used
for labels only), an `attendee_ref`, a `key_version`, and the provider event reference from the
effect's receipt. The `attendee_ref` SHALL be the keyed HMAC-SHA256 of `invite_attendee:v1:` +
lower-cased, trimmed address under its own key `INVITE_ATTENDEE_REF_KEY`, never `OWNER_OUTBOUND_DEDUP_KEY`.
The key SHALL live in the shared credential store and be resolved with `env_fallback=False`, once
at startup, as `connectors/owner_outbound_events.py` resolves its dedup key (bu-szrvwu). A missing key
SHALL fail closed: the broker SHALL record no row, so a wait on that attendee is refused `resource`.
Rotating the key SHALL NOT rehash stored refs; every row carries the `key_version` it was written
under, and a row whose version is not the producer's current key reads `unknown` (REQ-005), never
false or silence. No row SHALL hold an address, a display name, a comment or an entity id.

Entity ids only was the stricter form and is dropped for one reason: the Switchboard role can
resolve only the owner (`public.resolve_owner_triple` returns owner matches only), so the broker
cannot turn a third party's address into an entity id, and a new definer to do so would be a new
`public` privilege over third-party identity. The keyed ref stores no entity and no address and needs
no resolution.

The owner's own attendee entry (the address that resolves to the owner by the same owner match the
broker already uses) and any room or equipment address (`@resource.calendar.google.com`) SHALL NOT
be recorded or waitable. The event reference is an internal column that no tool result, label,
prompt or owner card exposes. A row SHALL be written once, in the transaction that commits the effect,
and never change. An effect that is not a calendar create or update, or that named no attendee,
SHALL record nothing.

#### Scenario: A committed invite records its attendee

- **WHEN** a goal's calendar create with one third-party attendee commits
- **THEN** one row names the effect, index 0, a keyed ref, the key version and the created event
- **AND** it holds no address, name or entity id

#### Scenario: A room and the owner are never recorded

- **WHEN** an attendee is a room or equipment calendar, or the owner's own address
- **THEN** no row exists for it and a wait naming its index is refused `resource`

#### Scenario: No key records nothing

- **WHEN** `INVITE_ATTENDEE_REF_KEY` is not provisioned
- **THEN** the effect commits, no attendee is recorded, and a wait on it is refused `resource`

#### Scenario: The ref is not reversible from a known address list

- **WHEN** a reader holds the stored refs and a list of candidate addresses but not the key
- **THEN** no candidate can be confirmed

### Requirement: Effect Echo From Explicit Responses

ID: REQ-calendar-invite-await-002
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The calendar domain SHALL answer, read-only and ids-and-enums-only (plus the event's end instant), the current state of each
recorded attendee ref of a goal's effect, matching the projected event's attendees by recomputing
the keyed ref, never by `attendee_index` (the provider does not keep attendee order stable). The
answer for a ref SHALL be one of `accepted`, `declined`, `tentative` (only when the provider sent it
as an explicit response, as the explicit-versus-default flag distinguishes), `cancelled` (the event
was deleted, or the attendee's ref is missing from an event that is still projected because the
attendee was removed), `needs_action` (present, default), or nothing (the event is not projected
yet, which is not the same as removed). With no
key the domain SHALL report unavailable, never nothing; a ref whose `key_version` is not the current
key SHALL read `unknown`. The goal ledger SHALL keep, per `(effect_id, attendee_index)`, the current
echo `(value, revision)` in `switchboard.effect_echoes`, which is where the producer persists, so the
revision stays monotonic across restarts and resyncs. The ledger SHALL advance the revision by one
when the answer changes between explicit values, and SHALL set the closed value `reset`, also one
revision up, when an explicit value is followed by `needs_action` (a move re-asks). `reset` SHALL
never be true for any leaf. A `needs_action` with no prior explicit value SHALL produce no echo. An
echo SHALL carry no comment, address or other text.

#### Scenario: An explicit accept is echoed once

- **WHEN** the projection shows the attendee's explicit `accepted`
- **THEN** one echo `accepted` at revision 1 exists and re-reading it changes nothing

#### Scenario: A default needs-action is never echoed

- **WHEN** the status is the provider's default and no explicit value preceded it
- **THEN** no echo exists

#### Scenario: A flipped response is a new revision

- **WHEN** an explicit `accepted` becomes an explicit `declined`
- **THEN** the echo is `declined` at revision 2

#### Scenario: E1, a stale accept after a move does not count

- **WHEN** an explicit `accepted` at revision 1 is followed by `needs_action` after the event moved
- **THEN** the echo is `reset` at revision 2 and an accepted leaf is false
- **AND** a later explicit `accepted` is revision 3 and fires

#### Scenario: E2, the revision survives a restart

- **WHEN** the feed restarts and re-reads the same explicit value
- **THEN** the stored revision is unchanged and no new event is produced

#### Scenario: A reordered attendee list still matches

- **WHEN** the provider returns the attendees in another order
- **THEN** each ref still reads its own attendee's answer

#### Scenario: A deleted event is cancelled

- **WHEN** the owner deletes the event the effect created
- **THEN** the echo for each attendee is `cancelled`

#### Scenario: A removed attendee is cancelled, not unprojected

- **WHEN** the event is still projected but an attendee's ref is no longer on it
- **THEN** that attendee's echo is `cancelled`, and an event not yet projected reports nothing

### Requirement: Attendee-Response Leaf

ID: REQ-calendar-invite-await-003
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The closed predicate language SHALL gain the leaf `attendee_response {effect_id, attendee_index,
response_in}`, where `effect_id` is a canonical UUID, `attendee_index` is an integer from 0 to 49,
and `response_in` is a non-empty subset of `accepted`, `declined`, `tentative` and `cancelled`
without repeats. The leaf carries no revision: the revision it is armed against lives in the
generation's registration cursor and instance, so the leaf stays immutable across generations (S2.2).
The leaf SHALL count toward the existing depth, leaf and size bounds, SHALL be a goal-own leaf needing
no approval, and its source SHALL be a new goal source for effect echoes. The three validators of the
language (`conditions/predicate.py`, `perception_private.valid_predicate` in `scripts/init-db.sql`,
and a new core migration that replaces the `core_322` function) SHALL accept and refuse the same
predicates, proven by a contract test over one shared case table run through the Python and the SQL
validator in both directions. The label of an echo SHALL name "attendee #n of effect X", never a
person.

#### Scenario: A well-formed leaf is accepted

- **WHEN** a predicate holds one `attendee_response` leaf with `response_in = [accepted]`
- **THEN** all three validators accept it

#### Scenario: An unknown value or a revision field is refused

- **WHEN** `response_in` holds a value outside the four, or the leaf carries a `revision`
- **THEN** all three validators refuse it

### Requirement: Registration Checks Name Only The Goal's Own Invite

ID: REQ-calendar-invite-await-004
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

`goal__wait_until` SHALL refuse with reason `resource`, recording nothing, a predicate with an
`attendee_response` leaf whose `effect_id` is not a committed calendar create or update effect of
this goal, or whose `attendee_index` is not one of that effect's recorded attendees (which excludes a
room). A child SHALL be refused `capability`, as for every wait. Registration SHALL add `cancelled`
to the fire set of every such leaf, whatever the model named. The grant and the registration
snapshot SHALL be derived from the goal's ledger rows, never from the model. A response already
echoed when the wait is registered SHALL count in the registration snapshot, and the revision it was
armed against SHALL be stored in the instance cursor.

#### Scenario: A foreign effect is refused

- **WHEN** a leaf names another goal's invite effect
- **THEN** the call is refused `resource` and nothing is recorded

#### Scenario: An unrecorded attendee or a room is refused

- **WHEN** a leaf names an index the effect did not record
- **THEN** the call is refused `resource`

#### Scenario: Cancelled is always in the fire set

- **WHEN** a wait names only `accepted`
- **THEN** the stored leaf's fire set also holds `cancelled`

### Requirement: Echo Feed And Wake Label

ID: REQ-calendar-invite-await-005
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

The goal-event feed SHALL pull the current echoes of a waiting goal's recorded effects from the
calendar domain through the broker's domain protocol, as `sync_parked` pulls the domain's decisions
(a new `Domains.effect_echoes(domain, goal_id, invites)`, read-only, ids, enum values and the
event's end instant only).
The domain SHALL answer only for effect ids recorded for that `goal_id` in `effect_attendees`. The
broker SHALL validate every reply item: a closed-enum value, an effect id, an
`attendee_index` among those recorded and an event end that is a timezone-aware timestamp or null
(the broker assigns revisions itself, so a reply carries none); it SHALL drop or refuse anything else and never coerce it. An
unreachable domain, a failed read, a missing key or a key-version mismatch SHALL evaluate to
`unknown` and report `system.dep.conditions`; it SHALL never read as "no echo" or as false, and after
a key rotation outstanding refs that no longer match read `unknown`. The feed SHALL stamp each echo's
label at ingestion from `effect_attendees`, so no unlabelled value reaches the evaluator; the label
principal SHALL be "attendee #n of effect X", with no address and no entity, and the principal SHALL
never be the owner. The feed SHALL store the echoes and map each to a condition event for the leaf,
with an event id derived from the source, effect, attendee, value and revision and a position from the
echo's last change. A feed-triggered wake from an echo SHALL carry an **exposed** label so the woken
lead's first call is already under exposure and any message to a person parks. The feed and the leaf
SHALL ship dark behind `WAIT_UNTIL_LIVE`: until bu-dhloi1.305 PR5 sets that flag and calls the feed in
the sweep, no echo wakes or settles any goal.

#### Scenario: An echo is one event

- **WHEN** the same echo is fed twice
- **THEN** the leaf sees one event and fires at most once

#### Scenario: A decline wakes an exposed lead

- **WHEN** a goal waits on `declined` and the attendee declines
- **THEN** exactly one lead launches and its label is exposed to "attendee #n of effect X"
- **AND** a message it tries to send parks

#### Scenario: A foreign effect in a reply is dropped

- **WHEN** the domain answers an effect id not recorded for the goal, an unknown value or an unrecorded index
- **THEN** the broker drops it and stores nothing

#### Scenario: A failed read is unknown, not false

- **WHEN** the domain is unreachable or the read fails
- **THEN** the leaf evaluates `unknown` and `system.dep.conditions` is reported
- **AND** an accepted leaf neither fires nor goes false

#### Scenario: A key rotation reads unknown

- **WHEN** the key is rotated and a stored ref was written under the old version
- **THEN** that attendee reads `unknown`, never false

#### Scenario: Dark means inert

- **WHEN** `WAIT_UNTIL_LIVE` is off
- **THEN** no echo is fed and `goal__wait_until` is not offered

### Requirement: Settle On Accept With No Model Launch

ID: REQ-calendar-invite-await-006
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

`goal__wait_until` MAY be registered with a settle marker `settle_reply_effect_id`, stored as an
envelope flag that is immutable across generations and is not part of the AST. Registration SHALL
accept the marker only when the goal already has a committed owner-delivered reply effect with that
id, and only for a predicate that holds an accept-only `attendee_response` leaf; otherwise the call
is refused `resource` and nothing is registered. When the accept leaf is the
only true leaf of the fire, its echo value in that fire is `accepted`, AND the goal has no unsettled effect and no open decision (D11
`_UNSETTLED`), the fire SHALL resolve through the settle path, completing the goal deterministically
with no model launch; the outcome SHALL be the fixed `completed` template carrying ids only, bound to
the registering lead's invocation, citing the reply effect, the create effect and the echo revision.
When another leaf is true, the settle leaf's echo value is anything other than `accepted` (a
`cancelled` deletion fires the leaf, REQ-004, and wakes), or the precondition fails, the fire SHALL
wake a lead. The wake label SHALL
join the label of every true echo leaf, including when another source (such as the `at` deadline)
triggered the fire. The settle path SHALL record the echo revision it relied on.

#### Scenario: Accept settles the goal

- **WHEN** a goal with a committed reply effect waits with the marker and the attendee accepts
- **THEN** the goal completes with no lead launched and its outcome cites the effects and revision

#### Scenario: No committed reply effect, no settle

- **WHEN** the marker names an effect that is not a committed owner-delivered reply of this goal
- **THEN** registration is refused `resource`

#### Scenario: An unsettled effect wakes instead

- **WHEN** the accept is the only true leaf but an effect is still dispatched or a decision is open
- **THEN** a lead is woken, not settled

#### Scenario: A deleted event wakes a lead and does not settle

- **WHEN** a goal waits with the marker and the owner deletes the invited event
- **THEN** one lead wakes on the `cancelled` fire and the goal is not settled

#### Scenario: Another true leaf wakes a lead

- **WHEN** the accept and a deadline leaf are both true in one fire
- **THEN** a lead is woken with a label joining the accept leaf's label

#### Scenario: The marker survives the next generation

- **WHEN** `goal__wait_again` arms the next generation
- **THEN** the same marker applies and the predicate carries no marker field

### Requirement: Decline, Tentative, Deadline And Cancellation

ID: REQ-calendar-invite-await-007
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

A `declined` echo SHALL wake one exposed lead when the wait names it; that lead may read free time,
and any move that names an attendee parks for the owner. A `tentative` echo SHALL fire only a wait
that names it, and by default a wait keeps waiting through it. A wait with no response by its
deadline SHALL expire as every wait does: its undelivered wake intents are cancelled and the goal
ends `failed`, or `partial` when an outcome exists, with no lead launched. A `cancelled` echo SHALL be in the
fire set of every attendee leaf (REQ-004), so a deletion is an ordinary fire that wakes one lead;
there is no implicit "goal ends" rule.

#### Scenario: Tentative keeps waiting by default

- **WHEN** a wait names only `accepted` and the attendee answers `tentative`
- **THEN** nothing fires and the goal keeps waiting

#### Scenario: The deadline ends the wait

- **WHEN** the deadline passes with no explicit response
- **THEN** the envelope expires, no lead wakes, and the goal ends `failed`

#### Scenario: A deleted event wakes one lead

- **WHEN** the owner deletes the invited event while the goal waits and the wait named only `accepted`
- **THEN** exactly one lead wakes on the `cancelled` fire

### Requirement: A Response Can Flip

ID: REQ-calendar-invite-await-008
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

Unlike a decision or a settled effect, an RSVP can change. The revision a wait is armed against SHALL
live in the generation's registration cursor and instance, not in the leaf, and `goal__wait_again`
SHALL arm the next generation against the next revision, so an old value fed again never fires a new
wake. The producer SHALL keep reading the recorded attendees of goals that already settled, until the
event's end. The component is the goal-event feed's post-settle pass, which calls
`Domains.effect_echoes` for settled goals; the calendar reader returns the event's end instant (a
timestamp, no text) with each answer and the ledger keeps it in `effect_echoes.event_ends_at`, so the
internal event reference is never needed to learn it. When an `accepted` response then flips to `declined`, `tentative` or `reset`, the system
SHALL raise one owner condition `calendar:invite_answer_changed`, carrying ids only (goal, effect,
attendee index, closed value), resolved at the event's end or on owner acknowledgement, and SHALL NOT
reopen the goal or send anything.

#### Scenario: An old revision cannot wake the next generation

- **WHEN** a generation fired on revision 1 and the next generation registers
- **THEN** feeding revision 1 again does not fire

#### Scenario: A flip after settle is shown, not acted on

- **WHEN** an accepted response becomes declined after the goal completed
- **THEN** the owner sees one `calendar:invite_answer_changed` condition and the goal stays completed

#### Scenario: The condition resolves

- **WHEN** the event ends or the owner acknowledges
- **THEN** the condition is resolved

### Requirement: Stop And Content Boundary

ID: REQ-calendar-invite-await-009
Source: bu-5ii4gj.8.1 (Invite-and-await)
Scope: v1-mandatory

Stop SHALL cancel the wait envelope and the goal's condition instance in one transaction, as it
does for every wait, and a stopped goal SHALL ignore a later echo. No echo, record row, label, log
line, outcome or owner condition of this capability SHALL contain an attendee's address, display
name, comment or any other third-party text; they carry ids, enum values, revisions and the event's end instant only.

#### Scenario: Stop leaves nothing to fire

- **WHEN** the owner stops a goal waiting on its invite and the attendee then accepts
- **THEN** no wake and no settle occurs

#### Scenario: No third-party text is stored

- **WHEN** the attendee's response carries a comment
- **THEN** the comment is stored nowhere by this capability
