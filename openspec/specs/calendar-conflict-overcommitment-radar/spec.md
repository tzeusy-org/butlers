# calendar-conflict-overcommitment-radar Specification

## Purpose

The conflict and overcommitment radar scans the forward calendar window at read
time to detect scheduling problems — overlapping events, back-to-back density,
and overloaded days — and surfaces them in the calendar workspace as a radar
banner and amber-edged grid entries. The scan is a pure read: it runs off the
projected `calendar_event_instances` store, makes no provider API call and no LLM
call at request time, and fails open (degraded mode is silent). Detected issues
carry any `pending` fix proposals from the shared `calendar_event_proposals`
store so the UI can offer one-tap fixes, rendering an empty/informational state
until a proposal producer runs.

## Requirements

### Requirement: Forward-Window Conflict Scan Endpoint

The capability SHALL expose `GET /api/calendar/workspace/conflicts` that
accepts `start`, `end`, optional `timezone`, and optional `butler_name`
parameters and returns a `ConflictScanResponse`. The endpoint MUST be
deterministic and read-only — it queries the synced `calendar_events` /
`calendar_event_instances` tables using the existing `GIST(tstzrange)` index
and SHALL make no provider API call and no LLM call at request time.

The endpoint MUST reject windows where `end <= start` or `end - start > 90 days`
with HTTP 400. It MUST be fail-open: any DB query failure SHALL return HTTP 200
with `issues: []` and `issues_available: false`; HTTP 500 MUST NOT be returned.

Before detection runs, the endpoint MUST collapse cross-source duplicate rows
with the SAME dedup pass the workspace grid read applies (persisted match
strategy, keep-separate pins honored). Provenance-based candidate exclusion
MUST be governed exclusively by the Provenance-Aware Conflict Candidate
Filter; title prefixes, source names, and calendar lanes MUST NOT infer
authorship or exclude a timed row. A dedup-store read failure degrades to the
default strategy with no overrides (fail-open) rather than failing the scan.

#### Scenario: Overlap detected in window

- **WHEN** two confirmed or tentative events in the window share overlapping
  time ranges (`tstzrange(a.starts_at, a.ends_at, '[)') &&
  tstzrange(b.starts_at, b.ends_at, '[)')`) and belong to active sources
- **THEN** the endpoint returns a `ConflictIssue` with:
  - `kind: "overlap"`
  - `date`: the calendar date (in the display timezone) of the earlier event
  - `summary`: a human-readable one-liner (e.g. "Design review and 1:1 overlap by 30 min")
  - `severity: "warning"`
  - `events`: the two overlapping `ConflictEventRef` objects
  - `proposal_ids`: UUIDs of any `pending` proposals in `calendar_event_proposals`
    whose `source_event_id` matches the canonical overlap-pair id (deterministic
    UUID5 of the sorted pair of the two entries' provider identities, so it does not
    rotate when a resync makes another butler schema's copy survive the dedup) or,
    for proposals stored before that keying, the legacy UUID5 of the sorted
    `entry_id` pair
- **AND** `issues_available: true`

#### Scenario: Back-to-back density detected

- **WHEN** two consecutive non-cancelled events in the same calendar day are
  separated by fewer than `back_to_back_gap_minutes` (default 15) minutes
- **THEN** a `ConflictIssue` of `kind: "back_to_back"` is returned covering the
  cluster of consecutive events with no adequate gap
- **AND** `severity: "info"` when exactly two events are adjacent; `"warning"` when
  three or more form an unbroken chain

#### Scenario: Overloaded day detected

- **WHEN** the total confirmed/tentative meeting time on a calendar day exceeds
  `overloaded_day_hours` (default 6.0 hours)
- **THEN** a `ConflictIssue` of `kind: "overloaded_day"` is returned with
  `severity: "warning"` and the total meeting-hours in `summary`

#### Scenario: No issues in window

- **WHEN** no overlaps, back-to-back chains, or overloaded days exist in the window
- **THEN** HTTP 200 with `issues: []` and `issues_available: true`

#### Scenario: DB unreachable (degraded mode)

- **WHEN** the entire events fan-out fails during the scan (no schema responded)
- **THEN** HTTP 200 with `issues: []` and `issues_available: false`
- **AND** no HTTP 500 is returned

#### Scenario: Partial fan-out failure (degraded mode)

- **WHEN** at least one targeted butler schema's events fan-out query fails but
  one or more other schemas respond successfully
- **THEN** HTTP 200 with `issues_available: false`
- **AND** `issues` reflects only the conflicts detectable among the schemas that
  DID respond (it MAY be non-empty)
- **BECAUSE** the failed schema's events were silently dropped, so a real overlap
  could be hidden — the scan MUST NOT report a fabricated "all clear". A
  non-empty `issues` list with `issues_available: false` therefore means "these
  are real, but the set is incomplete", and the FE hides the banner (silent
  degraded mode) exactly as for a total failure.

