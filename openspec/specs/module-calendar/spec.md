# Calendar Module

## Purpose

The Calendar module is a provider-agnostic module that reads and writes calendar events, manages event lifecycle (create, update, reschedule, cancel), enforces conflict detection policies, supports timezone-aware scheduling with all-day and timed event semantics, and projects scheduled tasks and reminders into a unified calendar view.

## Requirements

### Requirement: Provider-Agnostic Architecture

The module defines an abstract `CalendarProvider` interface with concrete implementations per provider. Currently only Google Calendar is implemented. The module SHALL track the dedicated "Butlers" calendar id and the user's primary calendar id as distinct roles, and SHALL NOT overwrite the Butlers calendar id when the user changes the default target.

ID: REQ-module-calendar-033
Source: accepted bu-qozovd.1 slice 2; canonical credential and account isolation contracts
Scope: v1-mandatory

#### Scenario: Provider selection at startup with account

- **WHEN** the Calendar module starts up with `provider = "google"` and `account = "work@gmail.com"` in config
- **THEN** a Google provider instance is created with OAuth credentials resolved from the credential store for the specified Google account
- **AND** for normal startup with `core` or `butler_events` selected, the butler calendar ID is resolved from credential store or auto-discovered via shared "Butlers" calendar on that account
- **AND** response-only startup retains the same account-bound credentials but skips calendar discovery and creation

#### Scenario: Provider selection at startup without account (primary)

- **WHEN** the Calendar module starts up with `provider = "google"` and no `account` field in config
- **THEN** credentials are resolved for the primary Google account
- **AND** for normal startup with `core` or `butler_events` selected, behavior is identical to pre-multi-account single-account deployments
- **AND** response-only startup resolves the same primary account without starting normal Calendar discovery or workers

#### Scenario: Calendar ID role resolution

- **WHEN** the Calendar module completes startup and calendar discovery
- **THEN** distinct calendar IDs are tracked with distinct roles:
  - the Butlers calendar id: the dedicated "Butlers" group calendar (auto-discovered or created via `discover_or_create_calendar("Butlers")`, persisted to credential key `GOOGLE_CALENDAR_ID`). This is the **default write target for all butler-authored events** and is also the calendar that scheduled tasks and reminders are pushed to on Google.
  - the primary calendar id: the user's primary Google Calendar (the one marked `primary: true` in Google's calendarList). The user's own events live here; the butler edits them in place but does not create new butler-authored events here by default.
- **AND** the "Butlers" calendar id is treated as immutable for the lifetime of the connected account and is NOT overwritten by `calendar_set_primary`

#### Scenario: Unsupported provider configured

- **WHEN** a provider not in the `_PROVIDER_CLASSES` dict is configured
- **THEN** startup fails with a descriptive error

#### Scenario: Account not connected

- **WHEN** the Calendar module starts with `account = "nonexistent@gmail.com"`
- **AND** no `google_accounts` row exists for that email
- **THEN** startup SHALL fail with a descriptive error directing the user to connect the account via the dashboard OAuth flow

#### Scenario: Account missing required scopes

- **WHEN** the Calendar module starts with an account that does not have `calendar` in its `granted_scopes`
- **THEN** startup SHALL fail with a message directing the user to re-authorize the account with Calendar scope

### Requirement: CalendarConfig Validation

Configuration SHALL be declared under `[modules.calendar]` in `butler.toml` with fields: `provider` (required), `account` (optional, email string — Google account to use), `calendar_id` (optional), `timezone` (default `"UTC"`), `conflicts` (policy defaults), `event_defaults` (notification defaults), and `sync` (sync interval settings).

#### Scenario: Valid calendar config with account

- **WHEN** config is provided with `provider = "google"`, `account = "work@gmail.com"`, and valid timezone
- **THEN** the config is validated and normalized (provider lowercased, timezone stripped, account stripped)

#### Scenario: Valid calendar config without account

- **WHEN** config is provided with `provider = "google"` and no `account` field
- **THEN** the config is valid and the module SHALL use the primary Google account at startup

#### Scenario: Conflict policy configuration

- **WHEN** `conflicts` is configured with a `default_policy`
- **THEN** valid policies are `suggest`, `fail`, `allow_overlap`

### Requirement: Calendar Event CRUD Tools

With omitted or empty tool groups, the module SHALL register 20 MCP tools before conditional invitation-response and historical-fence tools are added under their own requirements. An explicit group list SHALL select only its named groups: the 16 core tools and 4 butler_events tools retain their existing contracts, while invitation responses belong to the response group. Historical-fence reads retain their independent registration contract. The core CRUD tools are: `calendar_list_events`, `calendar_get_event`, `calendar_create_event`, `calendar_update_event`, `calendar_delete_event`, the occurrence-targeted `calendar_update_event_instance`, `calendar_delete_event_instance`, and the read/utility tools `calendar_find_free_slots` and `calendar_list_calendars`. The remaining tools are enumerated by the Butler Event Management Tools (4: `calendar_create_butler_event`, `calendar_update_butler_event`, `calendar_delete_butler_event`, `calendar_toggle_butler_event`), Reminder Tools (3: `reminder_create`, `reminder_list`, `reminder_dismiss`), and Calendar Sync Tools (3: `calendar_sync_status`, `calendar_force_sync`, `calendar_set_primary`) requirements below, plus the `calendar_propose_event` producer (behavior specified by the `calendar-event-proposals` capability). Butler-authored events SHALL default to the dedicated "Butlers" calendar when no explicit `calendar_id` is given; the user's own events SHALL be edited in place on whichever calendar they live on, resolved by event id. A caller MAY pass an explicit `calendar_id` to target a specific calendar; the available `calendar_id` values SHALL be enumerated by the read-only `calendar_list_calendars` source-listing tool (see the Calendar Source Listing Tool requirement).

The retired `attendees` group SHALL register no tools, including when explicitly requested. The standalone `calendar_add_attendees` and `calendar_remove_attendees` tools SHALL NOT be registered. Event attendee fields, attendee arguments on retained create/update tools and approval-bound self invitation responses retain their separate contracts.

ID: REQ-module-calendar-031
Source: accepted bu-qozovd.1 slice 1 design and unchanged AC5
Scope: v1-mandatory

#### Scenario: List events with time window

- **WHEN** `calendar_list_events` is called with optional `start_at`, `end_at`, and `limit`
- **THEN** events from the provider are returned as serialized dicts
- **AND** provider failures return a fail-open response with empty events list and error metadata

#### Scenario: Get single event

- **WHEN** `calendar_get_event` is called with an event_id
- **THEN** the full event is returned from the provider
- **AND** a 404 response returns `{"status": "not_found", "event": null}`

#### Scenario: Caller arguments cannot open a calendar approval gate

- **WHEN** a session passes an approval-asserting argument (such as `_approval_bypass`) to a calendar mutation tool
- **THEN** argument validation SHALL reject it, or the ordinary approval gate SHALL still park the call, and no mutation SHALL occur
- **AND** no calendar tool input schema SHALL declare a parameter that asserts approval
- **AND** a gated mutation SHALL run without parking only while the approvals executor replays the exact stored call, proven by the execution context for that tool and argument digest
- **AND** a parked call SHALL store every public parameter, defaults included, so the replay executes exactly what the owner approved
- **AND** a parked call to a tool that takes `calendar_id` SHALL bind the concrete calendar resolved at park time, so a later default-calendar change cannot redirect the approved effect; an approved row without a bound `calendar_id` SHALL be refused before effect

#### Scenario: Create butler-generated event

- **WHEN** `calendar_create_event` is called with title, start_at, end_at, and optional fields
- **THEN** the event is created on the provider with butler-generated metadata in `extendedProperties.private`
- **AND** conflict detection runs according to the configured policy (suggest alternatives, fail, or allow with approval gate)
- **AND** the event payload is normalized (timezone, all-day inference, notification defaults)

#### Scenario: Create event on an explicitly selected calendar

- **WHEN** `calendar_create_event` is called with an explicit `calendar_id` chosen from the `calendar_list_calendars` result
- **THEN** the event is created on that calendar
- **AND** the `calendar_id` must be one of the discovered provider calendars, else a validation error is raised

#### Scenario: Eager projection write-through on provider mutations

- **WHEN** a provider mutation succeeds (`calendar_create_event`, `calendar_update_event`, or `calendar_delete_event`)
- **THEN** the event is visible in the projection tables before the next sync round-trip
- **AND** a background projection sync still runs for reconciliation and freshness metadata
- **AND** failures in eager projection are logged but do not block the mutation response (fail-open)
- **BECAUSE** Google's incremental sync API has indexing latency (1-5s) after writes, and relying on a sync round-trip to project the mutation creates a race condition where the event may never reach the projection tables

#### Scenario: Update event with partial patch

- **WHEN** `calendar_update_event` is called with an event_id and partial fields
- **THEN** only non-None fields are sent to the provider's PATCH endpoint
- **AND** timezone changes re-emit start/end boundaries with the new timezone
- **AND** `all_day=true` serializes Google `start` and `end` as date-only
  boundaries, never `dateTime` boundaries

#### Scenario: Delete event

- **WHEN** `calendar_delete_event` is called with an event_id
- **THEN** the event is deleted from the provider calendar

### Requirement: CalendarEvent Model

The canonical `CalendarEvent` model SHALL be provider-neutral with fields:
`event_id`, `title`, `start_at`, `end_at`, `timezone`, `all_day`,
`description`, `body`, `location`, `attendees` (list of `AttendeeInfo`),
`recurrence_rule`, `color_id`, `butler_generated`, `butler_name`,
`source_butler`, `source_session_id`, `entity_ids`, `status`, `organizer`,
`visibility`, `etag`, `created_at`, and `updated_at`.

- `all_day` is provider-authoritative boolean truth. Google `start.date` and
  `end.date` boundaries set it to `true`, and all-day writes SHALL preserve the
  same date-only representation.

#### Scenario: Google date-only event preserves all-day truth

- **WHEN** a Google event payload has date-only `start.date` and `end.date`
  boundaries
- **THEN** its `CalendarEvent` has `all_day=true`
- **AND** a create or update carrying that truth serializes Google `start.date`
  and `end.date`, never `dateTime` boundaries

#### Scenario: Google event parsing

- **WHEN** a Google Calendar API event payload is received
- **THEN** it is parsed into a `CalendarEvent`
- **AND** cancelled events return `None`
- **AND** attendees are parsed into `AttendeeInfo` objects with email, display_name, response_status, optional, organizer, self_, and comment fields
- **AND** recurrence rules are extracted from the `recurrence` array
- **AND** butler-generated metadata is extracted from `extendedProperties.private`
- **AND** `description` field is mapped to `body` on the model
- **AND** date-only `start.date` and `end.date` boundaries set `all_day=true`

#### Scenario: Authorship annotation on create

