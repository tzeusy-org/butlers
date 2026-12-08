# Calendar Module

> **Purpose:** Provider-agnostic calendar integration with event CRUD, conflict detection, sync, and a workspace projection model for the dashboard.
> **Audience:** Contributors and module developers.
> **Prerequisites:** [Module System](module-system.md).

## Overview

![Calendar Sync Mechanism](./calendar-sync.svg)

The Calendar module gives butlers the ability to read and write calendar events through a provider-agnostic interface. Google Calendar is the v1 provider, with the architecture designed for future iCloud/CalDAV support.

Key capabilities:

- **Event CRUD** -- create, read, update, delete events with timezone-aware scheduling.
- **Conflict detection** -- pre-write overlap checking with configurable policies (suggest alternatives, fail, or allow with approval gate).
- **Butler-managed events** -- dedicated subcalendar for butler-generated schedules and reminders, tagged with `BUTLER:` prefix.
- **Polling-based sync** -- periodic sync from the provider with local projection for fast dashboard queries.
- **Attendee data** -- retain provider attendee/RSVP details on events and attendee fields on event create/update. Standalone attendee add/remove tools are retired.
- **Approval integration** -- overlap overrides and high-impact actions (e.g., cancelling events with external attendees) route through the approvals module.

Source: `src/butlers/modules/calendar/` (the public module class is in `__init__.py`).

## Configuration

Enable in `butler.toml`:

```toml
[modules.calendar]
provider = "google"
account = "user@gmail.com"        # optional: specific Google account
calendar_id = "primary"            # optional: auto-discovered if omitted
timezone = "America/New_York"

[modules.calendar.conflicts]
policy = "suggest"                 # "suggest", "fail", or "allow_overlap"
suggestion_count = 3

[modules.calendar.sync]
enabled = true
interval_minutes = 5
full_sync_window_days = 30
```

### Credentials

Google Calendar uses OAuth2 refresh-token exchange. Credentials are resolved via the shared credential store:

- `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` from `butler_secrets`.
- Refresh token from `public.entity_info` on the owner entity (or the specific Google account entry in `public.google_accounts`).

When `calendar_id` is not explicitly configured, the module auto-discovers or creates a shared "Butlers" subcalendar.

## Tools Provided

Tools are registered in `CalendarModule.register_tools` (`src/butlers/modules/calendar/__init__.py`); read
it for the current names and signatures. The families:

- **Event CRUD** (`calendar_*_event`, `calendar_*_event_instance`) -- read and
  write provider events; every create/update runs through the conflict engine below. Instance
  tools edit or delete one occurrence of a recurring event.
- **Butler-managed events** (`calendar_*_butler_event`) -- schedules and reminders the butler owns,
  including enable/disable.
- **Reminders** (`reminder_*`) -- reminders stored as native calendar events attributed to the
  calling butler.
- **Planning** -- `calendar_find_free_slots` (read-only availability finder) and
  `calendar_propose_event` (stages a pending proposal for review without writing to the provider).
  `calendar_plan_change` compiles one owner verb (`clear_window`, `shift_window`) over a window
  into ordered steps with their exact calls, authority classes and `depends_on` (a step that uses a slot another step vacates) plus the events it skipped and
  why. It is read-only and deterministic, reads this butler's own projection, and returns no
  titles. A stale or partial source (`plan_unavailable`), an oversized window (over 25 hours or 16 steps) or an unknown owner zone
  gives no steps and a reason.
  `calendar_apply_plan(plan_id, plan_digest, kind, window_start, window_end, shift_minutes)`
  re-compiles the plan, refuses `plan_changed` (writing nothing) if the digest differs, and parks
  one approvals card per move step, each bound to the etag the plan saw and sent once; a step that
  uses a slot another step vacates declines `dependency_not_applied` unless that step applied. It
  returns `pending` with one receipt per step (outcome read off its card: `applied`, `pending`,
  `declined`, `uncertain`, `skipped`; a move the executor failed on reads off its audit: waiting for a dependency is `pending`, a known refusal such as `changed_since_check` is `declined`, and any other failure is `uncertain` with reason `execution_failed`) and records `plan` and `plan_step` rows in
  `calendar_action_log`; re-applying the same plan replays the receipts (only until a card executes; after that plan the change again) and parks only what has
  none. A step approved before its dependency is decided is deferred: nothing is written, its card stays
  approved and reads `pending`, and it runs on its own once the dependency applies (the write releases
  its dependents within seconds; the calendar module's periodic projection loop is the backstop). A
  dependency that is rejected, expired, declined or never applied makes it decline
  `dependency_not_applied`, and so does waiting out the card's own 48 hours. Only a card the owner
  already approved is ever re-run, through the approvals executor's own retry, so the stored call,
  etag and plan digest are never rebuilt. Only moves (`calendar_update_event`) are ever deferred or
  re-run: a plan's respond steps are never anyone's dependency. A deferral is audited today as the
  executor's `action_execution_failed` event whose reason is the closed text `dependency_pending: ...`
  and is logged at error level by the executor; it is not a failure, and readers key off that
  closed text (the core executor is unchanged). An invited meeting's decline parks `calendar_respond` for the owner through the module's own
  response preparer (`response_park.park_response`), so no MCP round trip and no second
  implementation (a crash mid-send reads `pending` until the executor retry settles it); it is undone from the dashboard's response-inverse flow, not by the plan undo. An approved move records the etag it left and the times
  it replaced; `calendar_undo_plan(plan_id)` then parks one approvals card per applied step, each
  bound to that recorded etag (`changed_since_move` if the event changed since), and never reverses
  a declined, pending, skipped or uncertain step (`openspec/specs/calendar-change-plans/spec.md`).
- **Calendar and sync management** -- list calendars, set the primary calendar, check sync
  status, and force a sync cycle.

The retired `attendees` group registers no tools, even when explicitly listed. Default and empty
group configurations still expose every retained group. Approval-bound invitation responses and
their historical-owner fence retain their existing registration and authority contracts.

## Conflict Detection

Every create/update operation runs through the conflict engine before writing:

- **`suggest`** (default): Returns up to N alternative time slots when overlap is detected.
- **`fail`**: Rejects the operation with an error listing conflicting events.
- **`allow_overlap`**: Proceeds with the write. When the approvals module is co-loaded, an overlap approval may be enqueued for high-impact operations.

The check reads all owner time, not just the calendar the write lands on (REQ-module-calendar-046).
The target calendar goes through the provider's free/busy. Every other owner calendar (sources
with role `owner` or `butler`, plus the primary even before it has a source row) is read from the
stored projection, with cancelled, free, owner-declined and quarantined-invitation rows excluded, so an outsider's
invite cannot veto a write; an updated event is excluded by its event id. Another person's shared
calendar is never consulted, and a source switched off in the sources toggle is left out; the result then carries `conflict_check: "partial"` and `skipped_calendars`, and a no-park replan move is declined. If an owner calendar has no successful sync within twice the configured poll
interval (10 minutes at the 5 minute default, as the sync deadman computes it), or any read fails, the write is refused with "Couldn't
read your calendars to check for overlaps. Try again, or allow overlap to write anyway." (a replan
move is declined as `conflict_check_unavailable`). Under the `allow_overlap` policy an unavailable
check does not block the owner's write and claims no conflict.

### Day sheet push

The dashboard-api process also runs a supervised `day_sheet_push` loop
(`src/butlers/jobs/day_sheet_push.py`, REQ-butler-general-010), dark unless
`DAY_SHEET_PUSH_ENABLED` is set. Between 22:30 and 23:30 owner-local it sends the owner-local
tomorrow's `render_day_sheet_text` to Telegram through `owner_notify`, from the same
`query_calendar_day_sheet` fan-out as `GET /api/calendar/workspace/day-sheet`, so the message and
the dashboard share one projection and one digest. A delivered ledger row for the digest ends the
day; a failed or suppressed send retries. It records `day_sheet/pushed/<date>` and
`day_sheet/pushed/latest` in the general butler's state, which the `eod-tomorrow-prep` prompt reads.

