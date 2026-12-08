# Chronicler Butler

## Purpose

The Chronicler butler is a domain butler that reconstructs past time from already-captured evidence across the Butlers ecosystem. It owns retrospective time reconstruction with point events, overlapping episodes, correction overlays, and source projection adapters. Chronicler reads from approved migration-tracked source surfaces, writes only to its own schema, preserves source provenance, precision, and uncertainty on every row, and never invokes an LLM per ingestion event. Per RFC 0014, Chronicler does not plan, schedule, dispatch, ingest externally, or notify.

## Requirements

### Requirement: Butler Identity and Wire Contract

The Chronicler butler SHALL expose a stable identity as a domain butler (not
a staffer). Identity details that may drift (model, cron minutes, module list,
concurrency caps) are owned by `roster/chronicler/butler.toml` per
`about/heart-and-soul/vision.md` Rule 5 and are NOT mirrored here.

#### Scenario: Stable wire identity

- **WHEN** the butler is loaded from `roster/chronicler/butler.toml`
- **THEN** it SHALL have `name = "chronicler"`
- **AND** its database binding SHALL be `[butler.db]` with `name = "butlers"` and `schema = "chronicler"`
- **AND** its runtime role SHALL resolve to `butler_chronicler_rw`

#### Scenario: Domain butler type, not staffer

- **WHEN** the daemon classifies the Chronicler butler
- **THEN** it SHALL be a butler-typed agent eligible for routing from the
  Switchboard as a retrospective-time specialist
- **AND** it SHALL NOT be a staffer (it has no ingress routing authority,
  no connector ownership, and no infrastructure role)

### Requirement: Retrospective-Only Scope

The Chronicler butler SHALL reconstruct past time from already-captured
evidence and SHALL NOT plan, schedule, dispatch, ingest externally, or send
proactive notifications. The sanctioned owner-facing messages are the
existing once-daily retrospective day-close summary (a scheduled recap, not a
proactive notification) and the opted-in correction prompts in the amendment
below. No other owner-facing messages are permitted.

**Amendment (memory write-back):** the Chronicler MAY synthesize durable
insights into a private memory schema it owns (`chronicler_mem`) via the memory
module, and MAY propose entity-enrichment facts to the `relationship` butler
over MCP. These derived write-backs add no new owner-facing message, do not
constitute ingestion or scheduler authority, and never write another butler's
schema directly. `chronicler_mem` is a bounded, module-private schema owned by
the Chronicler, kept distinct from the domain `chronicler.episodes` table; it
is not generic cross-schema access.

**Amendment (opted-in correction prompts, owner decision bu-idc5mx.8 = A):**
opted-in correction prompts are the second sanctioned owner-facing surface.
Today the only one is the day-close gap interview ask
(`REQ-butler-chronicler-008`). It sends at most one prompt per closed day, passes
the owner's delivery-preferences and quiet-hours gate, and takes its answer
through the Chronicler corrections contract. "Opted-in" means it runs only
while its schedule is enabled and the owner's Telegram delivery is configured,
and only when the owner's delivery preferences allow it. It is a retrospective correction
request, not a plan, schedule or nudge. Any other owner-facing message,
including a new kind of correction prompt, remains forbidden unless its own
requirement sanctions it.

ID: REQ-butler-chronicler-011
Source: owner decision bu-idc5mx.8 (2026-10-24); bu-whhll.12; REQ-butler-chronicler-008
Scope: v1-mandatory

#### Scenario: No ingestion ownership

- **WHEN** a passive timestamped event arrives (Spotify playback change,
  Steam game start, OwnTracks point, Home Assistant state change, Google
  Health reading)
- **THEN** Chronicler SHALL NOT receive the event directly
- **AND** the event SHALL route to its owning domain butler per existing
  Switchboard rules
- **AND** Chronicler's projection of that event SHALL run asynchronously
  on schedule, reading only from the owning domain's approved read surface

#### Scenario: No scheduling or planning

- **WHEN** a user request asks "schedule X" or "plan Y"
- **THEN** the Switchboard SHALL NOT route the request to Chronicler
- **AND** Chronicler's tool surface SHALL NOT include scheduling tools

#### Scenario: Synthesized insight stays within own schema

- **WHEN** the Chronicler synthesizes a durable insight at day-close
- **THEN** it is written only to the Chronicler's own `chronicler_mem` schema
- **AND** no external data is ingested and the owner is not notified

#### Scenario: Cross-butler enrichment is an MCP proposal

- **WHEN** the Chronicler has a candidate entity fact worth sharing
- **THEN** it is proposed to `relationship` over MCP
- **AND** the Chronicler does not write `entity_facts` directly

#### Scenario: Only the sanctioned surfaces reach the owner

- **WHEN** the Chronicler sends anything to the owner
- **THEN** it SHALL be either the once-daily day-close summary or the opted-in
  gap interview ask, which sends at most one prompt per closed day
- **AND** no other proactive, coaching or correction message SHALL be sent

### Requirement: Storage Shape

The Chronicler schema SHALL contain point events, episodes,
**episode-entity links**, episode-event links, overrides, projection
checkpoints, source adapter state, and idempotency keys. Episodes and point
events SHALL retain their existing shape, with two additions: every episode
MUST carry a `layer` (`intent` | `evidence` | `activity`) and every
`activity`-layer episode MUST carry a `confidence` (`high` | `medium` | `low`)
and `evidence_refs[]`. Overlapping episodes SHALL remain permitted.