- **WHEN** `calendar_create_event` or `calendar_update_event` is called
- **THEN** the resulting event is annotated with `source_butler` (the butler's name) and `source_session_id` (the current runtime session ID)
- **AND** both values are written to the `calendar_events` row in the projection table

#### Scenario: Entity association on create and update

- **WHEN** `calendar_create_event`, `calendar_update_event`, or `calendar_update_butler_event` is called with a non-empty `entity_ids` set
- **THEN** the junction table `calendar_event_entities` is updated
- **AND** existing entity links for the event are replaced with the new set (full replace, not additive)

#### Scenario: Explicitly clear every entity association

- **WHEN** `calendar_update_event` is called with `entity_ids=[]` and `clear_entity_ids=true`
- **THEN** every existing `calendar_event_entities` row for that event is deleted without attempting an empty insert
- **AND** the eager projection write-through carries the same explicit-clear signal so the workspace reflects the removal before the next provider sync
- **AND** `clear_entity_ids=true` with an omitted or non-empty `entity_ids` value is rejected as ambiguous
- **AND** an omitted `entity_ids`, or an empty list without `clear_entity_ids=true`, remains a no-op that preserves existing links

#### Scenario: Entity association on read

- **WHEN** an event is returned from `calendar_get_event`, `calendar_list_events`, or any projection read path
- **THEN** the event's `entity_ids` field is populated from `calendar_event_entities`

### Requirement: calendar_event_entities Junction Table

The `calendar_event_entities` table SHALL be the cross-reference between `calendar_events` rows and entities in the memory module's entity graph. It MUST enable reverse lookup — given an entity, find all calendar events associated with it — and it SHALL be the authoritative source of participant entity membership for downstream retrospective projection by the Chronicler butler.

Schema: `(event_id UUID REFERENCES calendar_events(id) ON DELETE CASCADE, entity_id UUID REFERENCES public.entities(id) ON DELETE CASCADE)` with a UNIQUE constraint on `(event_id, entity_id)`.

#### Scenario: Entity merge re-pointing

- **WHEN** two entities are merged via `entity_merge()` in the memory module
- **THEN** `calendar_event_entities` rows referencing the source entity are re-pointed to the target entity
- **AND** any duplicates created by the re-point are deleted (deduplication on `(event_id, entity_id)`)
- **AND** failures in the re-pointing step are swallowed gracefully if the table does not exist
- **AND** the parallel chronicler join table `chronicler.episode_entities` is re-pointed in the same `entity_merge()` flow so the two surfaces do not drift; see `butler-chronicler` for the chronicler-side requirement

#### Scenario: Authoritative source for chronicler participant resolution

- **WHEN** the Chronicler `CalendarCompletedAdapter` projects a completed calendar instance into a `chronicler.episodes` row
- **THEN** the adapter SHALL read the upstream attendee → entity resolution from `{schema}.calendar_event_entities` joined through `calendar_events.id` (the upstream event row), NOT from the raw Google Calendar attendee payload
- **AND** the calendar module SHALL remain the sole writer to `calendar_event_entities`; chronicler SHALL NOT mutate or re-resolve attendees on its own
- **AND** when the upstream `calendar_event_entities` table is absent in a deployment (calendar module disabled), the chronicler adapter SHALL degrade gracefully by writing only the owner row into `chronicler.episode_entities` (see `butler-chronicler`)
- **BECAUSE** attendee → entity resolution is a write-time deterministic step owned by the calendar module; the chronicler retrospective view must reflect that decision rather than invent its own

### Requirement: RRULE and Cron Support

The module SHALL support both RFC-5545 RRULE recurrence and cron expressions for event and task projection.

#### Scenario: RRULE occurrence expansion

- **WHEN** an event has a `recurrence_rule` (with or without `RRULE:` prefix)
- **THEN** instances are expanded within a given time window using dateutil
- **AND** each occurrence gets a `(starts_at, ends_at)` pair with configurable duration

#### Scenario: Cron task projection

- **WHEN** a scheduled task has a cron expression
- **THEN** firing times are expanded within a window using croniter
- **AND** each occurrence gets a default duration of 15 minutes

#### Scenario: Recurrence projection window

- **WHEN** recurring events are projected
- **THEN** a rolling 90-day window (`RECURRENCE_PROJECTION_WINDOW_DAYS`) is used

### Requirement: Conflict Detection and Resolution

The module enforces conflict detection policies when creating or rescheduling events. When the policy is `suggest`, suggested alternative slots SHALL respect the owner's scheduling-availability preferences so that no suggestion falls outside the owner's allowed hours/days or inside a no-meeting block.

#### Scenario: Suggest conflict resolution

- **WHEN** an event creation conflicts with existing events and policy is `suggest`
- **THEN** up to 3 alternative time slots are suggested (default `DEFAULT_CONFLICT_SUGGESTION_COUNT = 3`)
- **AND** each suggested slot lies within the owner's scheduling-availability preferences when such preferences are configured

#### Scenario: Fail on conflict

- **WHEN** an event creation conflicts and policy is `fail`
- **THEN** event creation is rejected with a structured error

#### Scenario: Allow overlap with approval gate

- **WHEN** an event creation conflicts and policy is `allow_overlap`
- **THEN** the event is created if no approval enqueuer is set
- **AND** if an approval enqueuer is wired, high-impact overlaps produce `status=approval_required`

#### Scenario: Suggestions respect owner scheduling preferences

- **WHEN** suggested slots are built and owner scheduling-availability preferences are configured (earliest/latest meeting time, allowed days, no-meeting blocks)
- **THEN** the suggestion list SHALL NOT contain a slot that starts before the earliest meeting time, ends after the latest meeting time, falls on a disallowed weekday, or overlaps a no-meeting block

#### Scenario: Suggestions with no owner preferences configured

- **WHEN** suggested slots are built and no owner scheduling-availability preferences row exists
- **THEN** slot suggestion behaves as before (forward-stepping from the last conflict), applying no life-availability filtering

### Requirement: Butler Event Management Tools

The module registers MCP tools for managing butler-owned workspace events (scheduled tasks and reminders projected as calendar entries): `calendar_create_butler_event`, `calendar_update_butler_event`, `calendar_delete_butler_event`, `calendar_toggle_butler_event`. Deletion of a butler workspace event SHALL be scope-aware (`this`, `following`, or the default `series`) rather than series-only.

#### Scenario: Create butler event

- **WHEN** `calendar_create_butler_event` is called with title, timing, and source type (reminder or scheduled task)
- **THEN** a butler-managed event is created with recurrence support (RRULE or cron)
- **AND** the event is tagged with butler metadata for unified calendar projection

#### Scenario: Update butler event

- **WHEN** `calendar_update_butler_event` is called with an event ID and partial fields
- **THEN** only the provided fields are updated (timing, recurrence, enabled status)

#### Scenario: Delete butler event

- **WHEN** `calendar_delete_butler_event` is called with an event ID
- **THEN** the butler event is deleted with scope-aware semantics (`this`, `following`, or the default `series`)
- **AND** high-impact mutations require approval gate

#### Scenario: Toggle butler event

- **WHEN** `calendar_toggle_butler_event` is called with an event ID and enabled flag
- **THEN** the butler event is paused or resumed without deletion
- **AND** high-impact mutations require approval gate

### Requirement: Google OAuth and Rate Limiting

The Google provider SHALL handle OAuth token refresh and rate-limited retries, resolving credentials for the configured account.

#### Scenario: OAuth token refresh for specific account

- **WHEN** the access token expires or is not cached
- **THEN** a refresh-token exchange is performed against `https://oauth2.googleapis.com/token` using the refresh token for the configured Google account
- **AND** the new token is cached with an early-expiry safety margin (60s before actual expiry)
- **AND** on successful refresh, `google_accounts.last_token_refresh_at` SHALL be updated

#### Scenario: Rate-limit retry

- **WHEN** a Google Calendar API request returns 429 or 503
- **THEN** the request is retried up to 3 times with exponential backoff (base 1.0s)

#### Scenario: Credential redaction in errors

- **WHEN** an error message might contain credential values
- **THEN** patterns like `client_secret=...`, `refresh_token=...`, `access_token=...` are redacted before logging or returning to the caller

### Requirement: Reminder Tools

The module SHALL register three MCP tools for managing butler-owned reminders as native calendar events: `reminder_create`, `reminder_list`, `reminder_dismiss`. Reminders are stored as `calendar_events` rows with `source_kind = 'internal_reminders'` and scoped to the calling butler via `source_butler`. `calendar_events` is the sole authoritative store for reminders.

#### Scenario: Create reminder as calendar event

- **WHEN** `reminder_create` is called with `title`, `due_at`, and optional `body`, `ends_at`, `recurrence`, `entity_ids`, `timezone`
- **THEN** a row is inserted into `calendar_events` with `source_kind = 'internal_reminders'`, `source_butler = <calling butler>`, `status = 'confirmed'`
- **AND** `ends_at` defaults to `due_at + 15 minutes` when not provided
- **AND** `recurrence` accepts `"daily"`, `"weekly"`, `"monthly"`, or `"yearly"` and is mapped to an RRULE string
- **AND** `entity_ids` are stored in `calendar_event_entities` for reverse lookup
- **AND** the response includes `event_id`, `title`, `starts_at`, `ends_at`, `recurrence_rule`, `entity_ids`, and `source_butler`

#### Scenario: List reminders

- **WHEN** `reminder_list` is called with optional `entity_id`, `due_before`, and `include_dismissed` filters
- **THEN** reminders are fetched from `calendar_events` where `source_kind = 'internal_reminders'` and `source_butler = <calling butler>`
- **AND** entity associations are resolved in a single batch fetch from `calendar_event_entities`
- **AND** dismissed reminders (status = 'cancelled') are excluded unless `include_dismissed=True`
- **AND** an unavailable DB pool returns an empty list (fail-open)

#### Scenario: Dismiss one-time reminder

- **WHEN** `reminder_dismiss` is called with an `event_id` that has no `recurrence_rule`
- **THEN** the `calendar_events` row `status` is set to `'cancelled'`

#### Scenario: Dismiss recurring reminder occurrence

- **WHEN** `reminder_dismiss` is called with an `event_id` that has a `recurrence_rule`
- **THEN** the earliest non-cancelled instance in `calendar_event_instances` has its `status` set to `'cancelled'`
- **AND** the series event row remains active so future occurrences continue to be projected

### Requirement: Reminder Dispatch via tick()

The module SHALL expose an async `tick(source_butler, notify_fn=None)` method that the butler core can call periodically to evaluate and dispatch due reminders.

#### Scenario: One-time reminder dispatch

- **WHEN** `tick(source_butler)` is called
- **AND** a one-time reminder (no `recurrence_rule`) has `starts_at <= now` and `metadata->>'last_notified_at'` is absent
- **THEN** `notify_fn` is called with a `notify.v1` envelope containing the reminder title and `due_at`
- **AND** `metadata.last_notified_at` is updated on the event row to prevent duplicate delivery

#### Scenario: Recurring reminder per-occurrence dedup

- **WHEN** `tick(source_butler)` evaluates recurring reminders
- **THEN** it joins `calendar_event_instances` to find instances where `starts_at <= now` and `metadata->>'notified_at'` is absent
- **AND** each instance fires exactly once: after dispatch, `notified_at` is stamped on the instance row (not the series event)
- **AND** cancelled instances (status = 'cancelled') are skipped
- **BECAUSE** stamping dedup metadata on the instance ensures each occurrence of a recurring series fires independently

#### Scenario: Scoping to a butler

- **WHEN** `tick(source_butler)` is called with a butler name
- **THEN** only `calendar_events` owned by that butler (via `calendar_sources.butler_name = source_butler`) are evaluated
- **AND** each butler's due reminder evaluation is isolated from other butlers

#### Scenario: tick() with no notify_fn

- **WHEN** `tick(source_butler, notify_fn=None)` is called
- **THEN** due reminders are identified and logged but not dispatched
- **AND** dedup metadata is NOT written (so they will fire again when a real notify_fn is provided)

### Requirement: Calendar Sync Tools

The module registers MCP tools for sync observability and manual triggering: `calendar_sync_status`, `calendar_force_sync`, and `calendar_set_primary`. `calendar_force_sync` SHALL support an operator-driven full re-sync (cursor recovery) in addition to the default incremental sync, and `calendar_sync_status` SHALL expose a per-source `error_kind` classification so the dashboard can distinguish a stale source that needs **Recover** (full re-sync) from one that needs **Reconnect** (re-authorization).

#### Scenario: Query sync status

- **WHEN** `calendar_sync_status` is called
- **THEN** it returns the current sync state: last sync time, sync token validity, pending changes count, and last error
- **AND** if sync is not configured, returns `sync_enabled=False` (fail-open)

#### Scenario: Sync status carries per-source error_kind

- **WHEN** `calendar_sync_status` is called and a source has a recorded error
- **THEN** the per-source freshness includes an `error_kind` classifying the failure as one of `none`, `token_expired`, `auth`, `not_found`, or `transient`
- **AND** a healthy source reports `error_kind = "none"`
- **AND** the raw `last_error` string remains available alongside `error_kind`

#### Scenario: Force incremental sync (default)

- **WHEN** `calendar_force_sync` is called without `full` (or with `full=false`)
- **THEN** an immediate sync is triggered outside the normal polling schedule using the stored incremental sync token
- **AND** if a background poller is running, it is signaled; otherwise an inline one-off sync runs
- **AND** provider errors are recorded in `last_sync_error` rather than raised (fail-open)

#### Scenario: Force full re-sync for cursor recovery

- **WHEN** `calendar_force_sync` is called with `full=true`
- **THEN** the sync runs against `sync_token=None` (a full re-sync over the configured `full_sync_window_days` window) instead of the stored incremental token
- **AND** the recovery is logged so operators can see that a full re-sync ran
- **AND** the response indicates that a full recovery was performed

#### Scenario: Token-expiry recovery is logged

- **WHEN** an incremental sync fails because the sync token expired (Google `410 Gone`) and the module falls back to a full re-sync
- **THEN** the token-expiry recovery is logged
- **AND** the source's `error_kind` is classified as `token_expired`

#### Scenario: Set primary calendar

- **WHEN** `calendar_set_primary` is called with a `calendar_id`
- **THEN** the default target calendar is updated to the specified calendar
- **AND** the choice is persisted to the credential store so it survives restarts
- **AND** the `calendar_id` must be one of the discovered provider calendars

### Requirement: Event Home-Calendar Resolution

When a mutation (`calendar_update_event`, `calendar_delete_event`) is issued by event id without an explicit `calendar_id`, the module SHALL resolve the calendar the event actually lives on rather than defaulting to a single calendar. This prevents butler-authored events on the Butlers calendar from being mutated against the wrong calendar (404 / silent miss) once they no longer live on primary.

#### Scenario: Home calendar resolved from the projection

- **WHEN** a mutation is issued for an `event_id` whose provider origin reference exists in the `calendar_events` projection
- **THEN** the home calendar is resolved by joining `calendar_events.origin_ref` to its `calendar_sources.calendar_id`
- **AND** the mutation targets that calendar

#### Scenario: Explicit override wins over resolution

- **WHEN** a mutation is issued with an explicit `calendar_id`
- **THEN** the resolver is bypassed and the supplied calendar is used (validated against discovered calendars)

#### Scenario: Fallback when the projection has no record

- **WHEN** a mutation is issued for an `event_id` not present in the projection
- **THEN** the resolver performs a bounded search across discovered calendars (Butlers calendar and primary at minimum) to locate the event
- **AND** if the event cannot be located, the mutation falls back to the primary calendar and a not-found response is surfaced fail-open rather than raising

### Requirement: Programmatic Butler-Authored Event Creation

The programmatic inter-module entry point `create_user_event` (used by e.g. health/meal logging) SHALL be a first-class butler-authored write: it targets the dedicated "Butlers" calendar and stamps butler-generated provenance, consistent with `calendar_create_event`.

#### Scenario: Meal/health event lands on the Butlers calendar

- **WHEN** another module calls `create_user_event(title, start_at, end_at, description)`
- **THEN** the event is created on the dedicated "Butlers" calendar
- **AND** it is stamped with butler-generated metadata (`butler_generated=true`, `butler_name`) and `BUTLER:` title branding
- **AND** the `calendar.write` permission grant is enforced via the permissions matrix before the provider write

### Requirement: [TARGET-STATE] Calendar Sync and Projection

The module SHALL provide provider sync with incremental/full modes and a unified projection table for fast dashboard queries.

#### Scenario: Incremental sync via sync token

- **WHEN** a sync token exists for a calendar
- **THEN** incremental sync fetches only changed events since the last token
- **AND** an expired sync token triggers a full sync fallback

#### Scenario: Internal task projection

- **WHEN** the butler has scheduled tasks with cron expressions
- **THEN** a periodic background task projects them as `SOURCE_KIND_INTERNAL_SCHEDULER` entries

#### Scenario: Sync deadman escalates persistent staleness to QA

- **GIVEN** an enabled provider source's `calendar_sync_cursors` has not
  stamped `last_synced_at` within 2x the poll interval
  (`DEFAULT_SYNC_INTERVAL_MINUTES`, absent a per-butler override)
- **WHEN** the dashboard-api's independent sync-deadman check (external to
  each butler's own sync-poller task, so a dead poller loop cannot silence
  its own watchdog) observes the same stale-source composition across two
  consecutive check ticks
