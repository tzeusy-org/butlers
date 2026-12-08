# dashboard-chronicles Specification

## Purpose

Defines the dashboard surface contract for the Chronicles page — the retrospective
lived-time reconstruction UI backed by Chronicler-owned API endpoints. The page
renders at `/chronicles` inside the standard dashboard shell and is distinct from
the operational `/timeline` route (live cross-butler ops stream). This spec was
promoted from the `add-dashboard-chronicles` OpenSpec change upon archive.

## Requirements

### Requirement: Chronicles Frontend Route

The dashboard SHALL expose a top-level route `/chronicles` rendered by
a page component at `frontend/src/pages/ChroniclesPage.tsx`. The route
SHALL render inside the standard dashboard shell (sidebar + header +
error boundary) and SHALL adopt the **editorial archetype** as defined
in `about/heart-and-soul/design-language.md` for its landing surface.
The landing SHALL be a date-navigable retrospective archive: the owner
SHALL be able to view any settled past day, not only the most recent one.

#### Scenario: Editorial archetype landing

- **WHEN** a user navigates to `/chronicles`
- **THEN** the dashboard shell SHALL render with the sidebar present
- **AND** the page content SHALL render the editorial archetype layout: a
  serif Voice column on the left (a date eyebrow carrying a prev/next day
  stepper, a stale-only briefing indicator, Display headline, Voice
  paragraph) and an index rail on the right (attention list, KPI strip,
  and a navigable recent-days index)
- **AND** the existing workspace components (Gantt, Map, Scrubber,
  Aggregations, Drawer) SHALL be reachable via a `<ChroniclesDrilldownPanel>`
  mounted below the editorial fold, disclosed on demand, and lazy-loaded on
  first interaction
- **AND** the route SHALL be wrapped in the dashboard's standard
  `ErrorBoundary`

#### Scenario: Operational timeline route preserved

- **WHEN** Chronicles is rendered
- **THEN** the existing `/timeline` route SHALL continue to render the
  unified operational stream of sessions, notifications, and errors
  unchanged
- **AND** Chronicles SHALL NOT mount any handler at `/timeline` or at
  any path under `/api/timeline`

### Requirement: Sidebar Placement and Discrimination

The sidebar nav config in `frontend/src/components/layout/nav-config.ts` SHALL place the Chronicles entry under the Dedicated Butlers section, not under Telemetry. Tooltips SHALL distinguish Chronicles from the operational timeline view.

#### Scenario: Dedicated Butlers section placement

- **WHEN** the sidebar is rendered
- **THEN** the Chronicles entry SHALL appear under the Dedicated
  Butlers section
- **AND** Chronicles SHALL NOT be placed under the Telemetry section
  alongside Timeline / Notifications / Issues / Audit Log

#### Scenario: Tooltip discrimination from /timeline

- **WHEN** a user hovers the `/chronicles` sidebar entry
- **THEN** the tooltip SHALL read "Retrospective lived-time
  reconstruction"
- **AND** the `/timeline` sidebar tooltip SHALL state that it is the
  live cross-butler operational stream

### Requirement: Page-Level Invariants

The Chronicles page SHALL keep frontend hooks, render components, and
backend briefing / attention / KPI handlers inside Chronicler's existing
ownership boundaries. These handlers SHALL NOT introduce LLM invocations
or cross-schema reads beyond what Chronicler already owns.

#### Scenario: No new LLM call paths

- **WHEN** the briefing, attention, KPI, or any page-driven endpoint is
  invoked
- **THEN** no LLM call SHALL be initiated by the request handler
- **AND** the only LLM-bearing user action permitted SHALL be an explicit
  click that re-invokes the existing scheduled `chronicler_day_close`
  Tier-2 entry point via `POST /api/chronicler/aggregate/day-close/refresh`
- **AND** the briefing endpoint SHALL source its `voice_paragraph` from
  `chronicler.tier2_cache` (fresh or stale) or from a deterministic
  templated fallback; it SHALL NOT call the LLM directly

#### Scenario: No cross-schema reads

- **WHEN** any backend handler that the page consumes executes SQL
- **THEN** the SQL SHALL reference only `chronicler.*` schema
  relations
- **AND** a guardrail test SHALL fail any change that introduces a
  non-`chronicler.` schema reference in a Chronicles-page handler

### Requirement: Editorial Briefing Endpoint

The chronicler API SHALL expose `GET /api/chronicler/briefing?date=YYYY-MM-DD`
returning a `ChroniclesBriefing` object. The endpoint SHALL determine
authoritative local-day coverage and availability before selecting any day-close
cache content, SHALL NOT initiate an LLM call, and SHALL serve any historical
date deterministically. When `date` is omitted it SHALL default to the most
recent settled day (yesterday in the owner timezone).

#### Scenario: Response shape

- **WHEN** the endpoint returns successfully
- **THEN** the response body contains: `date`, `state_class` (one of
  `urgent`, `busy`, `mild`, `quiet`, `no_data`, `unavailable`, or `degraded`),
  `headline` (string), `voice_paragraph` (string), `voice_source` (one of
  `llm·cached`, `templated`, `stale`), `kpi` (object), `attention_items`
  (array), `recent_days` (array), `earliest_date`, and additive
  `subquery_availability`
