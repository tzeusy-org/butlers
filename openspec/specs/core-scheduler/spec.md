# Task Scheduler

## Purpose
Provides cron-driven task dispatch for butlers, supporting TOML-configured and runtime-created scheduled tasks with deterministic staggering, dual dispatch modes (prompt and job), auto-disable boundaries, calendar projection fields, and a one-shot `remind` tool.

## Requirements

### Requirement: Cron Evaluation and next_run_at Computation

All cron expressions SHALL use 5-field format (minute hour day month day-of-week).
During daemon startup synchronization, `sync_schedules()` SHALL calculate
`next_run_at` for a new or changed TOML schedule using the startup-resolved
owner general timezone, unless the TOML entry declares its own `timezone` (an IANA
name), which `sync_schedules()` SHALL use instead and store on the row. Startup
synchronization does not read the stored per-row `timezone` value of an existing row
when computing the replacement `next_run_at`, and an otherwise unchanged TOML row
retains its existing `next_run_at` even if the owner timezone has changed. An unknown
TOML `timezone` is a configuration error.

During `tick()` evaluation, cron fields SHALL use an effective timezone: the
scheduler loop's resolved owner general timezone is the default; a stored
`timezone` of `UTC`, `NULL`, or empty is a default sentinel that follows that
default; and a non-UTC `timezone` is an explicit per-schedule override. Because the
literal `UTC` is that sentinel, a schedule pins real UTC with the alias `Etc/UTC`.
If the owner default or effective timezone is invalid, the scheduler SHALL fall
back to UTC. The `croniter` library validates and computes the next occurrence
in the applicable timezone; the scheduler SHALL convert the occurrence to UTC
for `next_run_at` and then apply deterministic staggering as specified below.

#### Scenario: Valid cron expression
- **WHEN** `sync_schedules()` creates or updates a TOML schedule with a valid
  5-field cron expression
- **THEN** `croniter.is_valid(cron)` passes and `next_run_at` is computed from
  the next occurrence in the startup-resolved owner-general timezone, converted to UTC,
  and subject to deterministic staggering
- **AND WHEN** `tick()` computes a subsequent `next_run_at`
- **THEN** it uses that stored row's effective timezone, converted to UTC and
  subject to deterministic staggering

#### Scenario: Startup synchronization uses the owner default
- **WHEN** a daemon creates or updates a TOML schedule during
  `sync_schedules()`
- **THEN** the cron fields SHALL be interpreted in the startup-resolved
  owner-general timezone unless the TOML entry declares `timezone`
- **AND** startup synchronization SHALL NOT inspect a retained per-row
  `timezone` override when computing that row's replacement `next_run_at`
- **AND** if the owner timezone cannot be resolved, the cron fields SHALL be
  interpreted in UTC

#### Scenario: Unchanged TOML rows retain their prior startup computation
- **WHEN** a TOML schedule's synced fields are unchanged on a later daemon
  startup, including after an owner timezone change
- **THEN** `sync_schedules()` SHALL leave that row's existing `next_run_at`
  unchanged

#### Scenario: Tick-time default schedule timezone follows the owner
- **WHEN** `tick()` evaluates a schedule whose stored `timezone` is `UTC`,
  `NULL`, or empty
- **THEN** the cron fields SHALL be interpreted in the scheduler loop's
  resolved owner-general timezone
- **AND** if that timezone cannot be resolved, they SHALL be interpreted in UTC

#### Scenario: A running scheduler loop retains its resolved owner default
- **WHEN** the owner general timezone changes while a scheduler loop is running
- **THEN** subsequent `tick()` calls in that loop SHALL continue using the
  owner-general default resolved when the loop started
- **AND** the changed owner timezone SHALL take effect after the next daemon
  restart starts a new scheduler loop

#### Scenario: Explicit schedule timezone overrides the owner default
- **WHEN** `tick()` evaluates a schedule with a non-UTC stored `timezone`
- **THEN** the cron fields SHALL be interpreted in that timezone rather than the
  owner's configured general timezone