#### Scenario: Point events and episodes separated

- **WHEN** a source adapter projects evidence
- **THEN** instantaneous evidence SHALL be written to `point_events`
- **AND** span-shaped evidence SHALL be written to `episodes`
- **AND** every row SHALL carry `source_name`, `source_ref`, `precision`,
  `privacy`, `retention_days`, and optional `tombstone_at`

#### Scenario: Episode records its layer and confidence

- **WHEN** an inferred activity is stored
- **THEN** its `layer` is `activity`
- **AND** it carries a `confidence` and links to its corroborating evidence

#### Scenario: Overlapping episodes permitted

- **WHEN** two episodes from different sources cover overlapping time
- **THEN** both SHALL be stored
- **AND** neither SHALL be merged or discarded at storage time
- **AND** overlap queries SHALL return both

#### Scenario: Idempotent replay

- **WHEN** a source adapter re-projects the same source record
- **THEN** the stored row SHALL be updated in place via its
  `(source_name, source_ref)` idempotency key
- **AND** no duplicate row SHALL be created
- **AND** episode-entity links for the replayed episode SHALL be
  replaced atomically (DELETE-then-INSERT within the same transaction)
  so attendee removals and additions on the upstream source propagate
  on the next adapter run

#### Scenario: Episode-entity link cardinality

- **WHEN** a multi-participant event (such as a Google Calendar meeting)
  is projected as an episode
- **THEN** exactly ONE row SHALL be inserted into `episodes` for the
  upstream event, keyed by `(source_name, source_ref)` as today
- **AND** every participant entity that the upstream source has already
  resolved SHALL appear as a row in `episode_entities` referencing the
  episode's `id` and the participant's `entity_id`
- **AND** the participant's role SHALL be recorded as one of `'owner'`,
  `'organizer'`, or `'participant'`
- **AND** unresolved attendees (no entity match in `public.entities`)
  SHALL NOT create rows; they remain visible in the source-side
  payload but not in the chronicler join

#### Scenario: Episode entity link table contract

- **WHEN** the `chronicler.episode_entities` table is created
- **THEN** its primary key SHALL be `(episode_id, entity_id)` to
  enforce per-attendee idempotency
- **AND** `episode_id` SHALL have an ON DELETE CASCADE reference to
  `chronicler.episodes(id)` so episode tombstones cascade to the join
- **AND** the table SHALL NOT enforce a foreign key on `entity_id`
  against `public.entities(id)`, so chronicler boots in deployments
  where the relationship butler schema is not yet wired

#### Scenario: Missing upstream join table degrades gracefully

- **WHEN** a calendar adapter runs against a butler schema whose
  upstream `calendar_event_entities` table is absent (calendar module
  not installed on this deployment)
- **THEN** the adapter SHALL emit a debug-level log
- **AND** it SHALL write only the owner row (if resolvable) into
  `episode_entities`
- **AND** it SHALL NOT raise

#### Scenario: Multi-entity does NOT cross the LLM-free boundary

- **WHEN** the calendar adapter resolves participants
- **THEN** it SHALL read the entity set already resolved by the calendar
  module's `_upsert_event_entities` write path
- **AND** it SHALL NOT invoke an LLM for attendee classification or
  entity resolution
- **AND** the no-per-event-LLM invariant from RFC 0014 §D5 SHALL hold

### Requirement: Owner-Only Adapter Entity Attribution

Projection adapters for owner-driven self-tracking data SHALL attribute every
projected row to the owner entity when the source carries no distinct
participant set (focus, sessions, spotify, steam, meals, owntracks, reading,
google_health), mirroring the calendar adapter's entity surface without
invoking attendee resolution.

#### Scenario: Owner entity resolved once per run

- **WHEN** an owner-only adapter's `project()` executes
- **THEN** the owner `entity_id` SHALL be resolved exactly once via
  `public.entities WHERE 'owner' = ANY(roles)` (not per row)
- **AND** the resolved `entity_id` SHALL be stamped on every upserted
  episode and point-event row
- **AND** a single `episode_entities` row with `role='owner'` SHALL be
  written per episode within the same transaction as the episode upsert

#### Scenario: Unresolved owner degrades to NULL

- **WHEN** no owner entity exists, the owner entity's `entity_id` is
  NULL, or `public.entities` is absent
- **THEN** the adapter SHALL write `entity_id = NULL` and SHALL NOT write
  an `episode_entities` row
- **AND** it SHALL log at DEBUG level and SHALL NOT raise

#### Scenario: Backfill enumerates all owner-only source names

- **WHEN** historical owner-only rows are backfilled with the owner entity
- **THEN** the backfill SHALL enumerate every owner-only `source_name`
  including the distinct health values `health.steps` and
  `health.heart_rate` separately from `google_health.measurements`
- **AND** it SHALL resolve the owner via `public.entities` rather than the
  calendar-specific `google_accounts` path

### Requirement: Home Assistant Presence Person Attribution

The Home Assistant presence adapter SHALL attribute each `presence_episode`
to the resident whose presence is tracked (the `person.*` entity), not the
schema owner, resolving the entity per tracked person without an LLM call.

#### Scenario: Person entity resolved per tracked person