#### Scenario: Cross-source duplicate cluster does not produce phantom overlaps

- **GIVEN** the same real-world provider event is synced into the workspace as
  N rows sharing one `origin_ref` — cross-butler-schema copies of one Google
  Calendar event
- **WHEN** `GET /api/calendar/workspace/conflicts` scans the window
- **THEN** the scan collapses the cluster with the same cross-source dedup
  pass the workspace grid read applies (persisted match strategy and
  keep-separate pins honored) BEFORE running overlap/back-to-back/overloaded-
  day detection
- **AND** the collapsed cluster yields ZERO `overlap` issues and no
  duplicate-hour double-counting in any `overloaded_day` issue
- **BECAUSE** scanning the raw, un-collapsed fan-out pairs every member of an
  N-row cluster combinatorially, fabricating N-choose-2 phantom overlaps for
  a slot the grid renders as a single entry — the radar's word must match
  exactly what the owner can see and act on

#### Scenario: Time-drifted re-sync of one event collapses to the fresher row

- **GIVEN** two workspace rows share one non-recurring `origin_ref` but sit at
  different start instants — a time-drifted re-sync of the same provider event
  (e.g. one window 8h off the corrected one)
- **WHEN** the workspace grid read or the conflict scan collapses the window
- **THEN** the `origin_ref` dedup pass keys on `origin_ref` ALONE (not
  `(origin_ref, start)`) so the two rows collapse to a single entry
- **AND** the surviving row is the most-recently-synced copy (highest
  `instance_updated_at`), with keyset order breaking ties deterministically
- **AND** a recurring event's occurrences (many rows legitimately sharing one
  `origin_ref` at different starts) and rows with no `origin_ref` are NOT
  collapsed by this pass — they retain the `(origin_ref, start)` key
- **BECAUSE** a re-sync that drifts an event's time leaves a stale prior copy in
  the ledger; keying identity on `origin_ref` alone lets the read converge to
  the copy that reflects the provider's current truth instead of rendering the
  same event twice

#### Scenario: Butler-authored shadow copy excluded from overlap pairing

- **GIVEN** a butler-authored event whose title carries the
  `BUTLER: ` prefix and whose stripped title case-insensitively matches
  another (non-butler-titled) row in the same window — a butler-projected
  copy of the owner's own event, not caught by the dedup pass above because
  its title and `origin_ref` genuinely differ from the row it shadows
- **WHEN** the conflict scan builds its candidate set
- **THEN** the butler-titled row is excluded from overlap/back-to-back/
  overloaded-day pairing
- **AND** a genuine overlap between two DIFFERENT butler-authored events
  (neither shadows a same-titled non-butler row) is still detected normally

### Requirement: ConflictScanResponse Model

The response envelope MUST conform to the following schema, with all fields
present. `issues_available` SHALL be `false` in degraded mode — which includes
BOTH a total fan-out failure AND a partial per-schema failure (any targeted
schema erroring). `issues` SHALL be an empty list when no problems exist in a
healthy scan, MAY be non-empty on a partial degraded scan (the conflicts found
among the responding schemas), and is empty on a total failure.

```
ConflictScanResponse {
  issues: ConflictIssue[]        # detected issues; empty on total-fail, may be partial+incomplete on partial-fail
  scan_window: { start, end }    # the requested window (ISO-8601)
  issues_available: bool         # false on degraded; FE hides banner when false
}

ConflictIssue {
  kind: "overlap" | "back_to_back" | "overloaded_day" | "outside_declared_hours"
  date: str                      # YYYY-MM-DD in display timezone
  summary: str                   # human-readable one-liner
  severity: "info" | "warning"
  events: ConflictEventRef[]     # events contributing to the issue
  proposal_ids: str[]            # UUIDs of pending fix proposals (empty list when none)
  reasons: str[]                 # outside_declared_hours only (see Events Outside the Owner's Declared Hours Are Flagged); empty for every other kind
}

ConflictEventRef {
  entry_id: str                  # workspace entry id
  title: str
  start_at: str                  # ISO-8601 with timezone offset
  end_at: str
  timezone: str
  status: str                    # "confirmed" | "tentative"
}
```