- **AND** every `subquery_availability` entry identifies a stable owned
  briefing concern and a state of `available`, `unavailable`, or
  `not_requested`
- **AND** `unavailable` entries SHALL NOT expose SQL, a raw exception,
  connection detail, credential, or source payload
- **AND** `earliest_date` is the earliest authoritatively covered local calendar
  day in the owner timezone, or `null` when no such coverage is established
- **AND** every numeric field is `tabular-nums` safe (integer or fixed decimal)

#### Scenario: Expected optional or cold-boot relation absence remains non-degraded

- **WHEN** a deliberately optional briefing relation is absent during a
  cold-boot or pre-feature installation path
- **THEN** its `subquery_availability` entry SHALL be `not_requested` rather
  than `unavailable`
- **AND** the response SHALL NOT create a high source-error attention item
  solely because of that expected absence
- **AND** a successful empty source-state registry SHALL remain distinct from a
  failed source-state request

#### Scenario: Owned briefing query failure is named and cache-safe

- **WHEN** an owned coverage, content, or current-source-health briefing query
  fails for a reason other than an expected optional relation absence
- **THEN** the response SHALL include a named `subquery_availability` entry in
  state `unavailable` for every failed concern
- **AND** it SHALL include high-severity `source_error` attention for the
  named concern or concerns with safe actionable copy
- **AND** a failed coverage read SHALL select `unavailable`, while a failed
  content or current-source-health read SHALL select `degraded`
- **AND** the response SHALL use deterministic state-specific copy and SHALL
  NOT read or use fresh or stale day-close cache prose
- **AND** it SHALL NOT present a calm empty day, a false archive floor, or a
  complete KPI/recent-day reconstruction

#### Scenario: Local-day coverage requires a durable witness

- **WHEN** the endpoint determines whether a selected local day is covered
- **THEN** it SHALL call that day authoritatively covered only when a durable,
  Chronicler-owned `covered-local-day` witness exists for that exact
  owner-timezone local date
- **AND** Chronicler SHALL record that witness only after every required owned
  Chronicle evidence read for that local day has succeeded
- **AND** `earliest_date` SHALL be the minimum successful exact-date witness,
  but SHALL NOT imply that a later local day is covered
- **WHEN** no authoritative coverage floor is established, the selected day
  lacks its successful exact-date witness, its coverage evidence is incomplete
  or failed, or the selected day falls in a coverage-evidence gap on or after
  the floor
- **THEN** the coverage verdict SHALL resolve `unavailable`
- **AND** it SHALL NOT resolve `no_data` or `quiet`, or permit cached prose
- **WHEN** the coverage verdict positively establishes that the selected local
  day precedes the authoritative coverage floor
- **THEN** it SHALL resolve `no_data`; `no_data` SHALL NOT be inferred from
  missing evidence, an empty result, or an operational proxy

#### Scenario: Cache applies only to a covered and available payload

- **WHEN** the selected local day is authoritatively covered, all required
  owned reads succeed, and a day-close cache row is fresh and admissible
- **THEN** `voice_paragraph` is the cached prose
- **AND** `voice_source` is `llm·cached`
- **AND** a valid-but-stale cache row MAY be returned with `voice_source` set to
  `stale` only after those coverage and availability conditions hold

#### Scenario: Missing or invalid cache uses deterministic fallback

- **WHEN** the selected local day is authoritatively covered and available but
  no day-close cache row exists or the row is invalid
- **THEN** `voice_paragraph` is deterministic templated text keyed by the
  resolved state class and trustworthy KPI shape
- **AND** `voice_source` is `templated`
- **AND** the endpoint SHALL NOT render, return, or transform invalid cached LLM
  prose

#### Scenario: No-data and degraded states bypass cached prose

- **WHEN** the authoritative coverage verdict positively establishes that the
  selected local day precedes the authoritative coverage floor
- **THEN** `state_class` is `no_data`
- **AND** the response uses deterministic no-data copy and SHALL NOT read or use
  a fresh or stale day-close cache row
- **WHEN** an owned query fails, coverage cannot be established, or the
  availability result supplied by the owning availability path is
  `unavailable` or `degraded`
- **THEN** `state_class` is respectively `unavailable` or `degraded`
- **AND** the response uses deterministic state-specific copy and SHALL NOT read
  or use a fresh or stale day-close cache row
- **AND** neither availability state SHALL be represented as `no_data` or
  `quiet`

#### Scenario: Covered empty day is confirmed quiet

- **WHEN** the selected local day is authoritatively covered, all required owned
  reads succeed, and no reader-visible evidence or attention item is present
- **THEN** `state_class` is `quiet`
- **AND** the resulting quiet state SHALL remain distinct from pre-coverage
  `no_data` and unavailable/degraded availability

#### Scenario: State precedence is deterministic

- **WHEN** a payload has both a cache row and a coverage or availability signal
- **THEN** unavailable/degraded availability or coverage evidence that is
  absent, incomplete, or failed SHALL take precedence over `no_data`, `quiet`,
  cache freshness, and cached prose