- **WHEN** the adapter rolls up `home` state runs for a `person.*` entity
  into a `presence_episode`
- **THEN** the HA entity id SHALL be resolved to a graph `entity_id` via
  the `connectors.home_assistant_persons.entity_id` column (a direct FK to
  `public.entities` added in migration core_132, no longer joined through
  `public.contacts`), resolved once per tracked person (not per row)
- **AND** the resolved `entity_id` SHALL be stamped on the episode
- **AND** an `episode_entities` row SHALL be written for the resolved
  person with `role='owner'` (the subject of the episode)

#### Scenario: Unmapped resident degrades to NULL

- **WHEN** the `connectors.home_assistant_persons` mapping is absent, has
  no row for the `person.*` entity, or the mapped contact has a NULL
  `entity_id`
- **THEN** the presence episode SHALL be written with `entity_id = NULL`
  and no `episode_entities` row
- **AND** the adapter SHALL log at DEBUG level and SHALL NOT raise

### Requirement: Correction Overlay Model

User corrections SHALL layer on top of canonical projections via an
`overrides` table without mutating or deleting the canonical rows.

#### Scenario: Correction preserves canonical row

- **WHEN** a user submits a correction for an episode
- **THEN** the canonical episode row SHALL remain unchanged
- **AND** an `overrides` row SHALL reference the canonical row with the
  corrected fields
- **AND** the corrected view SHALL surface the effective values

#### Scenario: Later override wins

- **WHEN** a user submits a second correction for the same episode
- **THEN** the later override SHALL apply on top of the earlier override
- **AND** correction history SHALL expose both via
  `GET /api/chronicler/episodes/{id}/corrections`

### Requirement: Source Compatibility Declarations

Every source adapter SHALL declare its chronicler compatibility status before
projection runs against it. A supported Health source is a read-only projection
of durable `health.facts` evidence after the Health memory `mem_011` migration
has established its table-specific `SELECT` grant for
`butler_chronicler_rw`, not direct delivery of a raw external event to
Chronicler.

ID: REQ-butler-chronicler-007
Source: RFC 0014 Amendment 1; [Observed] `src/butlers/chronicler/contracts.py`

#### Scenario: Initial supported sources

- **WHEN** Chronicler starts for the first time
- **THEN** `core.sessions` SHALL be declared `supported`
- **AND** `google_calendar.completed` SHALL be declared `supported`
- **AND** `spotify.session_summary` SHALL be declared `deferred` unless a
  durable evidence surface exists
- **AND** `google_health.measurements` SHALL be declared `supported` for
  Health fact projections
- **AND** `health.steps` and `health.heart_rate` SHALL each be declared
  `supported` for their Health fact projections

#### Scenario: Health fact projection is not direct connector ingest

- **WHEN** a supported Health source is projected after its Health memory
  `mem_011` read prerequisite is applied
- **THEN** Chronicler SHALL read only its approved `health.facts` surface on
  its scheduled adapter path
- **AND** that surface SHALL be accessed through the existing, migration-
  tracked `mem_011` `SELECT` grant rather than a direct runtime ACL fallback
- **AND** Chronicler SHALL NOT receive or retain the raw Google Health
  connector envelope as a projection input
- **AND** source availability SHALL remain independent of connector heartbeat
  status and of any direct connector-to-Chronicler route

#### Scenario: Optional schema guard

- **WHEN** a source adapter's optional schema is missing on the current
  deployment
- **THEN** the adapter SHALL mark its state as inactive with the missing-
  schema reason
- **AND** SHALL NOT raise an unhandled exception
- **AND** the missing-schema state SHALL be visible via
  `source_adapter_state`

### Requirement: No Per-Event LLM Invocation

Chronicler projection adapters SHALL NOT invoke an LLM on a per-event basis.

#### Scenario: Projection adapter path forbids LLM

- **WHEN** a projection adapter runs under its scheduled job
- **THEN** it SHALL NOT make any LLM call
- **AND** guardrail tests SHALL assert the no-LLM invariant

#### Scenario: Bounded Tier 2 interpretation

- **WHEN** a Tier 2 interpretation path runs (day-close, drilldown,
  ambiguity resolution, correction assistance)
- **THEN** its input bundle SHALL be bounded to a fixed maximum size
- **AND** the call SHALL preserve provenance in output
- **AND** the call SHALL be a single LLM invocation, not a fan-out over
  events

#### Scenario: Day-close prose stays human-readable and local-day bound

- **WHEN** the scheduled day-close interpretation produces a candidate
  human-facing summary for a closed local day
- **THEN** timestamps SHALL be described in the owner's configured timezone
- **AND** raw source references, connector row IDs, truncation flags, and other
  machine-only provenance fields SHALL NOT be printed by default
- **AND** machine provenance SHALL remain available to the cache/staleness path
  from tool-call results rather than depending on prose citations
- **AND** the candidate SHALL carry a structured `date_label` equal to the
  owner-timezone local day represented by its cache key and cache window
- **AND** the cache key SHALL bind that date to the exact resolved owner IANA
  timezone, so different local-day windows cannot share a cache row or writer
  lock
- **AND** writer serialization SHALL retain the actual date and exact timezone
  tuple rather than treating a fixed-width hash as identity
- **AND** the cache writer SHALL use a documented deterministic shape predicate
  to admit only owner-facing retrospective prose, not a model judgment or a
  second LLM call