### Day verdict

`GET /api/calendar/workspace/day-verdict` (`build_day_verdict` in
`src/butlers/core/temporal/day_verdict.py`, REQ-module-calendar-051) projects the same day sheet
into a few facts: the meeting in progress, the next attended meeting, committed minutes, tentative
count and the longest free window still ahead. It opens the `/calendar` page, replacing the old
event tally. Without a date it reads the owner's today, or tomorrow from 18:00 local. An unreadable
calendar returns `available=false` and the opener says the day is unknown; a stale read drops the
free window; only a current read with no items is `empty`. The opener's committed-hours and free-window
clauses open the day view (`/calendar?view=user&range=day&anchor=<date>`); the free window adds
`&time=HH:mm`. That time is formatted in the browser's zone, because the grid scrolls in browser
hours, so it can differ from the owner-zone clause text when the two zones differ. The page re-reads
the verdict when the current meeting ends, the next one starts, at 18:00 owner-local and at
midnight.

### Agenda line on /now

`GET /api/now` appends an `owner.agenda` line (`src/butlers/perception/agenda.py`,
REQ-module-calendar-052) to the slot signals: "In meeting until HH:MM; next HH:MM", "Free until
HH:MM", "No more today", or "Unknown (last known: ..., as of HH:MM)". It is read at request time
from the same day verdict as the opener, in the owner's zone, with no event title in the text. An
unreadable or stale calendar is unknown and never free; the last known text is held in process
memory only. The dashboard shows it in the shell header and on the Overview through `useNow`
(`["now"]`, invalidated by `calendar` bus events and at the line's `fresh_until`).

Anchored reminders also follow their event (slice R-S2, `reminder_follow.py`, core_383). When a
provider event is written to the projection, a cancelled event or one the owner declined retires
its anchored reminders (cancelled, reason `anchor_cancelled`), and a moved occurrence rebases them
to the new start plus the offset and moves the stored anchor with it. Each change writes one
`reminder_receipts` row in the same transaction, keyed on the transition (old start to new start), so
a replayed sync changes nothing twice and a move, move back and move again each write their own
receipt. Once per successful sync pass (not per projected event) every unannounced receipt is
proposed as one insight candidate through the broker, never a direct notify: a timed line when the
reminder is under two hours away (falling back to the digest while the timed lane is dark), a
digest line otherwise. A receipt is tried at most five times: a broker that is down costs one failed
call per pass, and one that answers `error` or `skipped` has refused it and is not asked again. The
candidate carries no premise. Recurring anchors are not followed yet.

### Overcommitment owner conditions

The dashboard-api process runs a supervised `calendar_overcommitment` loop
(`src/butlers/jobs/calendar_overcommitment.py`, REQ-owner-condition-ledger-007) that scans
`[owner-local midnight today, + N days)` with the radar's own `query_calendar_conflicts` and
reconciles `public.owner_conditions` under source `calendar:overcommitment`. Only `warning`
`overlap`, `overloaded_day` and `outside_declared_hours` issues qualify; `back_to_back` never does.
An `outside_declared_hours` issue is one event that breaks the owner's declared meeting hours or days
(`public.owner_scheduling_preferences`, judged in its zone): a warning while the owner has not answered
it or it repeats, information otherwise, with a reason (`before_earliest`, `after_latest`, `off_day`,
`no_meeting_block`). It is also the flag on the invitations inbox entry. Declined, free, all-day,
butler-generated and declared-status (out of office, working location, focus time) events are never
flagged, and a tick whose declared hours could not be read is skipped, not read as "within hours". Its
identity is the event's provider identity plus the reason. An overlap's identity
is a pair of provider identities (`origin_ref`, plus start for a recurring occurrence), not
instance ids, because the dedup survivor rotates between butler schemas as each one syncs. The
radar's own overlap `pair_id` uses the same provider-identity pair, so a pending fix proposal
(`calendar_event_proposals.source_event_id`) stays attached across a resync; the join also
accepts the legacy instance-based pair id so proposals stored before that change still attach. An
overloaded day's identity is its owner-local date. Condition text carries the kind, date,
severity, overlap minutes and entry ids, or meeting hours and event count, never a title,
attendee or location.

A scan with a failed schema fan-out confirms what it saw and resolves nothing. A tick with no
Switchboard pool, an unreadable owner timezone, or an unread dedup store reconciles nothing.
Environment: `CALENDAR_OVERCOMMITMENT_CHECK_INTERVAL_S` (default 1800) and
`CALENDAR_OVERCOMMITMENT_LOOKAHEAD_DAYS` (default 7, 1..90).

## Workspace Projection

The module maintains a local projection of calendar data for the dashboard at `/butlers/calendar`. The projection store normalizes both external provider events and internal butler schedules/reminders into unified records. A background projector refreshes this data periodically (default: every 15 minutes) and on sync completion.

Projection sources:

- **Provider events** -- synced from Google Calendar.
- **Scheduled tasks** -- butler cron schedules projected as calendar entries.
- **Butler reminders** -- reminder-type events from the butler's domain.

Projection authorship is normalized before write-through: blank or sentinel
`source_butler` values fall back to the module's canonical butler name (and
then `DEFAULT_BUTLER_NAME`), while blank `source_session_id` values are stored
as `NULL`.

Projection status is tracked as `fresh`, `stale`, or `failed`.

Lane reads never wear calm they cannot back (REQ-module-calendar-047). The proposals lane
(`view=proposals`) returns `proposals_available` and `proposals_dropped_rows`, and the overlays
lane and day briefing return `overlays_available`. A failed read returns HTTP 200 with the flag
`false`, and the dashboard shows "Proposals unavailable" or an overlays-unavailable state instead of
"Nothing awaiting your review" or "No domain context"; a confirmed-empty read keeps the calm text.
When some rows loaded the banner reads "Some proposals couldn't be loaded; this list may be
incomplete."; a row that cannot be converted is counted, not fatal, and each schema read has a 5
second deadline.

## Source roles

Calendar discovery registers every calendar the account can see, so a partner's shared calendar,
holidays and birthdays sit beside the owner's own. Each `calendar_sources` row therefore carries a
`time_role` (`owner`, `household_member`, `other_person`, `team`, `subscription`, `holidays`,
`birthdays`, `butler`, `unclassified`) and a `role_basis` (`provider_inferred` or
`owner_confirmed`).

- Roles come from provider facts only: the primary flag, the holiday and birthday calendar id
  shapes, and the resolved Butlers calendar. Never a title. A writable non-primary calendar is
  `unclassified`.
- `unclassified` fails safe: its events are the owner's time only when the owner is a non-declined
  attendee.
- One predicate, `counts_as_owner_time` in `butlers.core.temporal.calendar_source_roles`, decides
  owner time for the context producers, the conflict radar, meeting debrief and card, calendar
  prep, working location and the default free-slot search.
- An `owner_confirmed` role is never overwritten by discovery.

## Organizer verdict

Every provider event carries one trust verdict for its organizer, stamped into the event's
`metadata` as `organizer_verdict`, `lure_badges` and `verdict_version`
(REQ-module-calendar-039/040). The verdict is `owner`, `known_entity`, `known_domain`,
`vouched`, `first_contact`, `blocked` or `unknown`. `organizer_verdict()` in
`src/butlers/modules/calendar/organizer_verdict.py` is pure: it takes server-verified provider
fields and the results of two owner-owned lookups, and has no parameter for a title, description,
location or any other free text, so third-party text can never raise an invitation's trust.

