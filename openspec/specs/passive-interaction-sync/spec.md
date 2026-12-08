# Passive Interaction Sync

## Purpose

Automatically detect and log interactions from communication channels and
calendar events so the Dunbar tier system has accurate data. Today, interaction
facts are only created when the user explicitly narrates them ("I had coffee with
Chloe"). This spec defines a background job that passively creates interaction
facts from data already in the system: messages in `switchboard.message_inbox`
and events in `relationship.calendar_events`.

## Context

The Dunbar tier engine (`roster/relationship/tools/dunbar.py`) ranks contacts by
exponential-decay scoring over interaction facts (`predicate LIKE 'interaction_%'`,
`scope='relationship'`). Contacts with zero interaction facts are hard-assigned
to tier 1500 regardless of actual communication frequency. This creates a
systematic blind spot: the user's most-contacted people (partner, family, close
friends) can sit at the lowest tier because no pipeline logs their conversations
as interaction facts.

## Requirements

### Requirement: Message-based interaction detection

The relationship butler SHALL run a scheduled job (`interaction_sync`) that scans `switchboard.message_inbox` for recent messages on user-to-person channels, groups them by chat context, and creates direction-aware, group-size-annotated interaction facts for resolved contacts.

#### Scenario: Group-aware pre-grouping by chat identity
- **WHEN** `interaction_sync` runs
- **THEN** it SHALL query `switchboard.message_inbox` grouped by `(chat identity, source_channel, DATE(received_at))` instead of `(source_sender_identity, source_channel, DATE(received_at))`
- **AND** the chat identity SHALL be `request_context->>'external_conversation_id'`, falling back to `request_context->>'source_thread_identity'` for rows without it and then to `source_sender_identity`
- **AND** consecutive messages in one Telegram user-client chat SHALL form one chat group even though each carries a distinct per-message `source_thread_identity` reply target
- **AND** it SHALL collect the DISTINCT sender identities per chat per day from `request_context->'source_sender_identities'` when present, falling back to the scalar `source_sender_identity` otherwise
- **AND** it SHALL skip messages where `request_context->>'interaction_eligible'` is `'false'`

#### Scenario: Batch envelopes carry per-sender identities
- **WHEN** a connector submits a buffered/batch envelope covering several senders
- **THEN** `sender.identity` MUST remain the collapsed sentinel `'multiple'` for backward compatibility
- **AND** the ingest path MUST persist the real per-sender identities to `request_context.source_sender_identities` (a JSON array, derived from `sender.participants`)
- **AND** it MUST persist `sender.owner_sender_id` to `request_context.owner_sender_identity` when the connector reports one
- **AND** `interaction_sync` MUST NOT treat the literal `'multiple'` (or `'unknown'`) as a sender identity
- **AND** single-message envelopes MUST omit both keys, keeping `request_context` unchanged

#### Scenario: Message count is not inflated by the sender fan-out
- **WHEN** the grouping query expands each inbox row to one row per (message, sender) pair
- **THEN** the `message_count` recorded in fact metadata MUST count DISTINCT inbox rows, not fanned-out pairs

#### Scenario: Participant count gate
- **WHEN** the interaction_sync job processes a chat group
- **THEN** it SHALL read `participant_count` from `request_context` if available
- **AND** it SHALL fall back to COUNT(DISTINCT source_sender_identity) in the group if `participant_count` is absent
- **AND** if the resolved participant count exceeds 20, the entire chat group MUST be skipped
- **AND** for DM chats (only one non-owner sender), `group_size` MUST be 1

#### Scenario: Connector-reported owner identity outranks role lookup
- **WHEN** `request_context.owner_sender_identity` is present for a chat group
- **THEN** owner presence SHALL be determined by testing that identity for membership in the group's sender set
- **AND** that sender MUST be excluded from contact resolution, counting as `skipped_owner`
- **AND** this MUST hold even when the owner entity carries no identifier fact for the channel (the normal case for WhatsApp, where resolution runs through phone numbers)
- **AND** when the key is absent, the job SHALL fall back to role-based detection via `public.entities.roles`