`proposal_ids` MUST reference only `pending` rows in `calendar_event_proposals`;
accepted or dismissed proposals MUST NOT appear in this list.

#### Scenario: Response includes proposal_ids for pending proposals

- **GIVEN** a `pending` row in `calendar_event_proposals` whose `source_event_id`
  equals the canonical overlap-pair id for two events in the window
- **WHEN** `GET /api/calendar/workspace/conflicts` is called for a window
  containing those events
- **THEN** the matching `ConflictIssue` includes that proposal's UUID in `proposal_ids`
- **AND** the proposal UUID is NOT included if its status is `accepted` or `dismissed`

#### Scenario: Proposal stays attached when a resync rotates the surviving copy

- **GIVEN** a `pending` proposal stored under an overlap's canonical pair id
- **WHEN** a resync makes another butler schema's copy of one event survive the dedup,
  changing that event's `entry_id`
- **THEN** the overlap issue still includes that proposal's UUID in `proposal_ids`

### Requirement: FE Radar Banner

The week/day view SHALL fetch `GET /api/calendar/workspace/conflicts` for the
visible window and MUST render a radar banner above the calendar grid when
`issues_available: true` and `issues` is non-empty.

The banner MUST:
- Show a condensed one-liner summarising issues by day (e.g.
  "Tue has 2 overlaps · Wed has 8.5h of meetings").
- Expand to per-issue cards on click; each card shows contributing event titles
  and, when `proposal_ids` is non-empty, a fix action backed by the existing
  proposals accept/dismiss surface.
- Include a dismiss control that hides the banner for the current browser session
  (client-side only; not persisted server-side; reappears on next page load).
- Not render at all when `issues_available: false`; degraded mode SHALL be silent.

#### Scenario: Banner rendered with overlap issue

- **GIVEN** the visible week contains a Tuesday with two overlapping events
- **WHEN** the FE fetches `GET /api/calendar/workspace/conflicts?start=...&end=...`
  and the response contains an `overlap` issue dated Tuesday
- **THEN** a radar banner appears above the grid: "Tue has 2 overlaps"
- **AND** expanding the banner shows the two event titles

#### Scenario: Fix card with proposal

- **GIVEN** the overlap issue has a non-empty `proposal_ids` list
- **WHEN** the fix card is expanded
- **THEN** it shows a "Fix" action backed by `POST /proposals/{id}/accept` and
  `POST /proposals/{id}/dismiss` (the existing proposals surface)

#### Scenario: Fix card without proposal (LLM session not yet run)

- **GIVEN** `proposal_ids` is empty for an issue (session not yet run)
- **WHEN** the fix card is shown
- **THEN** the card is informational only (issue and events shown, no action button)

#### Scenario: No banner in degraded mode

- **WHEN** the conflicts endpoint returns `issues_available: false`
- **THEN** no radar banner is rendered (silent degraded mode)

### Requirement: Amber Edge on Overlapping Grid Entries

The FE MUST render each grid event block whose `entry_id` appears in any
`overlap` issue's `events` list with a thin amber left border. The implementation
SHALL derive the amber-edge entry set client-side from the conflicts response,
keyed by `entry_id`, and MUST NOT add a new field to `UnifiedCalendarEntry` for
this signal. The workspace read path and the `UnifiedCalendarEntry` model MUST
NOT be changed for this feature.

#### Scenario: Amber edge on overlapping event block

- **GIVEN** a grid event block whose `entry_id` appears in a conflict issue's
  `events` list
- **WHEN** the conflicts response is available to the FE
- **THEN** the grid block receives a CSS class (`conflict-edge` or equivalent)
  rendering a thin amber left border
- **AND** non-conflicting event blocks are unaffected

#### Scenario: No amber edge when conflicts unavailable

- **WHEN** the conflicts endpoint returns `issues_available: false`
- **THEN** no event blocks receive the amber-edge style

### Requirement: Provenance-Aware Conflict Candidate Filter

The conflict radar SHALL continue to render all projected workspace rows, but
before overlap, back-to-back, or overloaded-day detection it SHALL exclude an
event with explicit `metadata.butler_generated=true`. It SHALL also exclude an
all-day event and a legacy locally-midnight-aligned event spanning at least 24
hours in its valid stored IANA timezone. The filter SHALL run before all three
detectors so an excluded row cannot pair, extend a density chain, or contribute
meeting hours.