- **AND** a positive pre-floor verdict SHALL take precedence over empty evidence
  and cached prose
- **AND** `quiet` SHALL be selected only after affirmative coverage and
  successful owned reads

### Requirement: Editorial Attention Endpoint

The chronicler API SHALL expose `GET /api/chronicler/attention` returning
the list of attention items the briefing surfaces. The endpoint SHALL
accept the same `date` and `tz` parameters as the briefing and SHALL scope
its items to the requested day.

#### Scenario: Anomaly source: short sleep

- **WHEN** today's sleep_minutes is less than 0.7 × the median sleep_minutes
  of the prior seven days
- **THEN** an attention item with `kind = anomaly`, severity `medium`,
  and a title naming "Short sleep" is included

#### Scenario: Anomaly source: waking gap

- **WHEN** the contiguous gap between consecutive episodes within the
  window exceeds six hours during waking hours (06:00–22:00 in the
  owner's timezone)
- **THEN** one attention item per qualifying gap is included with
  `kind = anomaly`, severity `low`

#### Scenario: Source health degradation

- **WHEN** any chronicler source-state row carries a non-null `last_error`
  in the last twenty-four hours OR a non-null `inactive_reason`
- **AND** the requested date is the most recent settled day or today
- **THEN** an attention item with `kind = source_health` is included,
  severity `high` for `last_error`, severity `medium` for
  `inactive_reason`, and an `action_href` pointing to the connector page

#### Scenario: Source health excluded for older archive dates

- **WHEN** the requested date is older than the most recent settled day
- **THEN** no `source_health` attention item is included regardless of
  current connector state
- **AND** the day's `state_class` SHALL NOT be driven to `urgent` by
  present-day connector health

#### Scenario: Open corrections

- **WHEN** override rows exist whose target episode lies within the
  active window and whose `corrected_tombstone_at` is null
- **THEN** a single attention item with `kind = open_correction` is
  included carrying the count of unresolved overrides

### Requirement: Editorial KPI Endpoint

The chronicler API SHALL expose `GET /api/chronicler/kpi?date=YYYY-MM-DD`
returning the KPI snapshot the briefing also embeds. Every
`hours_by_top_lanes[*].lane` value SHALL use the Activity lane taxonomy:
`sleep`, `exercise`, `work`, `butler_ops`, `play`, `social`, `travel`, `eat`,
or `rest`. These KPI entries SHALL be derived only from activity-layer records;
`work` SHALL represent the owner's occupation and `butler_ops` SHALL represent
internal butler sessions separately.

#### Scenario: KPI fields

- **WHEN** the endpoint returns successfully
- **THEN** the response includes `hours_by_top_lanes` (top three by
  total minutes), `longest_episode_minutes`, `longest_episode_title`,
  `longest_gap_minutes`, `sleep_minutes`, and `streaks` (a small object
  with `sleep` and `exercise` integer streak counts)

#### Scenario: KPI top lanes use Activity taxonomy

- **WHEN** the endpoint returns one or more `hours_by_top_lanes` entries
- **THEN** each entry's `lane` is one of `sleep`, `exercise`, `work`,
  `butler_ops`, `play`, `social`, `travel`, `eat`, or `rest`
- **AND** intent- and evidence-layer records do not produce a KPI lane
- **AND** owner occupation time counts toward `work`, while internal butler
  session time counts toward `butler_ops` and not toward `work`

### Requirement: Category Taxonomy Mapping

The "where the time went" surface SHALL render the Activity lane taxonomy
(`sleep`, `exercise`, `work`, `butler_ops`, `play`, `social`, `travel`, `eat`,
`rest`) rather than source-shaped categories. The pie chart SHALL be removed;
lane time is presented via the Day Ribbon and balance rings. No "calendar" lane
is rendered.

The `work` lane SHALL represent the OWNER's occupation only — the `occupation`
source category, which folds the occupation-block inference plus the owner's
direct desk signals (`chronicler.focus_inferred`, `chronicler.reading_inferred`,
`activitywatch.window`). The butlers' own LLM sessions (`core.sessions`,
categories `conversations`/`tasks`) SHALL be a **separate** `butler_ops` lane,
never counted toward `work` and never a sub-series inside it: the
owner's workday and the butlers' cron work are distinct signals and must be
independently visible and toggleable.

#### Scenario: Lanes rendered, pie removed

- **WHEN** the chronicles page renders the time surface for a day
- **THEN** Activity lanes are shown via the Day Ribbon and balance rings
- **AND** no pie chart and no "calendar" lane are rendered

#### Scenario: Owner occupation and butler ops are distinct lanes

- **WHEN** a day has both owner-occupation episodes (e.g.
  `chronicler.occupation_inferred`/`activitywatch.window`) and butler LLM-session
  episodes (`core.sessions`)
- **THEN** the occupation time counts toward the `work` lane and the
  butler-session time counts toward the `butler_ops` lane
- **AND** no butler-session time is counted toward `work`, and no owner
  occupation time is counted toward `butler_ops`

### Requirement: Disabled Lane Affordances