#### Scenario: Invalid cron expression
- **WHEN** a schedule is created or updated with an invalid cron expression
- **THEN** a `ValueError` is raised with a descriptive message

#### Scenario: A TOML timezone pins the schedule to that zone
- **WHEN** a TOML schedule declares `timezone = "Etc/UTC"` and the owner timezone is `Asia/Singapore`
- **THEN** `sync_schedules()` SHALL compute `next_run_at` from the cron fields in `Etc/UTC` and store `Etc/UTC` on the row
- **AND** `tick()` SHALL keep interpreting the cron fields in `Etc/UTC` because it is an explicit override

#### Scenario: Roster schedules fire at the time they state
- **WHEN** a roster schedule's own prompt or comment names an owner-local time
- **THEN** the schedule SHALL fire at that local hour, either as an owner-local cron with that hour or as a cron pinned to a zone in which it reaches the same instant
- **AND** a roster schedule commented with a UTC time SHALL declare `timezone = "Etc/UTC"`

### Requirement: Dispatch Modes
Scheduled tasks SHALL support two dispatch modes: `prompt` (sends text to the LLM CLI spawner) and `job` (sends a structured job name and optional arguments). Mode-specific constraints are enforced: prompt mode requires non-empty `prompt` and forbids `job_name`/`job_args`; job mode requires non-empty `job_name` and forbids `prompt`.

Prompt-mode dispatch SHALL pass the task's `complexity` field through to the spawner's `trigger()` call.

#### Scenario: Prompt mode dispatch
- **WHEN** a due task has `dispatch_mode='prompt'`
- **THEN** the dispatch function is called with `prompt=<text>`, `trigger_source="schedule:<task-name>"`, and `complexity=<task-complexity>`

#### Scenario: Job mode dispatch
- **WHEN** a due task has `dispatch_mode='job'`
- **THEN** the dispatch function is called with `job_name=<name>`, `job_args=<dict|None>`, and `trigger_source="schedule:<task-name>"`

#### Scenario: Invalid dispatch mode combination
- **WHEN** a task is created with `dispatch_mode='prompt'` but no prompt text
- **THEN** a `ValueError` is raised requiring a non-empty prompt

### Requirement: Deterministic Staggering
When multiple tasks share the same cron cadence, a deterministic hash-based offset SHALL disperse their dispatch times across the cron interval. The offset is computed via SHA-256 of the `stagger_key`, capped at `min(max_stagger_seconds, cadence - 1)`, defaulting to 900 seconds (15 minutes) maximum.

#### Scenario: Same key produces same offset
- **WHEN** `_stagger_offset_seconds()` is called twice with the same `stagger_key` and cron
- **THEN** both calls return the same offset value

#### Scenario: Offset never exceeds cadence
- **WHEN** a task has a cron cadence of N seconds
- **THEN** the stagger offset is strictly less than N seconds

#### Scenario: No staggering when key is absent
- **WHEN** `stagger_key` is `None` or empty
- **THEN** no offset is applied to `next_run_at`

### Requirement: TOML-to-DB Schedule Synchronization
At daemon startup, `sync_schedules()` SHALL reconcile `[[butler.schedule]]` TOML entries with the `scheduled_tasks` DB table. Matching is by `name` field. New entries are inserted with `source='toml'`, changed entries are updated, and TOML tasks removed from config are disabled (not deleted) to preserve history.

The `complexity` field is included in the sync comparison and persisted alongside other schedule fields.

TOML schedule entries MAY now include `task_type = "deadline"` with associated deadline fields (`target_date`, `lead_time_days`, `alert_thresholds`). These are synced alongside cron-type schedules.

#### Scenario: New TOML schedule inserted
- **WHEN** a TOML schedule entry has no matching row in DB
- **THEN** a new row is inserted with `source='toml'`, `enabled=true`, computed `next_run_at`, and `complexity` from TOML (default `medium`)

