# Relationship Butler Role

## Purpose
The Relationship butler (port 41102) is a personal CRM that manages contacts, relationships, important dates, interactions, gifts, reminders, and loans.

## Requirements

### Requirement: Relationship Butler Identity and Runtime

The relationship butler SHALL maintain personal CRM context with 40+ domain tools.

#### Scenario: Identity and port
- **WHEN** the relationship butler is running
- **THEN** it operates on port 41102 with description "Personal CRM. Manages contacts, relationships, important dates, interactions, gifts, and reminders."
- **AND** it uses the `codex` runtime adapter with a maximum of 3 concurrent sessions
- **AND** its database schema is `relationship` within the consolidated `butlers` database

#### Scenario: Module profile
- **WHEN** the relationship butler starts
- **THEN** it loads modules: `calendar` (Google provider, suggest conflicts policy), `contacts` (Google provider, sync enabled, 15-minute interval, 6-day full sync), and `memory`

### Requirement: Relationship Butler Tool Surface — Dunbar Tier
The relationship butler SHALL expose Dunbar tier management and group interaction tools.

#### Scenario: Dunbar tier tool in tool inventory
- **WHEN** a runtime instance is spawned for the relationship butler
- **THEN** it MUST have access to `dunbar_tier_set(contact_id, tier)` for setting or clearing manual Dunbar tier overrides
- **AND** `contact_get` and `contact_search` responses MUST include `dunbar_tier` and `dunbar_score` fields
- **AND** it MUST have access to `interaction_log_group(group_id, direction, occurred_at, summary)` for logging interactions with all members of a contact group in a single call

### Requirement: Entity Resolution Pipeline

The relationship butler SHALL follow a 7-step entity resolution pipeline for person mentions.

#### Scenario: Entity resolution flow
- **WHEN** the relationship butler processes a message mentioning a person AND the separately adopted read-only Relationship entity group is implemented and active
- **THEN** it follows a 7-step pipeline: (1) identify person mentions, (2) resolve each via `entity_resolve` with context hints, (3) apply disambiguation policy (zero candidates: create entity; single candidate or top leads by 30+ points: use entity_id; multiple candidates with gap less than 30 points: ask user), (4) handle new people, (5) store facts with entity_id, (6) log interactions, (7) update domain records
- **AND** before that activation the runtime MUST NOT claim `entity_resolve` as a registered callable tool

### Requirement: Relationship Butler Schedules

The relationship butler SHALL run date checks, maintenance sweeps, and memory jobs. `upcoming-dates-check` and `relationship-maintenance` SHALL be deterministic jobs: each renders a fixed template from an existing read and sends it to the owner through the owner-notify boundary, spawning no session and calling no model.

The registered upcoming_dates management tool and the scheduled upcoming-dates-check birthday/anniversary push SHALL consider only canonical people whose current posture is active at the date query; an unreadable posture SHALL raise rather than fabricate active or empty results. This contract SHALL preserve historical dates and the separate calendar overlay's existing remembrance behavior.

ID: REQ-butler-relationship-005
Source: RFC 0038 D2 and D18; bu-idc5mx.4
Scope: v1-mandatory

#### Scenario: Scheduled task inventory
- **WHEN** the relationship butler daemon is running
- **THEN** it executes: `upcoming-dates-check` (0 8 * * *, job: check birthdays/anniversaries in the next 7 days), `relationship-maintenance` (0 9 * * 1, job: rank overdue contacts by Dunbar tier-weighted urgency and suggest top 3 reconnections), `memory-consolidation` (0 */6 * * *, job), `memory-episode-cleanup` (0 4 * * *, job), and `insight-scan` (0 7 * * *, job: evaluate relationship domain data and generate insight candidates)

#### Scenario: Both upcoming date anchor paths enforce active posture
- **WHEN** listed contact-anchored or contactless local-entity-anchored people have dates inside the lookahead window
- **THEN** upcoming_dates SHALL return active people under the existing listed/date guards
- **AND** it SHALL omit memorial, quiet and no_contact people in both UNION arms while retaining an unrelated active positive row

