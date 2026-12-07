# Calendar Overlay Aggregation

## Purpose

Cross-domain overlay aggregation for the calendar workspace. Specialist butlers
(finance, travel, relationship, health) contribute structured domain events into
a shared read-only SQL view that the calendar workspace projects without LLM cost
or on-demand cross-schema queries. The meeting-prep rail builds on the same
cached-view discipline for per-event attendee context.

## Requirements

### Requirement: Cross-Schema Overlay View

A SQL view `calendar.v_overlay_contributions` SHALL provide read-only access to overlay contribution state entries across the contributing specialist schemas. The view SHALL union `butler`, `key`, and `value` columns from the `state` table of each contributing schema (`finance`, `travel`, `relationship`, `health`, `education`) filtered to keys matching `calendar/overlay/%`. Each UNION term SHALL include an explicit `butler` column as a string literal identifying the source schema (e.g. `SELECT 'finance' AS butler, key, value FROM finance.state WHERE key LIKE 'calendar/overlay/%'`), mirroring `general.v_briefing_contributions` (migration `core_063`). The view SHALL be empty (zero rows) when no specialist has written a contribution.

This view is a sanctioned exception to schema isolation (RFC 0006), reusing the RFC 0010 Cross-Butler Briefing Exception under RFC-0020's accepted criteria. The five guardrails are inherited verbatim and encoded as the scenarios below: read-only/DB-enforced, hardcoded source column, key-filtered, migration-tracked reversible grants, and zero-LLM in the read path.

#### Scenario: View returns contributions from available specialists
- **WHEN** multiple contributing specialist butlers have written overlay contributions for a given date
- **THEN** querying `calendar.v_overlay_contributions WHERE key = 'calendar/overlay/<date>'` returns all those contributions with their source schema identifiable via the `butler` column
- **AND** the `butler` column value is a string literal set per UNION term, not derived from the JSON payload

#### Scenario: View returns empty when no contributions exist
- **WHEN** no specialist butler has written any overlay contribution
- **THEN** querying `calendar.v_overlay_contributions` returns zero rows
- **AND** no error is raised (empty-when-none, not failure)