#### Scenario: Execution trace or date mismatch is not cacheable prose

- **WHEN** a day-close candidate is empty, lacks or mismatches its structured
  `date_label`, contains a machine role/tool-call/protocol payload, serialized
  object, code fence, or documented execution-planning/planning-verb preamble,
  or otherwise fails the deterministic shape predicate
- **THEN** Chronicler SHALL classify the candidate as invalid
- **AND** it SHALL NOT create or replace a renderable day-close cache entry
- **AND** it SHALL NOT invoke an LLM to repair, classify, or rewrite the
  candidate

#### Scenario: Invalid persisted cache is contained on read

- **WHEN** a cache reader encounters a previously persisted day-close row that
  fails the same deterministic admission predicate or local-day binding
- **THEN** it SHALL treat the row as invalid rather than fresh or stale
- **AND** it SHALL retain the row for audit/recovery without returning its prose
  to an owner-facing caller
- **AND** a covered, available briefing SHALL use deterministic fallback copy
  instead of the invalid prose

### Requirement: Owner-Day Narrative Composition

Chronicler SHALL compose bounded day-close recaps from supported owner activity
with explicit uncertainty, preserving producer ownership and machine provenance.

#### Scenario: Day-close describes supported owner activity

- **WHEN** the bounded day-close bundle contains source inventories alongside
  supported owner-day observations
- **THEN** the recap SHALL foreground supported place, movement, sleep and
  interaction evidence with explicit uncertainty rather than raw source counts
- **AND** automated Butler processing SHALL NOT be narrated as owner activity
- **AND** inbound email alone SHALL NOT establish social interaction, and an
  owner outbound message alone SHALL NOT establish a two-way exchange
- **AND** playback overlapping recorded sleep SHALL be background or uncertain
  playback, never confirmed listening
- **AND** unknown places, destinations, travel modes and evidence gaps SHALL
  remain unknown, with machine provenance retained independently of prose
- **AND** this narration view SHALL NOT alter the underlying source producers,
  time aggregates, privacy projection or local-day coverage authority
- **AND** recognized delivery-status/tool-summary bookkeeping from the exact
  scheduled day-close SHALL NOT enter automatic session-episode memory; session
  audit and legitimate corrections or retrospective interactions SHALL remain intact

### Requirement: API Surface Distinct from /api/timeline

Chronicler SHALL expose its read and correction API under `/api/chronicler/*`.
The existing `/api/timeline` route SHALL remain the operational cross-butler
session/notification stream.

#### Scenario: Distinct namespace

- **WHEN** a request arrives at `/api/timeline`
- **THEN** it SHALL continue to return aggregated session + notification
  events across all butlers
- **AND** Chronicler SHALL NOT claim or modify this route

#### Scenario: Chronicler endpoints

- **WHEN** a request arrives at `/api/chronicler/events`, `/api/chronicler/episodes`,
  `/api/chronicler/episodes/{id}`, `/api/chronicler/episodes/{id}/events`,
  or `/api/chronicler/episodes/{id}/corrections`
- **THEN** the Chronicler-owned router SHALL handle it
- **AND** responses SHALL carry provenance fields (source_name, source_ref,
  precision, privacy)

### Requirement: Switchboard Routing Boundary

Switchboard routing SHALL route only explicit retrospective time-review
requests to Chronicler.

#### Scenario: Explicit retrospective routes to Chronicler

- **WHEN** a user asks "what did I do yesterday?", "how much time did I
  spend listening to music?", "when did I last go running?"
- **THEN** the Switchboard SHALL route the message to Chronicler

#### Scenario: Domain-next-action stays with owning butler

- **WHEN** a user asks "recommend me music"
- **THEN** the message SHALL route to Lifestyle, NOT Chronicler

#### Scenario: Scheduling intent stays with calendar-capable butler

- **WHEN** a user asks "schedule a meeting"
- **THEN** the message SHALL route to a calendar-capable butler, NOT
  Chronicler

#### Scenario: Passive event routes to owning butler

- **WHEN** a Spotify/Steam/OwnTracks/Google-Health event is ingested
- **THEN** it SHALL route to its owning domain butler, NOT Chronicler

### Requirement: Cross-Schema Fan-Out Collapse

Chronicler projection adapters SHALL collapse a single upstream event mirrored across multiple butler schemas into exactly one chronicler episode by deriving the episode's `source_ref` from the upstream identifier (not the per-schema row id), so the persistent `(source_name, source_ref)` upsert key naturally dedups the fan-out independent of which schema the row was read from first.

#### Scenario: Calendar event present in multiple butler schemas

- **WHEN** the same Google Calendar event appears in three or more
  `{schema}.calendar_event_instances` tables (because three or more
  butlers have the calendar module enabled)
- **THEN** `chronicler.episodes` SHALL contain exactly one row for
  that upstream event
- **AND** the episode's `source_ref` SHALL be derived from
  `origin_instance_ref` (the upstream Google Calendar instance ID),
  NOT from the per-schema `calendar_event_instances.id`

#### Scenario: Same upstream instance synced under multiple event_id values within one schema

- **WHEN** a butler schema's calendar sync inserts the same
  `origin_instance_ref` under two different `calendar_events.id`
  values (the unique key is `(event_id, origin_instance_ref)`, so
  this is permitted)