- **THEN** it escalates once — a `public.healing_attempts` case in terminal
  `unfixable` status with a human-action `error_detail` — debounced via
  `public.audit_log` first-detected/escalated markers so a single-tick blip
  or an already-escalated composition never re-fires (no notification storm)
- **AND** an operator-disabled source (`sync_enabled: false`) and an internal
  (non-provider) source are never flagged — only genuine provider-sync death
  counts

#### Scenario: Superseded provider instance pruned on time-drifted re-sync

- **GIVEN** a provider (`lane="user"`) event already projected as one
  `calendar_event_instances` row, whose `origin_instance_ref` embeds the event
  start (`f"{event_id}:{start.isoformat()}"`)
- **WHEN** a later sync re-projects the same event at a drifted start (the
  `ON CONFLICT (event_id, origin_instance_ref)` upsert INSERTs a NEW instance
  under a different `origin_instance_ref` rather than updating the prior one)
- **THEN** the sync deletes every other instance of that
  `event_id` (`origin_instance_ref IS DISTINCT FROM` the just-written ref) so the
  ledger converges to exactly one instance per provider event
- **AND** the prune is fail-open — a DB error is logged and never propagates into
  the sync loop
- **BECAUSE** a provider event projects to exactly one instance per sync; without
  the prune, each time-drifted re-sync leaves a stale copy behind and the same
  event renders twice with two different windows

#### Scenario: Probe/sentinel calendar source never registered and purged once

- **GIVEN** a sentinel calendar id used only by credential/health probes
  (`__invalid_check__`), never a real calendar
- **WHEN** any source-registration path is reached
  with that calendar id
- **THEN** registration is refused (returns `None`, no `calendar_sources` row
  written) so no bogus `provider:<name>:__invalid_check__` source can pollute the
  source-freshness ledger
- **AND** on module startup a one-time idempotent purge deletes any residual
  probe source (`DELETE FROM calendar_sources WHERE calendar_id = ANY(...)`,
  cascading to its events/instances/cursors), a no-op once clean
- **BECAUSE** a probe that historically reached the sync path persisted a
  permanent phantom source that showed as a perpetually-stale lane in the
  freshness ledger

#### Scenario: Projection authorship fields normalize missing provenance

- **WHEN** a projection row is written and `source_butler` is null, blank, or the sentinel `"unknown"`
- **THEN** the write SHALL fall back to the module's canonical butler name and finally `DEFAULT_BUTLER_NAME` before inserting into `calendar_events.source_butler`
- **AND** `source_session_id` SHALL be stripped and blank values SHALL be stored as `NULL`
- **BECAUSE** projection authorship columns are part of the durable calendar event provenance contract and must remain canonical while satisfying the non-null database constraint

### Requirement: Dual-Lane Ownership and Authoritativeness

The projection SHALL use a dual-lane model to separate event authority. Each `calendar_sources` row has a `lane` field: `"user"` or `"butler"`. The lane determines which system is authoritative for an event's state.

- **`lane="user"`** — Provider-synced external events (meetings, appointments created by humans on Google Calendar). Google is the source of truth. The local projection faithfully mirrors whatever the provider reports on each sync cycle.
- **`lane="butler"`** — Internal scheduled tasks and reminders managed by the butler. The butler's `calendar_events` rows (for reminders with `source_kind='internal_reminders'`) and `scheduled_tasks` table are the source of truth. These are pushed outbound to Google for visibility but Google is never read back as authoritative for them.

#### Scenario: Butler-generated events in provider sync projection

- **WHEN** the provider sync processes events returned by an incremental or full sync
- **THEN** all events are persisted to the projection, including butler-generated ones
- **AND** butler-generated metadata (`butler_generated`, `butler_name`) is preserved in the projection row metadata for UI differentiation
- **BECAUSE** butler events created via `calendar_create_event` are user-lane workspace mutations (not internal scheduler items) and should be visible in the provider projection

#### Scenario: Butler overwrites external edits to butler-owned events

- **WHEN** a user manually moves or edits a pushed butler-owned event (a scheduled task or internal reminder) directly on Google Calendar
- **AND** the next sync and push cycle runs
- **THEN** the provider sync persists the edited copy to the projection with its butler-generated metadata, like any other butler-generated event (there is no butler-generated filter)
- **AND** the outbound push of internal events overwrites the Google event with the butler's local state (title, start/end from `scheduled_tasks` or `calendar_events` with `source_kind='internal_reminders'`)
- **AND** the projection converges on the restored state on the following sync
- **BECAUSE** the butler's database is authoritative for butler-owned events; Google is a read-only mirror for them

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
- **AND** direct Google Calendar edits will be silently reverted on the next sync cycle

### Requirement: [TARGET-STATE] Unified Calendar View

The dashboard SHALL provide a page at `/butlers/calendar` with a view toggle between user events and butler-managed schedules/reminders, backed by an in-app projection table.

#### Scenario: Projection status tracking

- **WHEN** the projection is queried
- **THEN** a staleness status is returned: `fresh`, `stale` (exceeds 2x sync interval), or `failed`

#### Scenario: Grid-level sync-freshness plaque

- **GIVEN** the worst (maximum-staleness) enabled source's `sync_state` is not
  `fresh` (per the per-source status above)
- **WHEN** the calendar workspace page renders
- **THEN** a degraded clause appears above the grid — where the owner actually
  looks, not only as a small dot in the Sources tab — naming the worst
  source's staleness (e.g. "Last synced Apr 7 — 96 days ago") with a
  "Sync now" action wired to the existing sync mutation
- **AND** the clause is absent (quiet) when every enabled source is fresh
- **AND** only provider sources count: each connected source carries
  `sync_applicable` (true only for `source_kind = provider_event`), and an
  internal source (schedules, reminders) is excluded from the worst-of because
  it is projected locally and never gets a sync cursor — its null
  `last_synced_at` is normal, not "Never synced" (same rule as the sync
  deadman)

#### Scenario: Freshness plaque never silently reads as fresh

- **WHEN** the source-freshness data is unavailable (the meta fetch errored)
  or empty despite sources genuinely existing
- **THEN** the plaque renders a degraded clause ("Sync status unavailable" /
  "Sync status unknown") rather than rendering nothing
- **BECAUSE** rendering nothing is indistinguishable from "everything is
  fresh" to the owner — the exact failure mode that let a 96-day-old sync
  outage present as a healthy, fully-authoritative week

#### Scenario: Freshness plaque honors a partial sources fan-out failure

- **WHEN** the workspace meta fetch returns HTTP 200 but at least one targeted
  butler schema's `calendar_sources` fan-out FAILED (so `connected_sources` is
  silently incomplete) and the sources that DID respond all read `fresh`
- **THEN** the meta envelope carries `sources_available: false` and the plaque
  renders a degraded clause ("Sync status unavailable") rather than the quiet
  all-clear the returned-fresh sources would otherwise produce
- **BECAUSE** a partial fan-out failure drops the failed schema's sources
  entirely, so the worst-of the *returned* sources is not the worst of the
  *real* sources — reading it as fresh is the same false all-clear as an
  outright meta error, and MUST be surfaced, never suppressed

### Requirement: Calendar Event Full-Text Search Index

The calendar projection SHALL support index-backed substring search over the human-readable event text. A core Alembic migration (next in the `core_*` chain) SHALL ensure the `pg_trgm` extension and create a GIN trigram index over `calendar_events(title, description, location)` in each butler schema, so free-text lookups do not require a sequential scan of the projection.

#### Scenario: Trigram index migration is idempotent and reversible
- **WHEN** the search-index core migration runs against a butler schema
- **THEN** it executes `CREATE EXTENSION IF NOT EXISTS pg_trgm` and creates a GIN trigram index (`gin_trgm_ops`) over `calendar_events(title, description, location)` with `IF NOT EXISTS`
- **AND** re-running the migration is a no-op (no duplicate index, no error)
- **AND** the migration `downgrade()` drops the index (`DROP INDEX IF EXISTS`) while leaving the shared `pg_trgm` extension installed

#### Scenario: Search index covers the searchable projection columns
- **WHEN** the projection stores a `calendar_events` row with `title`, optional `description`, and optional `location`
- **THEN** all three columns are covered by the trigram index so a substring query against any of them is index-eligible
- **AND** the index is per-schema, consistent with the projection's per-butler-schema layout

### Requirement: Calendar Event Full-Text Search Query

The module SHALL expose a fan-out search over the `calendar_events` projection that matches a free-text query against `title`, `description`, and `location`, returns matches ranked by trigram relevance with each match's date(s), and degrades fail-open when the trigram index or extension is unavailable. This is the contract behind the `GET /api/calendar/workspace/search` endpoint (see `dashboard-api`). The result envelope SHALL carry an `available` boolean that is `false` only when EVERY targeted schema fails to respond, so callers can distinguish "nothing matched" from "search could not run".

#### Scenario: Ranked match across title, description, and location
- **WHEN** a non-empty query is searched against the projection
- **THEN** `calendar_events` rows whose `title`, `description`, or `location` match the query (trigram similarity / substring) are returned
- **AND** results are ranked by trigram relevance and carry each match's event date(s) so callers can group by day and jump-to
- **AND** the search is fanned out across butler schemas and honors lane (`view`) and `butlers`/`sources` scoping

#### Scenario: Empty query returns no matches
- **WHEN** the search is invoked with a missing or blank query string
- **THEN** an empty result set is returned (the search SHALL NOT return the entire projection)
- **AND** no error is raised

#### Scenario: Degraded search when the trigram index is unavailable
- **WHEN** a probed butler schema lacks the `pg_trgm` extension or the trigram index
- **THEN** the search degrades fail-open — it falls back to a substring (`ILIKE`) match for that schema or skips it — rather than raising a 500
- **AND** results from schemas where the index is present are still returned

#### Scenario: available signal is false only when all targeted schemas fail
- **WHEN** the search fan-out completes across all targeted butler schemas
- **THEN** the result envelope's `available` flag is `false` if and only if every targeted schema failed to respond (pool error, or both trigram and ILIKE queries raised for that schema)
- **AND** `available` is `true` whenever at least one schema responded successfully — even if it returned an empty match set or fell back to ILIKE
- **BECAUSE** `available=false` means "the search could not run" (caller should show "search unavailable"), whereas an empty `matches` with `available=true` means "the search ran and found nothing"

### Requirement: Free/Busy Availability Query

The `CalendarProvider` interface SHALL expose a windowed, multi-calendar free/busy query `get_free_busy(calendar_ids, start_at, end_at)` that returns merged busy windows. This generalizes the existing single-calendar, candidate-window free/busy lookup that previously lived only inside conflict detection. `find_conflicts` SHALL be implemented in terms of `get_free_busy` so the provider's `/freeBusy` request/response handling exists in exactly one place.