#### Scenario: Guardrail 1 — view is write-forbidden at the database level
- **WHEN** an INSERT, UPDATE, or DELETE is attempted on `calendar.v_overlay_contributions`
- **THEN** the operation fails because UNION views are not updatable in PostgreSQL
- **BECAUSE** the read-only constraint is enforced by the database engine, not application convention (RFC 0010 Guardrail #1)

#### Scenario: Guardrail 2 — source column is hardcoded, not from payload
- **WHEN** the workspace projection reads a row from the view
- **THEN** the `butler` source column value comes from the hardcoded UNION literal and the projection validates that `value->>'butler'` matches it
- **AND** if `value->>'butler'` does not match the hardcoded source column, the contribution is treated as malformed and skipped with a warning log
- **BECAUSE** the hardcoded literal is the tamper-resistant source attribution; a mismatch indicates a tampered or misconfigured payload (RFC 0010 Guardrail #2)

#### Scenario: Guardrail 3 — view is key-filtered to overlay keys only
- **WHEN** a contributing specialist's `state` table contains keys outside the `calendar/overlay/%` prefix (e.g. `briefing/daily/%` or arbitrary domain keys)
- **THEN** those rows are NOT visible through `calendar.v_overlay_contributions`
- **BECAUSE** each UNION term filters with `key LIKE 'calendar/overlay/%'`, bounding access to overlay keys only rather than the whole `state` table (RFC 0010 Guardrail #3)

#### Scenario: Guardrail 5 — zero LLM session in the read path
- **WHEN** the overlay view is queried and projected for rendering
- **THEN** the read is a pure deterministic SQL/Python projection with no LLM session and no cross-schema fan-out at request time
- **BECAUSE** RFC-0020 rejected the per-open / LLM-synthesis design under RFC 0010 reuse criteria #2 (deterministic) and #3 (batch); any narrative summary is batch pre-rendered and deferred

### Requirement: Overlay View Migration

An Alembic migration SHALL create the `calendar.v_overlay_contributions` view and grant SELECT on each contributing specialist schema's `state` table to the database role used by the calendar butler. The migration MUST be reversible: downgrade drops the view and revokes the grants. The migration SHALL reuse the `core_063` optional-schema guard contract (`to_regclass`-based `_state_table_exists`, best-effort `_ensure_role_exists`, and a NULL-returning stub UNION term for any absent specialist `state` table) so it is safe on fresh/core-only databases.

#### Scenario: Migration upgrade (Guardrail 5 — grants are migration-tracked)
- **WHEN** the Alembic migration is applied
- **THEN** the view `calendar.v_overlay_contributions` exists and is queryable from the calendar schema
- **AND** SELECT grants on the contributing specialist `state` tables are active for the calendar reader role
- **BECAUSE** cross-schema access is created via migration (tracked in version control), not ad-hoc SQL or runtime code (RFC 0010 Guardrail #5)

#### Scenario: Migration downgrade is reversible
- **WHEN** the Alembic migration is reverted
- **THEN** the view `calendar.v_overlay_contributions` is dropped
- **AND** the cross-schema SELECT grants are revoked

#### Scenario: Absent specialist state table is guarded
- **WHEN** a contributing specialist's `state` table does not exist at migration time (specialist butler not yet deployed)
- **THEN** the migration emits a NULL-returning stub UNION term (`SELECT NULL::text AS butler, NULL::text AS key, NULL::jsonb AS value WHERE FALSE`) for that specialist and the SELECT grant for it silently no-ops
- **AND** the overall view is still created and queryable

### Requirement: Overlay Contribution Schema and State Key Convention

ID: REQ-calendar-overlay-aggregation-006
Source: bu-5ii4gj.5.1 (run 26 move 5)
Scope: v1-mandatory

Each contributing specialist butler MUST write its daily overlay contribution as a JSON envelope with fields `butler` (string, butler name), `date` (string, ISO date YYYY-MM-DD), `has_entries` (boolean), and `entries` (array of entry objects), under a state key matching `calendar/overlay/<YYYY-MM-DD>` where the date is the target calendar date in the owner's configured timezone (falling back to SGT (UTC+8) only when the owner never saved one; a failed or invalid zone read skips the run). Each entry object SHALL have `kind` (string), `label` (string), and `priority` (one of `"high"`, `"medium"`, `"low"`), plus an optional kind-specific `meta` object. The v1 envelope MUST NOT contain a generated-prose `summary` field (the narrative layer is deferred).

#### Scenario: Envelope with entries written under the date key
- **WHEN** a contributing specialist has domain-relevant events for a target date
- **THEN** it writes an envelope with `has_entries=true` and a non-empty `entries` array to its state store under key `calendar/overlay/<date>`
- **AND** entries are ordered by priority descending (`"high"` first, then `"medium"`, then `"low"`)

#### Scenario: Envelope with no entries is still written (honest empty-state)
- **WHEN** a contributing specialist has no domain events for a target date in its lookahead window
- **THEN** it writes an envelope with `has_entries=false` and an empty `entries` array under `calendar/overlay/<date>`
- **BECAUSE** persisting the empty envelope lets the read layer distinguish "job ran, nothing found" from "job has not run"

#### Scenario: Key upserts stale entry
- **WHEN** the contribution job runs and an envelope for a given date already exists
- **THEN** the existing entry is overwritten via `state_set` (upsert semantics)

#### Scenario: Pruning removes old entries
- **WHEN** the contribution job completes its writes
- **THEN** it deletes all `calendar/overlay/*` state entries whose date suffix is older than the retention window
- **AND** when there are no entries to prune, the prune step completes as a no-op

#### Scenario: v1 envelope carries no generated prose
- **WHEN** a v1 overlay envelope is written
- **THEN** it contains no `summary` (generated-prose) field
- **BECAUSE** RFC-0020 adopted the no-LLM structured variant; the batched pre-rendered narrative layer is deferred

### Requirement: Per-Butler Overlay Contribution Job

Each contributing specialist butler — and exactly the set `finance`, `travel`, `relationship`, `health`, `education` — SHALL implement a `calendar_overlay_contribution` deterministic job that queries its own domain tables and writes per-date overlay envelopes. The job MUST be a pure deterministic Python/SQL function with zero LLM cost, and SHALL be registered in the existing `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY` under the specialist's butler name (reusing the briefing contribution registry, not a parallel system). Education contributes only its aggregated daily reviews-due claim (REQ-calendar-overlay-aggregation-010). Lifestyle and Home are excluded because their domain data is not date-keyed calendar events.

#### Scenario: Finance overlay entries
- **WHEN** the Finance butler runs `calendar_overlay_contribution`
- **THEN** it writes entries of kind `bill_due` (bills due on that date) and `subscription_renewal` (subscriptions renewing on that date)
- **AND** a date with no bills and no renewals produces an envelope with `has_entries=false`

#### Scenario: Travel overlay entries
- **WHEN** the Travel butler runs `calendar_overlay_contribution`
- **THEN** it writes entries of kinds `departure`, `arrival`, `check_in`, and `check_out` for dates in the lookahead window
- **AND** a date with no travel events produces an envelope with `has_entries=false`

#### Scenario: Relationship overlay entries
- **WHEN** the Relationship butler runs `calendar_overlay_contribution`
- **THEN** it writes entries of kinds `birthday`, `important_date`, and `follow_up` for dates in the lookahead window
- **AND** a date with no relationship events produces an envelope with `has_entries=false`

#### Scenario: Health overlay entries
- **WHEN** the Health butler runs `calendar_overlay_contribution`
- **THEN** it writes entries of kinds `appointment` and `medication_reminder` for dates in the lookahead window
- **AND** a date with no health events produces an envelope with `has_entries=false`

#### Scenario: Contribution job is deterministic and zero-LLM
- **WHEN** any `calendar_overlay_contribution` job executes
- **THEN** it runs as a pure Python/SQL function on the daemon with no LLM session spawned
- **BECAUSE** the whole RFC 0010 / RFC-0020 justification is avoiding LLM sessions for deterministic cross-schema work

#### Scenario: Non-contributing butlers are excluded
- **WHEN** a butler NOT in the contributing set (`home`, `lifestyle`, `general`, `calendar`, or any staffer) starts
- **THEN** it has no `calendar_overlay_contribution` handler in `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY`
- **AND** it has no `calendar_overlay_contribution` schedule entry

### Requirement: Contribution Job Scheduling

Each contributing specialist butler SHALL have a `calendar_overlay_contribution` entry in its `butler.toml` with `dispatch_mode="job"`, `job_name="calendar_overlay_contribution"`, and a fixed daily cron, registered through the same TOML-schedule sync path the briefing contribution jobs use.

#### Scenario: Schedule entry present
- **WHEN** a contributing specialist butler daemon starts and syncs TOML schedules
- **THEN** a `calendar_overlay_contribution` scheduled task exists with `dispatch_mode="job"` and the configured daily cron

#### Scenario: Job registered in daemon
- **WHEN** the scheduler dispatches the `calendar_overlay_contribution` job on a contributing specialist
- **THEN** the job handler is found in `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY` under that butler's name
- **AND** it executes deterministically with no LLM session

### Requirement: Meeting-Prep Contribution Schema and State Key Convention

Each contributing specialist butler SHALL write a structured per-event meeting-prep envelope into its own `state` store under the key `calendar/prep/<event_id>`. The envelope MUST be deterministic and contain no generated prose. It MUST carry a hardcoded `butler` source field, the `event_id`, the event title and start time, a `has_context` boolean, and an `attendees` array. Each attendee entry MUST carry `entity_id`, `name`, an optional `dunbar_tier` (the relationship letter-mark source), a `notes` list, `last_met` / `last_met_event` (from the most recent prior co-attended event that could have been held: never a native reminder, never an event the owner declined or did not accept, never one this attendee declined; INTERIM until the encounter ledger records what happened), and a `message_context` list reserved for email/message-owning butlers. Each attendee entry MUST also carry a `commitments` list containing active commitment-class `owner_conditions` rows where the attendee's `entity_id` matches `metadata->>'counterparty_entity_id'`. Each commitment entry MUST carry `kind`, `direction`, `summary` (the condition's `label`), `deadline` (from metadata, nullable), `escalation_level` as one of the established `L0`, `L1`, `L2`, or `L3` labels, and `fingerprint`. The list MUST be capped at a configurable maximum per attendee (default 10), ordered `L3` through `L0`, and MUST be empty -- not absent -- when no active commitments exist for the attendee.

ID: REQ-calendar-overlay-aggregation-005
Source: bu-5ii4gj.3 slice E1; RFC 0026 §Out of Scope ("Moment Prep integration — consumes commitment query surface")
Scope: v1-mandatory

#### Scenario: Relationship writes per-event prep envelopes
- **WHEN** the relationship `calendar_prep_contribution` job runs for an entity-linked event in its lookahead window
- **THEN** it writes one envelope under `calendar/prep/<event_id>` with `butler="relationship"`, the event's attendees resolved to `entity_id` + `name`, each attendee's durable relationship notes, their Dunbar-tier override (when set) and their last-met from the most recent prior co-attended event
- **AND** `has_context` is `true` when at least one attendee resolved, `false` otherwise (honest empty-state)
- **AND** no LLM session is spawned

#### Scenario: Stale per-event envelopes are pruned
- **WHEN** the prep contribution job runs and a previously-written `calendar/prep/<event_id>` key references an event no longer in the lookahead window
- **THEN** that stale key is deleted, while keys for events still in the window are upserted (idempotent re-runs)

#### Scenario: Prep envelope includes active commitments per attendee

- **WHEN** the relationship `calendar_prep_contribution` job runs for an
  entity-linked event whose attendee has active commitment-class
  `owner_conditions` rows
- **THEN** the prep envelope's attendee entry carries a `commitments` list with
  each commitment's `kind`, `direction`, `summary`, `deadline`,
  `escalation_level`, and `fingerprint`
- **AND** commitments are ordered `L3`, `L2`, `L1`, then `L0` (highest urgency
  first), capped at `MAX_COMMITMENTS_PER_ATTENDEE`
- **AND** no LLM session is spawned

#### Scenario: Attendee with no commitments gets an empty list

- **WHEN** the prep job runs for an attendee who has no active commitment-class
  `owner_conditions` rows
- **THEN** the attendee's `commitments` field is an empty list `[]`, not absent
  from the envelope
- **BECAUSE** downstream consumers distinguish "no commitments" from "commitments
  not yet populated" by field presence

#### Scenario: Commitment query failure degrades gracefully

- **WHEN** the query against `public.owner_conditions` fails during the prep job
- **THEN** the prep envelope is still written with an empty `commitments` list
  per attendee and the failure is logged at WARNING level
- **AND** existing prep context (notes, Dunbar tier, last-met, message context)
  is unaffected
- **BECAUSE** the prep rail's honest empty-state contract requires fail-open
  behavior per RFC-0020

#### Scenario: Last met ignores plans that were not meetings

- **WHEN** an attendee's most recent prior linked event is a native reminder, an event the owner declined or never accepted, or one that attendee declined
- **THEN** that event SHALL NOT set `last_met` or `last_met_event`, and an earlier held candidate SHALL
- **AND** a butler-created event linked by the owner, which has no provider participants, SHALL still count
- **AND** an event with no owner participant row counts when its `metadata.organizer` is an address the owner holds, as in interaction sync
- **AND** this differs from interaction sync on purpose for a provider event that was never backfilled: sync logs nothing without participant rows, while an owner-made link is the owner's own word

### Requirement: Cross-Schema Prep View and Migration

A migration-tracked read-only SQL view `calendar.v_prep_contributions` SHALL UNION the `butler`, `key`, and `value` columns from each contributing specialist's `state` table, filtered to `key LIKE 'calendar/prep/%'`, with a hardcoded `butler` source literal per UNION term — mirroring `calendar.v_overlay_contributions` (core_140). The migration MUST grant SELECT on each contributing specialist's `state` table to the calendar reader role, emit a NULL-returning stub UNION term for any absent specialist schema, and reverse both the view and the grants on downgrade.

#### Scenario: Prep view created and queryable
- **WHEN** the `calendar.v_prep_contributions` migration is applied
- **THEN** the view exists and is queryable from the calendar schema, UNIONs the contributing specialists' (`messenger`, `relationship`, `travel`) `state` rows filtered to `key LIKE 'calendar/prep/%'` with a hardcoded `butler` literal per term, and returns zero rows before any prep job runs

#### Scenario: Prep view is read-only and absent-schema-safe
- **WHEN** an INSERT/UPDATE/DELETE is attempted on the view, OR a contributing specialist's `state` table is absent at migration time
- **THEN** the write fails (UNION view is not updatable) and the missing schema is represented by a NULL-returning stub term so the view still creates

#### Scenario: Migration is reversible
- **WHEN** the migration is reverted
- **THEN** the view is dropped AND the cross-schema SELECT grants are revoked

### Requirement: Prep Contribution Job Registration (relationship, messenger, travel)

The relationship butler SHALL register a `calendar_prep_contribution` deterministic (`dispatch_mode="job"`, zero-LLM) job in the existing `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY` and schedule it via its `butler.toml`. The messenger and travel butlers SHALL likewise register and schedule a `calendar_prep_contribution` job so they can populate the `message_context` panel reserved for email/message-owning butlers, matching the three contributing schemas (`messenger`, `relationship`, `travel`) that migration `core_142` UNIONs into `calendar.v_prep_contributions`. No parallel scheduler or dispatch mechanism may be introduced.

#### Scenario: Prep jobs registered and scheduled deterministically
- **WHEN** the daemon loads the scheduled-job registry
- **THEN** `calendar_prep_contribution` is registered under `relationship`, `messenger`, and `travel` in the existing `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY` and is scheduled from each of `roster/relationship/butler.toml`, `roster/messenger/butler.toml`, and `roster/travel/butler.toml` with `dispatch_mode="job"`
- **AND** each job handler takes only `(pool, job_args)` and spawns no LLM session
- **AND** relationship contributes attendee context (entities, notes, Dunbar tier, last-met) while messenger and travel contribute the message-context panel

### Requirement: Email/Message-Context Prep Contribution Job

The email/message-owning butlers (messenger, travel) SHALL each run a
deterministic (`dispatch_mode="job"`, zero-LLM) `calendar_prep_contribution` job
that precomputes the meeting-prep `message_context` panel into their own `state`
store under the key `calendar/prep/<event_id>`. For each entity-linked event in
the rolling lookahead window, the job MUST collect the recent inbound
`email`-channel threads each attendee wrote — read from the persisted
inbound-message store (`switchboard.message_inbox`) during the scheduled job, NOT
a direct cross-butler Gmail read at request time and NOT via an LLM session — and
key them by the resolved sender `entity_id` so the prep read merges them into the
relationship-sourced attendee. The envelope MUST carry a hardcoded `butler` source
field and, per attendee, an `entity_id`, `name`, and a `message_context` list. To
preserve the prep rail's honest empty-state, an envelope MUST be written only for
events where at least one attendee has recent message context; events with none
MUST be skipped and any previously-written `calendar/prep/<event_id>` key pruned.
The job MUST be registered in the existing `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY`
under `messenger` and `travel` and scheduled via each `butler.toml`; no parallel
scheduler may be introduced.

#### Scenario: Email butler writes per-event message context
- **WHEN** the messenger (or travel) `calendar_prep_contribution` job runs for an entity-linked event whose attendee has recent inbound email threads
- **THEN** it writes one envelope under `calendar/prep/<event_id>` with `butler="messenger"` (resp. `"travel"`), and that attendee's `message_context` list carries the recent threads (channel, thread id, subject, snippet, last-message time, message count) keyed by the attendee's `entity_id`
- **AND** no LLM session is spawned and no Gmail/IMAP read occurs at request time

#### Scenario: Events without message context are skipped
- **WHEN** the job runs and an entity-linked event has no attendee with recent message context
- **THEN** no envelope is written for that event, preserving the prep rail's honest empty-state, and any stale `calendar/prep/<event_id>` key from a prior run is pruned

#### Scenario: Fail-open when the message store is unreadable
- **WHEN** the job cannot read `switchboard.message_inbox` (table absent or no grant)
- **THEN** the job surfaces no message context for that run and completes without raising (logged at WARNING), rather than crashing the scheduled job

#### Scenario: Registered deterministically for both email butlers
- **WHEN** the daemon loads the scheduled-job registry
- **THEN** `calendar_prep_contribution` is registered under both `messenger` and `travel` in the existing `_DETERMINISTIC_SCHEDULE_JOB_REGISTRY`, each scheduled from its `butler.toml` with `dispatch_mode="job"`
- **AND** each job handler takes only `(pool, job_args)` and spawns no LLM session

### Requirement: Overlay freshness and failure are stated

ID: REQ-calendar-overlay-aggregation-007
Source: bu-5ii4gj.13 (run 26 move 13), slice S1
Scope: v1-mandatory

Every overlay envelope SHALL carry `generated_at` (the instant the producing job ran) and
`cadence_seconds` (how often that job is scheduled). The workspace read SHALL derive, per
contributing butler, one of five states and SHALL return them with the overlay lane: `ok` (an
envelope exists and `now` is within twice the cadence of `generated_at`), `stale` (an envelope
exists but is older than that), `partial` (the envelope is marked incomplete, because the producer
could not read all of its records), `missing` (the view was read and holds no envelope for the
butler), and `failed` (the view could not be read, so every contributor is `failed` and
`overlays_available` is false). A `stale`, `partial` or `failed` butler SHALL be named in the
response, and its entries SHALL NOT be presented as current. A failed read is never presented as "no
domain context": `overlays_available=false` disambiguates, and the empty value stays reserved for
`missing` and for `ok` with no entries. An envelope written before this requirement, with no
`generated_at`, SHALL read as `stale`. Per-butler reads of the view are later work, if ever.

#### Scenario: A frozen producer reads as stale

- **WHEN** a butler's job has not run for longer than twice its cadence
- **THEN** the response names that butler as stale and marks none of its entries as current

#### Scenario: An incomplete envelope reads as partial

- **WHEN** a butler's envelope is marked incomplete
- **THEN** the response names that butler as partial and marks its entries as not current

#### Scenario: An unreadable view is not an empty one

- **WHEN** the overlay view cannot be read
- **THEN** every contributor is `failed`, `overlays_available` is false, and `has_domain_context` is not read as "no domain context"

### Requirement: A domain record owns one claim

ID: REQ-calendar-overlay-aggregation-008
Source: bu-5ii4gj.13 (run 26 move 13), slice S2
Scope: v1-mandatory

The overlay envelope SHALL be schema version 2: besides `butler`, `date`, `generated_at`,
`cadence_seconds` and `has_entries`, it carries `claims`, an array with one claim per domain record.
A claim SHALL carry `claim_key` (`<domain>:<record_kind>:<record_id>`, stable for the record's
life), `record_version` (changes when the time, amount or status the claim depends on changes),
`kind`, `label`, `priority`, a `span` (start and end, or an all-day date), `presence`
(`overlay`, `block` or `reminder`), `reminder_offsets` (for `reminder`), `owner_action` (whether the
owner must act), `status` (`active`, `settled` or `cancelled`) and a `door` naming the route and the
record reference. Claims SHALL live under the existing `calendar/overlay/<date>` key in the owning
butler's own state, read through the existing view; no new view, grant or migration is introduced.
Labels SHALL be limited to what the overlay already carries (payee, trip name, person name), and the
person-posture filter SHALL still apply. No model SHALL write or reconcile a claim.

#### Scenario: One record, one claim

- **WHEN** a producer emits claims for a day
- **THEN** each domain record appears once, under one `claim_key`, whatever its presence

### Requirement: A claim is moved or retracted with its record

ID: REQ-calendar-overlay-aggregation-009
Source: bu-5ii4gj.13 (run 26 move 13), slice S2
Scope: v1-mandatory

The producing job SHALL be the one that reconciles: it reads its own domain tables, emits the
complete set of claims for its window, and reconciles the calendar rows for them in the same run
(REQ-module-calendar-061). A claim whose record is settled, cancelled or gone, or whose person is
quiet or no-contact, SHALL be emitted with its settled or cancelled status or omitted, and its
calendar row SHALL be retracted in that run. A record whose `record_version`, presence and span signature are unchanged SHALL cause no write. A run that fails, reads a source only partially, or fails to reconcile its claims SHALL keep the
previous claims, mark the envelope incomplete, report the error in its result, and retract nothing.
A run in which any claim is invalid SHALL likewise be partial, with the error code `invalid_claims`,
and a run in which retraction did not run (for example the projection tables are absent) SHALL be
partial with the error code `retraction_skipped`. A claim names its span in the owner's IANA zone,
the one the briefing day resolves: when no owner zone was ever saved a producer SHALL emit no claims
and reconcile nothing (result `skipped: owner_zone_unsaved`), leaving the existing calendar rows as
they are, and when the zone read fails or the saved zone is invalid the run SHALL be skipped before
it writes anything, never keying a claim to a guessed zone. A run that cannot
read the owner's bill reminder preference SHALL leave the bill claims as they are for that run, not
reconcile them with the default.

A bill's reminder SHALL fall at the owner's `bill_reminder_preference` days before the due date (a number
of days, or N weeks as 7N days, at most 30), and 3 days before when none is stored; an auto-renewing
subscription's reminder falls 7 days before it renews and a `cancel_by` reminder 3 days before.

#### Scenario: A settled bill is retracted

- **WHEN** a pending bill's claim has a calendar row and the bill is auto-settled
- **THEN** the next run retracts that row and the provider receives the delete

#### Scenario: A rebooked flight moves the same row

- **WHEN** a leg's departure changes
- **THEN** the next run updates the same row in place (same `claim_key`) and the provider receives a patch, not a new event

#### Scenario: A partial read retracts nothing

- **WHEN** a producer cannot read part of its source in a run
- **THEN** no calendar row is retracted and the envelope is marked incomplete

### Requirement: Claim producers

ID: REQ-calendar-overlay-aggregation-010
Source: bu-5ii4gj.13 (run 26 move 13), slices S3 to S5b
Scope: v1-mandatory

The producers SHALL be the butlers that own the record: finance (bills, subscription renewals,
`cancel_by`), travel (legs, accommodations, reservations, check-in reminders, document expiry),
health (the visits Health booked, read from its calendar projection by the same structural rule
the visit brief uses, never from `appointment` facts), relationship (important dates, follow-ups) and education (one aggregated daily
"N reviews due" claim, never one per node). Education is in the contributing set of the job requirement
for this claim only. The finance and travel agent instructions SHALL no
longer tell a model to create reminders or block flights for records a claim now covers.

#### Scenario: Education claims are aggregated

- **WHEN** education has reviews due on a day
- **THEN** it emits one claim for that day carrying the count, not one per item

### Requirement: The workspace shows a record once, with a door

ID: REQ-calendar-overlay-aggregation-011
Source: bu-5ii4gj.13 (run 26 move 13), slice S6
Scope: v1-mandatory

The workspace SHALL deduplicate the overlay lane and the butler lane on `claim_key` for each day
the calendar row covers, so one record renders once on a day (the calendar row when one exists,
else the overlay entry); a record's overlay marker on a day its row does not cover stays, so a bill's
reminder row three days ahead hides nothing on the due date. An item that came from a claim SHALL
offer a door through the claim's `door`: a route the dashboard declares, with the record reference as
`?ref=<id>`. A producer whose domain has no page that can select a record gets a door to its domain
page, and every producer's door route SHALL resolve to a declared dashboard route.

#### Scenario: No duplicate between lanes

- **WHEN** a claim has presence `block` and also appears in the overlay on a day the block covers
- **THEN** the workspace renders one item for its `claim_key` on that day

#### Scenario: A reminder row does not hide the due-date marker

- **WHEN** a bill reminder row sits three days before the due date and the due-date marker shares its `claim_key`
- **THEN** a week view shows both

### Requirement: An owner override survives a re-emit until the record changes

ID: REQ-calendar-overlay-aggregation-012
Source: bu-5ii4gj.13 (run 26 move 13), slice S6
Scope: v1-mandatory

When the owner snoozes, moves or deletes a claim's calendar row, the override SHALL be kept with that
row (through the existing butler-event tools, so no new write path). It SHALL hold across re-emits
of the same `record_version`, and across a new `record_version` whose span signature (times,
timezone, all-day flag and label) is unchanged, because such a change only refreshes the claim's
metadata. A changed span signature drops the override and writes the row from the claim again. A
claim a producer changes in time or title SHALL therefore change its span signature. A stay's
check-in and check-out days SHALL be overlay presences, not blocks, so a hotel day does not read as
busy all day.

#### Scenario: Snooze survives an unchanged record

- **WHEN** the owner snoozes a reminder claim and the producer re-emits the same `record_version`
- **THEN** the snooze is kept