- **Inputs.** The projection runs under the hosting butler's role, which cannot read the identity
  tables or Switchboard's ingestion rules, so it calls two read-only SECURITY DEFINER functions
  from core_370: `public.organizer_identity_class(email)` (one exact address in, a class out, no
  names or ids) and `public.organizer_policy_rules()` (the enabled global and Google Calendar
  connector rules, evaluated with the connector's own first-match engine).
- **Failure never admits.** An unreadable lookup stamps `unknown` with `lookup_failed: true`, which
  quarantines like `first_contact`; the sweep re-selects those rows (still bounded, after unstamped
  and stale ones) so they are evaluated again once the store reads. Only the owner's own address
  needs no lookup. The policy definer returns only the matchable rule types and columns.
- **Stamping.** The projection stamps each provider event as it writes it. A bounded sweep
  (`SWEEP_BATCH` events per sync pass) stamps rows with no stamp or an older `verdict_version`, so
  events projected before the verdict existed are covered without a backfill migration.
- **Quarantine.** `first_contact`, `blocked`, `unknown` and unstamped `needsAction` invitations are
  quarantined (REQ-module-calendar-041): no time held, no load or conflict, no prep, card or
  debrief, and no title or description in a prompt. The owner's own accept or decline always wins.
  One predicate gates every reader: `is_quarantined_invitation` (Python) is folded into
  `is_owner_attending` and `asserts_owner_time`, so the radar, day load, day sheet, prep, meeting
  card, debrief, household context, context producers, working location and the relationship
  interaction sync all skip a quarantined invitation, including one on the owner's own calendar.
  Readers that filter in SQL before a `LIMIT` (the Chronicler calendar adapter) use the twin
  `QUARANTINED_INVITATION_SQL`; a parity test runs both on a real Postgres, and a contract test
  fails when a SQL statement reading `calendar_events` carries neither the predicate nor an inline
  `-- quarantine-exempt: <reason>` comment. The provider-direct tools `calendar_list_events` and
  `calendar_get_event` read the provider, so each event is checked against the verdict stamped on
  its stored row (one batched lookup, the series row for a recurring instance): a quarantined,
  unstamped or unreadable-stamp invitation comes back as a stub with its time, `organizer_verdict`
  and the fixed title `[quarantined invitation]`, never its description, attendees or location. `GET /api/calendar/workspace/invitations` returns a separate `quarantined` list with
  time, verdict and lure badges only, and reports `issues_available = false` when a row has no
  verdict. Provider free/busy (`calendar_find_free_slots`) is the provider's own answer and is not
  affected.
- **Vouch and Block.** `POST /api/calendar/workspace/organizer-decision` (owner-only; body is the
  entry id and `vouch` or `block`, never an address) writes calendar-connector ingestion rules,
  one per registered calendar endpoint in one transaction, and re-stamps the organizer's stored
  events at once (REQ-module-calendar-042). The organizer address is read from the stored event.
  Block writes `block` and Vouch writes `pass_through` in `connector:google_calendar:<endpoint>`
  scopes only, so the same sender's email is never blocked. A verb is idempotent and removes the
  opposite rules it wrote and keeps manual rules. The Vouch (priority 10) is evaluated first: a
  same-scope block at a lower priority number, or at 10 and older, still wins, and a global block
  always wins. Concurrent verbs on one organizer serialise on an advisory lock. A Vouch only lifts an
  otherwise first-contact organizer to `vouched` (trusted). A calendar endpoint registered later is
  covered for trust, because the verdict reads every calendar scope; only the connector's
  ingest-time suppression of a Block is per endpoint. The Switchboard's 5-minute eligibility sweep copies the verbs' rules (by `created_by`,
  never manual rules) onto endpoints registered later, idempotently.
- **Not yet stamped.** The lure badges that need hidden-guest-list, conference-host and link facts
  (`hidden_guest_list_large`, `organizer_domain_mismatch_conference`, `external_link_present`) wait
  for the Google mapping to carry those fields; `from_gmail` and `mass_invite` are stamped now.

## Calendar event participants

The projection writes one `calendar_event_participants` row per attendee address of every provider
event (REQ-module-calendar-043), so a synced meeting has people on it the way a butler-created one
does. A row is an invited claim: it carries the address (normalized, never shown), the organizer's display name only for an
unresolved or ambiguous address (untrusted, never shown), a role, the RSVP status and a resolution state. It is never an interaction or an encounter.

- **Resolution.** A pure function over exact, normalized addresses (REQ-module-calendar-044): one
  live `has-email` claimant is `exact`; two or more is `ambiguous` and names no one; none is
  `unresolved`; the owner's own address is `owner`; a room or resource address is `resource`. No
  model, no fuzzy or name matching, no entity created from a stranger.
- **The cross-schema read.** `public.attendee_identity_claims(text[])` (SECURITY DEFINER, pinned
  `search_path`, at most 200 addresses, exact match, no names, merged, deleted and unidentified
  entities excluded) is executable only by the runtime roles of butlers that enable `[modules.calendar]`
  (`db_authority.roles.module_roles`, read from the roster). Readers get the entity's own name.
- **Failure.** A failed read never fails the event write: prior rows and `resolver_version` stay, a
  counter (`butlers.calendar.participant_resolution_failed`) increments, and readers get
  `available=false`, not an empty list.
- **Quarantine.** A quarantined invitation (REQ-module-calendar-041) has no provider-derived rows.
  The owner's accept lifts it on the next sync.
- **Merge.** Entity rebind repoints participants with the calendar links (REQ-module-calendar-045).
- **Backfill.** A bounded sweep derives rows for events whose stored rows do not match their
  attendees (none, stale, changed list); an event attempted in the last hour is skipped so a failing
  one cannot hold the window; it re-checks quarantine per event and never reads quarantined text.
- **Re-resolution.** A has-email fact that appears, goes away or gains a second holder changes what
  an address resolves to without touching the event, so after each successful provider sync a
  bounded sweep re-derives the rows of events within 30 days back and 14 days ahead that already
  have current rows (nearest first, one batch, none checked within the hour). Unchanged events are
  not rewritten, `manual` rows stay, a failed claimant read keeps the prior rows, and nothing
  already written from earlier rows (an interaction, an encounter) is rewritten.

**What counts as met (interim).** Participant rows are invited claims, so the readers that talk
about people met filter them (bu-5ii4gj.3 E1). `interaction_sync` logs a calendar interaction, and
mints a co-attended edge, only for an occurrence the owner accepted and that has started, for
guests resolved `exact` or `manual` that did not decline; an occurrence whose participants are not
resolved yet logs nothing and holds the checkpoint (there is no fallback to the invitation's
addresses). The prep job's "last met" skips native reminders, events the owner declined or did
not accept, and events that guest declined. The encounter ledger replaces "accepted and started"
with "it happened".

## Owner agreements

When the owner's own response to a provider event they did not organise becomes `accepted` or
`tentative`, the projection records the agreed terms in `calendar_owner_agreements` (core_378, slice
A-S1 of bu-5ii4gj.10): the start and end, and digests of the location and of the other attendees,
never the location, a join link or an address. One row per event: a later move or edit leaves the
row as agreed, so a later drift job can compare the event with what the owner said yes to. The
owner declining or clearing their answer, the event being cancelled, or the event going away ends
the agreement: the row is kept with `ended_at` stamped, so a reader can tell an ended agreement from
none, and accepting again starts a fresh one. Recurring events are not recorded yet, and `join_digest` stays empty until the
provider mapping carries conference data.

The row also carries `current_*` columns (start, end, location and attendee digests) that follow
the event on every write, so the agreed and the current terms can be compared in SQL. The Switchboard
reads that comparison through `public.resolve_calendar_occurrence(butler, event_id, original_start)`
(core_379, slice A-S3), a SECURITY DEFINER function granted to the Switchboard role only. It answers
one boolean: true while the occurrence differs from what the owner accepted, false when it matches
again or the agreement ended (declined, cleared, cancelled), and unknown (NULL) when there is no
agreement row or the butler schema has no such table. The
insight engine reaches it through the premise probe `("calendar", "occurrence_still_changed")`
whose args are `butler`, `event_id` and a timezone-aware `original_start`.

The dashboard-api process runs a supervised `calendar_agreement_drift` loop
(`src/butlers/jobs/calendar_agreement_drift.py`, slice A-S2, every 10 minutes) that compares each
accepted occurrence with the calendar and reconciles one `public.owner_conditions` episode per
material change under source `calendar:changed_since_accepted`. Material means the start moved 15
minutes or more, the location digest changed, or every other attendee was removed; a title or
description change alone never is. The connector's revision journal can be newer than a projection
that has not synced yet, so the job reads the journal's newest version of each checked event through
the narrow `public.read_calendar_event_heads` definer (core_380: status, start, end and observation
time only, granted to the Switchboard role). Copies of one provider event across butler schemas are
one condition. A tick that cannot measure (journal unreadable, a stale or unreadable calendar source,
no pool) reconciles nothing and records an incomplete tick; a partial fan-out never resolves by
omission.

A resolution carries its cause in the condition's `resolution_cause` metadata: `reverted` (the
event matches what the owner accepted again), `declined`, `cancelled` or `started`. Only
`reverted` amends a delivered insight (struck through); the others resolve with no amendment,
because the delivered line was true when it was sent. Several copies of one provider event are
reported from the copy observed most recently (ties by butler name). The comparison against the
revision journal treats a head as newer when it was observed after the calendar source's last sync
(the sync cursor), not after the projection's last change.