#### Scenario: Free/busy across multiple calendars over an arbitrary window

- **WHEN** `get_free_busy` is called with a list of `calendar_ids` and a `start_at`/`end_at` window
- **THEN** the provider returns the busy windows for all requested calendars merged into a single list bounded by the requested window
- **AND** for the Google provider this reuses the existing `/freeBusy` request body (`timeMin`, `timeMax`, `timeZone`, `items`) and the existing `calendars` → `busy[]` parsing, with `items` carrying every requested calendar id

#### Scenario: Empty result when no busy windows

- **WHEN** `get_free_busy` is called and no calendar reports any busy window in the requested range
- **THEN** an empty list of busy windows is returned

#### Scenario: find_conflicts delegates to get_free_busy

- **WHEN** `find_conflicts` is called for a candidate event on a single calendar
- **THEN** it resolves conflicts via `get_free_busy(calendar_ids=[calendar_id], start_at=candidate.start_at, end_at=candidate.end_at)`
- **AND** its return shape (a list of synthetic `(busy)` `CalendarEvent`s) and signature are unchanged from before the refactor

#### Scenario: Free/busy uses the existing calendar OAuth scope

- **WHEN** the Google provider issues a free/busy query
- **THEN** it authorizes the request with the already-granted `calendar` scope and requires no additional OAuth scope

### Requirement: Find Free Slots Tool

The module SHALL register an MCP tool `calendar_find_free_slots` that turns free/busy data into ranked open time slots. It is a read-only availability tool: it proposes slots and never creates, updates, or deletes an event.

#### Scenario: Rank open slots over a search window

- **WHEN** `calendar_find_free_slots` is called with a `duration_minutes`, a `search_start`/`search_end` window, optional `calendar_ids`, and optional structured `constraints`
- **THEN** it queries `get_free_busy` over the window, subtracts the busy windows to obtain free gaps, splits each gap into `duration_minutes`-sized candidate slots, and returns them ranked earliest-first (constraint-matching slots preferred)
- **AND** at most `limit` slots are returned
- **AND** no event is created, updated, or deleted as a side effect

#### Scenario: Slots respect owner scheduling preferences

- **WHEN** `calendar_find_free_slots` runs and owner scheduling-availability preferences are configured
- **THEN** returned slots lie within the owner's allowed meeting hours and days and do not overlap any no-meeting block
- **AND** when no owner preferences row exists, only busy-window subtraction and the search window constrain the results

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

### Requirement: Recurrence-Scoped Occurrence Mutation

When a mutation targets a recurring event, the module SHALL support operating on a single occurrence (`this`) or the occurrence-and-onward remainder (`following`) in addition to the whole series (`series`), via the `recurrence_scope` argument on `calendar_update_event` / `calendar_delete_event` and the dedicated `calendar_update_event_instance` / `calendar_delete_event_instance` tools. Occurrence-scoped mutations SHALL persist provider EXDATE/RDATE recurrence entries and mark the affected `calendar_event_instances` rows `is_exception = true`.

#### Scenario: Single occurrence detached as an exception

- **WHEN** an occurrence-scoped mutation (`recurrence_scope="this"` or `calendar_*_event_instance`) is applied to a base recurring `event_id` and an `instance_start_at`
- **THEN** the original occurrence slot is EXDATE-d from the series recurrence array on the provider
- **AND** the matching `calendar_event_instances` row (keyed by `event_id` + occurrence start) is marked `is_exception = true`
- **AND** occurrences other than the named one are unaffected

#### Scenario: This-and-following split at the boundary

- **WHEN** a mutation is applied with `recurrence_scope="following"` for a base recurring `event_id` and an `instance_start_at`
- **THEN** the original series RRULE is bounded with an `UNTIL` just before `instance_start_at`
- **AND** the mutation applies to the named occurrence and every later occurrence
- **AND** occurrences before the boundary remain unchanged

#### Scenario: Impact preview reports occurrences touched

- **WHEN** a recurrence-scoped mutation is evaluated before the provider write
- **THEN** an impact preview reports the number of occurrences the mutation will touch: 1 for `this`, the remaining-from-boundary count for `following`, and the whole-series occurrence count for `series`
- **AND** the count feeds the high-impact approval gate so large `series` / `following` mutations are gated while a single-occurrence `this` mutation is not

#### Scenario: Large series edit requires exact approved replay

- **WHEN** a series update or delete affects at least ten occurrences in the 90-day recurrence projection window
- **THEN** it SHALL return `approval_required` and park the canonical executable call before any provider write
- **AND** the parked call SHALL bind the resolved calendar and every public argument with its default
- **AND** only the approvals executor replaying that exact approved call SHALL resume its pending workspace action and execute once
- **AND** a changed default calendar SHALL NOT redirect the approved replay

#### Scenario: Approval unavailable refuses high-impact mutations

- **WHEN** no approval enqueuer is wired and a series or following mutation affects at least ten projected occurrences, or a workspace butler-event delete or toggle is requested
- **THEN** the tool SHALL return `approval_unavailable` without any provider or native mutation
- **AND** the workspace action SHALL record a terminal no-effect result so its request ID replays the refusal instead of remaining pending
- **AND** after approvals become available a new request ID MAY request approval

#### Scenario: Low-impact mutations do not require an enqueuer

- **WHEN** no approval enqueuer is wired and a recurrence mutation affects only `this` or fewer than ten projected occurrences
- **THEN** the recurrence impact gate SHALL permit the mutation while preserving permission, overlap and other applicable checks

#### Scenario: Unknown recurrence scope rejected

- **WHEN** `calendar_update_event` or `calendar_delete_event` is called with a `recurrence_scope` other than `this`, `following`, or `series`
- **THEN** the call is rejected with a validation error and no provider mutation is issued

### Requirement: Calendar Source Listing Tool

The module SHALL register a read-only `calendar_list_calendars` MCP tool that wraps `provider.list_calendars()` and returns the calendars available on the connected account in a normalized, butler-aware shape. This backs the dashboard's per-event calendar selector and the sources drawer; it is the source of the `calendar_id` values a caller may pass as an explicit target to `calendar_create_event`.

#### Scenario: List calendars on the connected account

- **WHEN** `calendar_list_calendars` is called
- **THEN** each calendar is returned with `calendar_id`, `summary` (display name), `primary`, `access_role`, `is_butlers_calendar`, and `selectable`
- **AND** the dedicated "Butlers" calendar is flagged with `is_butlers_calendar = true`
- **AND** a calendar whose access role is not `writer` or `owner` is marked `selectable = false` so it cannot be offered as a write target

#### Scenario: Provider failure fails open

- **WHEN** `calendar_list_calendars` is called and the provider raises an error
- **THEN** an empty calendar list is returned with error metadata rather than the call raising

### Requirement: Reversible Mutation Pre-State Capture

The calendar module SHALL capture the pre-mutation event state of every
reversible user-lane mutation into the recorded `action_result` so an inverse
is reconstructable. For `workspace_user_update` and `workspace_user_delete`,
the captured pre-image MUST include `all_day` with the existing title, start,
end, timezone, recurrence, calendar, and linked-people fields. The dashboard
undo endpoint SHALL pass the nullable `all_day` truth through the inverse
`calendar_update_event` or `calendar_create_event` payload without an extra
provider read.

**Amendment (bu-q11586.7, owner decision bu-kf3n4i = A).** The dashboard undo
endpoint (`POST /api/calendar/workspace/undo/{action_id}`) no longer exists. The
module's pre-state capture and the calendar MCP tools are unchanged: the captured
pre-image stays in `action_result` as audit evidence and for any future inverse
caller, but no dashboard route consumes it.

#### Scenario: All-day pre-state round-trips through undo

- **WHEN** an applied user-lane update or delete has a captured pre-state with
  `all_day=true` and the dashboard reverses it
- **THEN** the inverse `calendar_update_event` or `calendar_create_event` call
  carries `all_day=true` with the captured start and end boundaries
- **AND** Google receives `start.date` and `end.date`, with no `dateTime`
  boundary in the inverse write
- **AND** the existing `this`, `following`, and `series` recurrence-scope
  semantics remain unchanged

#### Scenario: Update captures the pre-mutation event state

- **WHEN** `calendar_update_event` resolves an existing event and applies a patch
- **THEN** the finalized `action_result` for the `workspace_user_update` row
  includes the pre-mutation event state (at least title, start_at, end_at,
  timezone, `all_day`, location, description, attendees, recurrence_rule, the
  resolved calendar id, and `entity_ids`) under a stable key, alongside the
  existing post-mutation outcome
- **AND** the pre-state reuses the `existing_event` already fetched before the
  PATCH and reads local `entity_ids` from the projection when available, adding
  no extra provider round-trip

#### Scenario: Delete captures the pre-deletion event state

- **WHEN** `calendar_delete_event` removes an existing event
- **THEN** the finalized `action_result` for the `workspace_user_delete` row
  includes the pre-deletion event state (the fields needed to recreate the event)
  under the same stable key
- **AND** the captured pre-image is sufficient for an inverse
  `calendar_create_event` to recreate the event and its linked people on its home
  calendar

#### Scenario: Pre-state is absent for non-reversible or non-applied outcomes

- **WHEN** a mutation finalizes with status `failed` or `noop` (e.g. the target
  event was not found), or the mutation is a create (which has no pre-image)
- **THEN** no pre-mutation state is required in `action_result`
- **AND** the undo endpoint treats the absence of pre-state on an otherwise
  reversible action as a fail-fast condition (it does not guess an inverse)

#### Scenario: Idempotent-replay path is unchanged by capture

- **WHEN** a mutation is replayed under the same `request_id` and resolves to the
  previously recorded projection action
- **THEN** the existing replay behavior is preserved (the prior `action_result` is
  returned with `idempotent_replay=true`)
- **AND** capturing pre-state does not alter the `idempotency_key`, the action
  status transitions, or the replay contract

### Requirement: Projection Provenance Truth and Source-Ledger Hygiene

The Calendar module SHALL preserve provider events in the workspace projection
while carrying durable provenance needed by downstream analysis. A Google
date-only event (both boundaries use the provider `date` form) SHALL project
with `all_day=true`. A legacy event with `all_day=false` whose duration is at
least 24 hours and whose boundaries are both local midnight in its valid stored
IANA timezone SHALL be recognized as a non-meeting by analysis consumers.

The module SHALL retain provider rows whose `metadata.butler_generated` value
is true in the workspace projection. It SHALL not delete, hide, or change the
provider-authoritative state of those rows merely because they are
butler-generated.

On startup, the module SHALL idempotently delete source-ledger rows with
exactly these source keys: `internal_scheduler:butler`,
`internal_scheduler:butlers`, and `internal_reminders:butlers`. The purge SHALL
use no wildcard or source-name policy and SHALL preserve normal source/event/
instance cascade semantics. Internal source registration SHALL reject an
invalid roster butler name without writing a source row, and SHALL continue to
register valid roster names. All of these projection paths SHALL retain their
existing fail-open behavior when projection tables are unavailable.

#### Scenario: Google date-only event projects as all-day

- **WHEN** a Google event payload has date-only `start.date` and `end.date`
- **THEN** the parsed provider event and its projected `calendar_events` row
  have `all_day=true`
- **AND** the original date boundaries and provider source remain preserved

#### Scenario: Butler-generated provider event remains visible

- **WHEN** a provider event carries `metadata.butler_generated=true`
- **THEN** it is upserted into the existing workspace projection with that
  provenance retained
- **AND** no source or event row is deleted or hidden because of the marker

#### Scenario: Only obsolete internal source keys are purged

- **WHEN** startup ledger hygiene runs with obsolete rows and a valid internal
  source row present
- **THEN** it deletes only `internal_scheduler:butler`,
  `internal_scheduler:butlers`, and `internal_reminders:butlers`
- **AND** the valid source row remains registered with its existing events and
  instances intact

#### Scenario: Invalid roster name cannot create an internal source

- **WHEN** internal source registration is requested for a butler name that is
  not present in the roster
- **THEN** no `calendar_sources` row is written
- **AND** a request for a valid roster name still performs the normal idempotent
  source upsert

### Requirement: Durable Queued Force-Sync Commands

`calendar_force_sync` SHALL preserve its existing inline behavior by default and SHALL accept a dashboard-requested queued mode. Queued mode SHALL durably record the request in the owning schema's `calendar_action_log`, return acknowledgement before provider I/O, and execute the request through the owning CalendarModule rather than the dashboard process.

#### Scenario: Queue acknowledgement is durable and prompt

- **WHEN** `calendar_force_sync` is called with `queue=true`, a `request_id`, and optional `calendar_id`/`full`
- **THEN** the module records a `calendar_force_sync` action-log row in `pending` status before returning
- **AND** it returns `status="queued"` with the durable request correlation and requested recovery strength
- **AND** it does not perform provider pull or mirror I/O in that acknowledgement path

#### Scenario: Owner drains queued command serially