#### Scenario: New TOML deadline inserted
- **WHEN** a TOML schedule entry has `task_type = "deadline"` with `target_date`, `lead_time_days`, and `alert_thresholds`
- **THEN** a new row is inserted with `task_type='deadline'` and deadline metadata

#### Scenario: Changed TOML schedule updated
- **WHEN** a TOML schedule entry's cron, prompt, dispatch_mode, job_name, job_args, or complexity differ from the DB row
- **THEN** the DB row is updated and `next_run_at` is recomputed

#### Scenario: Removed TOML schedule disabled
- **WHEN** a DB row with `source='toml'` has no matching TOML entry
- **THEN** the row is set to `enabled=false` (not deleted)

### Requirement: Tick Handler
The `tick()` function SHALL query all due tasks (`enabled=true AND next_run_at <= now()`) ordered by `next_run_at`, dispatch each serially, and update `next_run_at`, `last_run_at`, and `last_result` for every task regardless of success or failure. A telemetry span `butler.tick` is created with `tasks_due` and `tasks_run` attributes.

Additionally, `tick()` SHALL perform three new evaluation passes:

1. **Deadline evaluation**: For each enabled task with `task_type='deadline'`, compute `days_remaining` and evaluate alert thresholds. Dispatch deadline tasks whose thresholds are newly satisfied.
2. **Event chain trigger detection**: Check deadline status transitions and threshold matches. Fire matching deadline event chains by materializing their actions as one-shot scheduled tasks. Historical calendar-end chains remain readable and removable, without querying calendar projection, marking an event or materializing work.
3. **Deferred notification flush**: Query `deferred_notifications` where `status='pending' AND deliver_at <= now()`, pass a solo row's stored envelope verbatim to the standard notify pipeline, and update a row to delivered only after successful delivery. The flush SHALL NOT re-evaluate approvals-policy quiet hours or context for a stored envelope; `deliver_at` is the durable admission decision. Existing same-target coalescing and pending-row retry behavior remain unchanged.

The tick span attributes SHALL include `deadlines_evaluated`, `chains_fired`, and `deferred_flushed` in addition to the existing `tasks_due` and `tasks_run`.

#### Scenario: Due tasks dispatched serially
- **WHEN** `tick()` is called and multiple tasks are due
- **THEN** each task is dispatched one at a time in `next_run_at` order

#### Scenario: Dispatch failure does not block other tasks
- **WHEN** one task's dispatch raises an exception
- **THEN** the error is captured in `last_result` as `{"error": "..."}` and the remaining due tasks continue dispatching
- **AND** the failed task's `next_run_at` is still advanced to the next cron occurrence

#### Scenario: Manual tick reports a busy scheduler
- **WHEN** the MCP `tick` tool or `POST /api/butlers/{name}/tick` is invoked while a tick is running or waiting on the same daemon
- **THEN** the manual tool promptly replies with `status: "busy"` and `dispatched: 0`
- **AND** the request dispatches no task
- **AND** the API returns `data.success: false` with the busy message

#### Scenario: The loop waits behind a running manual tick
- **WHEN** the daemon's loop reaches its next tick while a manual tick holds its scheduler slot
- **THEN** the loop waits for the manual tick to finish before evaluating due tasks
- **AND** an idle daemon's manual tool keeps the successful response `{"dispatched": n}`

#### Scenario: A CancelledError with no cancel of the running task is a dispatch failure
- **WHEN** a cron or deadline dispatch raises `asyncio.CancelledError` and `Task.cancelling()` is zero for the task running `tick()`
- **THEN** it is handled as that dispatch's failure and the remaining due tasks continue dispatching

#### Scenario: A real cancel of the running task propagates
- **WHEN** the task running `tick()` is itself cancelled during a dispatch
- **THEN** `CancelledError` propagates out of `tick()` and no later due task is dispatched