Each newly opened or reopened condition yields one insight candidate (slice A-S4) whose premise is
the condition itself, so a revert before delivery withdraws it unsent and a revert after delivery
amends it in place. It goes on the timed lane when the occurrence starts within 24 hours (the timed
lane's shared per-day cap of six still applies, enforced by the timed cycle) and falls back to the
digest lane while the timed lane is dark; it never calls notify. The line is built from the title
through `inert_text` and the delivery defang, and never carries description text.

## Anchored reminders

`reminder_create` can follow an event instead of an absolute time (slice R-S1 of bu-5ii4gj.10): pass
`anchor_event_id` (the provider's event id), `anchor_original_start` (that occurrence's start) and
`offset_minutes` (negative means before, at most 14 days either way) in place of `due_at`. The
reminder's time is the occurrence's start plus the offset and the anchor is stored in the event's
`metadata.anchor`. The anchor must name a live (not cancelled, not quarantined) provider occurrence
in this butler's own calendar projection, on a user-lane calendar with the owner's own time role
(the only copy a later slice follows), or the call is refused with that reason. An anchored reminder cannot also
recur. Rebasing when the event moves and retiring when it is cancelled are later slices.

At fire time the reminder tick rechecks an anchored reminder's occurrence in this schema's
projection (slice R-S3). While the occurrence is live at its original start the reminder is sent as
usual. If its event was cancelled, or the occurrence moved or was cancelled, the reminder is held:
neither sent nor marked sent, so a move back sends it and the rebase or retire path owns the rest.
If no projection row names the event, or the read fails, it still fires, with an
"(as of HH:MM <owner zone>; event not rechecked)" suffix in the owner's zone, never dropped silently.
Absolute reminders are never rechecked. Recurring anchors are rechecked on their instance (the
anchor stores the instance's start when the reminder was set; an instance that moves again holds
the reminder).

## Connector sync

The Google Calendar connector captures events separately from this module's own sync. Its sync
filters, sync-token cursor and degraded-health reasons are in
[Google Calendar connector](../connectors/google-calendar.md).

### Household context

A `household_member`, `other_person` or `team` source may carry `role_subject_entity_id` (core_368,
a reference to `public.entities`), which the owner sets with the role in `POST
/api/calendar/sources/role`. Events on those sources that the owner is not attending are not owner
time, but they are readable as attributed context.

- `GET /api/calendar/workspace/household-time` groups them by subject. The conflict scan, the
  free-slot result and the meeting card show the same events as context
  (`household_context`, "Also on Alex's calendar: 14:00-15:00").
- Opaque by construction: window, role and subject name only. No title, location, description or
  attendee leaves the read, for any non-owner role (`HouseholdEvent` has no such field).
- Never load: they add no conflict, day load or busy time, and `unclassified`, `subscription`,
  `holidays`, `birthdays` and `butler` sources appear nowhere in the read. The calendar context
  producer reports their count as `household_events` and sets no signal. Every surface (free slots,
  meeting card, producer) selects them by overlap with its window through one shared read, so an
  already-running event, an all-day event and a recurring occurrence are all found.

## Rate Limiting

Ordinary Google Calendar API calls include retry logic for `429 Too Many Requests` and `503 Service Unavailable` with exponential backoff (max 3 retries, base 1s).

## Database Tables

The module does not own dedicated Alembic migrations (`migration_revisions()` returns `None`). Sync state is persisted to the butler's existing state store (KV JSONB) under keys prefixed with `calendar::sync::`.

## Dependencies

None. The calendar module is a leaf module. When the approvals module is co-loaded, the daemon wires an approval enqueuer callback via `set_approval_enqueuer()`.

## Package ownership

`butlers.modules.calendar` remains the real import surface. Its `__init__.py` defines the
single `CalendarModule` and directly exports the existing types and helpers from their
owners. Plain behavior mixins operate on that same module instance; static tool registrars
run synchronously inside `register_tools` and preserve typed callable signatures and order.

- `models.py`, `constants.py`, `errors.py`, and `time_helpers.py`: validated values and primitives.
- `provider.py`, `google.py`, `google_mapping.py`, and `oauth.py`: the provider contract,
  Google transport/conversion and token lifecycle.
- `event_tools.py`, `butler_events.py`, `tools.py`, and `response_tools.py`: registered callables.
- `mutations.py`, `recurrence.py`, and `conflicts.py`: existing permission, audit, action-log,
  recurrence and availability behavior.
- `projection.py`, `internal_projection.py`, `sync.py`, and `sync_queue.py`: the single live
  projection and sync engine, including durable force-sync commands and internal sources.
- `reminders.py`: native reminder operations, due dispatch and reminder tool registration.

The external `calendar_response.py` and `calendar_response_fence.py` retain their existing
single implementations. This mechanical split does not change response ownership, retire
the fence, add a response-only registration group or introduce a shared mutation runner.
The later authorized sync-engine cutover must remove the single implementation in these
owners, without keeping a second engine. Every Calendar package Python file is limited to
2,000 physical lines and `CalendarModule.register_tools` to 300 lines.

## Implementation Notes

- Existing `calendar.write` effect checks refuse a missing permission pool, failed read or malformed row with a typed transient `PermissionUnavailable` before provider writes and workspace mutation preparation. A readable missing row remains default-allow; explicit revocations and approvals still apply. Every fresh or deferred execution rechecks state without a new retry loop. The staged bu-30sah4 fix protects effects first; bu-svqpzo.3 owns the remaining shared callers and final fail-closed policy including spawn.

- `GET /api/calendar/workspace/invitations` reads the current provider projection
  without provider requests or RSVP writes. Only an explicit `self=true`, exact
  `needsAction` status and literal `response_status_explicit=true` marker admit an
  unanswered occurrence. Google parsing retains this projection-only provenance in an ordered
  `attendee_status_provenance` companion binding email and status; projected
  attendees remain exactly the unchanged MCP payloads. Unmarked legacy/defaulted
  status is unknown, omitted and suppresses empty/calm admission until ordinary
  sync supplies genuine provenance; reads never backfill it.
- Invitation lookup discovers bounded-window identities, then includes relevant
  same-origin tombstones and moved copies before deduplication and final window,
  eligibility and keyset slicing. A stale unanswered copy cannot resurrect a
  newer accepted, cancelled or out-of-window copy. The window is at
  most 90 days, limit at most 200, and cursors bind range/timezone. Organizer
  absence stays unknown; an organizer-attendee fallback is labelled. Radar doors
  contain only actually observed matching occurrence IDs. Source or conflict
  failure retains successful rows with unavailable status and named degraded
  sources. The Calendar strip preserves these states during refresh and has no
  response action or mutation receipt; invitation response authority is separate.

- `CalendarConfig` requires `provider`; `calendar_id` is optional and resolved at startup.
- Core `scheduled_tasks` carries calendar-linkage columns (`timezone`, `start_at`, `end_at`,
  `until_at`, `display_title`, `calendar_event_id`) with bounds checks and a partial unique index on
  `calendar_event_id`. `calendar_event_id` is only ever the id Google returned; a butler-authored
  task's stable handle lives in `calendar_link_id` (core_377). Each mirrored task records
  `mirror_state` (`pending`, `mirrored`, `failed`, `retiring`), its last error and attempt count: a
  failed push or delete keeps the provider id and is retried with a capped exponential backoff (a
  push row parks after 8 attempts until what is sent changes), an unchanged task sends nothing, and
  calendar sync health and the dashboard source freshness report the failing counts and mark the
  internal scheduler source failed. Creates are idempotent: the provider id derives from the task
  id, one pass runs at a time per module and a 409 adopts the existing event. Deleting a task that
  has, or may have, a provider copy (`schedule_delete`, `deadline_delete`,
  `calendar_delete_butler_event`) retires it (`delete_requested_at`, hidden, `retiring`) until the
  mirror has deleted the copy, then purges the row.
- An unchanged mirrored task sends nothing, so the push alone cannot see an edit made on Google.
  The mirror pass therefore reads the provider copy back (at most once per task per 10 minutes, and
  not for occurrences that ended over a day ago) and compares its title, start and end with the
  task. A move, a rename, a delete or a cancel is put back by the ordinary push, with one
  `calendar_action_log` row of type `mirror_revert` per provider revision and one insight
  candidate through the broker; a replayed pass adds neither, and a candidate the broker did not
  take is retried. A copy that cannot be read is never a divergence.
- An owner's own move or delete of a one-off native reminder is adopted instead of reverted when
  the owner is the Butlers calendar's sole writer by its ACL (REQ-module-calendar-065; unknown
  never adopts; scheduled tasks and recurring items always revert). The reminder row, the receipt
  (`owner_edit_adopted`, with `pre_state` and `post_state`) and one undo approvals card commit in
  one transaction. Approving the card runs `calendar_undo_owner_edit(receipt_id)`, which puts the
  row back only while it is still exactly the receipt's `post_state` (otherwise it declines
  `changed_since_adoption`); the mirror then carries it to Google, creating a new copy after an
  adopted delete. Called without an approval the tool only parks or returns the card, and every
  undo is its own decision.