- **WHEN** a pending queued force-sync command exists in a running CalendarModule
- **THEN** the module atomically claims it as `running` and executes the existing incremental or full force-sync behavior
- **AND** it processes at most one queued force-sync command at a time for that owner
- **AND** it records terminal `applied` when the provider/mirror operation completes without recorded errors, otherwise `failed` with the structured result/error

#### Scenario: Restart resumes interrupted queued command

- **WHEN** the owning CalendarModule starts and finds an interrupted `calendar_force_sync` action-log command in `running` status
- **THEN** it returns that command to `pending` and drains it after provider initialization
- **AND** the command is not silently discarded because the dashboard API process or prior daemon process restarted

#### Scenario: Redundant manual clicks coalesce without weakening recovery

- **WHEN** a compatible queued force-sync command is pending or an incremental command is already running for the owner
- **THEN** an additional incremental request returns a queued/coalesced acknowledgement instead of creating duplicate provider work
- **AND** a `full=true` recovery request upgrades a pending incremental command or creates one pending full successor behind a running incremental command
- **AND** a full recovery request is never acknowledged as satisfied solely by an incremental command

#### Scenario: Direct tool callers retain inline semantics

- **WHEN** `calendar_force_sync` is called without `queue=true`
- **THEN** it retains the existing inline incremental/full behavior and response fields
- **AND** queued-command processing does not require the normal sync poller to be enabled

### Requirement: Explicit Provider Invitation Status Provenance

Calendar provider projection SHALL distinguish a provider-supplied valid RSVP
from the AttendeeInfo default, without changing existing tool defaults, declined
or transparency radar behavior, recurrence expansion, or provider write authority.

ID: REQ-module-calendar-028
Source: bu-q7vx1q.17; explicit-status preserving adjudication; Non-Negotiable Rules 1 and 7; RFC 0006
Scope: v1-mandatory

#### Scenario: Explicit status survives the provider projection
- **WHEN** a provider attendee carries a valid explicit responseStatus
- **THEN** projection retains the exact normalized response_status and a literal true response_status_explicit marker
- **AND** self and organizer remain actual provider-copy flags
- **AND** existing projected attendees stay exactly equal to the unchanged tool payloads; a separate ordered attendee_status_provenance companion binds each marker to its exact email and normalized status

#### Scenario: Default and malformed statuses remain unknown
- **WHEN** a provider attendee omits responseStatus or supplies a malformed value
- **THEN** AttendeeInfo and tool payload defaults remain compatible
- **AND** projected response_status_explicit is false, so no unanswered invitation can be inferred from the default

#### Scenario: Legacy projection is never restamped by a read
- **WHEN** a legacy projected needsAction attendee lacks explicit-status provenance
- **THEN** the invitation read omits that ambiguous candidate and reports admission unavailable
- **AND** no provider request, backfill, RSVP write or projection rewrite is performed

### Requirement: Approval-Bound Self Invitation Response

The Calendar module SHALL expose occurrence-only calendar_respond through its actual server approval gate and shared owning executor. It MUST prepare one immutable source/account/self/occurrence/version command before approval, claim at most one write attempt durably, preserve all other event fields, and expose honest noop, rejection, uncertainty, confirmed receipt and guarded self-only inverse outcomes. Missing capability or target proof MUST refuse before effect; no caller assertion, generic retry, provider-read inference or new request key may bypass a started unresolved command.
For this dedicated response write only, this requirement SHALL narrow the existing Google OAuth and Rate Limiting rate-limit retry scenario: a started participant-response request MUST NOT be retried, including after 401, 429 or 503. Readiness and token refresh precede its write-start claim; all existing operations retain their current OAuth, retry and error-redaction behavior.

ID: REQ-module-calendar-029
Source: bu-q7vx1q.18 original AC1-4; bu-q7vx1q.3 consequential-write posture; heart-and-soul/security.md Approval Gates; RFC0023 authority separation; design.md
Scope: v1-mandatory

#### Scenario: Exact self participant response preserves the event

- **WHEN** an approved response targets a verified configured self attendee on an eligible exact occurrence
- **THEN** only that attendee response is changed by one conditional participant-only write
- **AND** organizer, every other attendee, title/time and recurrence remain unchanged
- **AND** send_updates is the exact approved choice, default none

#### Scenario: Ambiguous or ineligible response targets cause no write

- **WHEN** self/account/source/ownership or occurrence is missing, ambiguous, cancelled, read-only, foreign or a series root
- **THEN** the command is refused before any provider write
- **AND** legacy normalized response status does not supply explicit provider truth
- **AND** existing provider/tool read defaults remain unchanged

#### Scenario: Same response is a no-op

- **WHEN** the exact current self response already equals the approved choice
- **THEN** execution returns noop with zero writes
- **AND** no applied inverse is created

#### Scenario: Unapproved autonomous response is parked

- **WHEN** an autonomous session invokes the registered response without the exact approved executor context
- **THEN** the real gate prepares and parks one canonical command without provider write
- **AND** caller actor, recipient, approval-id or bypass flags cannot authorize it
- **AND** an outbound-owner exemption or standing rule cannot supply the missing exact decision

#### Scenario: Unavailable capability fails closed

- **WHEN** the owning daemon lacks the registered canonical preparer, enabled approval gate, executor or verified eligible source
- **THEN** response is unavailable and performs no provider effect
- **AND** another butler capability cannot be substituted

#### Scenario: Approved replay is bound to one task and command

- **WHEN** dispatch uses the owning action and exact persisted tool args
- **THEN** only the executor task with the matching immutable command binding can execute
- **AND** wrong owner/tool/args and inherited child context refuse

#### Scenario: Concurrent requests share one atomic command

- **WHEN** concurrent calls use the same request key and full command digest
- **THEN** one owning command and one pending action are admitted
- **AND** identical replays return that outcome
- **AND** changed digest is refused without replacing its target or approval

#### Scenario: Post-start uncertainty never resends

- **WHEN** timeout, cancellation, restart or disconnect follows a committed write-start marker
- **THEN** the attempt remains uncertain with no applied success receipt or inverse
- **AND** same or replacement request cannot dispatch a second write for that unresolved target
- **AND** current-status readback alone cannot attribute the prior effect or clear the fence

#### Scenario: Physical response fencing spans owning schemas

- **WHEN** the same provider/account/calendar/self/occurrence is projected by multiple response-capable butlers
- **THEN** an unresolved write-start marker in any historical owner prevents a replacement provider attempt through every owner
- **AND** each command, approval and marker remains in its original owner's schema, with content-blind evidence exchanged only through Switchboard MCP routing
- **AND** missing, incompatible or unreachable historical owner evidence never counts as clear; disabling execution does not waive probing retained fence evidence
- **AND** claims prove one shared database lock space, serialize target admission, check all historical owners and commit the owning marker before releasing serialization
- **AND** coordination has dedicated bounded capacity and a finite deadline so reciprocal probes do not depend on a peer's held work-pool connection
- **AND** pre-start refusal preserves the command; retry must re-read its durable phase and cannot replace a marker whose commit is uncertain

#### Scenario: Provider rejection preserves honest failure

- **WHEN** a provider explicitly rejects the one conditional request including an ETag conflict
- **THEN** failure audit is retained without an applied receipt or usable inverse
- **AND** no write retry occurs
- **AND** projection/UI do not fabricate a responded status

#### Scenario: Confirmed provider effect survives projection failure

- **WHEN** the original provider response verifies the exact target effect but projection persistence fails
- **THEN** the applied provider receipt reports projection unavailable
- **AND** the action is not labelled rolled back and is not resent

#### Scenario: Restart and retention preserve non-reacceptance

- **WHEN** an unresolved started response outlives a request task or ordinary receipt-detail retention
- **THEN** durable owning evidence or a safe compacted fence prevents a duplicate attempt
- **AND** no elapsed deadline, guessed update sequence or detached periodic resend supplies authority

#### Scenario: Guarded inverse restores only the previous self response

- **WHEN** the applied receipt has retained prior self status and exact unchanged post-status/version
- **THEN** a newly approved single-use inverse restores only that self status including server-recorded needsAction
- **AND** all other event fields are preserved
- **AND** unknown, failed, stale, repeated or missing pre-state requests cause zero write

### Requirement: Calendar Write Permission Availability

Existing `calendar.write`-guarded CRUD, recurrence-scoped mutation and programmatic `create_user_event` paths SHALL refuse unavailable permission state before provider mutations or workspace idempotency preparation. This requirement refines Calendar Event CRUD Tools, Programmatic Butler-Authored Event Creation and Recurrence-Scoped Occurrence Mutation; it does not add permission gates to other operations or alter approval requirements.

#### Scenario: Readable permission state
- **WHEN** a guarded calendar operation reads no permission row or `granted=true`
- **THEN** it MAY proceed through its existing validation, approval and idempotency path
- **AND** an explicit `granted=false` row SHALL continue to refuse the operation

#### Scenario: Unavailable permission state
- **WHEN** the permission pool is missing, the lookup fails, or its row is malformed
- **THEN** create, update, delete, occurrence mutations and `create_user_event` SHALL raise a typed transient permission-unavailable error before provider mutations or workspace mutation preparation
- **AND** no applied mutation receipt SHALL be created by that refusal
- **AND** availability errors and gate logs SHALL exclude effect content, row reasons and raw database exception text

#### Scenario: Fresh execution after recovery
- **WHEN** a caller retries or deferred execution resumes after permission-store recovery
- **THEN** the guarded path SHALL read current permission state again
- **AND** existing request-id idempotency and approval behavior SHALL remain in force

### Requirement: Conditional Replan Move

A broker-forwarded `calendar_update_event` whose verified assertion names the `replan_move` condition (RFC 0038 D13 calendar replan exception, owner decision `bu-qlx055` q12 = B) SHALL move the event only if the provider's copy of it, read at execution, carries the `butler_generated` marker the server wrote when Butlers created it, has no attendees, is neither recurring nor all-day, and the new time overlaps no other event. The tool SHALL judge the event from provider state and never from the call's arguments, and SHALL bind the write to the etag it checked. Otherwise it SHALL write nothing and return `status: "replan_declined"` with a reason, so the broker parks the call as it would have. Events made before Butlers wrote the marker carry none and SHALL count as owner-created. Without the condition the tool's behaviour SHALL be unchanged, and `calendar_respond` SHALL keep `always_per_event`.

#### Scenario: A Butlers-made owner-only block moves with an undo receipt
- **WHEN** a conditional move targets a non-recurring event the provider reports as `butler_generated` with no attendees, and the new time is free
- **THEN** the event SHALL move under the etag that was checked
- **AND** the result SHALL carry the pre-image (`pre_state`) and an `undo` receipt naming the exact inverse `calendar_update_event` move

#### Scenario: Anything else is declined before any write
- **WHEN** the provider reports the event unmarked, with attendees, recurring or all-day, or the event cannot be read, or the new time overlaps another event, or the overlap check cannot be read, or the call changes anything other than the event's time
- **THEN** the tool SHALL make no provider write
- **AND** it SHALL return `status: "replan_declined"` with the reason

#### Scenario: Provider write errors are never a plain result
- **WHEN** the provider refuses a conditional move's etag-bound write with 412 Precondition Failed
- **THEN** the tool SHALL return `status: "replan_declined"` with reason `changed_since_check`
- **AND** the etag-bound write SHALL be sent exactly once, never through the generic rate-limit retry, so a 412 cannot answer a retry of its own committed first attempt
- **WHEN** the provider write fails in any other way under the condition
- **THEN** the tool SHALL end the call as an error result, never a plain result the broker would record as committed

#### Scenario: Every move that might land leaves the owner one undo card
- **WHEN** a conditional move is about to write
- **THEN** exactly one pending approvals card per goal and event SHALL already carry the inverse `calendar_update_event` as its call, reaching the owner on the existing approvals surfaces
- **AND** that card SHALL return the block to the earliest pre-image the goal recorded for the event, so a retry after a failed move that in fact committed still undoes to where the block started
- **AND** when the card cannot be parked the move SHALL write nothing and decline with reason `undo_unavailable`
- **AND** a card past its expiry SHALL NOT be reused; the next move SHALL park a new one

#### Scenario: A refused move cancels its card
- **WHEN** the provider refuses the move's write on the etag (412)
- **THEN** a card that attempt opened SHALL be cancelled with a summary saying nothing happened
- **AND** after any other write failure the card SHALL remain

#### Scenario: The undo is bound to the move
- **WHEN** the owner approves the undo card and the event changed since the move, or the move never landed
- **THEN** the tool SHALL write nothing and return `status: "undo_declined"` with reason `changed_since_move` or `not_moved`
- **AND** the approvals record SHALL show a failed execution, never an executed one
- **AND** the undo's write SHALL be etag-bound, sent exactly once, and a 412 SHALL also decline

### Requirement: Organizer Verdict