The page SHALL render lane controls for every category in the taxonomy,
adjusting state based on `/api/chronicler/source-state` so that the operator
can see which categories are unblocked, unavailable, or explicitly deferred.

#### Scenario: Supported and active source

- **WHEN** a source's `chronicler_compatibility = supported` AND
  `active = true`
- **THEN** the corresponding lane SHALL be rendered enabled with no
  banner

#### Scenario: Supported but inactive

- **WHEN** a source's `chronicler_compatibility = supported` AND
  `active = false`
- **THEN** the lane SHALL render with a yellow "no recent data" banner
- **AND** the banner tooltip SHALL show the source's
  `inactive_reason` and the latest `last_error`

#### Scenario: Planned source

- **WHEN** a source's `chronicler_compatibility = planned`
- **THEN** the lane SHALL render disabled with the tooltip "Adapter
  planned; not yet implemented"

#### Scenario: Deferred source

- **WHEN** a source's `chronicler_compatibility = deferred`
- **THEN** the lane SHALL be hidden by default
- **AND** the page SHALL provide a toggle to reveal deferred lanes for
  diagnostic purposes

#### Scenario: Not-time-bearing source

- **WHEN** a source's `chronicler_compatibility = not_time_bearing`
- **THEN** the source SHALL never be rendered as a lane

#### Scenario: Source-state request failure is explicit and retryable

- **WHEN** the source-state request fails with no retained source-state data
- **THEN** the badge strip SHALL render a named unavailable alert with a
  semantic retry control rather than render as an empty strip
- **WHEN** the source-state request fails while retained badges are available
- **THEN** the strip SHALL label those badges as stale or unavailable and render
  the same retry control
- **AND** a completed successful response with zero rows SHALL remain the
  ordinary cold-boot empty state

### Requirement: Map Render Privacy Contract

The map widget and Gantt swimlane SHALL enforce privacy and tombstone
rules at render time. Default API parameters SHALL produce a
privacy-safe view; the frontend SHALL NOT relax defaults without an
explicit user-toggle gated by the `Per-Recipient Masking Toggle`
requirement.

The classification of a row as `sensitive` is a source-level decision
made by the projection adapter — it does NOT imply that the dashboard
viewer is untrusted. Per the owner-view doctrine in
`about/heart-and-soul/security.md` L168–185, the Butlers instance has
a single trusted viewer (the owner) and "the system does not apply
differential privacy, anonymization, or special-purpose encryption to
any data category." Adapters SHOULD therefore default to
`privacy=normal` for owner-originated data; the `sensitive` tier exists
for rows whose payload masks make sense for shared, screenshot, or
third-party views once the per-recipient toggle is implemented.

#### Scenario: Restricted episodes excluded entirely

- **WHEN** an episode or point event has `privacy_tier = restricted`
- **THEN** the page SHALL NOT render it on the Gantt or the map
- **AND** the underlying API request SHALL omit `restricted` from the
  `privacy_tier` query parameter unless explicitly overridden
- **AND** this default-exclusion of `restricted` SHALL apply to the
  page's calls to existing `Chronicler Temporal Reads` endpoints
  (`/api/chronicler/episodes`, `/api/chronicler/events`) as well as the
  new aggregate endpoints, even though the upstream `Chronicler Temporal
  Reads` Requirement does not impose this default at the API layer

#### Scenario: Sensitive episodes masked

- **WHEN** an episode has `privacy_tier = sensitive`
- **AND** the dashboard is rendering for the owner with no per-recipient
  masking toggle engaged
- **THEN** the Gantt SHALL render the lane bar as a generic masked
  entry (no title, no payload contents)
- **AND** the map SHALL NOT plot any coordinates derived from that
  episode or its linked point events
- **AND** the spec MAKES NO CLAIM about which adapters emit `sensitive`
  rows by default — that decision lives with each projection adapter
  per the owner-view doctrine. As of `core_086`, no in-tree adapter
  defaults to `sensitive`; rows reach this tier only via per-row
  corrections or future adapter changes.

#### Scenario: Tombstoned data excluded by default

- **WHEN** the page issues an aggregate, episode, or point-event
  request
- **THEN** it SHALL omit `include_tombstoned` (default `false`) so
  that tombstoned rows are excluded
- **AND** any future operator-visible "show tombstoned" toggle SHALL
  surface a clear visual indicator that tombstoned data is rendered

#### Scenario: Retention enforcement is upstream

- **WHEN** retention windows expire on a source (e.g. OwnTracks
  default 30-day retention per `about/heart-and-soul/security.md`
  L172–175)
- **THEN** the projection adapter and storage layer SHALL drop expired
  rows
- **AND** the map widget SHALL NOT add a separate retention filter

### Requirement: Per-Recipient Masking Toggle

The Chronicles dashboard SHALL gate the relaxation of `sensitive`-tier
masking on an explicit viewer-context signal. The default rendering
posture SHALL be fail-safe-closed: in the absence of a viewer-context
that identifies the viewer as the owner, all `sensitive`-tier episodes
and their derived map coordinates SHALL be rendered as masked
envelopes per the `Sensitive episodes masked` scenario.