- **THEN** the chronicler projection SHALL still collapse them into
  a single episode by keying on `origin_instance_ref` alone

#### Scenario: In-run dedup is an optimisation, not the correctness layer

- **WHEN** the projection adapter iterates butler schemas in a
  single run
- **THEN** the `seen_origin` short-circuit SHALL be keyed on the
  same upstream identifier the persistent `source_ref` is derived
  from
- **AND** removing the in-run guard SHALL leave correctness intact
  (the persistent upsert key is the source of truth); the in-run
  guard is purely an efficiency hedge against redundant writes

### Requirement: Episode Title Resolution Order

Projection adapters that compose a human-readable episode title SHALL favour the most-specific available signal, SHALL NOT discard evidence already present in the source row when a fallback is taken, and SHALL document the resolution chain in the adapter docstring so it is deterministic and exhaustive.

#### Scenario: Spotify session prefers track names over endpoint identity

- **WHEN** a Spotify listening session has neither a `context_name`
  nor a `context_uri`, but `track_names` is non-empty
- **THEN** the resulting episode title SHALL surface the track
  names (e.g. `Listened to Beneath the Blazing Sky`)
- **AND** the title SHALL NOT degrade to `Spotify session
  ({endpoint_identity})` while track names are still available

#### Scenario: Routed conversation prefers resolved contact over channel

- **WHEN** a routed `core.sessions` row has a non-NULL
  `ingestion_event_id` AND the `(source_channel,
  source_sender_identity)` pair joins to a known
  `public.contacts.name`
- **THEN** the episode title SHALL be `Conversation with
  {display_name}`

#### Scenario: Routed conversation falls back to channel when contact is unknown

- **WHEN** the same row's contact is unresolved but the channel is
  known
- **THEN** the title SHALL be `Conversation via {channel}` (e.g.
  `Conversation via telegram_user_client`)

#### Scenario: Routed conversation only emits "unknown channel" when no signal is recoverable

- **WHEN** the routed session has no `ingestion_event_id` AND no
  resolvable channel
- **THEN** the title MAY fall through to `Conversation via unknown
  channel`
- **AND** every routed session that DID arrive through a
  switchboard ingest SHALL carry the ingestion event UUID so this
  catch-all is reserved for genuinely identity-less invocations
  (manual SQL, dashboard simulation, replay tooling)

### Requirement: Day-Precision Episodes Anchor to Latest Observation

Projection adapters whose source exposes only daily aggregates SHALL produce episodes with `precision = "day"` AND SHALL anchor the episode's end-of-day bound to the most recent observation timestamp inside the calendar day rather than always parking the bar at midnight UTC; when the daily aggregate exceeds the elapsed time since midnight, the episode start MAY clamp to start-of-day as documented best-effort behaviour for daily-aggregate sources.

#### Scenario: Steam playtime row produces a non-midnight episode

- **WHEN** a `connectors.steam_play_history` row has
  `playtime_minutes = 65`, `date = 2026-05-01`, and
  `recorded_at = 2026-05-01 16:24:00 UTC`
- **THEN** the resulting `chronicler.episodes` row SHALL have
  `start_at` near `15:19 UTC` and `end_at` near `16:24 UTC`
- **AND** the episode's `precision` field SHALL be `"day"`

#### Scenario: Daily playtime exceeds elapsed time

- **WHEN** `playtime_minutes` exceeds the wall-clock duration from
  start-of-day to the latest observation timestamp
- **THEN** the episode's `start_at` MAY clamp to start-of-day UTC
- **AND** the adapter SHALL log this clamp via its standard
  warnings channel so operators can detect connector polling gaps
  and accumulated overnight play

### Requirement: Operational Sessions Excluded from User-Visible Projection

`CoreSessionsAdapter` SHALL exclude operational (butler-internal) sessions
from the user-visible episode projection. Excluded sessions SHALL be reachable
only through the dedicated operational endpoint `GET /api/chronicler/ops/sessions`,
never through the user-facing `GET /api/chronicler/episodes` surface.

#### Scenario: Operational trigger sources are not projected

- **WHEN** `CoreSessionsAdapter` projects `core.sessions` rows into
  `chronicler.episodes`
- **THEN** rows whose `trigger_source` is exactly `tick`, `qa`, or `healing`
  SHALL be excluded
- **AND** rows whose `trigger_source` begins with `schedule:` SHALL be excluded
- **AND** the exclusion SHALL be applied at the SQL layer so the per-schema
  projection watermark advances only over user-visible rows
- **AND** `deadline:*` sessions SHALL NOT be excluded (they are user-proxied
  work and belong in the Tasks lane)

#### Scenario: Excluded sessions reachable only via the ops endpoint

- **WHEN** an engineer needs to audit scheduler cadence, switchboard tick rate,
  or QA canary health
- **THEN** `GET /api/chronicler/ops/sessions` SHALL return only the sessions
  whose `trigger_source` matches the exclusion set (`tick`, `qa`, `healing`,
  `schedule:*`)
- **AND** this endpoint SHALL read the raw per-butler sessions tables directly
  rather than `chronicler.episodes`
- **AND** data from this endpoint SHALL NEVER appear in
  `GET /api/chronicler/episodes`

### Requirement: Calendar Scheduled Blocks Are Not Attendance Assertions