The calendar SHALL compute one verdict per organizer with a pure function `organizer_verdict`
whose result is one of `owner`, `known_entity`, `known_domain`, `vouched`, `first_contact`,
`blocked` or `unknown`, together with lure badges from the closed set `hidden_guest_list_large`,
`organizer_domain_mismatch_conference`, `external_link_present`, `from_gmail` and `mass_invite`.
Inputs SHALL be server-verified provider fields (organizer email, the owner's own email, attendee
count, guests-hidden flag, event type, conference domain) and the owner-owned lookups passed in as
values: the identity class of the organizer address, whether connector or global ingestion
policy blocks it, and whether the owner vouched for it. The function SHALL NOT accept or read an event title, description, location or
any other free text. Precedence SHALL be `owner`, then `blocked`, then `known_entity`, then
`known_domain`, then `vouched`, then `first_contact`. When either lookup could not be read the verdict SHALL be
`unknown`, never a `known_*` value and never `owner` unless the organizer address equals the
owner's own address.

ID: REQ-module-calendar-039
Source: bu-5ii4gj.6 (run 26 move 6), slice S1
Scope: v1-mandatory

#### Scenario: Blocked outranks known

- **WHEN** the organizer address resolves to a known entity and a connector rule blocks that sender
- **THEN** the verdict is `blocked`

#### Scenario: An unreadable lookup never admits

- **WHEN** the identity lookup raises
- **THEN** the verdict is `unknown`, not `first_contact` and not `known_entity`

#### Scenario: Free text cannot change the verdict

- **WHEN** an event title or description claims the organizer is the owner or a known contact
- **THEN** the verdict is identical to the same event without that text, and the function signature has no text parameter

### Requirement: Verdict Stamp and Re-Stamp Sweep

The calendar projection SHALL stamp `organizer_verdict`, `lure_badges` and `verdict_version` into
every provider event's metadata when it writes the event. A bounded, idempotent sweep SHALL stamp
existing events that have no stamp or an older `verdict_version`, and SHALL re-stamp events when a
verdict input changes; re-stamping the same (event id, `verdict_version`) with unchanged inputs
SHALL write nothing. The cross-schema reads SHALL go through SECURITY DEFINER functions that
return an error on a read failure rather than an empty result, so that a failure stamps `unknown`.

ID: REQ-module-calendar-040
Source: bu-5ii4gj.6 (run 26 move 6), slice S1
Scope: v1-mandatory

#### Scenario: Existing rows are stamped

- **WHEN** an event projected before verdict stamping existed comes from an organizer matched by a connector block rule and the sweep runs
- **THEN** its metadata carries `organizer_verdict = blocked` and the current `verdict_version`

#### Scenario: The sweep is idempotent and bounded

- **WHEN** the sweep runs twice with unchanged inputs and more unstamped events than its batch size
- **THEN** each run stamps at most one batch, and the second run over stamped rows writes nothing

### Requirement: Invitation Quarantine

An invitation whose response status is `needsAction` and whose organizer verdict is
`first_contact`, `blocked` or `unknown`, or which carries no stamp, SHALL be quarantined: it SHALL
hold no time, SHALL NOT count toward day load or conflicts, SHALL NOT trigger prep, the meeting
card or the debrief, and its title and description SHALL NOT reach a prompt. An event the owner
has accepted, declined or marked tentative SHALL be unaffected regardless of verdict. A
`known_entity`, `known_domain`, `vouched` or `owner` organizer SHALL NOT be quarantined. Readers SHALL
exclude quarantined invitations before reading their text.

ID: REQ-module-calendar-041
Source: bu-5ii4gj.6 (run 26 move 6), slice S2
Scope: v1-mandatory

#### Scenario: A first-contact invite holds no time

- **WHEN** a needsAction invitation from a `first_contact` organizer overlaps an accepted event
- **THEN** no conflict is reported and the invitation appears in the quarantine section of the invitation list

#### Scenario: The owner's accept wins

- **WHEN** the owner has accepted an invitation whose organizer verdict is `blocked`
- **THEN** the event counts toward load and conflicts as an accepted event

#### Scenario: The quarantine section shows time and verdict only

- **WHEN** the invitation list is read and a quarantined invitation exists
- **THEN** its entry carries the entry id, start, end, timezone, verdict and lure badges, and no title, description, location, organizer or attendee

#### Scenario: An unreadable verdict degrades the envelope

- **WHEN** a needsAction invitation carries no verdict stamp
- **THEN** it is listed as quarantined with verdict `unknown` and the response reports `issues_available = false`

#### Scenario: No reader takes quarantined text into a prompt

- **WHEN** the meeting card, prep, debrief, household context, context producer or Chronicler calendar adapter reads a quarantined invitation, including one on the owner's own calendar
- **THEN** it contributes no time, no context and no text, and a contract test fails when a SQL statement reading `calendar_events` carries neither the quarantine predicate nor an inline `-- quarantine-exempt: <reason>` comment

#### Scenario: Provider-direct event reads return a stub for a quarantined invitation

- **WHEN** `calendar_list_events` or `calendar_get_event` returns an event whose owner attendee is unanswered and whose stored organizer verdict is `first_contact`, `blocked`, `unknown` or missing, or the verdict lookup fails
- **THEN** the event is returned as its time, `organizer_verdict` and the title `[quarantined invitation]`, with no description, attendees or location

#### Scenario: Provider free/busy is not a reader of stored invitations

- **WHEN** free slots are computed from the provider's free/busy answer
- **THEN** that answer is outside this requirement; the quarantine applies to the stored event rows only

### Requirement: Organizer Vouch and Block

The owner SHALL be able to Vouch for or Block the organizer of a stored invitation through an
owner-only dashboard route that takes only the entry id and the verb. The organizer address SHALL
be read from the stored event, never from the request, and the route SHALL refuse an entry whose
organizer is missing or is the owner. A verb SHALL write ordinary ingestion rules scoped to the
calendar connector only and never to `global`, one per registered calendar endpoint, in one
transaction: Block writes `block` and Vouch writes `pass_through`, so a calendar Block never blocks
the same sender's email or messages. A verb SHALL be idempotent, and a Vouch SHALL remove the Block
rules the verb wrote and a Block the Vouch rules it wrote, keeping rules the owner wrote any other
way. A Vouch SHALL yield the `vouched` verdict only for an organizer that is otherwise
`first_contact`. A Vouch rule has priority 10 and is evaluated first among connector rules, so it
beats a manual same-scope block at a higher priority number; a same-scope block at a lower number,
or at 10 and older, still wins, and a global block always wins. Concurrent verbs on one organizer
SHALL serialise. After the rules change the organizer's stored events SHALL be re-stamped at once, and
`verdict_version` SHALL advance so earlier stamps are re-stamped by the sweep.

ID: REQ-module-calendar-042
Source: bu-5ii4gj.6 (run 26 move 6), slice S3
Scope: v1-mandatory

#### Scenario: A vouch lifts a first contact out of quarantine

- **WHEN** the owner vouches for the organizer of a quarantined invitation
- **THEN** one `pass_through` rule exists per calendar endpoint, the organizer's events are re-stamped `vouched`, and the invitation is no longer quarantined

#### Scenario: A calendar block does not touch the sender's other channels

- **WHEN** the owner blocks a calendar organizer who also writes to the owner by email
- **THEN** only `connector:google_calendar:*` rules are written and no global or email rule changes

#### Scenario: A vouch does not override a block

- **WHEN** a global rule blocks the organizer and the owner vouches for the same address
- **THEN** the stored events stay `blocked`

#### Scenario: The organizer comes from the stored row

- **WHEN** the request body carries an organizer address
- **THEN** the route refuses it and no rule is written

### Requirement: Calendar Event Participants

Every provider calendar event SHALL have one participant record per attendee address in
`calendar_event_participants`, written by the calendar projection when it writes the event. A row
SHALL carry the normalized address, the organizer-supplied display name only for an `ambiguous` or
`unresolved` address (untrusted, never shown to a reader), a role (`organizer`, `required`, `optional` or
`resource`), the attendee's response status, a resolution state (`exact`, `ambiguous`,
`unresolved`, `owner`, `resource` or `manual`), the resolved entity id when the state is `exact`,
`owner` or `manual`, the resolver version and the resolution time. An empty attendee list SHALL
delete the provider-derived rows of that event and keep its `manual` rows. The same payload
synced twice SHALL produce identical rows. A participant row SHALL be an "invited" claim: it
SHALL NOT be written as an interaction, an encounter or an owner assertion. A quarantined
invitation (REQ-module-calendar-041) SHALL have no provider-derived participant rows. Readers
SHALL receive entity ids and the entity's own canonical name, resolved at read time and never the
organizer-supplied display name; a normalized address SHALL NOT appear in a prompt,
a log line or an MCP response, and unresolved attendees SHALL be reported as a count.

ID: REQ-module-calendar-043
Source: bu-5ii4gj.3 (run 26 move 3), slice S1
Scope: v1-mandatory

#### Scenario: A synced meeting resolves its attendees