This requirement is forward-looking. The current dashboard runs only
for the owner behind session-cookie auth, so today the viewer is
unconditionally the owner and `sensitive` masking is effectively
inactive (because no in-tree adapter emits `sensitive` rows by
default). The requirement codifies the contract the dashboard MUST
satisfy *if* shared-link, screenshot-publish, or third-party viewer
flows are added in the future.

The shape of the viewer-context plumbing (session role enum, share-link
tokens, screenshot-mode flag) is OUT OF SCOPE for this requirement —
those decisions belong to the implementing change.

#### Scenario: Owner viewer renders sensitive rows fully

- **WHEN** the dashboard renders for a viewer whose viewer-context
  identifies them as the owner
- **AND** an episode has `privacy_tier = sensitive`
- **THEN** the Gantt bar and map coordinates for that episode SHALL
  render with full title and payload, exactly as if the episode were
  `privacy_tier = normal`
- **AND** no per-row toggle SHALL be required for the owner to see
  their own data

#### Scenario: Non-owner viewer triggers fail-safe masking

- **WHEN** the dashboard renders for a viewer whose viewer-context
  does NOT identify them as the owner (e.g. a share-link viewer, a
  screenshot-publish render, a future third-party viewer)
- **AND** an episode has `privacy_tier = sensitive`
- **THEN** the Gantt SHALL render the lane bar as a generic masked
  entry (no title, no payload contents) per the `Sensitive episodes
  masked` scenario
- **AND** the map SHALL NOT plot any coordinates derived from that
  episode or its linked point events
- **AND** there SHALL be no frontend escape hatch — relaxation of the
  mask SHALL require an explicit owner-side configuration change, not
  a viewer-side toggle

#### Scenario: Absent viewer-context is treated as non-owner

- **WHEN** the dashboard renders without a resolvable viewer-context
  (e.g. unauthenticated request, missing session, malformed token)
- **THEN** the page SHALL apply the non-owner masking posture
  (fail-safe-closed)
- **AND** the page MAY additionally redirect to authentication, but
  SHALL NOT render unmasked `sensitive` content while the
  viewer-context is unresolved

#### Scenario: Toggle state is observable for audit

- **WHEN** the dashboard renders for any viewer
- **THEN** the rendered page SHALL expose the resolved viewer-context
  classification (owner / non-owner / unresolved) in a way an
  end-to-end test or audit log can read (e.g. a `data-viewer-role`
  attribute on a stable container element)
- **AND** the audit signal SHALL NOT itself be a vector for relaxing
  the mask — reading the role does not change it

### Requirement: Day-Close Cache Invalidation

Cached `chronicler_day_close` Tier-2 prose SHALL be invalidated and visually
flagged stale whenever any episode, point event, or override in the cached
window changes after the cache was built. The cache SHALL be identified by the
selected local `(date, timezone)` tuple, and that tuple SHALL define the cached
window used for invalidation.

#### Scenario: Cache stale on tombstone

- **WHEN** any row in `chronicler.episodes` or
  `chronicler.point_events` within the cached window has
  `tombstone_at > cache_built_at`
- **THEN** the cache entry SHALL be reported stale
- **AND** the page SHALL render the "Summary out of date — last
  refreshed YYYY-MM-DD" affordance instead of the cached prose

#### Scenario: Cache stale on update

- **WHEN** any row in `chronicler.episodes` or
  `chronicler.point_events` within the cached window has `updated_at
  > cache_built_at`
- **THEN** the cache entry SHALL be reported stale

#### Scenario: Cache stale on override

- **WHEN** any row in `chronicler.overrides` whose target falls in the
  cached window has `created_at > cache_built_at`
- **THEN** the cache entry SHALL be reported stale
- **AND** this rule SHALL apply even if `episodes.updated_at` is
  unchanged (because precision-reduction or correction landed on the
  override row)

#### Scenario: User-clicked refresh re-invokes existing path

- **WHEN** the user clicks the "regenerate" affordance on a stale
  cache entry
- **THEN** the page SHALL POST to a re-invocation endpoint that re-runs
  the existing scheduled `chronicler_day_close` Tier-2 entry point for the
  selected `(date, timezone)` tuple
- **AND** the POST body SHALL carry that exact selected `{date, tz}` pair
- **AND** a successful response SHALL re-fetch the same selected briefing
  tuple, while a failure leaves the stale state visible and reports the failed
  regeneration without substituting prose
- **AND** the re-invocation SHALL be rate-limited to 1 per day per
  tuple window
- **AND** no new LLM call path SHALL be introduced

#### Scenario: Client cache identity includes timezone

- **WHEN** the dashboard addresses a selected local day through the day-close
  cache client or its query key
- **THEN** it SHALL include the exact owner IANA timezone in the HTTP request
  and cache/query identity
- **AND** the same ISO date in two different timezones SHALL not reuse a
  client cache result
- **AND** a date-only legacy cache response SHALL not be requested as a
  compatibility fallback

### Requirement: Auto-Refresh Adoption

The Chronicles archive SHALL render only settled past days and SHALL NOT
auto-refresh. The page SHALL coin no new auto-refresh defaults and SHALL
provide a manual refresh control for the selected day's drilldown.