- `calendar_set_primary` writes the fleet-shared default-target key first (an error, with nothing
  changed, if it cannot) and every calendar butler re-reads that key when it resolves a tool call,
  so one change applies to all without a restart.
- `CalendarModule._sync_calendar` materializes unified projection rows: provider deltas upsert into
  `calendar_events` + `calendar_event_instances`, and internal scheduler/reminder sources refresh
  into the same tables with deterministic `origin_ref` linkage. Checkpoints live in
  `calendar_sync_cursors` (`provider_sync`, `projection`); each refresh records status in
  `calendar_action_log`. Projection writes hard-gate on `to_regclass(...) IS TRUE`, so pre-migration
  databases no-op.
- Google's resource `eventType` (not a connector change kind) is kept verbatim on
  `CalendarEvent.event_type` and `calendar_events.event_type` (core_341): `default`,
  `outOfOffice`, `focusTime`, `workingLocation`, `fromGmail`, `birthday` or a future value (up to
  64 printable characters; anything else is `default`, nothing is inferred from titles).
  A `workingLocation` event's `workingLocationProperties` become `working_location`
  (`{type: homeOffice, label: "home office"}`, or `officeLocation`/`customLocation` with their own
  non-empty label, cleaned and bounded to 256 characters), else NULL; building/desk ids, the
  summary and `location` are never substituted. It is stored as two text columns,
  `working_location_type` and `working_location_label` (both or neither), not JSONB: finance
  and health publish their JSONB columns through a declared map that must match exactly, and
  plain columns stay unpublished unless the projection manifest lists them. Every provider sync
  replaces both fields (a
  dropped location clears). They are read-side only: tool payloads include them, no create/update
  input or Google write body carries them, and list/sync requests omit `eventTypes` so every
  type is returned. Older rows are `default`/NULL; the core_341 downgrade keeps the columns.
  Test inputs for these shapes live in `tests/fixtures/google_calendar_typed_events/`. They are
  synthetic, shaped after the public Events resource reference, and hashed in a manifest that
  declares each file's expected typed fields. They are not captured payloads, so the recorded
  payload obligation stays open.
- Consumers of the type (bu-s11n0s.4 S2). `outOfOffice` and `workingLocation` are declared
  statuses, not meetings (`calendar_provenance.STATUS_EVENT_TYPES`, matched case-sensitively):
  - General's calendar context producer: a typed `focusTime` event is `focused` whatever its
    title; a working-location event never asserts `meeting`; an active out-of-office event
    (timed or all-day, not butler-generated) suppresses `focused` and asserts nothing itself.
    An attended meeting overlapping it still holds `meeting`: the owner's own meeting is the
    stronger signal (people take calls while away). No owner mode is entered.
  - In the conflict radar both add zero day-load hours. The candidate carries
    `counts_toward_day_load=False`, and only the overloaded-day sum reads it. An opaque
    out-of-office block still overlaps and chains back to back, as any busy time does. A free
    (transparent) one is skipped by the attendance rule. A `focusTime` block is ordinary busy
    time.
  - Relationship and email meeting prep, the meeting card, the meeting debrief and the
    connector's starting-soon notices skip both. A prep key left from before an event became
    a status is pruned on the next run, because the keep-set holds only selected events.
  - The insight broker is unchanged. It reads the bus, not the calendar, so an out-of-office-only
    calendar writes no `meeting` and holds nothing under it. A real meeting and DND still hold.
  - Out-of-office is calendar context only (bu-u33sb7): it never writes the legacy `away`
    signal (that maps to `owner.place`) and never enters an owner mode, since automatic entry
    is limited to asleep, in flight and house unattended. Mode entry from it would need an
    owner-confirmed M7 proposal.
  - Working location is a typed read, not a signal (S3).
    `butlers.modules.calendar.working_location.current_working_location(conn, now=, zone=)`
    runs one SELECT on `calendar_events` and writes nothing.
    - Eligible: active, confirmed `workingLocation` events with a normalized location, not
      butler-generated and not self-declined.
    - Selection: timed over all-day, then the latest start, then the shortest, then the
      smallest event id.
    - It returns only `type`, `label` and `until`. `until` is the earlier of the event end
      and the next owner-local midnight in `zone`, so DST days end at the real midnight.
    - A naive `now` or an unknown zone is refused before the read.
    - Nothing calls it yet. Publishing it is deferred to a perception kind
      (`owner.work_location`) at the M7/.21 switch, so the retiring context bus gets no new
      writer.
- `calendar_sync_status` / `calendar_force_sync` report `projection_freshness` (`last_refreshed_at`,
  `staleness_ms`, per-source `fresh|stale|failed`). Dashboard `calendar_force_sync(queue=true)`
  commands are durable `calendar_action_log` rows: the worker starts even with polling disabled,
  leases one `running` command at a time, coalesces one pending successor, and restart recovery
  requeues interrupted work without losing full-recovery intent.