- **WHEN** a Google event whose attendees are the owner, a known contact with one active `has-email` fact, an unknown address and a room resource is projected
- **THEN** four rows exist with resolutions `owner`, `exact` (carrying the contact's entity id), `unresolved` and `resource`

#### Scenario: A replay changes nothing

- **WHEN** the same payload is projected twice
- **THEN** the participant rows are identical

#### Scenario: An empty attendee list keeps manual links

- **WHEN** a provider update arrives with no attendees for an event that has provider rows and a manual row
- **THEN** the provider rows are deleted and the manual row is kept

#### Scenario: A quarantined invitation mints nothing

- **WHEN** an unanswered invitation from a `first_contact` organizer is projected
- **THEN** no provider-derived participant row exists for it, and a later accept by the owner derives them

### Requirement: Deterministic Attendee Resolution

Attendee addresses SHALL be resolved by a pure function over exact normalized (trimmed,
case-folded) addresses and the active, live `has-email` claimants returned for them. An address
with exactly one live claimant SHALL resolve to it; an address with two or more live claimants
SHALL be `ambiguous` and SHALL name no entity; an address with none SHALL be `unresolved`. The
resolver SHALL NOT use a model, a name, a domain, a prefix or any fuzzy comparison, and SHALL NOT
create an entity. The claimants SHALL come from the SECURITY DEFINER function
`public.attendee_identity_claims(text[])`, which SHALL accept at most 200 addresses, match them
exactly, return no names, exclude merged, deleted and unidentified entities, and be executable by
the calendar-hosting butler roles only. When that read fails, the event write SHALL still commit,
the event's prior participant rows and resolver version SHALL stay, a failure counter SHALL
increment, and readers SHALL be told the participants are unavailable rather than shown an empty
list.

ID: REQ-module-calendar-044
Source: bu-5ii4gj.3 (run 26 move 3), slice S1
Scope: v1-mandatory

#### Scenario: Two claimants never guess

- **WHEN** an attendee address is an active `has-email` of two live entities
- **THEN** the row's resolution is `ambiguous` and its entity id is null

#### Scenario: A failed read does not lose the event

- **WHEN** the claimant read raises while a provider event is projected
- **THEN** the event row is written, existing participant rows are unchanged, and the participants read as unavailable

#### Scenario: The read cannot enumerate

- **WHEN** the definer is called with more than 200 addresses or by a role that is not a calendar-hosting butler role
- **THEN** it refuses

### Requirement: Participants Follow Entity Rebind

Entity rebind SHALL repoint `calendar_event_participants` rows from the source entity to the
survivor in the same step that repoints `calendar_event_entities`, deleting a `manual` row that
would duplicate the survivor's on the same event.

ID: REQ-module-calendar-045
Source: bu-5ii4gj.3 (run 26 move 3), slice S1
Scope: v1-mandatory

#### Scenario: A merge repoints participants

- **WHEN** entity A is merged into entity B and an event has participant rows for A
- **THEN** those rows carry B's entity id afterwards

### Requirement: Participants Are Re-resolved When Claimants Change

A change to who holds an address (a `has-email` fact that appears, is retracted, or gains a second
holder) SHALL reach the participant rows of events whose attendee list did not change. A bounded
sweep run after each successful provider sync SHALL re-derive the provider rows of non-quarantined
provider events starting within 30 days before and 14 days after now that already have current
provider rows (an event with no attendees is skipped, so it cannot spend the batch), nearest to
now first, at most a fixed batch per run, skipping an event checked within the last hour. An unchanged event SHALL be left untouched, `manual` rows SHALL be kept, a failed
claimant read SHALL leave the prior rows in place (never an empty list), and a sweep failure SHALL
NOT fail the sync. Re-resolution SHALL NOT rewrite any interaction or encounter already written
from earlier rows.

ID: REQ-module-calendar-050
Source: bu-5ii4gj.3 (run 26 move 3), slice S4
Scope: v1-mandatory

#### Scenario: A late has-email resolves an unresolved attendee

- **WHEN** an event was synced with an address no entity held, then an entity gains that address as an active `has-email` fact, and the sweep runs
- **THEN** the participant row for that address has resolution `exact` and that entity's id

#### Scenario: A second holder makes the address ambiguous

- **WHEN** a second entity gains an address an event's participant row resolved `exact`, and the sweep runs
- **THEN** the row is `ambiguous` and carries no entity id

#### Scenario: A lost claim unresolves the address

- **WHEN** the only active `has-email` fact for an address is retracted and the sweep runs
- **THEN** the participant row for that address is `unresolved`

#### Scenario: The sweep is bounded and leaves the rest alone

- **WHEN** the sweep runs
- **THEN** it checks at most the batch size, skips events checked within the hour, ignores events outside the window and quarantined events, keeps `manual` rows, and writes nothing for an event whose rows are unchanged

### Requirement: Write Overlap Check Spans Owner Time

A calendar write that is overlap-checked (event create, event update, and a replan move) SHALL be
checked against the calendar the write targets, through the provider's free/busy, and against
every other owner calendar from the stored projection: every source whose stored role is `owner`
or `butler`, and the primary calendar even when it has no source row yet. Another person's shared
calendar SHALL NOT be consulted. Stored rows SHALL exclude cancelled events, free (transparent)
events, invitations the owner declined and quarantined invitations (REQ-module-calendar-041), so an outsider's invite cannot veto a
write, and an event being updated SHALL be excluded by its event id rather than by its time
window. An owner calendar with no source row, or with no successful sync within
`PROJECTION_STALENESS_MULTIPLIER` configured poll intervals (10 minutes at the 5 minute default,
the sync deadman's own expression), SHALL make the check unavailable. When the check is unavailable, because
free/busy, the role ledger or a stored read failed, the write SHALL be refused with "Couldn't read
your calendars to check for overlaps. Try again, or allow overlap to write anyway."; a replan move
SHALL be declined with the reason `conflict_check_unavailable`. Under the `allow_overlap` policy an
unavailable check SHALL NOT block the owner's write, no conflict SHALL be claimed, and no approval
SHALL be queued from it; a replan move is still declined. A source the owner switched off in the sources toggle SHALL be left out of the owner set, with one
warning per check, and the result SHALL carry `conflict_check: "partial"` and
`skipped_calendars` (a count, never ids); a no-park replan move SHALL be declined on a partial check
like an unavailable one, while a plain owner write proceeds (no-park replan moves are dark while `REPLAN_MOVES_LIVE` is off; every move parks until then). Dates and naive datetimes SHALL be read in the candidate's timezone, so an
all-day write is checked like any other. A write SHALL NOT report `clear` from a
check that did not read the owner's calendars, except by that explicit `allow_overlap` choice.

ID: REQ-module-calendar-046
Source: bu-5ii4gj.4 (run 26 move 4), slice A
Scope: v1-mandatory

#### Scenario: A block over a primary-calendar meeting reports the conflict

- **WHEN** a Butlers block is created over a meeting on the owner's primary calendar
- **THEN** the result is a conflict naming that meeting and nothing is written

#### Scenario: A shared calendar of another person is not checked

- **WHEN** another person's shared calendar has an event in the window
- **THEN** that calendar is not consulted and the write is not reported as conflicting

#### Scenario: An unreadable check refuses the write

- **WHEN** free/busy for an owner calendar, or the source role ledger, cannot be read
- **THEN** the write is refused with the unavailable message, never reported as clear

#### Scenario: A quarantined invitation does not block

- **WHEN** a needsAction invitation from an untrusted organizer sits on the primary calendar in the write's window
- **THEN** it is excluded from the owner's busy time and does not veto the write

#### Scenario: A stale or never-synced owner calendar makes the check unavailable

- **WHEN** the primary calendar has no successful sync within 10 minutes, or has no source row
- **THEN** the write is refused as unavailable, not checked against a narrower set

#### Scenario: An all-day write is checked against all-day events

- **WHEN** an all-day event is created on a day the primary calendar already has an all-day event
- **THEN** the conflict is reported, and an all-day write on a free day proceeds

#### Scenario: A switched-off source does not block writes

- **WHEN** the primary calendar's sync is switched off in the sources toggle
- **THEN** it is left out of the owner set rather than reading as stale forever
- **AND** the write result carries `conflict_check: "partial"` with `skipped_calendars: 1`, and a
  no-park replan move is declined as `conflict_check_unavailable`

#### Scenario: Allow overlap proceeds when the check cannot run

- **WHEN** the policy is `allow_overlap` and the check is unavailable
- **THEN** the write proceeds with no conflict claimed and no approval queued

#### Scenario: A no-park move onto a primary-calendar meeting is declined

- **WHEN** a replan move would land on a meeting on the owner's primary calendar
- **THEN** the move is declined with the reason `conflicts` and nothing is written

### Requirement: Scheduled-Task Mirrors Keep Their Truth

A scheduled task mirrored to the Butlers calendar SHALL keep the caller's stable handle in
`calendar_link_id` and SHALL reserve `calendar_event_id` for the provider's event id, so a
butler-authored task is created on the provider instead of being patched at an id that does not
exist. Each mirrored task SHALL record `mirror_state` (`pending`, `mirrored`, `failed` or
`retiring`), its last error and attempt count. A failed create or update SHALL set `failed` and a
failed delete of a disabled task's provider copy SHALL set `retiring`; both SHALL keep the provider
id, log at warning and be retried on every sync, and the provider id SHALL be cleared only after the
provider copy is deleted or reported missing. A task whose provider copy matches what was last sent
SHALL send nothing. A provider copy reported missing on update SHALL be created again. Calendar sync
health SHALL report the failed and retiring counts and SHALL mark the internal scheduler source
failed while any are non-zero, and the dashboard workspace source freshness SHALL carry the same
counts and report the internal scheduler source `failed` while any are non-zero.

A failed mirror SHALL be retried with a bounded exponential backoff (a minute doubling to an hour)
and the warning SHALL be logged only when the row enters a failure state, not on every retry. A
failed create or update SHALL park after 8 attempts, no longer retried until what would be sent changes
(not merely until the row is touched), and still count as failed. A retiring row SHALL keep retrying at the capped interval. A delete answered
404 or 410 SHALL count as deleted.

A create SHALL be idempotent: the provider event id SHALL be derived from the task id, passes over
a module's mirrors SHALL NOT overlap, and a create answered 409 SHALL adopt the existing event. A
failure to record one row SHALL NOT stop the remaining rows.

Deleting a scheduled task, through `calendar_delete_butler_event`, `schedule_delete` or
`deadline_delete`, SHALL NOT strand its provider copy. A task that has, or may have, a provider copy
SHALL be retired: disabled, hidden from listings and lookups, and kept as `retiring` until the
mirror has deleted the provider copy, then purged. A task that was never mirrored SHALL be deleted
outright. A retired task SHALL NOT be dispatched, claimed by a tick that read it before the retire,
triggered, edited, re-enabled, listed or projected as an event. A task deleted while its create is in flight SHALL have the just-created event removed.

ID: REQ-module-calendar-048
Source: bu-5ii4gj.4 (run 26 move 4), slice B
Scope: v1-mandatory

#### Scenario: A butler-authored task is mirrored and stays addressable

- **WHEN** a task created with a link id is pushed
- **THEN** the provider event is created, its id is stored apart from the link id, and both resolve the task

#### Scenario: A failed push is visible and retried

- **WHEN** the provider create or update fails
- **THEN** the row is `failed` with its error and attempt count, sync health reports it, and the next sync retries

#### Scenario: A failed delete leaves no unaddressable ghost

- **WHEN** a disabled task's provider delete fails
- **THEN** the provider id stays on the row as `retiring` and is deleted on a later sync before it is cleared

#### Scenario: Deleting a mirrored task leaves no ghost

- **WHEN** a mirrored task is deleted
- **THEN** its row is retired and hidden, the mirror deletes the provider copy, and only then is the row purged
- **AND** a delete that fails or is not yet allowed by the backoff leaves the row `retiring` and counted

#### Scenario: A crash after a create does not duplicate the event

- **WHEN** a create succeeded on the provider but its row was not recorded
- **THEN** the next pass gets 409 for the derived id and adopts the event, so one provider event exists

#### Scenario: A failing mirror backs off and parks

- **WHEN** a mirror keeps failing
- **THEN** it is not retried before its backoff elapses, warns once on entry, parks after 8 attempts, and still counts as failed

#### Scenario: An unchanged mirror sends nothing

- **WHEN** a mirrored task has not changed since its last push
- **THEN** the sync sends no update to the provider

### Requirement: The Default Calendar Is Fleet-Wide

`calendar_set_primary` SHALL write the fleet-shared default-target key before changing anything and
SHALL return an error, changing nothing, when that write fails. Every calendar butler SHALL re-read
that key when it resolves a tool call, re-reading the provider's calendar list (at most every five minutes) when the
stored id is unknown and ignoring it if it is still not a discovered calendar, keeping its last
known value when the read fails and never overwriting a newer local choice with an older read, so a change made through one butler applies to
all without a restart.

ID: REQ-module-calendar-049
Source: bu-5ii4gj.4 (run 26 move 4), slice B
Scope: v1-mandatory

#### Scenario: Another butler follows set_primary

- **WHEN** one butler sets the primary calendar and a second butler then resolves a call
- **THEN** the second butler uses the new default calendar

#### Scenario: A failed save changes nothing

- **WHEN** the shared key cannot be written
- **THEN** the tool returns an error and the in-memory default is unchanged

### Requirement: Owner day verdict

ID: REQ-module-calendar-051
Source: bu-5ii4gj.2 (run 26 move 2), slice P2
Scope: v1-mandatory

The calendar workspace SHALL expose a deterministic day verdict read, computed without a model,
from the owner day sheet (REQ-module-calendar-036) so the two cannot disagree. It SHALL return the
next commitment, committed minutes and the longest free window ahead of now for a local day, each
with the entry it came from, the meeting in progress leading before the next one. Without a date it
SHALL read the owner's today, or tomorrow from 18:00 owner-local. Tentative, declined and transparent events SHALL NOT count toward
committed minutes. The opener SHALL order its clauses by urgency: the next commitment with a
start-in countdown, then what needs the owner, then committed hours, then the longest free window,
and each clause SHALL be a door to the entry or picker it names. A stale read SHALL withhold the
free window, and only a readable, current day with nothing on it SHALL read "Nothing on today". A
failed read SHALL return `available=false` and the opener SHALL render it as unknown with a
degraded note, never as a clear, quiet or empty day.

#### Scenario: A busy day is not quiet

- **WHEN** a day holds six meetings, one tentative, one declined and one all-day out-of-office
- **THEN** committed minutes cover only the attended meetings, and the next commitment and longest free window are named

#### Scenario: Calm is earned

- **WHEN** the day has no events and every source was read current
- **THEN** the opener reads "Nothing on today"
- **AND** with any source unreadable or stale it does not

#### Scenario: Clauses are ordered doors

- **WHEN** the day has a next meeting, committed time and a free window
- **THEN** the clauses read next commitment with its countdown, needs-you count, committed hours, free window, in that order
- **AND** the next clause opens that entry

#### Scenario: The evening reads tomorrow

- **WHEN** no date is given and the owner's local time is 19:00 on 26 Nov
- **THEN** the verdict is for 27 Nov, labelled with that real date and not a fixed word

#### Scenario: A daylight-saving day keeps true durations

- **WHEN** the day is a 23-hour spring-forward or 25-hour fall-back day in the owner's zone
- **THEN** committed minutes and the free window use elapsed time, not wall-clock subtraction

#### Scenario: A failed read is unknown

- **WHEN** the verdict query fails
- **THEN** the response has `available=false` and the opener shows an unknown state with no "clear" or "quiet" wording

### Requirement: Owner agenda situation

ID: REQ-module-calendar-052
Source: bu-5ii4gj.2 (run 26 move 2), slice P3
Scope: v1-mandatory

`/now` SHALL carry an `owner.agenda` line derived at read time from the day verdict
(REQ-module-calendar-051), not from a stored slot, in the owner's local time. Its texts SHALL be
"In meeting until HH:MM; next HH:MM" when in a meeting, "Free until HH:MM" when free with a later
meeting, "No more today" when nothing remains, and "Unknown (last known ...)" when the calendar
cannot be read or is stale. Declined and transparent events SHALL be ignored. The line SHALL carry
`fresh_until`, the next boundary or the sync staleness bound, whichever is sooner, and the day
rolls over at local midnight. An unreadable or stale calendar SHALL NOT produce a free claim, and
with no last-known value (or one older than six hours) it SHALL read "Unknown (calendar ...)" with
no time in it. The last-known value is held per process and in memory only. No text SHALL carry an
event title, and a non-owner audience SHALL get no door to the event. `/now` is dark behind
`perception.flags.NOW_LIVE` (Owner /now Situation Card in dashboard-api), so the line is served
only once that flag is on.

#### Scenario: In a meeting

- **WHEN** an attended event ends at 15:00 and the next starts at 16:00
- **THEN** the line reads "In meeting until 15:00; next 16:00"

#### Scenario: Declined and transparent events are ignored

- **WHEN** the only event now is declined or transparent
- **THEN** the line reads "Free until HH:MM" or "No more today", never "In meeting"

#### Scenario: Unreadable calendar

- **WHEN** the producer cannot read the calendar
- **THEN** the line reads "Unknown (last known ...)" with the stale last value and makes no free-until claim

#### Scenario: Non-owner audience

- **WHEN** the text is rendered for a non-owner audience
- **THEN** no event title appears

### Requirement: Workspace entries keep the event's authoring zone

ID: REQ-module-calendar-053
Source: bu-5ii4gj.5 (run 26 move 5), slice P3
Scope: v1-mandatory

Each calendar workspace entry SHALL carry `source_timezone`, the IANA zone the event was authored in
(the instance zone, else the event zone when the instance zone is invalid), alongside `timezone`, the zone `start_at` and `end_at`
are converted to for display. The field SHALL be set only for a provider event whose payload carried
a `timeZone` (recorded at mapping time as `source_zone_from_payload`). Internal events, scheduler
rows (which store the `UTC` follow-the-owner sentinel) and provider events with no payload zone (which
take the module config zone) SHALL read `null`, as SHALL a missing or invalid zone; a zone SHALL NOT
be inferred from the display zone or any default.

The grid and agenda show the event's own clock at the display zone's wall-clock geometry: an event
whose own-zone start falls on another date or across a DST change is still placed by its display-zone
time, and the second time is a label, not a placement.

#### Scenario: A London event under a Sydney display zone

- **WHEN** an event authored in `Europe/London` is read with a Sydney display zone
- **THEN** `source_timezone` is `Europe/London`, `timezone` is `Australia/Sydney`, and the start is the Sydney wall time of the same instant

#### Scenario: An invalid zone is unknown

- **WHEN** the stored zone is blank or not a zone name
- **THEN** `source_timezone` is `null`

#### Scenario: A write-time default is not the event's zone

- **WHEN** a scheduler row stores `UTC`, or a Google event arrives with no `timeZone`
- **THEN** `source_timezone` is `null`

### Requirement: Projected owner zone for future days

ID: REQ-module-calendar-056
Source: bu-5ii4gj.5 (run 26 move 5), slice P4
Scope: v1-mandatory

A deterministic projection SHALL answer which zone the owner will be in at a future instant from
owner-confirmed itinerary legs and the home zone, with no model and no outside service. With no leg
reached the zone is the home zone with basis `home_assumed`; after an owner-confirmed leg whose
arrival the pinned table (or the owner's home city) names it is that place's zone with basis
`confirmed_booking`; between a leg's departure and arrival, after an unconfirmed leg, and after a
leg to a place the table does not name, the zone SHALL be unknown (`zone` absent) and no zone SHALL
be guessed. A consumer SHALL NOT raise an off-hours observation for an unknown zone.

The table is consulted by airport code first; a present airport code the table does not name is
unmapped and SHALL NOT be rescued by the city name. The leg reached is the one with the latest
arrival at or before the instant. Callers SHALL pass only the legs of current or future trips (a
past trip would pin the owner to its destination) and SHALL pass the owner's home city whenever it
is known; times SHALL be timezone-aware.

#### Scenario: Confirmed trip then return

- **WHEN** a confirmed outbound leg arrives in London and a confirmed return leg arrives home
- **THEN** instants between arrival and the return departure project to `Europe/London`, the flight intervals are unknown, and instants after the return project to the home zone

#### Scenario: An unconfirmed booking is not applied

- **WHEN** the latest leg reached is not owner-confirmed
- **THEN** the projected zone is unknown with basis `unconfirmed_booking`

### Requirement: Off-hours meetings in the zone the owner will be in

ID: REQ-module-calendar-060
Source: bu-5ii4gj.5 (run 26 move 5), slice P4b
Scope: v1-mandatory

When the owner clock is live (`perception.flags.OWNER_CLOCK_LIVE`; the condition is dark while
the flag is off), the overcommitment radar SHALL raise one `off_hours_in_local_zone`
owner condition for each timed owner meeting that touches local 23:00 to 07:00 in the projected
zone, only when that zone is known from a confirmed booking and is not the home zone. The
condition's text and metadata SHALL record the zone, the basis and the local start, and SHALL
carry no title, attendee or location. An unknown zone (in flight, an unconfirmed booking, an
unnamed place) SHALL raise nothing. An unreadable Travel schema SHALL make the tick incomplete, so
an open condition is never resolved by the absence of legs.

A Travel leg counts as a confirmed booking only when it carries a provider confirmation number and
its trip is not cancelled or tentative. This rule is one named function (`leg_is_confirmed`) and is
a stand-in: it is to be replaced by the owner clock's owner-confirm evidence (RFC 0038 S1,
bu-dhloi1.21) in that one place.

#### Scenario: A 09:00 home meeting during a confirmed London trip

- **WHEN** a confirmed trip puts the owner in London and an owner meeting is at 09:00 in the home zone (02:00 in London)
- **THEN** one open `off_hours_in_local_zone` condition records `Europe/London`, `confirmed_booking` and `02:00`

#### Scenario: A booking without a confirmation number

- **WHEN** the leg has no confirmation number
- **THEN** no off-hours condition is raised

#### Scenario: A trip that ended before the meeting is not read

- **WHEN** the only confirmed trip ended before the meeting day
- **THEN** its legs are not passed to the projection and no off-hours condition is raised

### Requirement: Domain time claim projection

ID: REQ-module-calendar-061
Source: bu-5ii4gj.13 (run 26 move 13), slice S2
Scope: v1-mandatory

`CalendarModule` SHALL expose an in-process `reconcile_domain_claims(source_butler, claims,
complete, window_start)` that the owning butler's own job calls inside its own daemon. For each claim with presence
`block` or `reminder` it SHALL upsert one `lane="butler"` row in that butler's own
`calendar_events`, keyed `(source_id, origin_ref = "claim:" + claim_key)`, carrying the claim's
`record_version` in its metadata; a claim with presence `overlay` SHALL produce no row. A changed
`record_version` SHALL update the row in place, as follows. The claim carries a span signature (its
times, timezone, all-day flag and label). An unchanged `record_version`, presence and span signature
SHALL write nothing, whatever the row's times or title now say. A new `record_version` whose span
signature is unchanged SHALL refresh the claim's metadata only, leaving the owner's times and title
on the row.
A changed span signature, a changed presence or a revival SHALL rewrite the row from the claim and
drop any owner override. A claim row the owner deleted SHALL stay gone until the claim's span
signature changes. When `complete` is true, a `claim:` row of that
butler whose claim is absent or whose status is `settled` or `cancelled` SHALL be retracted, but only
if the row ends at or after `window_start`: a row that has slid out of the producer's window keeps
its last state. A claim's label SHALL be at most 120 characters (producers clip longer labels with an ellipsis) and
its door at most 2 KB serialized, or the claim is invalid. The result SHALL report the invalid claims
and whether retraction ran. It SHALL
write only the calling butler's own rows: no cross-schema write, no new MCP tool, and no write to the
owner's primary calendar.

#### Scenario: Reconcile is idempotent

- **WHEN** the same complete claim set is reconciled twice
- **THEN** the second run writes nothing

#### Scenario: A row that left the window is not retracted

- **WHEN** a complete reconcile no longer lists a claim whose row ended before `window_start`
- **THEN** the row stays confirmed and the provider copy is not deleted

### Requirement: A retracted claim row is cancelled, not deleted

ID: REQ-module-calendar-062
Source: bu-5ii4gj.13 (run 26 move 13), slice S2
Scope: v1-mandatory

Retracting a claim row SHALL set its status to cancelled, so the existing outbound push of cancelled
butler-lane rows removes the provider's copy and the history stays (the push behaviour is unchanged;
the reconcile is tested at that seam). A claim that returns (the record becomes active again) SHALL revive the
same row, not create a second one. A butler's reconcile SHALL touch only rows whose `origin_ref`
starts with `claim:`.

#### Scenario: A returning claim revives its row

- **WHEN** a retracted claim's record becomes active again
- **THEN** the same row is un-cancelled, and the push recreates the provider copy if it was removed, or updates it otherwise

### Requirement: Explicit Calendar Response Group and Startup Isolation

The Calendar module SHALL expose invitation responses through an explicit
`response` group, separately from `core` and `butler_events`. Omitted or empty
`groups` SHALL retain the existing all-groups behavior. `response_enabled`
SHALL remain an independent opt-in switch; selecting a group does not authorize
an effect or waive any account, source, approval or historical-fence condition.

ID: REQ-module-calendar-032
Source: accepted bu-qozovd.1 slice 2 and unchanged original AC3; module-base tool group contract; REQ-module-calendar-029; REQ-dashboard-api-069
Scope: v1-mandatory

#### Scenario: Response-only registration

- **WHEN** responses are enabled and the explicit groups select only `response`
- **THEN** `calendar_respond` SHALL be registered with its existing public schema and default values, private command bindings excluded
- **AND** core and butler-event tools SHALL NOT be registered
- **AND** the canonical preparer and owning approval gate SHALL retain the actual registered handler captured by the shared executor
- **AND** the descriptor group SHALL be `response` with all other authority and sensitivity declarations preserved

#### Scenario: Explicit groups omit response

- **WHEN** `response_enabled` is true and a nonempty explicit group list omits `response`
- **THEN** response registration SHALL fail with a descriptive configuration error
- **AND** an omitted or empty group list SHALL continue selecting all groups

#### Scenario: Response-only cold startup

- **WHEN** `response` is selected with neither `core` nor `butler_events`
- **THEN** startup SHALL resolve canonical DB-backed credentials for the configured or primary Google account and construct the lazy provider
- **AND** startup SHALL NOT discover or create calendars, restore or persist calendar targets, perform source-ledger hygiene, recover or drain force-sync commands, or start sync, queue or internal-projection workers
- **AND** no provider request or credential-health update SHALL be caused by provider construction
- **AND** response admission SHALL continue requiring the exact existing eligible projected source and verified account, without discovery or backfill as a fallback
- **AND** successful approved response effects SHALL retain their existing projection updates

#### Scenario: Actual roster configuration preserves both historical owners

- **WHEN** Messenger and Relationship load their Calendar configuration
- **THEN** Messenger SHALL select `response` only, and Relationship SHALL select `core` and `response`
- **AND** both SHALL retain their enabled owning response approval gate and exact command dispatcher
- **AND** both SHALL retain the direct non-LLM-presentable `calendar_response_fence_status` read independently of selected groups and response execution enablement
- **AND** neither registration change SHALL select a new owner or retire historical evidence, physical fencing or route-dependent probing

#### Scenario: Normal Calendar startup remains operational

- **WHEN** omitted or empty groups, or explicit `core` or `butler_events`, select normal startup
- **THEN** existing discovery, calendar role resolution, hygiene, sync and internal projection behavior SHALL be preserved
- **AND** force-sync queue recovery and processing SHALL remain available independently of periodic sync enablement

### Requirement: Failed Lane Reads Are Unavailable, Not Empty

The calendar workspace SHALL NOT present a failed read as an empty one. For the proposals lane the
read response SHALL carry `proposals_available` and `proposals_dropped_rows`; for the overlays
lane and the day briefing it SHALL carry `overlays_available`. `proposals_available` and
`overlays_available` SHALL be `false` when any targeted schema's read failed, the fan-out raised,
or (for overlays) no calendar-enabled reader exists, and SHALL be `true` for a confirmed-empty
read. The dashboard SHALL render an unavailable state for a `false` flag, distinct from the empty
state ("Nothing awaiting your review", "No domain context for this day"), and SHALL still list
whatever entries could be read, saying "Some proposals couldn't be loaded; this list may be
incomplete." when some are shown and "Proposals unavailable" only when none loaded, in a
`role="status"` banner. A row that cannot be converted SHALL be counted in
`proposals_dropped_rows` without discarding the rows already read, and each schema read SHALL have a
5 second deadline so a hung schema is marked unavailable instead of hanging the response. The read
SHALL still return HTTP 200, never a 500.

ID: REQ-module-calendar-047
Source: bu-5ii4gj.4 (run 26 move 4), slice C
Scope: v1-mandatory

#### Scenario: A failed proposals read renders as unavailable

- **WHEN** one butler schema's proposals read fails and another returns a pending proposal
- **THEN** the response lists the readable proposal and `proposals_available` is `false`
- **AND** with no readable proposal the panel shows "Proposals unavailable", never "Nothing awaiting your review"

#### Scenario: A failed overlay read is not "no domain context"

- **WHEN** the overlay view cannot be read
- **THEN** `overlays_available` is `false` and the overlays toolbar and day briefing show an unavailable state
- **AND** a read that succeeds with no contribution keeps `overlays_available` `true` and shows "No domain context"

## Source References

- Non-Negotiable Rule 1 (single-owner data sovereignty)
- Non-Negotiable Rule 4 (LLM reasoning is ephemeral)
- RFC 0006 (Database schema isolation)
- RFC 0010 (Cross-Butler Briefing Exception)
- RFC 0014 (Chronicler Time Butler) §D3 Adapter Contract