#### Scenario: Memorial date reappears after reactivation
- **WHEN** a memorial person's birthday is in 3 days and the same person is later restored to active through the existing posture writer
- **THEN** upcoming_dates SHALL initially omit the date and then return the unchanged date after reactivation
- **AND** no historic date, memory or posture audit history SHALL be deleted

#### Scenario: Posture read failure cannot produce a reminder
- **WHEN** the real upcoming date query cannot read posture or its database query fails
- **THEN** the tool SHALL propagate the error rather than return an active fallback or a fabricated empty list
- **AND** the `upcoming-dates-check` job SHALL send no reminder or all-clear on that failed read, and the scheduler records the job failure

#### Scenario: Daily reminder uses only the successful active date projection
- **WHEN** the 08:00 upcoming-dates-check runs
- **THEN** its job SHALL call the registered upcoming_dates(days_ahead=7), stay silent for a successful empty result, and send one templated owner reminder only from a successful active-date result
- **AND** this tool/push SHALL NOT expose memorial remembrance without a separately adopted opt-in

#### Scenario: Maintenance job sends no all-clear when cadence is unmeasurable
- **WHEN** the weekly `relationship-maintenance` job runs and the overdue evaluation reports `cadence_available` false
- **THEN** it SHALL send no reconnect suggestion and no all-clear
- **AND** when cadence is available and no contact is overdue it SHALL send exactly "All your key relationships are up to date — no overdue check-ins this week."

#### Scenario: Maintenance ranks only eligible overdue contacts by unified urgency
- **WHEN** the weekly `relationship-maintenance` job finds overdue, measurable contacts
- **THEN** it SHALL rank only those contacts by the dunbar-tier-scoring unified urgency score and suggest at most 3, fewer when fewer qualify
- **AND** a contact that is not overdue SHALL NOT be suggested, whatever its context bonus
- **AND** an overdue contact missing from the tier ranking SHALL be counted and logged, not ranked from raw interaction rows

#### Scenario: Scheduled reminders spawn no session
- **WHEN** the `upcoming-dates-check` or `relationship-maintenance` job runs
- **THEN** it SHALL spawn no session and call no model, and its message text SHALL come from a fixed template
- **AND** it SHALL send through the owner-notify boundary: quiet-hours and context-bus suppression, the owner's resolved Telegram recipient, a `notify.v1` send through the Switchboard `deliver` tool, and one attention-ledger row per outcome (delivered, suppressed or failed)
- **AND** a suppressed send SHALL be dropped and recorded rather than deferred, and a failed send SHALL NOT be retried by the job

### Requirement: Relationship Butler Skills

The relationship butler SHALL have gift brainstorming and reconnection planning skills.

#### Scenario: Skill inventory
- **WHEN** the relationship butler operates
- **THEN** it has access to `gift-brainstorm` (personalized gift idea generation with budget tiers and gift pipeline integration) and `reconnect-planner` (Dunbar tier-aware stale contact identification and reconnection outreach planning using tier-weighted urgency ranking), plus shared skills `butler-memory` and `butler-notifications`

### Requirement: Relationship Memory Taxonomy

The relationship butler SHALL use a person-centric memory taxonomy.

#### Scenario: Memory classification
- **WHEN** the relationship butler extracts facts
- **THEN** it uses the person's human-readable name as subject (with entity_id as anchor); predicates like `relationship_to_user`, `birthday`, `preference`, `current_interest`, `workplace`, `lives_in`, `dunbar_tier_override`; permanence `permanent` for identity facts and tier overrides, `stable` for workplace/location, `standard` for interests, `volatile` for temporary states

### Requirement: Relationship data stored as temporal facts

