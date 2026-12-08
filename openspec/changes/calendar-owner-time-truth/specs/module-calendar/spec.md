## ADDED Requirements

### Requirement: Reminders can be anchored to an event occurrence

`reminder_create` SHALL accept an optional anchor: a provider event identity, the occurrence's
original start and an offset in minutes (negative means before), bounded to 14 days either way. The
anchor SHALL be stored in the reminder's event metadata and the reminder's time derived from it. An
anchor naming an occurrence that is not in this schema's projection SHALL be refused. When the
anchored occurrence moves, the reminder SHALL be rebased in the same transaction with one
`reminder_rebased` receipt, idempotent on the anchor's revision. When the occurrence is cancelled
or the owner declines it, the reminder SHALL be cancelled with reason `anchor_cancelled`. A
recurring anchor SHALL name one occurrence by its original start and leave the others alone; it is
rechecked at fire time (REQ-module-calendar-058) but the projection does not yet rebase or retire
it, which is a follow-up. While
the calendar source is stale, no rebase SHALL happen. A rebase or a retirement SHALL produce exactly
one insight candidate through the broker, never a direct notify: a digest line, or a timed line when
the reminder's new time is under 2 hours away. That candidate SHALL carry no premise, because
`occurrence_still_changed` answers a different question (whether an accepted occurrence still
differs from what the owner agreed to), not whether this reminder's time is still right.

ID: REQ-module-calendar-057
Source: bu-5ii4gj.10 slices R-S1, R-S2; design "Reminders that follow their event"
Scope: v1-mandatory

#### Scenario: The reminder follows a move

- **WHEN** a reminder anchored 60 minutes before a 15:00 event is synced after the event moved to 17:00
- **THEN** its time SHALL be 16:00, one `reminder_rebased` receipt SHALL exist, and a second unchanged sync SHALL add none

#### Scenario: A rebase tells the owner once

- **WHEN** an anchored reminder is rebased, and the same sync is replayed
- **THEN** exactly one insight candidate SHALL exist for it, in the digest lane (or the timed lane when under 2 hours away), carrying no premise, and the replay SHALL add none

#### Scenario: The reminder retires with its event

- **WHEN** the anchored event is cancelled
- **THEN** the reminder SHALL be cancelled with reason `anchor_cancelled` and the tick at the old time SHALL send nothing

### Requirement: The tick rechecks the anchor at fire

The reminder tick SHALL recheck an anchored reminder's anchor when it fires. It SHALL send only
while the anchor is still current. When the anchor cannot be determined the reminder SHALL still
fire, with an "as of" suffix, and SHALL NOT be dropped silently.

ID: REQ-module-calendar-058
Source: bu-5ii4gj.10 slice R-S3; design "Reminders that follow their event"
Scope: v1-mandatory

#### Scenario: A missing anchor row fires stamped

- **WHEN** the tick fires an anchored reminder whose anchor row is missing
- **THEN** the reminder SHALL be sent with an "as of" suffix

### Requirement: An owner's own drag or delete is adopted only when they are the calendar's sole writer

When a one-off native butler reminder (an internal reminder with no recurrence) is moved,
retimed or deleted on Google, the module SHALL adopt the edit as an owner instruction, with a
receipt and an undo, only when the owner is the sole writer of that calendar according to its
access control list, because Google reports no editor identity. On any other calendar the edit
SHALL NOT be adopted and the revert path of REQ-module-calendar-059 applies unchanged.

The owner is the sole writer when every ACL rule has role `none`, `reader` or `freeBusyReader`, except
exactly one rule with role `owner` or `writer` whose scope is a user equal, compared without regard to
case, to the owner's connected account address. An extra `owner` or `writer`, a `domain`, `group` or `default` scope with a
writing role, an unreadable ACL (including a 403), a failed or stale read, and any rule whose scope
or role the module cannot classify SHALL each mean "not the sole writer". The ACL SHALL be read at
detection time unless a read under one hour old is cached in the calendar source's metadata; a refresh
failure SHALL discard the cache and read as unknown, and unknown SHALL never adopt.

A recurring item or a member of a series SHALL never be adopted; it takes the revert path. A
scheduled-task mirror SHALL never be adopted either, because the task's cron expression and
`next_run_at` own its time: an edit to it is always reverted with a receipt that gives that reason.
An adoption SHALL write the edit to the reminder row (or cancel the row, for a delete), write
one receipt row that carries the hash of the ACL snapshot it relied on, propose exactly one insight
candidate through the broker, and park one approvals card, whose call is `calendar_undo_owner_edit`
for that receipt. Adoption takes Google's time even when Butlers changed the time in the same
window: the order cannot be known, and the receipt tells the owner. The undo of an adopted move or
delete is bound to the row's state after the adoption (start, end and status) and declines when the
row has been rescheduled or changed since. Undoing a move patches Google back, with no new receipt.
Undoing a delete restores the row's prior terms and un-cancels it, and the mirror then pushes a new
provider copy (its provider id may differ). A replayed pass SHALL add no second receipt, candidate
or card.

ID: REQ-module-calendar-065
Source: bu-5ii4gj.10 slices R-S4, gesture S2; owner decision 2026-12-08
Scope: v1-mandatory

#### Scenario: A drag on a sole-writer calendar is adopted

- **WHEN** a one-off native reminder's event is moved on Google and the calendar's ACL names only the owner's account as a writer
- **THEN** the reminder row SHALL take the new time, one receipt row SHALL record the ACL snapshot hash, one insight candidate SHALL be proposed, one undo card SHALL be parked, and a second pass SHALL add none of them

#### Scenario: A calendar anyone else can write is not adopted