#### Scenario: Settled days are static

- **WHEN** the archive renders any selected day
- **THEN** the page SHALL NOT enable auto-refresh
- **AND** the page SHALL NOT mount a time-window picker or an
  auto-refresh toggle on this surface

#### Scenario: Manual refresh re-fetches the selected day

- **WHEN** the owner activates the manual refresh control
- **THEN** the drilldown queries for the selected day's window SHALL be
  invalidated and re-fetched

### Requirement: Map Widget Style-Load Resilience

The map widget SHALL defer source and layer mutations until the underlying
MapLibre tile style has finished loading. Calling `map.addSource(...)` or
`map.addLayer(...)` synchronously after `new maplibreGl.Map(...)` throws
`Style is not done loading` because the style fetch is asynchronous; that
exception bubbles into `MapErrorBoundary` and renders the user-visible
`Failed to load the map. Try again` fallback even when valid trail or point
data exists.

ID: REQ-dashboard-chronicles-002
Source: [Observed] `frontend/src/components/chronicles/MapWidgetInner.tsx`
Scope: v1-mandatory

#### Scenario: Trail-only first mount succeeds

- **WHEN** the Chronicles page mounts the map widget for the first time with
  `points = []` and `trailPoints` containing two or more coordinate pairs
- **THEN** the map canvas SHALL render the CARTO raster tile layer plus the
  trail line layer
- **AND** the widget SHALL NOT fall through to the `MapErrorBoundary` fallback

#### Scenario: Trail data updates after style is loaded use setData

- **WHEN** the map style has already loaded AND `trailPoints` updates
- **THEN** the existing trail GeoJSON source SHALL be updated via
  `setData(...)` rather than re-added
- **AND** no re-mount of the map instance SHALL occur for trail-only changes

### Requirement: Page Telemetry

Backend handlers serving the page SHALL emit OTel spans for its aggregate and source-state endpoints so that operational health is observable without log scraping. Client-side telemetry is not required.

#### Scenario: Backend spans

- **WHEN** an aggregate or source-state endpoint executes
- **THEN** an OTel span SHALL be emitted with the name pattern
  `chronicler.aggregate.by_category`,
  `chronicler.aggregate.by_day`,
  `chronicler.aggregate.day_close`, or `chronicler.source_state`
- **AND** the span SHALL record query latency and the resulting bucket
  count (or, for source-state and day-close, the row / cache state)

### Requirement: Archive Date Navigation

The Chronicles landing SHALL let the owner navigate between settled past days.
The selected day SHALL be URL state so a day view is deep-linkable, and the
selected day SHALL drive both the editorial briefing and the drilldown.
Navigation SHALL NOT initiate an LLM call; viewing any past date uses only a
coverage-eligible cache result or deterministic state-specific copy.

#### Scenario: Default landing day

- **WHEN** the owner opens `/chronicles` with no `date` query parameter
- **THEN** the page SHALL show the most recent settled day (yesterday in
  the owner timezone)

#### Scenario: Day selection is URL state

- **WHEN** the owner opens `/chronicles?date=YYYY-MM-DD` for a settled day
- **THEN** the briefing, attention, KPI, recent-days index, and drilldown
  SHALL all reconstruct that day
- **AND** changing the selected day SHALL update the `date` query parameter

#### Scenario: Stepper clamps to authoritative coverage

- **WHEN** the owner steps forward
- **THEN** the page SHALL NOT advance past the most recent settled day
  (today is incomplete and not shown)
- **WHEN** the owner steps backward
- **THEN** the page SHALL NOT step before `earliest_date` when that value is an
  authoritative covered local day
- **AND** the page SHALL disable backward navigation when `earliest_date` is
  `null` because no authoritative coverage is established or coverage is
  unavailable
- **AND** when `earliest_date` is null because the coverage boundary is
  unavailable, the disabled control SHALL identify that boundary state in text
  or its accessible name rather than silently appearing to be a normal archive
  limit
- **AND** the page SHALL NOT derive an archive floor from source registry
  seeding, current feeder state or checkpoints, or trailing `daily_rollups`

#### Scenario: Pre-coverage URL is truthful

- **WHEN** a deep-linked selected day is before the authoritative coverage floor
- **THEN** the page SHALL render the deterministic `no_data` state rather than
  a quiet editorial day
- **AND** it SHALL not permit a further backward step
- **AND** it SHALL preserve the selected URL date unless the owner explicitly
  selects another day

#### Scenario: Recent-days rows navigate only to covered days

- **WHEN** the recent-days index is returned
- **THEN** every row SHALL identify an authoritatively covered local day
- **AND** activating a row SHALL select that row's day and reconstruct it

#### Scenario: No new LLM call on navigation

- **WHEN** the owner navigates to any settled past day
- **THEN** the briefing handler SHALL NOT initiate an LLM call
- **AND** a covered, available day MAY use only admissible day-close cache prose
  (fresh or stale) or deterministic templated fallback
- **AND** no-data or unavailable/degraded navigation SHALL use deterministic
  state-specific copy without cached LLM prose

### Requirement: Day Ribbon With Ghost Intent Track