Calendar blocks SHALL project to the `intent` layer and MUST NOT be counted as
lived time on their own. Lived time SHALL be counted only from the `activity`
layer; a calendar block contributes time to an aggregate solely when an
independent activity corroborates it, attributed to that activity's lane.

#### Scenario: Calendar block never asserts attendance

- **WHEN** a calendar block is projected
- **THEN** it is layer `intent`
- **AND** it is excluded from lived-time totals unless an activity corroborates
  it
- **AND** corroborated time is attributed to the activity's lane, not "calendar"

### Requirement: Evidence-Mined Routine Lifecycle

The deterministic weekly routine miner SHALL retain only evidence-backed mined
patterns as active occupation-inference inputs. It SHALL record its most recent
re-detection time and reconcile a missing pattern only after a completed mining
window contains at least one primary activity episode. This lifecycle applies
only to rows with `origin = 'mined'`; owner-declared schedules remain under
owner control.

#### Scenario: Re-detected mined pattern is reconfirmed

- **WHEN** the miner re-detects an existing mined weekday pattern
- **THEN** it SHALL update `last_confirmed_at` using that deterministic run's
  timestamp
- **AND** it SHALL reset `missed_mine_cycles` to zero
- **AND** it SHALL preserve the owner's existing `enabled` and `label` values

#### Scenario: Evidence-backed pattern absence is bounded

- **WHEN** a completed mining run inspected one or more primary activity
  episodes and does not re-detect a mined routine
- **THEN** the routine's `missed_mine_cycles` SHALL increase by one
- **AND** the routine SHALL remain enabled through its first two consecutive
  misses so the owner can review the changed evidence
- **AND** the third consecutive miss SHALL disable that mined routine so it no
  longer feeds occupation inference

#### Scenario: Empty primary evidence does not age out a pattern

- **WHEN** a mining window contains no primary activity episodes
- **THEN** the miner SHALL NOT increment any routine's missed-cycle count or
  disable any routine, because a dark feeder is not evidence of a disappeared
  pattern

#### Scenario: Owner-declared and manually-disabled routines are protected

- **WHEN** a declared routine shares a weekday mask with a mined routine, or an
  owner has manually disabled a mined routine
- **THEN** mining reconciliation SHALL NOT modify the declared row
- **AND** re-detecting the mined row SHALL NOT silently re-enable it

### Requirement: Owner-Mapped Wi-Fi SSID Presence Projection

Chronicler SHALL deterministically project OwnTracks Wi-Fi observations into
owner-place presence episodes using the existing butler state store. The
owner-editable state key `chronicler/owntracks/ssid_places` SHALL contain an
exact, case-sensitive JSON object mapping SSID names to the canonical places
`home` or `work`. This projection SHALL NOT call an LLM.

#### Scenario: Contiguous mapped SSID observations produce presence

- **WHEN** two or more points from the same OwnTracks endpoint carry the same
  mapped SSID no more than 60 minutes apart
- **THEN** the first and last observations bound one activity-layer episode
  with minute precision and medium confidence
- **AND** the episode payload includes the owner-labelled `place`
- **AND** a home mapping produces `presence_episode` in the Rest lane
- **AND** a work mapping produces `occupation_presence_episode` in the Work
  lane and MAY corroborate an approved occupation routine

#### Scenario: Unknown evidence is an explicit boundary

- **WHEN** an observation omits `SSID`, carries an unlabelled SSID, changes to
  a different SSID, or follows the prior observation by more than 60 minutes
- **THEN** that observation closes the preceding contiguous run
- **AND** no episode is emitted for a missing or unlabelled SSID
- **AND** observations on either side SHALL NOT be bridged into one episode

#### Scenario: Mapping edits need no schema migration

- **WHEN** the owner writes a new valid SSID mapping through the Chronicler
  state API or MCP state tool
- **THEN** the scheduled projector reads the new mapping on its next run
- **AND** existing OwnTracks evidence is replayed idempotently when the mapping
  value changes
- **AND** projections made invalid by a removed or relabelled mapping SHALL be
  tombstoned before valid retained evidence is re-projected
- **AND** raw SSID names SHALL NOT appear in episode payloads or source refs

### Requirement: Day-Close Gap Interview Ask Job

The Chronicler SHALL run the once-daily day-close gap interview ask as a deterministic job-mode schedule. The job and the `chronicler_gap_interview` MCP tool SHALL share one ask service, which evaluates the closed day, enforces the max-one-per-day dedupe, applies the low-priority delivery-preferences gate and delivers the one-tap prompt. The answer contracts stay those of chronicler-api "Chronicler Corrections" and connector-telegram-bot gap-interview callback routing, unchanged.

ID: REQ-butler-chronicler-008
Source: RFC 0038 D2; bu-whhll.12; bu-idc5mx.4
Scope: v1-mandatory

#### Scenario: Ask job runs for yesterday in the owner's timezone
- **WHEN** the `chronicler_gap_interview` schedule fires (0 9 * * *, job, owner-local)
- **THEN** the job SHALL compute yesterday as the local calendar day before the dispatch instant in the owner's general timezone, correct across DST changes
- **AND** it SHALL call the shared ask service with that date and timezone and return its status unchanged: `asked`, `already_asked`, `no_gap`, `deferred_quiet_hours`, `delivery_failed` or `not_configured`
- **AND** it SHALL reject unsupported job arguments