#### Scenario: Only its own cancel ends the scheduler loop
- **WHEN** a tick or the work after it ends with `CancelledError` and the scheduler loop's task was not cancelled
- **THEN** the loop logs an error and runs its next tick
- **AND** when the loop's own task is cancelled it lets an in-progress tick finish, then ends

#### Scenario: Deadline evaluation runs each tick
- **WHEN** `tick()` is called
- **THEN** all enabled `task_type='deadline'` tasks are evaluated for threshold crossing
- **AND** newly satisfied thresholds trigger dispatch with deadline context

#### Scenario: Event chain detection runs each tick
- **WHEN** `tick()` is called
- **THEN** deadline status transitions and threshold matches are checked
- **AND** matching deadline event chains with `status='active'` are fired
- **AND** historical calendar-end chains remain inert without calendar projection reads or event marking

#### Scenario: Deferred notification flush runs each tick
- **WHEN** `tick()` is called
- **THEN** pending deferred notifications with `deliver_at <= now()` are delivered

#### Scenario: Stored owner-default envelope flushes without re-gating
- **WHEN** a due row was parked by an owner-default policy or context hold
- **THEN** the scheduler supplies its stored full envelope to the notifier
  without a second policy/context lookup
- **AND** a transport failure leaves the row pending for the next tick

#### Scenario: Seasonal context injected during dispatch
- **WHEN** `tick()` dispatches any task (cron or deadline)
- **AND** `get_active_seasons()` returns non-empty results
- **THEN** the dispatch context includes `active_seasons` metadata

#### Scenario: Migrated scheduler schema is required
- **WHEN** `tick()` runs against storage missing a required migrated column or table
- **THEN** the actual database fault remains visible instead of a schema probe, NULL projection or silent pass skip
- **AND** the scheduler does not reinterpret missing `task_type`, `until_at`, `max_token_budget`, `continuity`, deadline, event-chain or deferred-notification storage as a usable legacy schema
- **AND** current-schema claims, CAS, dispatch ordering, attention, continuity, quiet-window decisions, retry/coalescing and expiry remain unchanged

### Requirement: Auto-Disable via until_at Boundary
When a task has `until_at` set and the computed `next_run_at` exceeds it, the scheduler SHALL automatically set the task to `enabled=false` and `next_run_at=NULL` after its final dispatch.

#### Scenario: Task auto-disables after boundary
- **WHEN** a task fires and the next computed `next_run_at` is after `until_at`
- **THEN** the task is set to `enabled=false` and `next_run_at=NULL`

### Requirement: Schedule CRUD API
Runtime schedule management SHALL be exposed via `schedule_create`, `schedule_update`, `schedule_delete`, and `schedule_list`.

The CRUD API SHALL accept `task_type` as a parameter. When `task_type='deadline'`, deadline-specific fields (`target_date`, `lead_time_days`, `alert_thresholds`, `deadline_status`) are required on create and accepted on update. When `task_type='cron'` (default), existing behavior is unchanged.

#### Scenario: Create runtime schedule
- **WHEN** `schedule_create()` is called with valid parameters
- **THEN** a new row is inserted with `source='db'`, `enabled=true`, and computed `next_run_at`
- **AND** the new task's UUID is returned

#### Scenario: Create deadline via schedule API
- **WHEN** `schedule_create(task_type="deadline", target_date="2026-08-15", lead_time_days=42, alert_thresholds=[...])` is called
- **THEN** a deadline task is created with appropriate metadata
- **AND** `next_run_at` is computed based on the first alert threshold

#### Scenario: Duplicate name rejected
- **WHEN** `schedule_create()` is called with an existing task name
- **THEN** a `ValueError` is raised

#### Scenario: Update schedule fields
- **WHEN** `schedule_update()` is called with allowed fields
- **THEN** the specified fields are updated atomically
- **AND** if `cron` changes, `next_run_at` is recomputed
- **AND** if `enabled` is set to False, `next_run_at` is set to NULL