- Reminders are native-only (`calendar_events` with `source_kind='internal_reminders'`); the retired
  `reminders` table is migration history, never a fallback or fixture. The Butlers provider-calendar
  mirror stores its provider id in `calendar_events.metadata.provider_event_id`; series deletion
  removes the provider copy before the authoritative local row.
- Workspace: `/butlers/calendar` (`CalendarWorkspacePage.tsx`) reads `GET /api/calendar/workspace`
  and `/workspace/meta` via `use-calendar-workspace.ts`. Tests cover URL-backed `view=user|butler`,
  butler-lane grouping, and the butler-event create/edit payload shapes. The workspace is an
  operator view (bu-q11586.7): the dashboard no longer edits, deletes, drags, dedups, exports or
  undoes Google events, and `POST /api/calendar/workspace/user-events` accepts `action: "create"`
  only (the quick-add confirmation). The `dashboard-*` OpenSpec specs list that route and
  `/butler-events`, `projection_freshness` and `request_id`. Every calendar MCP write tool,
  including the provider update/delete and recurrence-scope tools, stays registered for
  butlers and chat except the separately retired standalone attendee add/remove tools.
- `src/butlers/modules/calendar/models.py::_normalize_recurrence()` rejects any rule containing `\n` or
  `\r` (iCalendar injection) and
  checks `FREQ` / `DTSTART` / `DTEND` case-insensitively. `CalendarEventCreate` and
  `CalendarEventUpdate` normalise `recurrence_rule` before any provider call.
- Recurring writes with naive datetime boundaries require an explicit `timezone`, and
  recurring update/delete tools accept `this`, `following` and `series` scopes.
- Conflict preflight always runs on `calendar_create_event` and on `calendar_update_event` only when
  the start/end window changes. Legacy policy values normalise (`allow` to `allow_overlap`, `reject`
  to `fail`).
- With `allow_overlap` and `conflicts.require_approval_for_overlap = true`, an overlapping write
  returns `status="approval_required"` and queues a `pending_actions` row carrying the executable
  tool name and args (the bound calendar, resolved policy and `request_id` included). The gate opens
  only while the approvals executor replays that exact call (`get_approval_execution_context` for
  the tool name and argument digest; for `calendar_update_event` the canonical
  `calendar_approval_args` form), so an approved overlap write runs once instead of re-parking.
  With approvals unavailable it returns `approval_unavailable` and never writes.
- Before provider writes, whole-series and following-scope update/delete count affected
  occurrences in the existing 90-day recurrence projection window. At least ten occurrences
  requires approval; `this` and fewer than ten continue without an impact approval. Large
  series/following edits and high-impact butler-event delete/toggle refuse with
  `approval_unavailable` when no approval enqueuer is wired, with no provider or native effect.
  The refusal is stored as a terminal no-effect workspace result, so repeating its `request_id`
  returns the same refusal rather than a phantom pending approval. After enabling approvals,
  use a new request ID. Exact executor replays retain the parked calendar and argument binding.
- Malformed provider payloads raise `ValueError`; `CalendarAuthError` is reserved for auth and
  transport failures. `src/butlers/modules/calendar/google.py::_GoogleProvider` validates credentials
  before creating its owned `httpx.AsyncClient`, so a credential error cannot leak a client.
- Read tools (`calendar_list_events`, `calendar_get_event`) go through the active
  `CalendarProvider`, and a per-call `calendar_id` override never mutates the configured default.
- Projection tables (`calendar_sources`, `calendar_events`, `calendar_event_instances`,
  `calendar_sync_cursors`, `calendar_action_log`) are core tables in every migrated schema, keyed
  for idempotency by `UNIQUE (source_id, origin_ref)`, `UNIQUE (event_id, origin_instance_ref)` and
  `UNIQUE (idempotency_key)`, with GiST range indexes for window queries.
- Workspace mutations (`POST /api/calendar/workspace/user-events` with `action: "create"` and
  `/butler-events`, envelope `{butler_name, action, request_id?, payload}`) proxy to MCP tools and return projection freshness
  (from the tool, else `calendar_sync_status`). A repeat `request_id` replays the stored
  `calendar_action_log` result instead of re-executing.
- Approval gates (high-impact butler-event delete/toggle, large `series`/`following` recurrence
  edits) cannot be skipped by any tool argument. A gated tool runs without parking only while the
  approvals executor replays the exact stored call: it checks `get_approval_execution_context`
  for its own tool name and the digest of its canonical public arguments. That canonical form
  comes from `calendar_approval_args` (`src/butlers/modules/calendar_approval.py`), which both
  the gates (to build the parked `tool_args`) and the tools (to check the context) use. It
  includes every public parameter with its default and stores datetimes as ISO strings; the
  tools parse them back at entry. When the call omits `calendar_id`, the gate binds the calendar
  it resolved at park time (`bind_calendar_approval_calendar`), so the approved digest names the
  calendar the owner saw and a later default-calendar change cannot redirect the replay (overlap
  gates bind it the same way). The same context lets a replay resume its own pending
  `calendar_action_log` row; any other caller is told the mutation is still queued.
- `POST /api/calendar/workspace/sync` keeps the raw `query_calendar_sources` fan-out, picks one
  canonical owner per calendar (enabled, `core` capability, freshest) and sends it a single
  `calendar_force_sync(queue=true)`, answering `202`. The module persists and serialises the command
  in `calendar_action_log` with `running` recovery, so a browser timeout never cancels provider
  work.

## Related Pages

- [Module System](module-system.md)
- [Approvals Module](approvals.md)

## Approval-bound invitation responses

`calendar_respond` is opt-in (`response_enabled = true`) and requires the
explicit `response` group, an enabled owning approval gate and the captured shared
executor. Only the Messenger and Relationship source configurations install
this capability. Messenger selects only `groups = ["response"]`; Relationship
selects `groups = ["core", "response"]` and retains normal Calendar startup.
Omitted or empty groups retain the full tool surface. An explicit group list
with responses enabled must include `response`; `core` alone does not select it.

Response-only startup resolves the configured account and canonical DB-backed
credentials and constructs the lazy provider. It does not discover or create
calendars, restore or persist calendar targets, clean source ledgers, recover or
drain force-sync commands, or start sync/internal projection pollers. Response
admission still requires the existing eligible projected source and verified
credential account; missing projection state never triggers discovery or
backfill. Successful approved responses retain their existing projection updates.
Both owners keep the direct historical `calendar_response_fence_status` read,
including when response execution is disabled. An invitation owned by a different
daemon is not rerouted to borrow it. Public arguments are the projection occurrence `entry_id`, an
accepted/declined/tentative choice, a UUID `request_id` and `send_updates`
(default `none`; `all` and `externalOnly` are explicit notification choices).

The actual registered pre-gate preparer resolves the owning pool, source,
credential account, live calendar access role, explicit self participant and
provider occurrence/ETag. It atomically parks the immutable command with its
pending action in the existing owning tables. A caller cannot supply private
bindings or select an account, ETag, actor, recipient, approval or bypass.
Standing rules and owner-recipient exemptions do not execute this operation.

Authenticated `POST /api/calendar/workspace/respond` composes that exact command
with the existing verified decision/audit and owning dispatch. The executor
binds the original arguments to its own task and a verified human decision.
Token readiness precedes a separately committed one-attempt fence. The dedicated
Google participant-only PATCH sets `attendeesOmitted=true`, sends only the
verified self response, and includes `If-Match`; it never uses the generic
401/429/503 write retry path. Existing operations retain their retry behavior.

Cancellation, restart or an unattributable provider result retains uncertainty.
Neither a fresh request key, provider readback, source-row replacement nor
ordinary approval retention clears the physical-target fence. The existing
action-log record is retained; any future action-log retention must preserve an
unresolved fence. An attributable provider response is committed before
projection, so projection failure remains applied-with-projection-unavailable.