The relationship butler SHALL store contact interactions, notes, gifts, loans, tasks, reminders, life events, and quick facts as SPO facts rather than dedicated CRUD tables. All facts use `scope='relationship'` and `entity_id = contact_entity_id` (the contact's canonical `public.entities` id), and their predicates are registered in the memory predicate registry.

The relationship butler maintains TWO temporal fact stores that the CRUD-to-SPO tools route between by predicate kind. Narrative triples (interactions, notes, gifts, loans, tasks, reminders, life events, quick facts) are written to the `memory.facts` store (snake_case predicates, `scope='relationship'`) via `memory_store_fact` and the CRUD wrappers. Registry-relational edges and identity-contact predicates are written to the `relationship.entity_facts` store (kebab-case RDF-style predicates) via the central writer `relationship_assert_fact`; this store powers the relational columns and Dunbar concentration views. After the separately adopted read-only entity group is implemented and active, `relationship_lookup` SHALL expose the corresponding read surface. Before that activation, the runtime MUST NOT claim `relationship_lookup` as a registered callable tool.

#### Scenario: Contact entity resolution before fact storage
- **WHEN** any relationship CRUD-migrated tool stores a fact for a contact
- **THEN** the tool MUST resolve the target to its canonical `public.entities` id: a contact UUID through its contact-to-entity link, an entity UUID as-is
- **AND** the resolved `entity_id` MUST be used as `entity_id` for the fact, and `subject` MUST be a stable identifier key (for example `entity:{entity_id}`), never a free-text name

#### Scenario: Interaction tools as temporal fact wrappers
- **WHEN** `interaction_log` is called
- **THEN** it MUST store a fact with `predicate='interaction_{type}'`, `valid_at=occurred_at`, `entity_id=contact_entity_id`, `scope='relationship'`, `content=summary`, and `metadata={type, notes}`
- **AND** `interaction_list` MUST query facts with predicate matching `interaction_%` for the contact's entity

#### Scenario: Note tools as temporal fact wrappers (append-only)
- **WHEN** `note_create` is called
- **THEN** it MUST store a fact with `predicate='contact_note'`, `valid_at=created_at`, `entity_id=contact_entity_id`, `scope='relationship'`, and `content=note_content`
- **AND** notes MUST NOT supersede each other (append-only temporal stream)
- **AND** `note_list` and `note_search` MUST query facts with `predicate='contact_note'` for the contact entity

#### Scenario: quick_facts as dynamic-predicate property facts
- **WHEN** `fact_set` is called with a key-value pair for a contact
- **THEN** it MUST store a fact with `predicate=key`, `content=value`, `valid_at=NULL`, `entity_id=contact_entity_id`, `scope='relationship'`
- **AND** `fact_list` MUST query all active facts for the contact entity in scope `relationship` excluding interaction, note, gift, loan, task, and reminder predicates
- **AND** supersession MUST apply so that re-setting the same key replaces the previous value

#### Scenario: Gift, loan, task, reminder as property fact wrappers
- **WHEN** `gift_add`, `loan_create`, `reminder_create`, or task tools are called
- **THEN** each MUST store a fact with the corresponding predicate (`gift`, `loan`, `contact_task`, `reminder`), `valid_at=NULL`, `entity_id=contact_entity_id`, `scope='relationship'`, and the appropriate metadata
- **AND** update operations (e.g. `gift_update_status`, `loan_settle`, `reminder_dismiss`) MUST supersede the existing active fact with a new fact carrying updated metadata
- **AND** list tools MUST query facts with the corresponding predicate for the contact entity

#### Scenario: Life events and activity as temporal fact wrappers
- **WHEN** a life event is recorded
- **THEN** it MUST store a fact with `predicate='life_event'`, `valid_at=happened_at`, and `metadata={life_event_type, description}`
- **AND** `feed_get` MUST query all temporal facts (`interaction_%`, `life_event`, `contact_note`, `activity`) for a contact entity ordered by `valid_at DESC`

### Requirement: Relationship Insight Scan Job
The relationship butler's `insight-scan` job SHALL evaluate relationship domain data and produce insight candidates covering upcoming dates, stale contacts, pending gifts, and interaction milestones. All candidates are submitted via the Switchboard's `propose_insight_candidate()` MCP tool — the butler does not write to `public.insight_candidates` directly.

#### Scenario: Insight-scan job handler registration
- **WHEN** the relationship butler starts
- **THEN** it SHALL register an `insight-scan` job handler that is invokable by the scheduler's `job` dispatch mode

#### Scenario: Candidate submission via Switchboard MCP
- **WHEN** the `insight-scan` job generates a candidate
- **THEN** it SHALL submit the candidate by calling the Switchboard's `propose_insight_candidate()` MCP tool
- **AND** if the tool returns `{"status": "filtered"}`, the butler SHALL skip remaining candidates of the same category (verbosity is off)
- **AND** if the tool returns `{"status": "error"}`, the butler SHALL log the error and continue with remaining candidates

#### Scenario: Upcoming date insights
- **WHEN** the insight-scan job evaluates upcoming dates
- **THEN** it SHALL generate candidates for birthdays and anniversaries occurring in the next 7 days
- **AND** dates within 1 day SHALL have priority 95 (time-critical)
- **AND** dates within 3 days SHALL have priority 80
- **AND** dates within 7 days SHALL have priority 70
- **AND** the `dedup_key` SHALL be `birthday:{contact-entity-id}:{year}` or `anniversary:{contact-entity-id}:{year}` (shared namespace for cross-butler dedup with Calendar)
- **AND** `expires_at` SHALL be the date of the event
- **AND** `cooldown_days` SHALL be 1 for dates within 1 day, 3 for dates within 3 days, 7 for dates within 7 days

#### Scenario: Stale contact insights
- **WHEN** the insight-scan job evaluates contact staleness
- **THEN** it SHALL generate candidates for contacts whose last interaction exceeds their tier-aware cadence threshold (or `stay_in_touch_days` if set)
- **AND** contacts overdue by more than 2x their cadence SHALL have priority 45
- **AND** contacts overdue by 1-2x their cadence SHALL have priority 35
- **AND** the `dedup_key` SHALL be `relationship:stale-contact:{contact-id}:{year-week}` (butler-scoped, weekly granularity)
- **AND** `expires_at` SHALL be 7 days from generation
- **AND** tier 1500 contacts without `stay_in_touch_days` SHALL be excluded

#### Scenario: Pending gift insights
- **WHEN** the insight-scan job evaluates pending gifts
- **THEN** it SHALL generate candidates for gifts with status `idea` or `purchased` that have an associated date within 14 days
- **AND** priority SHALL be 60 (informational)
- **AND** the `dedup_key` SHALL be `relationship:pending-gift:{gift-id}`
- **AND** `expires_at` SHALL be the associated date

#### Scenario: Interaction milestone insights
- **WHEN** the insight-scan job detects notable interaction milestones
- **THEN** it SHALL generate candidates for milestones such as "100th interaction with {contact}" or "1-year anniversary of first interaction with {contact}"
- **AND** priority SHALL be 30 (low-urgency nudge)
- **AND** the `dedup_key` SHALL be `relationship:milestone:{contact-id}:{milestone-type}`
- **AND** `cooldown_days` SHALL be 30
- **AND** `expires_at` SHALL be 7 days from generation

### Requirement: Stale-contact claims require one authoritative producer

Before classifying a contact as overdue, the Relationship butler MUST resolve exactly one
server-attested expected-signal producer and, for connector producers, its exact endpoint identity
for that contact. A missing, unsupported, mixed, conflicting, caller-asserted, or otherwise
unprovable source/endpoint MUST be `unmeasurable` and MUST NOT produce a stale-contact candidate,
overdue-contact result, reconnect suggestion, or scheduled relationship-maintenance nudge.

For connector producers, continued adoption SHALL persist a non-empty
`producer_endpoint_identity` on the shared expected signal and SHALL evaluate liveness by the exact
`(connector_type, endpoint_identity)` pair. Owner-produced signals SHALL keep that field null.

ID: REQ-butler-relationship-001
Source: RFC 0011

#### Scenario: Gmail interaction source maps to Gmail liveness

- **WHEN** an email interaction is server-attested by the passive interaction writer and the
  contact has corroborating active email identity evidence
- **THEN** its sole expected-signal producer MUST be `connector:gmail` bound to the exact
  server-derived Gmail endpoint identity that received the interaction
- **AND** no Telegram, WhatsApp, Discord, calendar, or generic connector health may authorize it
- **AND** another healthy Gmail endpoint MUST NOT authorize it

#### Scenario: Telegram user-client remains distinct from Telegram bot

- **WHEN** a Telegram user-client interaction is server-attested and the contact has a
  corroborating active `telegram:<id>` identity
- **THEN** its sole expected-signal producer MUST be `connector:telegram_user_client`
- **AND** it MUST be bound to the exact server-derived Telegram user-client endpoint identity
- **AND** `connector:telegram_bot` MUST NOT authorize the signal, even when that bot is healthy
- **AND** another healthy Telegram user-client endpoint MUST NOT authorize it

#### Scenario: WhatsApp user-client uses canonical identity corroboration

- **WHEN** a WhatsApp user-client interaction is server-attested and the contact resolved through
  an exact WhatsApp JID identity or the canonical E.164 phone fallback
- **THEN** its sole expected-signal producer MUST be `connector:whatsapp_user_client` bound to the
  exact server-derived WhatsApp endpoint identity
- **AND** another healthy WhatsApp user-client endpoint MUST NOT authorize it

#### Scenario: Owner-entered manual source requires server attestation

- **WHEN** an interaction is entered through a server-authenticated owner path and its origin is
  attested by the server rather than request metadata
- **THEN** its expected-signal producer MUST be `owner`

#### Scenario: Unattested manual source is unmeasurable

- **WHEN** a manual interaction's owner origin is absent or only caller-asserted
- **THEN** the interaction source MUST be `unmeasurable`

#### Scenario: Unsupported and legacy writers fail closed

- **WHEN** a stale-contact input comes from Telegram bot, Discord, a calendar-derived interaction,
  a legacy/backfilled row, an unknown writer, or an interaction with no authoritative attestation
- **THEN** the input MUST be `unmeasurable`
- **AND** the system MUST NOT infer a producer from its predicate, contact handle, row order, or any
  currently healthy connector

#### Scenario: Mixed ownership or endpoint identity is unmeasurable

- **WHEN** the participating contact identities or latest authoritative observations resolve to
  more than one expected-signal producer or endpoint identity
- **THEN** the contact's stale-contact signal MUST be `unmeasurable`
- **AND** the evaluator MUST NOT choose one source by recency, primary flag, row order, or health

#### Scenario: Live elapsed source follows the existing policy

- **WHEN** exactly one mapped producer is healthy and current and the contact's effective cadence
  has elapsed
- **THEN** the signal MAY be `absent` and the existing stale-contact policy MAY emit its existing
  candidate or overdue result
- **AND** the existing cadence, tier-1500 exclusion, priority, ranking, deduplication, and delivery
  rules MUST remain unchanged

#### Scenario: Dead or unreadable producer suppresses every stale-contact output

- **WHEN** a mapped connector is stale, dead/offline, unhealthy, missing, or unreadable after the
  contact's cadence has elapsed
- **THEN** the signal MUST be `unmeasurable`, never `absent`
- **AND** a healthy sibling endpoint of the same connector type MUST NOT substitute for the exact
  attested endpoint
- **AND** `insight-scan`, `contacts_overdue`, scheduled relationship maintenance, and on-demand
  reconnect planning MUST emit no owner-facing stale-contact candidate or nudge for that contact

#### Scenario: Legacy observation waits for a trustworthy baseline

- **WHEN** the latest interaction used by the cadence calculation predates server-attested producer
  provenance
- **THEN** the stale-contact signal MUST remain `unmeasurable`
- **AND** current contact identity alone MUST NOT backfill the legacy observation's producer
- **AND** a later server-attested observation MAY establish a new trustworthy baseline

### Requirement: Relationship Butler Registered Tool Surface

The relationship butler SHALL expose its currently approved manifesto-owned
personal CRM tool set. Its eight configured relationship-module groups
(`contacts`, `contacts_extended`, `interactions`, `relationships`, `social`,
`notes`, `tracking`, and `management`) own 58 tools. The mandatory
`relationship_assert_fact` approval-dispatch handler registers unconditionally,
for 59 relationship-module handlers in total. The mixed `entity` group SHALL
remain disabled until the adopted six-read/two-write split is implemented; it
MUST NOT be activated while it still exposes both reads and writes.

#### Scenario: Exact current registered inventory

- **WHEN** a runtime instance is spawned for the relationship butler
- **THEN** all 58 tools owned by the eight configured groups SHALL be registered
- **AND** the inventory SHALL include `contact_create`, `contact_update`,
  `contact_get`, `contact_search`, `contact_archive`, `contact_resolve`,
  `relationship_add`, `relationship_list`, `relationship_remove`, `date_add`,
  `date_list`, `upcoming_dates`, `note_create`, `note_list`, `note_search`,
  `interaction_log`, `interaction_list`, `fact_set`, `fact_list`, and `feed_get`
- **AND** `relationship_assert_fact` SHALL be the additional mandatory
  unconditional handler, making 59 relationship-module handlers total
- **AND** `entity_resolve`, `entity_get`, `entity_neighbors`,
  `relationship_fact_evidence`, `relationship_predicate_coverage`,
  `relationship_lookup`, `entity_update`, and `relationship_record_coverage`
  SHALL all be absent
- **AND** no bare `entity_create` MCP tool or alias SHALL be registered
- **AND** the separately configured memory module MAY expose
  `memory_entity_create` under that canonical prefixed name

### Requirement: Read-only Relationship entity tool group

The Relationship module's `entity` tool group SHALL contain exactly six
read-only MCP tools: `entity_resolve`, `entity_get`, `entity_neighbors`,
`relationship_fact_evidence`, `relationship_predicate_coverage`, and
`relationship_lookup`. The mutating tools `entity_update`,
`relationship_record_coverage`, and `entity_set_posture` MUST belong to a separate `entity_write` group,
which the Relationship roster MUST leave inactive. The approved-action handler
`relationship_assert_fact` MUST remain registered independently of both groups
and retain its existing approval behavior.

The memory module's group taxonomy is independent. Entity creation MUST remain
owned by that module under the canonical MCP name `memory_entity_create`; the
Relationship module MUST NOT register a bare `entity_create` alias.

ID: REQ-butler-relationship-003
Source: Closed bu-t89d9m option A (2026-10-20 14:36 UTC), RFC 0002 and relationship-facts read contracts; RFC 0004 (entity and contact resolution); Non-Negotiable Rules 2, 5 and 6; owner decision bu-uedyz Choice C
Scope: v1-mandatory

#### Scenario: Selecting the read group registers the exact six reads

- **WHEN** Relationship module tools are registered on FastMCP with
  `groups = ["entity"]`
- **THEN** `entity_resolve`, `entity_get`, `entity_neighbors`,
  `relationship_fact_evidence`, `relationship_predicate_coverage`, and
  `relationship_lookup` MUST be registered
- **AND** `entity_update`, `relationship_record_coverage`, and `entity_set_posture` MUST NOT be
  registered
- **AND** `relationship_assert_fact` MUST remain registered independently
- **AND** a bare `entity_create` tool MUST NOT be registered

#### Scenario: Omitting both entity groups prunes every grouped entity tool

- **WHEN** Relationship module tools are registered with an explicit group
  allowlist containing neither `entity` nor `entity_write`
- **THEN** all six read-group tools MUST be absent from FastMCP
- **AND** `entity_update`, `relationship_record_coverage`, and `entity_set_posture` MUST be absent
- **AND** `relationship_assert_fact` MUST remain registered for approved replay

#### Scenario: Roster activation has an exact relevant inventory

- **WHEN** the implementation approved by closed `bu-t89d9m` option A
  (2026-10-20 14:36 UTC) activates `entity` but not
  `entity_write` in `[modules.relationship].groups`
- **THEN** the six read-group tools MUST be present on the Relationship module
  surface and the three grouped writes MUST be absent
- **AND** the separately configured memory module MAY expose
  `memory_entity_create` under that prefixed canonical name
- **AND** the combined daemon surface MUST NOT contain a bare `entity_create`
  alias

#### Scenario: Missing evidence and unchecked coverage stay explicit

- **WHEN** `relationship_fact_evidence` is called with an unknown fact id
- **THEN** it MUST return
  `{fact: null, provenance: null, evidence: []}` rather than claim that a known
  fact has no evidence
- **WHEN** `relationship_predicate_coverage` finds no coverage receipt for an
  available entity and requested predicate
- **THEN** that predicate's state MUST be `unknown`, never `absent_proven`
- **AND** a missing or merged-away target MUST be reported as `unavailable`,
  never as proof that the predicate is absent

#### Scenario: Read failures remain distinguishable from domain misses

- **WHEN** a backing store or handler needed by any of the six read-group tools
  fails
- **THEN** the MCP call MUST surface a failure through the normal error path
- **AND** it MUST NOT return a fabricated successful miss, empty collection,
  `unknown`, `unavailable`, or `absent_proven` result

### Requirement: Meeting debrief job

The Relationship butler SHALL run a deterministic, zero-LLM `meeting_debrief` job that records one
`relationship.meeting_debriefs` row per `(event_id, occurrence_start)` for each ended, non-cancelled,
non-transparent, non-all-day calendar occurrence that the owner did not decline and that has at
least one other attendee, and proposes one batched insight listing the unprompted debriefs.
Recurring series SHALL be debriefed per occurrence. The job SHALL list and count only people whose
posture is `active`, and SHALL NOT prompt about a meeting whose other attendees are all non-active.

#### Scenario: Excluded meetings

- **WHEN** the job runs over a declined meeting, a solo block, an owner-only meeting and a
  transparent block
- **THEN** none of them gets a debrief row

#### Scenario: Idempotent per occurrence

- **WHEN** the job runs twice over the same ended meeting
- **THEN** exactly one debrief row exists and the meeting is prompted at most once

#### Scenario: Non-active attendee is never asked about

- **WHEN** the only other attendee of an ended meeting has posture `memorial`
- **THEN** no debrief prompt mentions the meeting

#### Scenario: Prompt failure retries

- **WHEN** the insight broker returns an error
- **THEN** no debrief is marked prompted and the next run proposes them again

### Requirement: Meeting debrief answer tools

The Relationship butler SHALL register `meeting_debrief_pending` and `meeting_debrief_answer` in its
`tracking` tool group. `meeting_debrief_answer` SHALL record `none_agreed` or `captured` exactly
once per debrief and SHALL create commitments only through `create_commitment`.

Exactly once SHALL include concurrent distinct answers and a competing empty answer. Answer
admission, all commitment effects and eligible projections, and the final answered state SHALL
commit in one owning transaction after the locked debrief state is rechecked. The losing call
SHALL report `already_answered` without changing commitments, evidence, answered state, timestamp
or session. Full batch validation SHALL precede its first effect. A propagated failure or
cancellation before commit SHALL roll back the answer's effects and leave its prior state intact;
the tool SHALL acknowledge `captured` or `none_agreed` only after commit. A response lost during
commit acknowledgment SHALL NOT license a second answer: retry SHALL observe the durable state
and either return `already_answered` for a committed answer or accept a new whole answer only
after rollback. A stale job snapshot SHALL NOT move an answered debrief back to answerable state.

#### Scenario: None agreed is a recorded answer

- **WHEN** the owner answers a debrief with nothing agreed
- **THEN** the debrief state is `none_agreed` with `answered_at` set and no commitment is created

#### Scenario: Re-answering does not duplicate

- **WHEN** an answered debrief is answered again
- **THEN** the second call reports `already_answered` and creates nothing


#### Scenario: Concurrent distinct answers accept one whole set

- **WHEN** two actual calls concurrently answer the same unanswered debrief with different valid commitment sets
- **THEN** exactly one call SHALL report `captured` and the other SHALL report `already_answered`
- **AND** only the winning set's commitments, meeting evidence and eligible graph effects SHALL commit

#### Scenario: None and captured compete for the same answer

- **WHEN** an empty answer and a non-empty answer concurrently target the same unanswered debrief
- **THEN** exactly one complete `none_agreed` or `captured` result SHALL commit
- **AND** the loser and any post-commit retry SHALL change no commitment, evidence, answered timestamp or session

#### Scenario: Failure after a real commitment write rolls back the whole answer

- **WHEN** a propagated later commitment, eligible graph, final-state error or cancellation occurs after an answer has written an actual commitment but before commit
- **THEN** the outer transaction SHALL roll back every effect executed by that answer and retain the debrief's prior unanswered state
- **AND** separate-connection readback SHALL find no surviving new commitment or graph rows and no partial updates to existing evidence or conditional premise effects

#### Scenario: An invalid later item refuses the entire answer

- **WHEN** an answer includes a valid item followed by an item rejected by common commitment validation
- **THEN** the tool SHALL return `invalid` after any transaction has rolled back and SHALL create no item from that answer
- **AND** current attendee/null and declared-sphere validation SHALL remain in force

#### Scenario: Counterparty no longer active refuses the answer

- **WHEN** an answer names a counterparty whose posture is no longer `active` (`memorial`, `quiet` or `no_contact`) at answer time
- **THEN** the tool SHALL return `invalid` with a fixed reason that does not state the posture, SHALL create no commitment from that answer, and SHALL leave the debrief answerable
- **AND** posture SHALL be read on the answer transaction's connection under the debrief row lock, through the same active-posture predicate the prompt path uses
- **AND** a null counterparty and an `active` counterparty SHALL behave as before, and a later answer without that item MAY be captured

#### Scenario: Lost acknowledgment does not permit a second answer

- **WHEN** the client loses the result while a complete answer is being committed and retries
- **THEN** the tool SHALL lock and inspect durable debrief state rather than infer permission from the missing response
- **AND** a committed result SHALL yield `already_answered`; a rolled-back result MAY accept one new complete answer
- **AND** no reply SHALL acknowledge `captured` or `none_agreed` before its commit is confirmed

#### Scenario: A stale prompt snapshot cannot reopen answered state

- **WHEN** the prompt job selected a pending unaskable debrief before an answer committed and later tries to expire that stale selection
- **THEN** `captured` or `none_agreed`, answered timestamp and session SHALL remain intact and the next answer SHALL report `already_answered`
- **AND** a genuinely still-pending unaskable debrief SHALL retain ordinary expiry behavior

### Requirement: Meeting debrief back-off

After three consecutive prompts without an answer the job SHALL propose a debrief batch at most
once every seven days, and the batch that crosses the threshold SHALL tell the owner the cadence has
dropped to weekly. An answer SHALL restore the daily cadence.

#### Scenario: Weekly cadence after disengagement

- **WHEN** three consecutive prompt batches are unanswered
- **THEN** a run within seven days of the last prompt proposes nothing