#### Scenario: Delete runtime schedule
- **WHEN** `schedule_delete()` is called for a `source='db'` task
- **THEN** the row is removed

#### Scenario: Cannot delete TOML schedule
- **WHEN** `schedule_delete()` is called for a `source='toml'` task
- **THEN** a `ValueError` is raised

### Requirement: Remind Tool
The `remind` MCP tool SHALL create one-shot scheduled tasks by generating a cron expression for a target time and setting `until_at` to auto-disable after firing. It supports `delay_minutes` (relative) and `remind_at` (absolute) timing with mutual exclusivity.

#### Scenario: Reminder created with delay
- **WHEN** `remind(message, channel, delay_minutes=60)` is called
- **THEN** a scheduled task is created with a cron matching `now + 60 minutes` and `until_at = target + 1 minute`

#### Scenario: Invalid timing parameters
- **WHEN** both `delay_minutes` and `remind_at` are provided
- **THEN** an error response is returned

### Requirement: Scheduled Task Complexity Field
Scheduled tasks SHALL support an optional `complexity` field that specifies the complexity tier for spawned sessions.

#### Scenario: Complexity in TOML schedule
- **WHEN** a `[[butler.schedule]]` entry includes `complexity = "high"`
- **THEN** sessions spawned by this task use complexity `high` for model resolution

#### Scenario: Complexity default
- **WHEN** a `[[butler.schedule]]` entry omits the `complexity` field
- **THEN** the complexity defaults to `medium`

#### Scenario: Invalid complexity value
- **WHEN** a `[[butler.schedule]]` entry includes `complexity = "invalid"`
- **THEN** a `ValueError` is raised listing valid complexity values

#### Scenario: Complexity in scheduled_tasks DB table
- **WHEN** the `scheduled_tasks` table schema is defined
- **THEN** it includes a `complexity` column (text, nullable, default `'medium'`)

#### Scenario: Complexity in schedule CRUD
- **WHEN** `schedule_create()` or `schedule_update()` is called
- **THEN** the `complexity` field is accepted as an allowed parameter
- **AND** valid values are: `trivial`, `medium`, `high`, `extra_high`

### Requirement: Calendar Projection Fields
Scheduled tasks SHALL carry optional fields for calendar module integration: `timezone`, `start_at`, `end_at`, `until_at`, `display_title`, `calendar_event_id`. These are validated on create/update (timezone-aware datetimes required, `end_at > start_at`, `until_at >= start_at`).

#### Scenario: Projection fields validated
- **WHEN** a schedule is created with `start_at` as a naive (non-timezone-aware) datetime
- **THEN** a `ValueError` is raised requiring timezone-aware datetimes

#### Scenario: Existing scheduler tables backfill projection fields
- **WHEN** core migrations run against an existing `scheduled_tasks` table that predates the calendar projection fields
- **THEN** the table includes `timezone`, `start_at`, `end_at`, `until_at`, `display_title`, and `calendar_event_id`
- **AND** the scheduler window and `until_at` bounds constraints are present
- **AND** a partial unique index enforces non-null `calendar_event_id` uniqueness

### Requirement: Task Continuity Ledger with Role-Fit Registration (Opt-In)
A recurring PROMPT-mode scheduled task MAY opt in to carrying forward what its previous run concluded, via a `continuity` boolean field (TOML `[[butler.schedule]]` entry, or `schedule_create`/`schedule_update` — PROMPT mode only; setting `continuity=true` with `dispatch_mode="job"` SHALL raise a `ConfigError`). `sync_schedules()` SHALL persist the field to `scheduled_tasks.continuity` (migration `core_229`).

When a session concludes, it MAY call the `carry_forward(task_name, content)` core tool to record its own conclusion. `record_carry_forward()` SHALL write to `public.task_continuity` in a transaction that archives (sets `is_live=false` on) any other live row for that `(butler_name, task_name)` before inserting the new live row, so at most one row is live per butler+task at a time. A repeated call within the same session (same `session_id`) SHALL update the existing row for that session rather than creating a duplicate (`ON CONFLICT (butler_name, task_name, session_id) DO UPDATE`).