#### Scenario: Ask job spawns no session and sends nothing else
- **WHEN** the `chronicler_gap_interview` job runs
- **THEN** it SHALL spawn no session and call no model
- **AND** it SHALL send no message beyond the single prompt the ask service delivers

#### Scenario: Tool and job share the per-day dedupe
- **WHEN** the owner calls the `chronicler_gap_interview` tool for a day the job already asked
- **THEN** the shared ask service SHALL return `already_asked` without delivering again
- **AND** the tool SHALL keep its signature and return statuses

### Requirement: Location-Aware Travel Intent Reconciliation

The deterministic day-close reconciler SHALL weigh one-way travel intents against accepted OwnTracks location fixes and SHALL stamp producer provenance on every calendar intent. A travel intent is a calendar intent between 30 minutes and 24 hours long whose title names a flight or a route written with an arrow. The check SHALL NOT call an LLM or any geocoding or external location service.

ID: REQ-butler-chronicler-013
Source: bu-2tsgqb.7; Chronicler review 2026-10-22 (Oct 16 SQ 800, Oct 21 SIN -> Aomori)
Scope: v1-mandatory

#### Scenario: Displacement across a flight is consistent, not attendance

- **WHEN** two or more accepted fixes at one place fall within 6 hours before (or 1 hour after) a travel intent's start
- **AND** two or more accepted fixes at another place fall within 1 hour before (or 6 hours after) its end
- **AND** the two places are at least 300 km apart and the implied speed is at most 1000 km/h
- **THEN** the intent SHALL be kept with a `consistent` location verdict and the displacement
- **AND** the narration SHALL NOT state that the owner took the planned trip

#### Scenario: Same place before and after contradicts a long trip

- **WHEN** both anchors exist and lie within 50 km of each other
- **AND** the intent expects a long displacement: its title contains explicit flight wording
- **THEN** the intent SHALL be dropped as contradicted with `evidence` set to `location`

#### Scenario: A local route is never contradicted by nearby anchors

- **WHEN** a route intent contains no flight wording (for example `Home -> Office`, `Home -> GYM`, or `SIN -> Aomori`)
- **AND** both anchors exist and lie within 50 km of each other
- **THEN** the intent SHALL be kept with an `unknown` location verdict

#### Scenario: Missing or unreliable location stays unknown

- **WHEN** either anchor has fewer than two fixes, or the anchors are between 50 and 300 km apart, or the implied speed is implausible, or the anchors are within 50 km for an intent that does not expect a long displacement
- **THEN** the location verdict SHALL be `unknown` and SHALL be narrated as neither corroborated nor contradicted
- **AND** fixes flagged `trail_outlier`, fixes with accuracy worse than 1000 m, fixes without a timezone and non-normal privacy fixes SHALL NOT form an anchor

#### Scenario: Travel across local midnight reads neighbouring days

- **WHEN** a travel intent's window plus 6 hours on either side extends beyond the closed local day
- **THEN** the day-close bundle SHALL read location fixes over that whole span, compared as absolute instants

#### Scenario: Butler-written plans keep producer provenance

- **WHEN** a calendar intent comes from an event the calendar module marked `butler_generated`, or its title starts with `BUTLER:`
- **THEN** the reconciled intent SHALL carry `plan_producer = butler`, otherwise `calendar`
- **AND** the narration SHALL describe a butler plan as a plan, never as the owner's own schedule or as attended

### Requirement: Calendar episodes are the owner's own time

The calendar adapter SHALL project a completed instance into an episode only when
`counts_as_owner_time(source role, event metadata)` holds: an event on a partner, household, team or
unclassified calendar with no accepted owner seat, a holiday or birthday feed, an event the owner
declined and an event marked free SHALL NOT become an episode. A skipped instance SHALL still advance
the adapter's watermark so it is not read again. Interaction sync and the encounter ledger SHALL
apply the role gate (`asserts_owner_time`) only, so a free-marked meeting the owner accepted still
counts as one that happened.

ID: REQ-butler-chronicler-024
Source: bu-5ii4gj.16; docs/redesigns calendar pursuit run 26
Scope: v1-mandatory

#### Scenario: A partner calendar's event makes no episode

- **WHEN** an event on a partner calendar lists the owner's address without an owner seat
- **THEN** no episode, interaction or encounter SHALL be created for it, and a primary-calendar event SHALL still create one

#### Scenario: A free accepted meeting still counts for interactions

- **WHEN** the owner accepted a meeting marked free
- **THEN** interaction sync SHALL log it and the chronicler SHALL NOT project it

### Requirement: OwnTracks Location Trail Quality

Chronicler SHALL apply one deterministic trail-plausibility policy to OwnTracks evidence before deriving any location episode. The point projection, the place-cluster projection and the dashboard Map trail SHALL share it. This projection SHALL NOT call an LLM or any external geocoding or location service.

ID: REQ-butler-chronicler-012
Source: bu-2tsgqb.6; Chronicler review 2026-10-22 (Oct 16-18 Beijing trail)
Scope: v1-mandatory

#### Scenario: Impossible jump is kept as evidence but excluded

- **WHEN** a fix lies 1 km or more from the endpoint's last accepted fix and would need a ground speed above 1000 km/h to reach
- **THEN** its `location` point event SHALL still be projected with `payload.trail_outlier` giving the reason and the implied speed
- **AND** the original evidence row SHALL stay unchanged
- **AND** the fix SHALL NOT contribute to any movement, place or away episode, or to the Map trail
- **AND** after three consecutive fixes that are plausible relative to each other, those fixes SHALL be accepted as the new anchor