#### Scenario: Direction detection from owner presence
- **WHEN** the interaction_sync job processes senders in a chat group
- **THEN** it SHALL partition senders into owner and non-owner sets
- **AND** if the owner sent at least one message in the chat on that day, non-owner contacts SHALL receive an outgoing interaction fact (direction='outgoing')
- **AND** non-owner contacts SHALL always receive an incoming interaction fact (direction='incoming') for their own messages
- **AND** the owner's own sender_identity MUST be excluded from contact resolution (no self-interaction)

#### Scenario: Outgoing deduplication via hour offset
- **WHEN** the interaction_sync job creates both incoming and outgoing facts for the same contact on the same day
- **THEN** incoming facts MUST use the existing channel hour offsets (telegram=0, whatsapp=1, email=2)
- **AND** outgoing facts MUST use offset +12 (telegram=12, whatsapp=13, email=14)
- **AND** this MUST prevent collision under the existing `interaction_log()` deduplication contract

#### Scenario: Group size in fact metadata
- **WHEN** the interaction_sync job creates an interaction fact for a contact in a group chat
- **THEN** the fact's metadata MUST include `group_size` equal to the participant count of the chat
- **AND** DM interactions MUST omit `group_size` or set it to 1

#### Scenario: Detect Telegram user client conversations
- **WHEN** `interaction_sync` runs
- **THEN** it SHALL query `switchboard.message_inbox` for messages where `request_context->>'source_channel'` is `'telegram_user_client'` and `received_at` is within the scan window

#### Scenario: Detect WhatsApp user client conversations
- **WHEN** `interaction_sync` runs
- **THEN** it SHALL apply the same scan-and-resolve logic for messages where `request_context->>'source_channel'` is `'whatsapp_user_client'`

#### Scenario: Detect email conversations
- **WHEN** `interaction_sync` runs
- **THEN** it SHALL apply the same scan-and-resolve logic for messages where `request_context->>'source_channel'` is `'email'`
- **AND** sender resolution SHALL match the sender email address against `relationship.entity_facts` rows with `predicate = 'has-email'`

#### Scenario: Interaction fact creation
- **WHEN** a (entity_id, date, channel, direction) group is resolved
- **THEN** the job SHALL call `interaction_log()` with:
  - `entity_id` = the resolved entity UUID
  - `type` = the source channel name (e.g., `'telegram_user_client'`)
  - `direction` = `'incoming'` or `'outgoing'` as determined by owner presence
  - `occurred_at` = the date with direction-appropriate hour offset
  - `metadata` = `{"source": "interaction_sync", "message_count": N, "group_size": G}`

#### Scenario: Unresolved senders are skipped
- **WHEN** a sender identity does not resolve to an active `relationship.entity_facts` triple for the expected predicate
- **THEN** the job SHALL skip that sender without error
- **AND** it SHALL increment a `skipped_unresolved` counter in the return stats

#### Scenario: Sender resolution uses the canonical channel resolver
- **WHEN** the job resolves sender identities to entities
- **THEN** it SHALL use the shared channel resolver (`resolve_contacts_by_channel_bulk`) rather than an exact-equality triple lookup
- **AND** it MUST therefore honour the canonical `telegram:<bare>` handle prefix and the WhatsApp JID → phone cross-reference

#### Scenario: A total resolution failure is not reported as an empty result
- **WHEN** the job has a non-empty set of sender identities to resolve and resolves none of them
- **THEN** it MUST NOT report a successful zero-fact run
- **AND** it SHALL increment `errors` and set `resolution_degraded` to `true` in the return stats
- **AND** the rationale is that the shared resolver is fail-open by contract (a database error yields all-unresolved rather than raising), which is otherwise indistinguishable from "none of these senders is a known contact"

#### Scenario: Owner messages are excluded from contact resolution
- **WHEN** the resolved entity has role `'owner'` in `public.entities.roles`
- **THEN** the job SHALL skip that entity for contact resolution (no self-interaction)
- **AND** the owner's presence as a sender SHALL be used solely to determine direction for other participants

### Requirement: Calendar-based interaction detection

The `interaction_sync` job SHALL also scan past calendar events for social
gatherings and log an interaction for each attendee who may have been met. INTERIM until the
encounter ledger exists (bu-5ii4gj.3): an occurrence counts when the owner accepted it and it has
started; the attendees are read from the occurrence's participant records
(REQ-module-calendar-043), never from the invitation's addresses.