Physical-target admission spans the fixed historical response owners Messenger
and Relationship. Each retains its own command and approval. While holding the
existing target advisory transaction lock, the claimant checks its own log and
calls the peer's content-blind `calendar_response_fence_status` through
Switchboard. The read tool stays registered when response execution is disabled.
It returns only a protocol-bound clear/unresolved/unavailable verdict. A fresh
random advisory nonce plus the claimant backend PID lets the peer verify both
locks in its own database through ordinary-role `pg_locks`; a different database,
old protocol, incomplete roster, missing peer or malformed unresolved evidence
cannot authorize egress. No cross-schema SQL or new shared writable table is used.

Coordination uses a separate ordinary-role pool of two connections per daemon,
one outgoing claim at a time and a ten-second coordination deadline. A peer
probe only reads its own log and never calls another peer. The transaction uses
READ COMMITTED, and the marker commits before lock release and provider I/O.
Normal approval executor row locks remain unchanged. Failed coordination leaves
the durable command phase intact; retry rechecks that phase, including an
ambiguous commit, rather than resetting it. Status queries return bounded EXISTS
results, not historical payloads. A new response owner requires extending the
historical census on every existing owner before enabling writes.

Deployment must disable new response execution and drain both existing writers
before activating this protocol on both daemons. Confirm ordinary-role lock
visibility and both peer tools before re-enabling responses; a partial rollout
cannot establish the cross-owner invariant while an old writer remains active.
If rollout fails, keep responses disabled and preserve the owning logs. Rolling
back to active old writers would restore the bypass. No migration or additional
database grants are required. Future history retention must preserve all
unresolved markers and their historical owners.

The mounted controls use the same typed handler for contextual, keyboard and
palette actions. Receipt state survives inbox-row removal; outcome refresh
reuses the original key and never optimistically labels an invitation accepted.
The dashboard offers no Undo for an invitation answer: the `/undo/{action_id}`
route was removed with the operator-view cut (bu-q11586.7), so a receipt reports
the outcome only. The module's server-owned inverse reservation
(`reserve_response_inverse`) and the stored-inverse receipt read below are
unchanged.

Response review links use the existing approval dossier with the distinct
`review_source=calendar:<owning-butler>` read selector. The server checks the
complete configured approvals-source census and the exact command/pending
private binding before selecting that pool. Missing, duplicate, degraded or
changed bindings withhold review; the Messenger notification-review selector
retains its separate admission. Rejected/expired approvals remain terminal on
registered replay and cannot reappear as a new pending decision.

### Response receipt recovery

Invitation controls use the physical schema that owns the displayed entry, not
another schema selected for logical source health. A freshest copy in a butler
without response capability remains visible without response controls; the UI
does not substitute an older supported copy. A matching writable response owner
retains its controls.

`GET /api/calendar/workspace/responses/{command_id}?source_butler=<owner>` reads
the existing durable response receipt. `inverse=true` follows the original
command's stored inverse claim and verifies the inverse's reciprocal command
binding. Both reads repeat complete approval-owner admission and do not dispatch,
approve, reserve, or call a provider. The mounted receipt keeps this identity when
an inbox row disappears or the undo HTTP reply is lost. A pending inverse remains
pending until the existing approval executor completes it; its owner-qualified
approval dossier is the execution recovery door. An unavailable read retains the
last known receipt and does not replay the original response.

### Party-reaching mutations

Creating an invitation or changing an event with non-owner or unresolved
attendees requires owner approval. Every attendee must pass the existing
ambiguity-safe identity resolver; one owner address cannot hide another guest.
The module checks inherited attendees before updates and notifying deletions.
For Google deletion, explicit `send_updates="none"` suppresses notifications;
`None` omits the provider flag, so its audience is conservatively gated.
See [Google's deletion contract](https://developers.google.com/workspace/calendar/api/v3/reference/events/delete).

Without a wired approvals producer, a party-reaching call returns
`approval_unavailable` before provider mutation. Existing permission, conflict,
series-impact and request-id replay checks still apply. Only the executor's
exact stored call can pass the new party boundary. Configured standing-rule
authority retains the existing generic approvals gate and safety-argument rules.

Dashboard guest creates remain on the selected calendar owner's credentials and
calendar. Every configured calendar owner has approvals capability; no unrelated
tool gates or rules are added. The authenticated owner submission approves only
the pending call whose digest the module returned, and the locked owning
approval checks that exact call again before dispatch. This self-submission
contributes no autonomy promotion history. Approved-but-undispatched remains
truthful rather than claiming an event was created.

The original bu-fg499t dashboard update/delete/undo wording refers to retired
surfaces: owner decision `bu-kf3n4i=A`, current dashboard-api requirement and
retirement commit `c064141c31f6b715911ede7e09cbe64a907b7c5d` (PR4901) retain
create-only dashboard mutation. Update/delete remain HTTP422 and undo remains
absent; the corresponding MCP mutation gates are covered instead.

Party approval receipts bind the complete stored call, owning butler, currently
verified Google account and concrete calendar. A retry with the same request ID
reuses its pending receipt only when these still match; changed invitations or
default destinations refuse. Rejected, expired and executed decisions are never
reactivated. This checks current module/account binding; it does not add a
cross-restart credential-generation fence or an atomic provider ACL/write CAS.

Approved party execution resolves its unique durable projection receipt by the
executor's action ID, including when the caller omitted `request_id`. The
receipt binds the fetched effective attendee set as well as the current owning
provider/account/calendar; any drift, missing or ambiguous receipt refuses
before mutation, including before an owner-only shortcut. Inherited
`attendees=None` remains unchanged in the stored call. Existing-event approved
non-owner mutations also require the fetched event version. Google update,
delete and recurrence writes carry that same snapshot ETag as `If-Match`;
concurrent changes return HTTP412 without silently refetching and retrying the
approved effect. A missing version refuses before effect. This protects that
event resource, not external calendar ACL changes or a multi-write transaction.
Owner-only legacy overlap/series approvals retain their original authority;
a generic overlap approval never authorizes a non-owner audience without the
owning party receipt.

## Event zone beside the display zone

Each workspace entry carries `source_timezone`, the IANA zone the event was authored in, beside
`timezone`, the zone its `start_at` and `end_at` are converted to. It is set only for a provider event whose payload carried a `timeZone`
(`source_zone_from_payload`); internal and scheduler rows and zone-less provider events are `null`
(unknown, never inferred, never a write-time default). The grid block, agenda row and detail panel show the event's own
start time and place ("09:00 London") when that zone differs from the display zone at that instant.

## Owner RSVP policies

The owner writes standing invitation judgment once, as policies (bu-5ii4gj.9 S1 and S2; the docket
that parks prepared answers follows in later slices). A policy is an ordered list of closed typed
predicates plus a verdict and a `send_updates` choice: organizer verdict, organizer role, overlap
with a focus or out-of-office block, conflict with an accepted event, outside declared hours,
recurring, attendee count, lead time. An event title or description is never an input.

- **Owner-only writes.** `/api/calendar/rsvp-policies` (list, create, patch, revoke) calls the
  definer `public.calendar_rsvp_policy_dashboard`, which rechecks the owner's cookie session and CSRF
  token at commit. No MCP tool reads or writes a policy and no butler role holds a grant on the
  table; a policy is revoked, never deleted, and every edit raises its `version`.
- **Deterministic evaluation.** `butlers.core.temporal.rsvp_policy.evaluate_policies` is a pure
  function of verified facts: the first non-revoked match by position wins, matches that disagree on
  verdict or `send_updates` prepare nothing and are all named, and an unknown fact never matches.
- **Prepares, never sends.** A policy can only prepare an answer for the owner to approve; no
  standing rule auto-applies `calendar_respond`.

### The invitation docket job

`butlers.jobs.calendar_rsvp_docket` (bu-5ii4gj.9 S3) turns policies into prepared answers. It is
deterministic, model-free and always on: the dashboard starts it with no feature flag.

- **Where.** A loop in the dashboard process, because focus blocks and accepted events live in
  other butlers' schemas. It belongs to Relationship, the butler whose calendar module holds the
  response fence: it reads policies through Relationship's pool (the one role with SELECT, core_389),
  parks each card by calling Relationship's gated `calendar_respond`, refuses to run unless
  Relationship is a configured response owner, and prepares nothing for another butler's entry.
- **Single flight.** Each tick holds a transaction advisory lock on Relationship's pool, so a second
  replica or a restart overlap does nothing. A park that fails or times out is counted `unprepared`.
- **One card per answer.** The request id is a digest of event, occurrence, etag, policy id and
  version, verdict and `send_updates`, so a rerun parks nothing new. The dossier names the policy,
  its version and each matched fact, never event text.
- **Superseded cards.** Each run re-evaluates every open docket card and rejects the ones no longer
  current through the approvals system reject, with a closed reason (`stale_event`,
  `policy_changed`, `policy_revoked`, `policy_no_longer_matches`) and the receipt kept.
- **Dashboard batch.** `GET /api/calendar/rsvp-docket` lists every parked docket answer with its exact
  call (event, verdict, `send_updates`), the policy id and version, the matched facts and each
  policy's agreement counts, beside how many invitations could not be evaluated (an empty docket with
  a non-zero count is not clean). `POST /api/calendar/rsvp-docket/submit` takes the ticked cards,
  re-runs the same evaluator over a fresh read, and approves each card individually through the
  existing approve path, bound to the stored call and the digest shown. A card whose event etag or
  policy version changed, that no longer matches, that cannot be re-checked, or that is no longer
  pending is refused and named; the rest are applied. Unticked cards stay pending. Owner cookie
  session only, never an API key. Each card reports its own `status`, `dispatched` and
  `execution_failure`, so a card approved but not sent never reads as done. An unexpected failure
  or a dispatch past the per-card timeout (75s) stops the batch: that card is `outcome_unknown`, the
  rest `not_attempted`, and the cards already committed are returned. A batch also starts no card
  it could not finish within 255s, so the response lands under the browser's header limit.
  The list also names invitations whose policies disagree (`disagreed`). The calendar workspace
  shows all of this in the **Docket** panel (S7): nothing is ticked by default, a changed card cannot
  be ticked and says why, the unprepared count stays visible on an empty docket, and every control
  is keyboard-operable.