The filter SHALL use only the explicit metadata marker for generated-event
exclusion. A comparable timed human event without that marker SHALL preserve
the existing radar behavior. Malformed metadata SHALL be treated as no explicit
marker; an invalid or missing timezone SHALL make only the legacy-midnight
inference unavailable. These malformed inputs SHALL not raise and SHALL not
hide a timed event solely through a failed parse.

#### Scenario: Generated row remains visible but produces no radar issue

- **WHEN** a butler-generated projection row overlaps or adjoins a human event
- **THEN** the workspace projection still returns the generated row
- **AND** the radar reports no overlap or back-to-back issue from that pair
- **AND** the generated row contributes no hours to an overloaded-day issue

#### Scenario: Equivalent human rows retain detector behavior

- **WHEN** two timed human projection rows have the same timing as excluded
  generated rows but lack `metadata.butler_generated=true`
- **THEN** overlap, back-to-back, and overloaded-day detection retain their
  existing behavior

#### Scenario: Unmarked BUTLER-prefixed provider event retains detector behavior

- **WHEN** a timed provider projection row has a title beginning `BUTLER:` but
  default or unmarked metadata, and it overlaps, adjoins, or contributes meeting
  hours alongside another timed human row
- **THEN** it remains a radar candidate and overlap, back-to-back, and
  overloaded-day detection retain their existing behavior
- **AND** title, source, and lane do not substitute for explicit generated
  metadata

#### Scenario: Legacy midnight row is excluded from every detector

- **WHEN** a legacy row has `all_day=false`, lasts at least 24 hours, and has
  local-midnight boundaries in its valid IANA timezone
- **THEN** it does not participate in overlap, back-to-back, or overloaded-day
  detection

#### Scenario: Malformed provenance does not hide a timed event

- **WHEN** an otherwise valid timed row has malformed metadata or an invalid
  timezone
- **THEN** the radar does not raise
- **AND** malformed metadata alone does not exclude it as generated
- **AND** an invalid timezone alone does not exclude it as a legacy all-day row

### Requirement: RSVP- and Transparency-Honest Conflict Candidate Filter

Before overlap, back-to-back, or overloaded-day detection the radar SHALL also
exclude an event the owner will not attend as busy time: an event whose `self`
attendee in `metadata.attendees` has response status `declined`, and an event
with `metadata.transparency="transparent"` (Google free). The owner's RSVP is
read from the `self` attendee only, accepting both the projected
`response_status` and the raw `responseStatus` spelling. A guest declining, a
`tentative` or `needsAction` owner response, `transparency="opaque"`, or absent
or malformed fields SHALL NOT exclude the event. The workspace projection SHALL
continue to return excluded rows; only analysis skips them.

The provider sync SHALL persist the event's Google `transparency`
(`opaque`/`transparent`) into projected `metadata.transparency`. The radar and
the relationship `interaction_sync` job SHALL share one helper
(`butlers.core.temporal.calendar_provenance`) for the owner-attendance rule.

#### Scenario: Declined event is neither a conflict nor day load

- **WHEN** an event the owner declined overlaps a confirmed event
- **THEN** no overlap or back-to-back issue is reported
- **AND** its hours do not contribute to an overloaded-day issue

#### Scenario: Free event does not count

- **WHEN** an event with `transparency="transparent"` overlaps a confirmed event
- **THEN** the radar reports no issue for the pair

#### Scenario: Only the owner's decline excludes

- **WHEN** a guest declined but the owner's response is `accepted` or `tentative`
- **THEN** the event remains a radar candidate

### Requirement: Declared Status Events Add No Day Load

A typed Google status event (`event_type` `outOfOffice` or `workingLocation`,
core_341) SHALL remain a radar candidate under the existing provenance and
RSVP/transparency filters. When opaque, it SHALL still take part in overlap and
back-to-back detection. It SHALL add zero hours to the overloaded-day sum. The
shared detector input carries `counts_toward_day_load`, which defaults to true
and is false only for these two types. Only the overloaded-day calculation
reads it. Ordinary, focus and unknown future event types SHALL count as before.
Thresholds, workspace visibility and the API response shape SHALL NOT change,
and no type SHALL be inferred from a title (bu-s11n0s.4 AC D, design E7).

ID: REQ-calendar-conflict-overcommitment-radar-001
Source: bu-s11n0s.4 AC D (declared status events), design E7; core_341 event_type
Scope: v1-mandatory