The day view SHALL render a horizontal timeline of Activity lanes with a faint
"ghost" Intent track showing planned (calendar) blocks above the lived
activities, so plan-vs-reality is visible. Each activity block SHALL be
clickable to reveal its evidence chain.

#### Scenario: Ribbon shows lived activities and ghost intent

- **WHEN** a day has both activities and calendar intent
- **THEN** lived activities render in their lanes and calendar intent renders as
  a faint ghost track
- **AND** clicking an activity reveals its evidence chain ("why?")

### Requirement: Balance Rings Vs Usual

The day view SHALL render per-lane balance (e.g. sleep, exercise, work, play,
social) annotated against the owner's usual baseline.

#### Scenario: Rings annotate deltas vs usual

- **WHEN** the day view renders balance
- **THEN** each lane shows the day's total and a signed delta vs usual
- **AND** lanes count only the Activity layer

### Requirement: Who-You-Were-With Panel

The day view SHALL render the resolved people the owner spent time with, with
co-present time and channel.

#### Scenario: Companions listed with time and channel

- **WHEN** the day has resolved social activity
- **THEN** companions are listed with co-present duration and channel
- **AND** an unresolved participant renders as unattributed rather than omitted

### Requirement: Where-You-Went Map Trail

The day view SHALL render the day's movement as a map trail, subject to the
existing map privacy contract. The trail SHALL omit point events that
Chronicler flagged as impossible jumps (`payload.trail_outlier`), the same
fixes its location episodes exclude.

ID: REQ-dashboard-chronicles-004
Source: bu-2tsgqb.6; butler-chronicler "OwnTracks Location Trail Quality"
Scope: v1-mandatory

#### Scenario: Movement rendered as a trail

- **WHEN** the day has movement evidence and the map privacy contract permits
- **THEN** a trail of the day's locations is rendered

#### Scenario: Impossible jumps are not drawn

- **WHEN** a day's point events include a fix carrying `payload.trail_outlier`
- **THEN** the trail SHALL NOT include that fix
- **AND** the remaining fixes SHALL render in time order

### Requirement: Low-Confidence Correction Prompts

The day view SHALL surface low-confidence activities as gentle correction
prompts ("best guess: errands — correct?") that write via the existing
corrections overlay.

#### Scenario: Correction prompt confirms or relabels

- **WHEN** a low-confidence activity is shown as a prompt
- **THEN** the owner can confirm or relabel it
- **AND** the choice writes a non-destructive correction overlay

### Requirement: Work Schedule Evidence Review

The work-schedule settings surface SHALL make a mined routine's evidence state
legible alongside its existing owner controls. It SHALL distinguish a mine
miss from a disabled toggle in text, not colour alone.

#### Scenario: Stale mined routine is reviewable

- **WHEN** a mined routine has one or more missed mining cycles
- **THEN** its row SHALL show a text label with the missed-cycle count and its
  last-confirmed timestamp
- **AND** the label SHALL remain understandable without its visual styling or
  colour
- **AND** a declared routine SHALL not show mining-lifecycle status

#### Scenario: Owner disable remains separately represented

- **WHEN** any routine is disabled
- **THEN** the row SHALL retain the existing disabled state indicator
- **AND** stale evidence, when present, SHALL be shown as a separate factual
  signal rather than claiming why the routine was disabled

### Requirement: Zoom-Out Trends Lens

The page SHALL offer a week/month zoom-out lens showing balance trends, streaks,
and social cadence.

#### Scenario: Week lens shows trends and streaks

- **WHEN** the owner switches to the week lens
- **THEN** per-lane balance trends and notable streaks are shown
- **AND** social cadence (e.g. companions gone quiet) is surfaced

### Requirement: MapLibre and CARTO Raster Basemap Contract

The page SHALL use the BSD-3-licensed `maplibre-gl` map renderer with CARTO's
label-free raster basemaps. The light theme SHALL use the label-free light
style, the dark theme SHALL use the label-free dark style, and both SHALL show
OpenStreetMap and CARTO attribution. An optional CARTO key SHALL remain
browser-visible client configuration and MUST be domain-restricted at the
provider rather than represented as a backend-only secret. Dependency
rationale SHALL remain documented in this spec and in the change's
`design.md`.

ID: REQ-dashboard-chronicles-003
Source: [Observed] `frontend/src/components/chronicles/carto-basemap.ts`; `docs/getting_started/dev-environment.md`
Scope: v1-mandatory

#### Scenario: License and tile source

- **WHEN** the Chronicles map widget renders in the light or dark theme
- **THEN** the renderer SHALL be the BSD-3-licensed open-source `maplibre-gl`
  fork
- **AND** the raster source SHALL use CARTO's matching `light_nolabels` or
  `dark_nolabels` style
- **AND** the map SHALL visibly attribute both OpenStreetMap and CARTO

#### Scenario: Configured key is URL encoded

- **WHEN** a non-blank browser-visible CARTO basemap key is configured
- **THEN** surrounding whitespace SHALL be removed from the configured value
- **AND** every light or dark raster tile URL SHALL append the URL-encoded
  value as its `key` query parameter