The `carry_forward` core tool SHALL NOT be registered for staffer-typed butlers (`ButlerType.STAFFER`: concierge, messenger, switchboard, qa), matching the existing non-STAFFER scoping already drawn around other narrative/dispatch-adjacent core tools (e.g. `notify`, the `temporal` group). `continuity=true` is restricted to PROMPT-mode schedules, and staffer butlers' schedules are exclusively job-mode deterministic handlers; the tool would have no reachable caller there. This is a role-fit and reachability constraint, not a registered-handler budget decision. RFC 0002 Amendment 1 and RFC 0027 apply the 30-50 target to full definitions initially loaded into model context, not to the canonical registered set; presentation discovery, admission, and initial-schema-byte evidence remain outside the scheduler contract.

`tick()` SHALL, only for tasks with `continuity=true`, read the current live row via `fetch_live_carry_forward()` after preparing the dispatched prompt and append a continuity block to it:
- naming the previous run's `session_id`, `recorded_at`, and age, plus the recorded `content`, when a live row exists;
- the literal text "the last run recorded no carry-forward" when no live row exists for that task (never fabricated content).

Continuity lookup SHALL be fail-open, not fail-closed: any exception during lookup SHALL be caught and logged, and the tick SHALL proceed by omitting the continuity block rather than failing the dispatch. This is deliberately the opposite of the blind-spot preamble's fail-closed contract (see core-spawner spec, Blind-Spot Preamble Injection) — continuity is an additive convenience, and a task that has always run without it must keep running unaffected by a lookup failure.

Tasks that do not opt in (`continuity=false`, the default) SHALL see no behavior change: `tick()` SHALL NOT query `task_continuity` for them and SHALL NOT alter their dispatched prompt.

ID: REQ-core-scheduler-002
Source: RFC 0038 D5, D6 and D7
Scope: v1-mandatory

#### Scenario: Opted-in task with no prior run gets an honest empty state
- **WHEN** a `continuity=true` task fires for the first time (no live row in `public.task_continuity`)
- **THEN** the dispatched prompt includes a continuity block reading "the last run recorded no carry-forward"

#### Scenario: Opted-in task with a prior conclusion carries it forward
- **WHEN** a `continuity=true` task's previous run called `carry_forward(task_name, content)`
- **AND** the task fires again
- **THEN** the dispatched prompt includes a continuity block naming the previous session_id, recorded_at, age, and content

#### Scenario: New session supersedes the previous live row
- **WHEN** a task calls `carry_forward()` from a new session
- **THEN** the prior live row for that `(butler_name, task_name)` is archived (`is_live=false`)
- **AND** the new row becomes the sole live row

#### Scenario: Same-session retry deduplicates instead of superseding
- **WHEN** a session calls `carry_forward()` more than once with the same `session_id`
- **THEN** the existing row for that session is updated in place
- **AND** no additional row is archived

#### Scenario: Non-opted-in tasks are unaffected
- **WHEN** a task has `continuity=false` (the default) or omits the field
- **THEN** `tick()` SHALL NOT call `fetch_live_carry_forward()` for that task
- **AND** its dispatched prompt is byte-identical to the pre-continuity behavior

#### Scenario: Continuity lookup failure does not block dispatch
- **WHEN** `fetch_live_carry_forward()` raises for an opted-in task
- **THEN** the exception is logged and the tick proceeds
- **AND** the dispatched prompt omits the continuity block entirely (not a fail-closed placeholder)

#### Scenario: Staffer butlers do not receive the carry_forward tool
- **WHEN** a staffer-typed butler (`ButlerType.STAFFER`) registers its core tools
- **THEN** `carry_forward` is NOT among them
- **AND** this does not affect any other butler's tool registration