#### Scenario: Alternating far-city fixes do not fragment the trail

- **WHEN** fixes alternate between two cities about 1,900 km apart within a minute
- **THEN** only the fixes consistent with the accepted trail SHALL be accepted
- **AND** no episode SHALL be derived from the alternating fixes

#### Scenario: One fix is not a movement

- **WHEN** a movement segment holds a single accepted fix, counting fixes carried from earlier batches
- **THEN** no `movement_episode` SHALL be emitted for it
- **AND** the segment SHALL be carried so a later fix within the gap can extend it
- **AND** an emitted episode's `point_count` SHALL count the whole episode, not only the current batch

#### Scenario: Overlapping movement chunks are merged

- **WHEN** a newly started movement segment overlaps a stored movement episode for the same endpoint
- **THEN** the stored episode SHALL be widened to cover both spans
- **AND** no second overlapping movement episode SHALL be emitted

#### Scenario: Stored overlapping movement episodes are repaired

- **WHEN** live movement episodes stored before this rule overlap for the same endpoint, directly or through a chain of overlaps
- **THEN** a one-time repair SHALL keep the earliest of them, widened to the group's full span with its distinct linked fixes and `point_count`
- **AND** the others SHALL be tombstoned with a reason naming the kept episode, and their evidence links SHALL also be linked to it
- **AND** projection carryover pointing at any of them SHALL point at the kept episode
- **AND** a group holding a user correction SHALL be left unchanged
- **AND** running the repair again SHALL change nothing

#### Scenario: Place labels name only justified places

- **WHEN** a place cluster is emitted
- **THEN** its label SHALL come from an owner-declared reference point within its radius
- **OR** failing that, from an OwnTracks region the owner defined that is reported on at least half the cluster's fixes
- **OR** otherwise SHALL be `place_unknown`
- **AND** `payload.label_source` SHALL record which of the three applied

#### Scenario: Away-from-home span

- **WHEN** the owner has declared a `home` reference and accepted fixes lie more than 50 km from every `home` reference
- **THEN** one evidence-layer `away_episode` SHALL span the first through the last such fix, with at least two fixes and a duration of at least 3 hours
- **AND** the span SHALL close at the first fix back within 50 km, and a gap of more than 36 hours SHALL split it
- **AND** the episode SHALL record the maximum distance from home and SHALL NOT count as lived activity time
- **AND** without a `home` reference no away span SHALL be emitted

#### Scenario: Tied fixes share a deterministic identity order

- **WHEN** both trail adapters process the same fixes with equal effective device timestamps
- **THEN** each SHALL use source UUID order for ties, including movement grouping by endpoint
- **AND** ingestion or insertion order SHALL NOT change their plausibility verdicts
- **AND** the existing timestamp-only cursor semantics SHALL remain unchanged

#### Scenario: Isolated startup seed is corrected across batches

- **WHEN** an endpoint's provisional first fix is inconsistent with three later consecutive mutually plausible candidates
- **THEN** the isolated seed SHALL be marked as an outlier and the three candidates accepted, including across batch boundaries
- **AND** a plausible companion SHALL confirm a good seed, while established or unidentified legacy history SHALL NOT be retracted
- **AND** only retained projections identified by their exact source identities SHALL be revised, with no raw evidence change, retention reset or resurrection of expired or tombstoned events
- **AND** movement, place and away carryover SHALL exclude the rejected seed and count re-admitted candidates once

#### Scenario: Bootstrap state and outcome commit together

- **WHEN** a trail adapter persists a bootstrap decision or revises an earlier point marker
- **THEN** bounded identity state, marker revisions and a successful run watermark SHALL commit atomically under source-local serialization
- **AND** a failed or cancelled transaction SHALL NOT advance that success watermark or leave a held lock
- **AND** retry or overlapping runs SHALL converge on the same identities, verdicts and evidence counts
- **AND** unrelated point metadata, privacy, retention, ownership, links and tombstones SHALL remain unchanged

#### Scenario: Merged movement retains its chronological terminal location

- **WHEN** a movement is widened by overlapping stored evidence or replayed with a shorter current span
- **THEN** its terminal coordinates and carryover SHALL correspond to the selected latest end time
- **AND** equal end times SHALL retain a valid stored pair deterministically
- **AND** a later legacy end without a valid pair SHALL remain explicitly unknown rather than borrowing an earlier location
- **AND** canonical source identity, earliest start, evidence union and replay-stable point count SHALL remain intact


## Source References

- Non-Negotiable Rule 1 (single-owner data sovereignty)
- Non-Negotiable Rule 3 (MCP-only inter-butler communication)
- Non-Negotiable Rule 4 (LLM reasoning is ephemeral)
- Non-Negotiable Rule 5 (butler.toml is identity; specs describe behavior)
- RFC 0006 (database schema isolation)
- RFC 0009 (situational context bus — Chronicler reads but does not write)
- RFC 0010 (cross-butler read surface precedent)
- RFC 0014 (Chronicler retrospective time butler — full normative contract)
  §D1 Storage Shape, §D3 Adapter Contract, §D5 Sparse Interpretation
  Guardrails