ID: REQ-passive-interaction-sync-001
Source: bu-5ii4gj.3 slice E1; existing passive-interaction-sync calendar scenarios; RFC 0006 (accepted) schema isolation; [Observed] core_003_calendar.py and CalendarModule._upsert_projection_event; bu-2mpps3 bounded repair
Scope: v1-mandatory

#### Scenario: Detect past calendar events with attendees

- **WHEN** `interaction_sync` runs
- **THEN** it SHALL query `relationship.calendar_events` for events where:
  - `starts_at` is within the scan window
  - `status` = `'confirmed'`
  - The event has attendees in `metadata->'attendees'` (JSONB array)

#### Scenario: Resolve attendees to contacts

- **WHEN** a calendar event has attendees
- **THEN** the job SHALL read the event's `calendar_event_participants` rows at the current resolver version and SHALL NOT resolve the invitation's addresses itself
- **AND** a participant counts only when its resolution is `exact` or `manual`, its role is not `resource` and its response status is not `declined`
- **AND** the owner's own row, an `ambiguous` or `unresolved` address and a resource SHALL NOT be logged (the first two are counted in `skipped_owner` and `skipped_unresolved`)

#### Scenario: An occurrence counts only when the owner accepted it

- **WHEN** the owner's own participant row does not say `accepted` (declined, tentative, unanswered or absent)
- **THEN** the job SHALL log no interaction and mint no co-attended edge for that event
- **AND** it SHALL count the event in `calendar_events_not_encounters`
- **AND** an event whose participants carry no owner row at all counts as accepted when its `metadata.organizer` is an address the owner holds (an event the owner organised through the API or a butler has no seat of the owner's own); an owner row's own answer always decides
- **AND** this is an interim stand-in for "the meeting happened" that the encounter ledger replaces

#### Scenario: An event the owner organised without a seat counts

- **WHEN** an event has no owner participant row and `metadata.organizer` is an address the owner holds
- **THEN** its exact and manual guests who did not decline SHALL count as for an accepted occurrence

#### Scenario: Missing participants are never a fallback

- **WHEN** a provider event has no participant rows, or its rows are not current for its attendee list or the resolver version
- **THEN** the job SHALL log nothing for it, SHALL NOT fall back to the invitation's addresses and SHALL NOT advance the checkpoint past it (see the checkpoint requirement for where it stops)
- **AND** it SHALL count such events in `calendar_participants_pending`
- **AND** a failed participant read SHALL increment `errors`, treat every scanned event as pending, and SHALL NOT read as an empty calendar

#### Scenario: Calendar interaction fact creation

- **WHEN** a participant counts
- **THEN** the job SHALL call `interaction_log()` with:
  - `entity_id` = the participant's entity UUID
  - `type` = `'calendar_event'`
  - `summary` = the event title (e.g., "Dinner at Mario's")
  - `occurred_at` = the event's `starts_at` timestamp
  - `direction` = `'mutual'`
  - `metadata` = `{"source": "interaction_sync", "event_id": "<uuid>", "event_title": "<title>"}`
- **AND** existing `calendar_event` interactions logged before participant records were read SHALL NOT be rewritten or retracted

#### Scenario: Declined events are excluded

- **WHEN** the owner's RSVP status on the event is `'declined'`
- **THEN** the job SHALL skip that event entirely

#### Scenario: Cancelled events are excluded

- **WHEN** a calendar event has `status = 'cancelled'`
- **THEN** the job SHALL skip that event

#### Scenario: Calendar projection query failure is visible

- **WHEN** the job cannot read `relationship.calendar_events` because the table is missing, a required column is missing, or access is denied
- **THEN** it SHALL increment the existing `errors` return counter and log the calendar query failure with its failure category
- **AND** it SHALL retain already-created message interactions and continue returning the existing job result shape
- **AND** a failed calendar read MUST NOT be represented as a successful empty calendar scan or an all-clear

### Requirement: Scan window and checkpoint

The job SHALL maintain a durable checkpoint to avoid re-scanning the full history
on every run.

ID: REQ-passive-interaction-sync-002
Source: Existing passive-interaction-sync Checkpoint persistence scenario and 30-day bound; RFC 0029 honest absence; bu-2mpps3 bounded failure/recovery correction; bu-5ii4gj.3 slice E1 (pending participants)
Scope: v1-mandatory

#### Scenario: Checkpoint persistence

- **WHEN** the job completes successfully and no scanned event is pending
- **THEN** it SHALL store the scan window end time in the butler's state store
  under key `interaction_sync.last_scan_at`
- **AND** the next run SHALL use this as the scan window start time

#### Scenario: Events whose participants are not resolved stop the checkpoint before them

- **WHEN** one or more scanned provider events have no current participant records, or the participant read failed
- **THEN** the job SHALL store a checkpoint just before the earliest such event's `starts_at`, never earlier than this window's start, instead of the scan window end
- **AND** the next run SHALL scan those events again, so a late resolution is counted once and an already-logged interaction is not duplicated
- **AND** the existing 30-day scan cap SHALL still bound how long an unresolved event holds the window

#### Scenario: First run without checkpoint

- **WHEN** the job runs for the first time (no checkpoint exists)
- **THEN** it SHALL scan the last 30 days of messages and calendar events
  as a backfill window

#### Scenario: Scan window cap

- **WHEN** the checkpoint is older than 30 days (e.g., after a long outage)
- **THEN** the scan window start SHALL be capped at 30 days ago to prevent
  unbounded backfill

#### Scenario: Calendar query failure retains the checkpoint

- **WHEN** the message portion has completed but the calendar projection query fails
- **THEN** the job SHALL leave `interaction_sync.last_scan_at` unchanged so the next scheduled run can read the unprocessed calendar events in the original bounded window
- **AND** it SHALL preserve message interactions already created by that run
- **AND** after the calendar query becomes available, rerunning SHALL create the recovered calendar interactions and co-attended edges once without duplicating the previously-created message interactions
- **AND** the existing 30-day scan cap SHALL still apply

#### Scenario: A successful empty calendar read advances normally

- **WHEN** the calendar query succeeds and returns no qualifying events, and the job otherwise reaches checkpoint persistence
- **THEN** the job SHALL persist the scan window end normally rather than treating a genuine empty result as a failed read

### Requirement: Schedule configuration

The relationship butler's TOML `interaction_sync` entry SHALL use
`30 6 * * *` as a 06:30 cron baseline. When `sync_schedules()` creates or
updates that TOML entry, it SHALL calculate `next_run_at` in the startup-resolved
owner-general timezone, falling back to UTC when that timezone
cannot be resolved. The scheduler SHALL apply its deterministic staggering to
that baseline, so dispatch may occur up to 15 minutes later.

The TOML entry does not define a per-row timezone override. At tick time, a
stored `UTC`, `NULL`, or empty sentinel follows the same loop-resolved owner
default, while a retained non-UTC per-row value is handled as that row's
explicit override. An unchanged synced row retains its existing `next_run_at`;
an owner timezone change alone does not cause startup synchronization to
recompute it.

#### Scenario: Default schedule startup synchronization

- **WHEN** the relationship butler starts and `sync_schedules()` creates or
  updates the `interaction_sync` entry
- **THEN** the job SHALL use cron `30 6 * * *` (a daily 06:30 baseline in the
  startup-resolved owner-general timezone, with UTC fallback and
  deterministic scheduler staggering of up to 15 minutes) and
  `dispatch_mode = "job"`

#### Scenario: Unchanged schedule is not recalculated for an owner timezone change

- **WHEN** the relationship butler starts with an unchanged
  `interaction_sync` TOML entry after the owner timezone changes
- **THEN** startup synchronization SHALL retain the row's existing
  `next_run_at` rather than recalculating it solely for that timezone change

### Requirement: Job return stats

The `interaction_sync` job SHALL return the stats described below. Because
messages with `interaction_eligible = 'false'` are filtered before grouping and
stats aggregation, the retained `skipped_ineligible` compatibility field SHALL
be zero and does not count those filtered rows.

ID: REQ-passive-interaction-sync-003
Source: bu-5ii4gj.3 slice E1 (backfills the ID onto the existing requirement)
Scope: v1-mandatory

#### Scenario: Return value

- **WHEN** the job completes
- **THEN** it SHALL return a dict containing:
  - `scan_window_start` (ISO8601 string)
  - `scan_window_end` (ISO8601 string)
  - `processed` (int) — total sender-channel-date combinations examined
  - `logged` (int) — interaction facts created (incoming + outgoing combined)
  - `skipped_unresolved` (int) — senders not found in `relationship.entity_facts`, and calendar attendees whose participant record is `ambiguous` or `unresolved`
  - `skipped_owner` (int) — owner's own sender or participant entries excluded
  - `skipped_ineligible` (int) — always zero; ineligible messages are filtered
    before stats aggregation
  - `skipped_group_too_large` (int) — chat groups exceeding the 20-participant gate
  - `calendar_events_scanned` (int)
  - `calendar_participants_pending` (int) — scanned provider events whose participants are not resolved yet, or every scanned event when the participant read failed
  - `calendar_events_not_encounters` (int) — scanned occurrences that counted for nothing: the owner did not accept them, or their participants are not resolved yet
  - `errors` (int) — checkpoint I/O failures and other non-fatal errors
  - `resolution_degraded` (bool) — `true` when a non-empty set of sender identities resolved to zero entities, which the fail-open resolver cannot distinguish from a genuine "no known contacts" result; callers MUST NOT read a zero-fact run as an all-clear while this is set
  - `co_attended_edges_minted` (int), count of co-attendance relationship edges created from shared calendar events
  - `knows_edges_minted` (int), count of "knows" relationship edges minted during the sync

## Design Notes

### Why a background job instead of ingestion-time extraction?

1. **Decoupled from ingestion hot path** -- the Switchboard ingestion pipeline is
   latency-sensitive. Adding per-message contact resolution and fact creation
   would slow down all message processing.
2. **Batch efficiency** -- grouping messages by (sender, date) produces one fact
   per day per contact instead of one per message.
3. **Idempotent** -- `interaction_log()` deduplicates by (entity_id, predicate, valid_at),
   so the job is safe to re-run.
4. **Channel-agnostic** -- new channels (Slack, Discord) can be added by
   extending the `SYNC_CHANNELS` list without touching the ingestion pipeline.

### Identity resolution strategy

Message channels store sender identifiers differently.  The job maps
`source_channel` to the expected `relationship.entity_facts` predicate and
lookup key for resolution:

| `source_channel`       | Lookup key type  | `entity_facts` predicate |
|------------------------|------------------|--------------------------|
| `telegram_user_client` | `telegram_chat_id` | `has-handle`           |
| `whatsapp_user_client` | `whatsapp_jid`   | `has-handle`             |
| `email`                | `email`          | `has-email`              |

Resolution delegates to the shared channel resolver rather than a bespoke
exact-equality join, so it walks the same candidate chain as the rest of the
system. Exact equality alone is insufficient in practice:

- **Telegram** handles are stored canonically as `telegram:<bare>` (rel_019)
  while senders arrive bare, so the prefixed form must be tried.
- **WhatsApp** has no `has-handle` triples at all; a JID resolves by extracting
  its phone digits and cross-referencing `has-phone`. Stored numbers keep their
  source formatting (`"+65 8000 0001"`, `"+6580000001"`, `"80000002"`), so the
  comparison is digits-only and suffix-based to bridge an omitted country code.
  A JID may also carry a device ordinal (`"<phone>:33@s.whatsapp.net"`) or be an
  opaque linked id (`"<lid>@lid"`); the connector strips the former and
  translates the latter before the identity leaves the ingest path.
- **Email** matches `LOWER()` equality on the address.

Because a digits suffix cannot distinguish a country code from a longer
national number, an ambiguous match (more than one entity) resolves to nobody.
Declining to match is deliberate: this path mints permanent facts, so crediting
the wrong person is worse than crediting none. Unresolved senders are skipped
without error.

### Calendar attendee resolution

Calendar events store attendees as email addresses in the `metadata` JSONB field.
Resolution uses case-insensitive exact match against `relationship.entity_facts`
rows where `predicate = 'has-email'` and `object_kind = 'literal'`.
This means contacts must have a `has-email` triple in `entity_facts` to be
detected from calendar events — contacts without an email fact will not match.