- **AND** the configured key MUST be restricted at CARTO to the dashboard's
  allowed browser domains

#### Scenario: Absent or blank key preserves tile URLs

- **WHEN** the CARTO basemap key is absent, empty, or whitespace-only
- **THEN** every light or dark raster tile URL SHALL remain unchanged
- **AND** no empty `key` query parameter SHALL be appended

#### Scenario: Bundle measurement

- **WHEN** the dependency is added
- **THEN** a measurement SHALL be recorded comparing pre-merge and
  post-merge frontend bundle sizes per
  `craft-and-care/performance-discipline.md` measure-before-optimize
- **AND** any regression SHALL be discussed in the PR description

### Requirement: Missing Day-Close Recovery

The Chronicles archive SHALL offer explicit regeneration for a selected
settled local day only when it has either an admissible stale cache entry or a
typed, successfully read missing-witness coverage gap. Regeneration SHALL keep
the selected date/timezone tuple and truthful pre-action state authoritative
until the same tuple is successfully re-fetched.

#### Scenario: Proven missing-witness gap is recoverable

- **WHEN** a selected settled briefing resolves `state_class=unavailable`
- **AND** its availability ledger reports both `coverage_floor` and
  `coverage_witness` as `available`
- **AND** no named briefing subquery is `unavailable`
- **THEN** the page SHALL render an accessible Regenerate action for that
  selected `(date, timezone)` tuple
- **AND** activating it SHALL POST the exact selected tuple to the existing
  day-close refresh endpoint
- **AND** the unavailable state SHALL remain visible while the request is
  pending or if it fails
- **AND** a successful response SHALL re-fetch that same briefing tuple

#### Scenario: Unproven or failed coverage is not offered regeneration

- **WHEN** the selected briefing has no availability ledger, either coverage
  read is not `available`, any named subquery is `unavailable`, or its state is
  `no_data`, `degraded`, unknown, or content-bearing without stale cache
- **THEN** the page SHALL NOT offer day-close regeneration
- **AND** it SHALL preserve the existing truthful state-specific presentation

#### Scenario: Regeneration control communicates progress and failure

- **WHEN** regeneration is pending for the selected tuple
- **THEN** its control SHALL be disabled and expose busy state accessibly
- **WHEN** regeneration fails
- **THEN** the control SHALL become available again
- **AND** the page SHALL announce an actionable failure without substituting
  cached or generated prose

### Requirement: Chronicles episode drawer has a stable query door

The canonical `/chronicles` route SHALL accept an optional `episode` query
parameter containing a Chronicler episode ID. When present with a valid
`date=YYYY-MM-DD`, the existing date behavior MUST continue to select the day
and the existing `EpisodeDrawer` MUST open for the exact episode ID. Closing
the drawer MUST remove only `episode` and preserve `date` plus every unrelated
query pair.

An absent `episode` parameter MUST leave all existing date-only behavior
unchanged. An episode that is missing, unavailable, or unreadable MUST use the
existing drawer error state without replacing or hiding the selected day. This
door MUST NOT create a `/chronicles/episodes/{id}` route, duplicate the episode
detail component, write a correction, or invoke an LLM merely by opening.

#### Scenario: Shared Chronicle link opens the exact episode and date

- **WHEN** a user follows `/chronicles?date=2026-09-05&episode=65e9b763-5e57-4e48-90a8-1e49f451789b`
- **THEN** the Chronicles page MUST select `2026-09-05`
- **AND** the existing EpisodeDrawer MUST open for episode `65e9b763-5e57-4e48-90a8-1e49f451789b`

#### Scenario: Closing the episode door preserves surrounding context

- **WHEN** an open episode drawer at `/chronicles?date=2026-09-05&episode=episode-id&lens=week` is closed
- **THEN** the resulting query MUST retain `date=2026-09-05&lens=week`
- **AND** only the `episode` pair MUST be removed

#### Scenario: Existing date links are compatible

- **WHEN** `/chronicles` or `/chronicles?date=2026-09-05` is opened without `episode`
- **THEN** the current default-day or selected-day behavior MUST remain unchanged
- **AND** no episode drawer MUST open automatically

#### Scenario: Unavailable episode stays inside the drawer boundary

- **WHEN** the episode query names an episode whose detail read fails or returns not found
- **THEN** the selected day MUST remain visible and usable
- **AND** the drawer MUST render its existing failure state without fabricated episode content
- **AND** no correction, LLM, or other write path MUST run


## Source References

- `about/heart-and-soul/design-language.md` — editorial archetype
  definition for the Chronicles landing surface.
- `about/heart-and-soul/security.md` L168–185 — owner-view doctrine
  (single trusted viewer; no differential privacy/anonymization).
- `about/heart-and-soul/security.md` L172–175 — OwnTracks default
  30-day retention enforced upstream of the map widget.
- RFC 0014 §D5 — scheduled `chronicler_day_close` Tier-2 entry point.
- `craft-and-care/performance-discipline.md` — measure-before-optimize
  discipline for the `maplibre-gl` bundle measurement.
- `core_086` — baseline at which no in-tree projection adapter defaults
  to the `sensitive` privacy tier.