#### Scenario: Opaque out-of-office still conflicts but adds no day load

- **WHEN** an opaque out-of-office block overlaps a meeting and ends just before
  another meeting
- **THEN** the radar reports the overlap and the back-to-back chain
- **AND** the block's hours do not contribute to an overloaded-day issue

#### Scenario: Ordinary and unknown types still count toward day load

- **WHEN** a default or unknown-type event pushes the day's meeting time over
  the budget
- **THEN** the radar reports an overloaded-day issue

#### Scenario: Transparent working location is ignored

- **WHEN** a working-location event is marked free (`transparency="transparent"`)
- **THEN** it produces no radar issue

### Requirement: Quarantined Invitation Candidate Filter

Before overlap, back-to-back or overloaded-day detection the radar SHALL exclude a quarantined
invitation as defined by REQ-module-calendar-041, in addition to its existing source, provenance,
RSVP and transparency filters. The workspace projection SHALL continue to return the excluded
rows; only analysis skips them.

ID: REQ-calendar-conflict-overcommitment-radar-004
Source: bu-5ii4gj.6 (run 26 move 6), slice S2
Scope: v1-mandatory

#### Scenario: Calendar spam never counts as load

- **WHEN** a needsAction invitation from a `blocked` organizer overlaps an accepted event
- **THEN** no overlap issue is reported and its hours do not contribute to an overloaded-day issue

### Requirement: Events Outside the Owner's Declared Hours Are Flagged

ID: REQ-calendar-conflict-overcommitment-radar-007
Source: bu-5ii4gj.9 (declared-hours guard)
Scope: v1-mandatory

The radar SHALL report an `outside_declared_hours` issue for a timed event whose start, end or day
breaks the owner's declared scheduling preferences (earliest and latest meeting time, meeting days,
no-meeting blocks), judged in the preferences' own timezone by the same check and the same zone resolution the slot ranking uses (a stored `UTC` default reads as unset and takes the owner's general zone). An `info` issue SHALL NOT appear in a day's headline.
Each issue SHALL cover one meeting (a repeating series is one meeting, flagged once on its earliest occurrence in the window, and keyed on the series) and carry `reasons` naming the first limit broken, in the order
`off_day`, `before_earliest`, `after_latest`, `no_meeting_block`. Only an event the declared hours
apply to SHALL be judged: one the owner attends (accepted, tentative or not yet answered), opaque,
timed, not generated by a butler and not a declared status (`outOfOffice`, `workingLocation`,
`focusTime`). A declined, free, all-day or declared-status event SHALL NOT be flagged, and a
quarantined invitation SHALL have no flag and no entry. The severity SHALL be `warning` when the
owner has not answered the event or it repeats, and `info` otherwise. No title or description SHALL
be read. With no declared hours, or none that constrain, no issue SHALL be reported.

When the declared hours cannot be read the radar SHALL report no `outside_declared_hours` issue and
SHALL mark the scan's hours as unavailable; a producer that resolves conditions on a clean scan
SHALL NOT read the missing issues as "all within hours" and SHALL skip that tick.

The invitations inbox SHALL carry the issue on its entry like any other radar issue, and the
overcommitment producer SHALL qualify a `warning` `outside_declared_hours` issue as a title-free
condition keyed on the event's provider identity and the reason. The flag only informs: it SHALL NOT
answer, move or decline anything.

#### Scenario: An unanswered invitation before the earliest meeting time

- **WHEN** a not yet answered invitation from a trusted organizer starts before the declared earliest time
- **THEN** the radar SHALL report a warning `outside_declared_hours` issue with the reason `before_earliest`
- **AND** the invitations inbox SHALL show the flag on that entry

#### Scenario: An accepted one-off outside the hours is information

- **WHEN** an accepted event that does not repeat ends after the declared latest time
- **THEN** the issue SHALL be `info` with the reason `after_latest`

#### Scenario: Events the hours do not govern are not flagged

- **WHEN** the event is declined, free, all-day, out of office or focus time
- **THEN** no `outside_declared_hours` issue SHALL be reported

#### Scenario: Hours judged in the owner's zone

- **WHEN** the declared hours carry a timezone and an event is inside them in that zone but outside them in UTC
- **THEN** no issue SHALL be reported

#### Scenario: Unreadable hours are not a clean bill

- **WHEN** the declared hours cannot be read
- **THEN** no issue SHALL be reported, the scan's hours SHALL be marked unavailable and the overcommitment producer SHALL skip that tick