#### Scenario: Missing migrated continuity column is a storage fault
- **WHEN** `tick()` runs against a `scheduled_tasks` table missing `continuity`
- **THEN** the database error remains visible without a column probe or implicit opt-out
- **AND** migrated rows with `continuity=false` still dispatch without a continuity block

#### Scenario: The ledger is excluded from the nightly backup, by design
- **WHEN** the nightly `pg_dump` backup runs
- **THEN** `public.task_continuity` is excluded (its RLS is FORCEd, like `public.expected_signals`, and pg_dump cannot read a FORCE-RLS table as the table owner without `--enable-row-security`, which this backup deliberately never sets)
- **AND** a restored database has no live carry-forward rows
- **AND** the next run of any opted-in task reports "the last run recorded no carry-forward" rather than failing or fabricating a conclusion

### Requirement: Runtime Schedule Toggle Is Idempotent and Authority-Bound

The scheduler SHALL expose a canonical `schedule_toggle` action in the
`scheduling` core-tool group. The action SHALL accept a schedule identifier and
an explicit requested `enabled` boolean, lock the addressed row, and persist
`enabled` and `next_run_at` atomically for `source='db'` rows. Enabling SHALL
compute the next cron occurrence using the row's stored timezone and the
daemon's deterministic stagger key; disabling SHALL clear `next_run_at`.

The action SHALL return a server-observed receipt containing the schedule ID,
name, source, requested state, observed state, whether a change landed, the
outcome (`applied` or `already_requested`), and safe `schedule.toggle` audit
evidence. Repeating the same requested state SHALL be a successful unchanged
outcome and SHALL NOT flip the row again.

TOML-owned rows and rows with any other non-DB source SHALL remain unchanged
and SHALL return typed bounded refusals. A missing row SHALL return a typed
missing refusal. These refusal results SHALL not include prompts, job
arguments, or other schedule runtime payload.

#### Scenario: Toggle requires an explicit boolean request

- **WHEN** a caller omits `enabled` or supplies a non-boolean value
- **THEN** the canonical action rejects the request before loading or changing a schedule row
- **AND** the dashboard API rejects the invalid body with HTTP 422 before calling MCP

#### Scenario: Runtime row applies the requested disabled state

- **WHEN** `schedule_toggle(task_id, enabled=false)` addresses an enabled
  `source='db'` row
- **THEN** the row is atomically persisted as disabled with `next_run_at=NULL`
- **AND** the receipt reports `requested_enabled=false`,
  `observed_enabled=false`, `changed=true`, and `outcome='applied'`

#### Scenario: Retrying an already-landed request is unchanged

- **WHEN** two concurrent or retried calls request the same DB-owned state
- **THEN** at most one call transitions the row
- **AND** every successful receipt reports the same observed requested state
- **AND** a later identical call reports `changed=false` and
  `outcome='already_requested'`

#### Scenario: Re-enabling computes a fresh next occurrence

- **WHEN** `schedule_toggle(task_id, enabled=true)` addresses a disabled
  `source='db'` cron row
- **THEN** the row is enabled with a newly computed non-null `next_run_at`
- **AND** the receipt reports the observed enabled state and that projection

#### Scenario: Missing schedule is typed and side-effect free

- **WHEN** the action addresses an unknown schedule ID
- **THEN** it returns code `SCHEDULE_NOT_FOUND`
- **AND** no schedule row is created or changed

#### Scenario: TOML and other managed schedules are refused

- **WHEN** the action addresses a row whose source is `toml` or another
  non-`db` managed source
- **THEN** it returns `SCHEDULE_TOML_MANAGED` for TOML or
  `SCHEDULE_MANAGED` for the other source
- **AND** it leaves the row unchanged

### Requirement: Administrative Hold Gate Fails Closed