- **WHEN** the same move happens on a calendar whose ACL has a second writer, a group or domain writer, or a rule the module cannot classify
- **THEN** the butler's state SHALL be restored on Google with a revert receipt and nothing SHALL be adopted

#### Scenario: An unknown ACL fails closed

- **WHEN** the ACL read fails, returns 403, or the cached read is older than one hour and cannot be refreshed
- **THEN** the edit SHALL NOT be adopted and the revert path SHALL apply

#### Scenario: A scheduled task is never adopted

- **WHEN** a scheduled task's mirrored event is moved or deleted on Google, on a calendar whose ACL names only the owner's account as a writer
- **THEN** the event SHALL be restored on Google with a revert receipt that says the task's schedule owns its time, and nothing SHALL be adopted

#### Scenario: A recurring item is never adopted

- **WHEN** a recurring butler-owned event or one of its occurrences is edited on Google on a sole-writer calendar
- **THEN** it SHALL be reverted with a receipt, and no "this occurrence or the series" question SHALL be asked

#### Scenario: A delete on a sole-writer calendar is adopted

- **WHEN** a one-off native reminder's event is deleted on Google and the calendar's ACL names only the owner's account as a writer
- **THEN** the reminder row SHALL be cancelled, one receipt row, one insight candidate and one undo card SHALL exist, and a second pass SHALL add none of them

#### Scenario: Undo of an adopted move puts the earlier terms back

- **WHEN** the owner approves the undo card of an adopted move and the row is still as the adoption left it (start, end and status)
- **THEN** the row SHALL return to its earlier terms, the provider copy SHALL be patched back, and no new receipt SHALL be written; if the row changed since, the card SHALL decline and write nothing

#### Scenario: Undo of an adopted delete restores the row

- **WHEN** the owner approves the undo card of an adopted delete and the row is still as the adoption left it
- **THEN** the row SHALL be un-cancelled with its prior terms and the mirror SHALL push a new provider copy; if the row has been rescheduled or changed since, the card SHALL decline and write nothing

## MODIFIED Requirements

### Requirement: Dual-Lane Ownership and Authoritativeness

The projection SHALL use a dual-lane model to separate event authority. Each `calendar_sources` row has a `lane` field: `"user"` or `"butler"`. The lane determines which system is authoritative for an event's state.

- **`lane="user"`** — Provider-synced external events (meetings, appointments created by humans on Google Calendar). Google is the source of truth. The local projection faithfully mirrors whatever the provider reports on each sync cycle.
- **`lane="butler"`** — Internal scheduled tasks and reminders managed by the butler. The butler's `calendar_events` rows (for reminders with `source_kind='internal_reminders'`) and `scheduled_tasks` table are the source of truth. These are pushed outbound to Google for visibility but Google is never read back as authoritative for them. An edit made to one of them on Google is never undone or kept silently: it is either reverted or, under REQ-module-calendar-065, adopted, and either way it leaves a receipt the owner can see.

ID: REQ-module-calendar-059
Source: bu-5ii4gj.10 slice gesture S2 (revert with receipt); design "The owner's gesture is an instruction"
Scope: v1-mandatory

#### Scenario: Butler-generated events in provider sync projection

- **WHEN** the provider sync processes events returned by an incremental or full sync
- **THEN** all events are persisted to the projection, including butler-generated ones
- **AND** butler-generated metadata (`butler_generated`, `butler_name`) is preserved in the projection row metadata for UI differentiation
- **BECAUSE** butler events created via `calendar_create_event` are user-lane workspace mutations (not internal scheduler items) and should be visible in the provider projection

#### Scenario: Butler overwrites external edits to butler-owned events

- **WHEN** a user manually moves, edits or deletes a pushed butler-owned event (a scheduled task or internal reminder) directly on Google Calendar
- **AND** the next sync cycle runs
- **THEN** the provider sync persists the edited copy to the projection with its butler-generated metadata, like any other butler-generated event (there is no butler-generated filter)
- **AND** the mirror pass SHALL compare the provider copy's title, start and end, or its absence or cancellation, with the terms of the task or reminder row (when a push is due because the butler's own terms changed, with the view the last push sent instead, so the butler's own change is not mistaken for an edit), and on a difference SHALL either adopt the edit (REQ-module-calendar-065) or restore the butler's state on Google and write one receipt row recording what the edit was and that it was reverted
- **AND** the projection converges on the resulting state on the following sync
- **BECAUSE** the butler's database is authoritative for butler-owned events; Google is a mirror for them

The outbound push is idempotent on the row's own fingerprint: an unchanged row is never sent
again, so the push alone cannot notice or undo an edit made on Google. Divergence is therefore
detected by comparing the provider copy with the row's terms (title, start and end; free text is not compared because Google normalises it), not by the push.

#### Scenario: External events faithfully track provider state

- **WHEN** a non-butler event is created or modified on Google Calendar
- **AND** the next sync cycle runs
- **THEN** the event is upserted into the `lane="user"` projection
- **AND** cancelled events are marked cancelled in the projection
- **AND** events no longer returned by a full sync are marked stale/cancelled

#### Scenario: Modifying butler events requires the butler

- **WHEN** a user wants to reschedule or edit a butler-managed event
- **THEN** they must use butler MCP tools (`calendar_update_butler_event`, `calendar_update_event` with the event ID)
- **AND** the butler updates both its local state and the Google Calendar event atomically
- **AND** a direct Google Calendar edit is reverted on the next mirror pass with a receipt, or adopted under REQ-module-calendar-065, never silently

#### Scenario: A revert tells the owner once

- **WHEN** an edit on Google to a butler-owned event is reverted
- **THEN** one receipt row SHALL exist and exactly one insight candidate SHALL be proposed through the broker (the same line as a reminder rebase: digest lane, or timed when the event is under 2 hours away), and a replayed mirror pass SHALL add neither