- **Agreement ledger.** Each run records, once per card, what the owner did with a prepared answer
  (`approved_as_prepared`, `owner_rejected`, or, when the owner answered the invitation themself and
  that made the card stale, `answered_same` / `answered_elsewhere`) in `public.calendar_rsvp_ledger`
  (core_390). System rejections and expiry record nothing. It is informational and is never read to
  widen autonomy.
- **Outages.** A read that failed prepares and rejects nothing, an unreadable fact never matches,
  and each card that could not be parked is counted `unprepared`, so an outage is never a clean
  docket. Policies that disagree prepare nothing and are named in the run summary.

## Asked for your time (time asks)

When someone asks for the owner's time, the owner picks the person on the calendar page and the
butler finds three spread slots, holds them privately and renders the reply from a template
(bu-5ii4gj.8 S1). It never sends and never books; the owner copies the text and pastes it.

- **Ledger.** `calendar_time_asks`, `calendar_time_ask_slots` and the append-only
  `calendar_time_ask_events` (`core_391`, one set per butler schema). Counterparty is a
  `public.entities` id; an ask states a closed set (`draft`, `offered`, `withdrawn`, ...).
- **Slots.** `offer_slots` in `calendar/conflicts.py` picks `k` (default 3) slots from free/busy,
  spread over distinct days where it can, after a minimum notice (18h default).
- **Holds.** Tentative events on the Butlers subcalendar only, idempotent three ways
  (nothing is passed to Google as an event id): placement is serialized per ask by an advisory lock
  (a second concurrent offer is refused `in_progress`); before creating, the calendar is searched for
  an event with the slot key `butlers_time_ask_slot=<ask>:<revision>:<n>` and a match is adopted; and an
  applied record under the module's mutation idempotency key in `calendar_action_log` is reused. A
  create that times out or answers 5xx leaves the slot `unknown`, not `failed`, so the retry adopts the
  event the provider may have made; a failed lookup creates nothing. Private metadata and a 72h
  lifetime. A draft expires 72h after creation and stops counting toward the open cap. The title reads
  `Held · <name> (n/<offered count>)`. A hold counts as
  busy to free/busy but is excluded from radar and day load. A partial placement leaves the ask a
  `draft`; a retry re-reads free/busy first and answers 409 with new slots when an unplaced slot is
  no longer free, else places only the missing holds. Nothing is offered until all are held, and an
  offer with no slot is refused as `no_slots`.
- **Tools.** `calendar_time_ask_preview`, `calendar_time_ask_offer` and `calendar_time_ask_withdraw`
  (owner authority). The offer binds the slot-set digest and ask version the owner was shown; a
  changed calendar answers `stale` with the new slots and holds nothing.
- **Caps and refusals.** Calendar config `time_asks` (`hold_hours`, `open_cap` 6, `hold_cap` 18,
  `min_notice_hours`). A `no_contact` or deceased counterparty, an unresolved one, or a cap is
  refused with a typed reason.
- **Routes.** `GET/POST /api/calendar/workspace/time-asks`, `POST .../{id}/offer` (delivery
  `copy` only) and `POST .../{id}/withdraw`; owner session only. A failed read answers
  `available=false`, shown as "Asks unavailable", never as "nothing waiting".
- **Page.** A strip beside the day verdict lists open asks (held count, expiry countdown), and the
  week/day grid draws held slots hatched as "Held for <name> n/3". `o` opens the composer.

### The time-ask sweep

`butlers.jobs.calendar_time_asks` (bu-5ii4gj.8 S2) runs in the dashboard API every 10 minutes and
calls the owner-authority tool `calendar_time_ask_sweep` on the butler that owns the ledger,
because deleting a hold needs that butler's provider. No model, no message.

- **Expiry and release.** An ask past `hold_expires_at` becomes `expired` A draft expires 72h after it was created (`hold_hours`), and a draft past that no longer
  counts toward the open cap. Every placed hold of an
  ask that is `declined`, `withdrawn`, `booked`, `booked_elsewhere` or `expired` is deleted. A delete
  the provider refuses leaves the slot `placed` ("release pending") and is retried next pass; a
  404/410 counts as gone.
- **Lost slots.** A slot is `lost(now_busy)` when another owner event now overlaps it; its hold is
  deleted first, and a hold that cannot be deleted is not marked lost, so none is left behind.
  `owner_deleted` and `owner_moved` are concluded only when the hold's calendar synced after the hold
  was placed and within the staleness grace; a stale or partial sync concludes nothing.
- **Orphaned holds.** A crash between the provider create and the ledger write can leave an event
  the ledger does not record. The pass lists the Butlers calendar from one day back to 31 days ahead
  (week-sized requests) and deletes any event carrying the `butlers_time_ask` property that no
  `placed` slot, no slot `lost` as `owner_moved` and no slot of an open ask records, once it is older than `time_asks.orphan_grace_minutes` (default 15) by the
  provider's created time. A failed listing, or a page that may be truncated, deletes nothing and
  marks the pass incomplete; a refused delete is retried next pass.
- **Booked elsewhere.** A projected event in the ask's window that lists the counterparty's email
  (`public.entity_info`, type `email`) closes the ask as `booked_elsewhere`.
- **Owner condition.** When every slot of an offered ask is lost the job raises one
  `calendar:time_ask_stale` condition for it (ids only) and resolves it on the next complete tick
  that finds the ask changed. A pass that did not complete (`complete=false`), an unreachable butler
  or a failed reconcile reconciles nothing and marks the tick incomplete.