A butler under an administrative hold (paused or quarantined eligibility, or a non-active policy row under the receiver cutover) SHALL NOT dispatch scheduled work: `tick()` SHALL skip its deadline and cron dispatch and leave `next_run_at` unchanged. When the gate is given an eligibility pool and the registry or policy lookup fails, the tick SHALL be gated the same way with the reason `eligibility unavailable: registry lookup failed`, SHALL log at ERROR, and the preserved due work SHALL run once on the first tick after the registry is readable. A caller that supplies no eligibility pool opts that butler out of gating.

ID: REQ-core-scheduler-005
Source: bu-svqpzo.3 fail-closed permission, spend and pause state; RFC 0038 D10
Scope: v1-mandatory

#### Scenario: Paused butler does not dispatch
- **WHEN** the butler's eligibility is quarantined or its policy is not active
- **THEN** the tick dispatches no deadline or cron work and `next_run_at` is unchanged

#### Scenario: Unreadable registry gates the tick
- **WHEN** the eligibility lookup raises
- **THEN** the tick dispatches nothing, logs at ERROR, and `next_run_at` stays due
- **AND** the first tick after the registry is readable dispatches the preserved work once

### Requirement: Always-Quiet Schedule Warning
When `sync_schedules()` is given a usable owner quiet-window policy, it SHALL log one
warning per prompt-mode schedule that references `notify` and whose every firing in the
next seven days, at both its nominal instant and the latest instant the schedule stagger can
move it to, falls inside the quiet window, because its notifications would always be held or
dropped.
The check SHALL be warn-only: it SHALL NOT reject a schedule or stop synchronization, and it
SHALL NOT warn when the policy is missing or invalid, the window is empty, the cron is
invalid or fires irregularly often, or the schedule is job-mode or does not reference
`notify`.

#### Scenario: A schedule that only fires while quiet is warned about once
- **WHEN** the quiet window is 22:00 to 07:00 in the owner zone and a notifying prompt-mode schedule fires only at 23:00
- **THEN** sync logs exactly one warning naming the schedule and still writes its row

#### Scenario: A schedule with a firing outside the window is not warned about
- **WHEN** at least one firing in the week falls outside the quiet window
- **THEN** sync logs no quiet-window warning for that schedule

#### Scenario: Uncertain cases stay silent
- **WHEN** no owner policy is configured, or the schedule is job-mode
- **THEN** sync logs no quiet-window warning

#### Scenario: A firing that only staggers into the window is not warned about
- **WHEN** the quiet window starts at 22:00 and a notifying schedule fires at 21:50 with a 15 minute stagger
- **THEN** sync logs no warning, because the nominal firing is outside the window

### Requirement: TOML Schedule Timezone Key
A `[[butler.schedule]]` entry MAY set `timezone` to an IANA zone name. The config parser
and `sync_schedules()` SHALL refuse the follow-the-owner sentinel values, the literal `UTC`
in any case and an empty or blank string, with an error that names `Etc/UTC`, because the
scheduler would otherwise silently re-resolve them to the owner timezone; real UTC is
pinned with `Etc/UTC`. An unknown zone or a non-string value SHALL be a configuration
error. When only the declared `timezone` of an existing TOML row differs, `sync_schedules()`
SHALL update that row, recompute `next_run_at`, and store the new zone.

#### Scenario: The UTC sentinel is refused with a pointer to Etc/UTC
- **WHEN** a TOML schedule sets `timezone = "UTC"`, `"utc"` or `""`
- **THEN** loading the configuration fails with an error naming `Etc/UTC`
- **AND** `sync_schedules()` given the same value raises a `ValueError` naming `Etc/UTC`

#### Scenario: A timezone-only change updates the existing row
- **WHEN** an existing TOML row matches the schedule in every field except that the TOML now declares `timezone = "Etc/UTC"`
- **THEN** `sync_schedules()` updates the row, recomputes `next_run_at` in `Etc/UTC`, and stores `Etc/UTC`
- **AND** a row whose stored zone already equals the declared zone is not updated
