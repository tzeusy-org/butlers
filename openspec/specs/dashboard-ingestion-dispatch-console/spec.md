# dashboard-ingestion-dispatch-console

## Purpose

`/ingestion` is the operator's audit surface for external signals. This
capability is the binding page-level contract for that surface in the Dispatch
visual language. It defines first-class ingestion routes — a Timeline ledger, a
Connectors roster, a per-connector detail page, and a Filters pipeline view —
rendered with bespoke hairline layouts rather than card/table/tab chrome.

The binding design language is `openspec/specs/dashboard-design-language/spec.md`
(the Dispatch spec) with the handoff at `docs/redesigns/ingestion-handoff.md`.
The contract requires real data behind every surface (no stubbed, synthetic, or
forever-loading sections), audited raw-payload access, explicit data states
(loading, empty, partial-error, unavailable), and committed visual and route
verification evidence. Backfill job management, a fanout distribution matrix, a
volume time-series chart, a tier-breakdown donut, and connector-card deletion
are not part of this surface.

## Requirements

### Requirement: Ingestion Dispatch Route Architecture

The dashboard SHALL expose the redesigned ingestion surface as first-class
routes, not as a page-level tab switcher.

The route hierarchy SHALL be:

- `/ingestion`: Timeline ledger.
- `/ingestion/connectors`: Connectors roster.
- `/ingestion/connectors/:connectorType/:endpointIdentity`: Connector detail.
- `/ingestion/filters`: Filters pipeline.

Legacy `?tab=timeline|connectors|filters|history` URLs SHALL redirect or
normalize into the route hierarchy while preserving compatible range, channel,
status, saved-view, and expanded-event query parameters. `history` SHALL map to
the Timeline route with an equivalent range or saved view; it SHALL NOT remain
a fourth redesigned tab.

Normalization SHALL be implemented by stripping the `tab` key and carrying
every remaining query parameter through unchanged, rather than by an allowlist,
so a parameter added later cannot be silently dropped by a stale list. An
unrecognized `tab` value SHALL normalize to `/ingestion` rather than error. When
no `tab` parameter is present the Timeline SHALL render in place with no
navigation, so the compatibility shim cannot loop.

Every legacy normalization SHALL replace the current history entry rather than
push a new one, so the back button returns to wherever the owner came from and
not to the legacy URL that would immediately redirect again. In addition to the
`?tab=` shim, the following bookmark-compatibility routes SHALL exist and SHALL
likewise replace rather than push:

- `/ingestion/history` → `/ingestion`. This is a redirect only; there SHALL be
  no `/ingestion/history` page component.
- `/connectors` → `/ingestion/connectors`.
- `/connectors/:connectorType/:endpointIdentity` →
  `/ingestion/connectors/:connectorType/:endpointIdentity`, preserving the full
  query string.

The ingestion sub-navigation SHALL be route-driven links whose active state is
derived from the current route, not a tab component holding local selection
state.

#### Scenario: Timeline route replaces legacy tab landing

- **WHEN** the owner navigates to `/ingestion`
- **THEN** the dashboard renders the Timeline ledger route
- **AND** the page-level `Timeline`, `Connectors`, `Filters`, `History`
  tab-switcher is not rendered as the route architecture
- **AND** the ingestion sub-nav links to `/ingestion`, `/ingestion/connectors`,
  and `/ingestion/filters`

#### Scenario: Legacy connectors tab normalizes to roster route

- **WHEN** the owner opens `/ingestion?tab=connectors&range=24h`
- **THEN** the dashboard redirects or replaces history state to
  `/ingestion/connectors?range=24h`
- **AND** no compatible query parameter is discarded

#### Scenario: History tab normalizes to Timeline state

- **WHEN** the owner opens `/ingestion?tab=history`
- **THEN** the dashboard renders `/ingestion` with the closest equivalent
  Timeline range or saved view
- **AND** no `/ingestion/history` primary redesigned route is required

#### Scenario: Unknown tab value normalizes rather than errors

- **WHEN** the owner opens `/ingestion?tab=<unrecognized>`
- **THEN** the dashboard normalizes to `/ingestion` with `tab` stripped

#### Scenario: Absent tab renders in place

- **WHEN** the owner opens `/ingestion` with no `tab` parameter
- **THEN** the Timeline renders without any navigation being issued

#### Scenario: Every non-tab parameter survives normalization

- **WHEN** a legacy URL carries query parameters beyond the compatible set
  named above
- **THEN** all of them are carried through to the normalized URL unchanged
- **AND** only the `tab` key is removed

#### Scenario: Normalization replaces rather than pushes

- **WHEN** any legacy path or `?tab=` URL normalizes
- **THEN** the current history entry is replaced
- **AND** pressing back does not return to the legacy URL

#### Scenario: Legacy connector paths redirect under /ingestion

- **WHEN** the owner opens `/connectors` or
  `/connectors/:connectorType/:endpointIdentity`
- **THEN** the dashboard replaces history state with the corresponding
  `/ingestion/connectors` path
- **AND** the full query string is preserved on the detail redirect

### Requirement: Dispatch Visual Language

The ingestion surface SHALL follow the Dispatch visual language from
`openspec/specs/dashboard-design-language/spec.md` and
`docs/redesigns/ingestion-handoff.md`.

The primary ingestion surfaces SHALL use hairline-divided, rhythm-based
layouts rather than card chrome. shadcn primitives MAY be used for low-level
behavior when appropriate, but the primary Timeline, Connectors, connector
detail, and Filters regions SHALL NOT be composed as visible shadcn `Card`
containers or the old page-level `TabsTrigger` control.

The surface SHALL preserve these visual contracts:

- mono uppercase eyebrows;
- tabular numeric cells;
- display headline only where the prototype calls for it;
- state colors as foreground or border signals, not broad background fills;
- butler hues only on letter marks;
- no emoji in interface chrome;
- empty states as one serif italic sentence.

#### Scenario: Old card shell is absent

- **WHEN** the owner loads `/ingestion` with event data available
- **THEN** the primary Timeline surface is a ledger with hour groups and
  hairline row separators
- **AND** it does not render a visible card headed `Ingestion Events`

#### Scenario: Typography and numeric cells are operational

- **WHEN** the owner views a ledger row, connector row, KPI strip, or pipeline
  gate count
- **THEN** counts, costs, durations, and token totals use tabular numerals
- **AND** status or section labels use the prototype's mono/eyebrow treatment

### Requirement: Timeline Ledger

The `/ingestion` Timeline SHALL render external events as a ledger stream.

It SHALL include:

- header band with eyebrow, live freshness/status pill, range-aware headline,
  one-sentence serif summary, and event/session/cost KPIs;
- sticky toolbar with range picker, search, saved views (with a
  filters-diverged indicator and a re-apply/update path), status filter chips
  (the badge vocabulary exactly), and an "add channel" control alongside any
  active channel chips;
- bulk-action bar when rows are selected, including a select-all-visible
  action (capped at the bulk replay batch limit) and, on a replay-unsafe
  (409) rejection, a one-click action to deselect exactly the ineligible
  events;
- hour-group headers with an honest event/error/replay count sourced from the
  histogram endpoint (correct even when only some pages of that hour have
  loaded) and a status-stacked, clickable, keyboard-operable per-minute
  activity strip;
- ledger rows with time (leftmost column, mono `HH:mm:ss` via the shared Time
  primitive), a click-to-filter channel glyph, sender summary with an inline
  filter/error reason, quiet dot-and-word status, a per-butler dispatch-ticks
  cell, cost, and an expand control; a demoted selection checkbox (hidden by
  default, revealed on hover/focus or once selection mode is active); token
  totals live in the expanded drawer, not the row;
- in-place expanded drawer with step ledger, raw payload, replay history,
  request metadata, session index, and copy/open actions;
- footer rollup band for the active filter window.

#### Scenario: Every ledger row can expand into full request detail

- **WHEN** the owner clicks or keyboard-activates (focus + Enter) any event
  row, regardless of its status — including `filtered` and `error` rows
- **THEN** an in-place drawer opens below that row
- **AND** the drawer includes a step-ledger tab for every session associated
  with the event
- **AND** each session block exposes status, session id, model, duration, cost,
  token totals, and step rows
- **AND** the drawer includes raw-payload and replay-history tabs
- **AND** the right rail exposes request metadata and a session index
- **AND** for `filtered` or `error` rows with no sessions, the drawer states
  the honest reason (skip-triage rule, filter reason, or dispatch failure)
  instead of a bare "no sessions" message

#### Scenario: Row status never renders as a filled pill

- **WHEN** the owner views the ledger
- **THEN** each row's status renders as a small dot plus a mono status word
  (state color as foreground/border only)
- **AND** no row renders a background-filled status badge
- **AND** the status word matches the badge vocabulary exactly: `ingested`,
  `skipped`, `filtered`, `error`, `failed`, `replay pending`,
  `replay complete`, `replay failed`
- **AND** `filtered` rows are visually de-emphasized (reduced opacity) rather
  than distinguished by a gray pill
- **AND** `filtered`/`error`/`failed` rows show their
  `filter_reason`/`error_detail` inline next to the sender, truncated with a
  title tooltip, instead of only on hover of the status control
- **AND** `failed` (a routing failure recorded after the event was already
  ingested — see `ingestion_event_mark_failed`) renders with the same
  destructive-red treatment as `error` and is replayable straight back to
  `ingested`, alongside `filtered`/`error`/`replay_failed`

#### Scenario: Ledger row shows a dispatch-ticks summary without opening the drawer

- **WHEN** the owner views a ledger row for an event with one or more butler
  sessions
- **THEN** the row's dispatch column renders one tick per session (from the
  list-provided, API-capped session summary), each tick's width proportional
  to that session's duration, with a minimum width and a total width bounded
  to the column
- **AND** a failed session's tick renders in the destructive color; other
  ticks render as a neutral foreground color (butler hue is not used on the
  tick fill, consistent with "butler hues only on letter marks"; the butler
  name appears in the tick's hover/focus tooltip instead)
- **AND** a trailing mono session count appears once more than one session
  fired
- **AND** the dispatch column as a whole is keyboard-focusable and activating
  it (click or Enter) opens the row's drawer at the sessions tab, without
  toggling any other row control
- **AND** an event with no sessions renders a muted em-dash instead of an
  interactive cell
- **AND** rendering the cell issues no additional network request beyond the
  events list response

#### Scenario: Raw payload access is audited

- **WHEN** the owner opens or downloads an event raw payload
- **THEN** the backend records an audit entry for that payload access
- **AND** the UI shows loading, unavailable, and permission/error states
  without exposing stale or partial PII as successful content

#### Scenario: Hour strip renders status-stacked activity and reads honestly

- **WHEN** the owner views an hour-group header
- **THEN** the header's event/error/replay counts come from
  `GET /api/ingestion/events/histogram` for that hour and its active
  filters, and are correct even when only some pages of that hour have
  loaded into the ledger
- **AND** the event and error counts include `failed` and `replay_failed`
  events (terminal failures recorded after ingestion or replay) — each counts
  as both an event and an error, the same as `error`, so it never silently
  vanishes from the honest hourly total
- **AND** the per-minute strip renders each minute as a status-stacked bar:
  ingested at a low foreground alpha, filtered/skipped at a lower foreground
  alpha, error/failed/replay failed together in the destructive color, replay
  pending in neutral, and replay complete in green
- **AND** a minute where every event errored, failed, or replay-failed renders
  as solid destructive color
- **AND** the strip exposes an `aria-label` summarizing the hour's activity
  instead of being hidden from assistive technology

#### Scenario: Hour strip minutes are keyboard-operable and route to the ledger or a scoped view

- **WHEN** the owner activates a minute in the strip (click or keyboard)
- **THEN** if a loaded ledger row falls within that minute, the ledger
  scrolls that row into view
- **AND** otherwise the ledger's window narrows to that exact minute,
  reflected in the URL like every other filter
- **AND** every minute is reachable via keyboard focus with a visible focus
  state
- **AND** hovering or focusing a minute shows its time and per-status counts

#### Scenario: Timeline URL opens an event drawer

- **WHEN** the owner loads `/ingestion?event=<event-id>`
- **THEN** the matching ledger row scrolls into view when present
- **AND** that row opens its drawer
- **AND** closing the drawer removes the `event` query parameter

### Requirement: Connectors Roster

The `/ingestion/connectors` route SHALL render every listening channel as a
dense roster, not as a card grid.

It SHALL include:

- attention strip when any connector has auth issues, health issues, or an
  additive operational warning;
- rows with health dot, channel glyph/name/kind, function gloss, last-event
  meta, 24h sparkline, auth pill, event/session/cost totals, and disclosure;
- dormant or available connector section with connect actions;
- footer KPI band and add-connector action.

The whole row SHALL be the navigation target to connector detail (click or
keyboard Enter/Space while the row has focus), with the disclosure chevron
kept as a visual cue rather than a separate click target. When a row's auth
pill reads `reauth`, the pill itself SHALL use the typed connector recovery
resolver (see "Ingestion-Originated OAuth page_of_origin Contract"), and it
remains independently clickable above the row's navigation target.

#### Scenario: Connector with auth issue appears in attention strip

- **WHEN** at least one connector has `auth.status` requiring action or
  degraded health
- **THEN** the roster renders a compact attention strip above the table
- **AND** each attention item links to the affected connector detail route
- **AND** the connector row displays the same auth state consistently
- **AND** if the row's auth status is `needs_reauth`, its auth pill is itself
  a reauth action rather than a static label

#### Scenario: Dormant connectors are discoverable

- **WHEN** the connector discovery endpoint reports available but unconnected
  connectors
- **THEN** the roster renders an `available` or `dormant` section
- **AND** each dormant row includes the connector's display name, its channel,
  and a connect action
- **AND** the connect action links to `/secrets?focus=u:<provider>` (the
  catalog's own `provider` field), deep-linking straight to that provider's
  credential entry instead of the bare `/secrets` page
- **AND** no per-row description line restates the section eyebrow (the
  discovery catalog carries no per-connector one-liner to show instead)

#### Scenario: Operational warning does not rewrite connector health

- **WHEN** a connector summary carries an `operational_warnings` entry while
  its transport state and liveness remain healthy/online
- **THEN** the connector appears in the attention strip with an operational
  warning label
- **AND** the full warning is readable on the roster row
- **AND** the row's health verdict remains online rather than being rewritten
  as degraded or error
- **AND** if the diagnostic source's additive availability flag is explicitly
  `false`, the roster names that degraded source instead of treating missing
  warnings as an all-clear

### Requirement: Connector Detail

The connector detail route SHALL render a two-zone operational detail page for
one connector endpoint.

It SHALL include:

- header band with large channel glyph, display headline, mono meta line, and
  purpose paragraph;
- reauth callout when the connector requires reauthorization;
- KPI strip, 24h histogram, recent events, and incident list;
- OAuth scope list when the connector supports OAuth scope introspection;
- schedule, routing rules, config fields, and safe action controls.

#### Scenario: Reauth callout follows connector auth state

- **WHEN** the connector detail response says auth requires reauthorization
- **THEN** the detail page renders a bordered reauth callout with explanatory
  copy and a reauthorize action
- **AND** successful reauthorization updates the auth state and clears the
  callout on refresh
- **AND** unsupported or unavailable OAuth scope state is rendered explicitly
  rather than hidden

#### Scenario: Scope list consumes the OAuth scope capability

- **WHEN** `connector-oauth-scope-surface` fields are available on the connector
  detail response
- **THEN** the detail page renders per-scope status, scope name, verdict, and
  explanatory note
- **AND** no access token, refresh token, or credential secret appears in the
  response or UI

### Requirement: Ingestion-Originated OAuth page_of_origin Contract

Any recovery control initiated from `/ingestion/connectors` SHALL first resolve
the connector's real recovery capability through one shared typed resolver.
The resolver SHALL be an allowlist: a `connector_type` is registry data, not an
OAuth provider identifier, and SHALL NOT be interpolated into an OAuth URL.

The resolver SHALL return exactly one of the following outcomes:

- **Generic Google OAuth:** `google`, `gmail`, `google_calendar`,
  `google_drive`, and `google_health` use the registered `google` OAuth
  provider. Google Health SHALL include `scope_set=health`.
- **Connector-owned Passport:** `spotify` navigates in-app to
  `/secrets?focus=u:spotify`. Its Passport projection owns the connect or
  reconnect control and delegates that control to the Spotify connector PKCE
  endpoint; it SHALL NOT construct a generic OAuth URL.
- **Passport pairing:** `whatsapp` and `whatsapp_user_client` navigate in-app
  to `/secrets?focus=u:whatsapp`; they SHALL NOT construct an OAuth URL.
- **Unsupported:** every other or unknown connector type renders a clear
  unavailable explanation with no recovery link and no network request.

The API SHALL normalize the scope carrier's stored
`expired | rotation-needed` → `needs_reauth` before this typed recovery
resolver runs, while preserving the stored cause as `auth.recovery_reason`.
Only the normalized `needs_reauth` SHALL create an interactive recovery
control. Generic Google OAuth then follows the registered generic flow;
Spotify follows its connector-owned Passport/PKCE flow. `unsupported`
non-OAuth or unknown connector types remain unavailable with no recovery link
and no network request. Other auth states remain informational.

A generic Google OAuth outcome SHALL stamp `page_of_origin=ingestion` in the
OAuth state token by passing it as a query parameter to
`GET /api/oauth/google/start`. It SHALL preserve an available
`connector_detail_path`, and it SHALL preserve `force_consent` when the
initiating surface requests fresh consent. Spotify's connector-owned PKCE
state and return target are not generic OAuth state.

The generic Google OAuth callback routes the post-dance redirect based on
`state.page_of_origin`; that callback and its routing table are owned by
`dashboard-api` (Requirement: OAuth Per-Provider Generalisation) and
`butler-secrets` (Requirement: Cross-Page Reauth Bookkeeping). This requirement
owns only the `/ingestion/connectors` side. For the Google contract to function:

1. The ingestion reauth initiation MUST pass `page_of_origin=ingestion` as a query
   parameter to `GET /api/oauth/google/start`.
2. The OAuth state token MUST carry `page_of_origin` through the dance.
3. The callback MUST redirect to `/ingestion/connectors` when `state.page_of_origin`
   is `ingestion`.

Spotify is not a generic OAuth provider; its connector-owned recovery boundary
is owned by `dashboard-spotify-setup` (Requirement: Connector-Owned Spotify
OAuth 2.0 PKCE Authorization Flow) and bound on this surface by Requirement:
Connector-owned Spotify recovery.

#### Scenario: Ingestion Google reauth stamps page_of_origin

- **WHEN** the owner clicks the reauthorize action on a connector detail page under
  `/ingestion/connectors` for a Google-backed connector
- **THEN** the generic Google OAuth recovery outcome calls
  `GET /api/oauth/google/start?...&page_of_origin=ingestion`
- **AND** the OAuth state token carries `page_of_origin=ingestion` through the dance
- **AND** on successful OAuth callback the browser is redirected to `/ingestion/connectors`
  (NOT to `/secrets`)

### Requirement: Connector-owned Spotify recovery

Spotify recovery from `/ingestion/connectors` SHALL open the content-blind,
connector-owned Passport projection at `/secrets?focus=u:spotify`. The
projection's action SHALL call `POST /api/connectors/spotify/oauth/start`,
and the connector callback is `GET /api/connectors/spotify/oauth/callback`.
This is the sole production Spotify recovery route. Spotify access and refresh
tokens are identity-bound RFC 0006 Tier 2 credentials: the connector-owned
callback stores them in `public.entity_info` on the owner entity, and
connector/runtime reads use `resolve_owner_entity_info()`. The Passport
projection presents closed recovery state only; it is not a secret authority.
The connector-owned Spotify OAuth lifecycle is the sole authority for those
Tier 2 rows: the callback is the sole initial token-creation writer, connector
refresh is the only permitted subsequent update, and connector disconnect is
the only permitted delete.

#### Scenario: Spotify recovery enters Passport before PKCE

- **WHEN** the owner clicks a Spotify recovery control from
  `/ingestion/connectors`
- **THEN** the dashboard SHALL navigate in-app to `/secrets?focus=u:spotify`
- **AND** it SHALL NOT invoke or construct `/api/oauth/spotify/start` or any
  generic OAuth Spotify URL
- **AND** the Passport projection SHALL render only its content-blind
  connector-owned state and capability evidence before the owner chooses a
  connector action

#### Scenario: Passport action delegates to the connector

- **WHEN** the owner chooses the Spotify projection's connect or reconnect
  action
- **THEN** the action SHALL call `POST /api/connectors/spotify/oauth/start`
- **AND** the resulting callback SHALL be handled by
  `GET /api/connectors/spotify/oauth/callback`
- **AND** the callback SHALL persist identity-bound access and refresh tokens
  only to the secured owner `public.entity_info` authority, with subsequent
  reads through `resolve_owner_entity_info()` rather than `CredentialStore`
- **AND** neither action SHALL create or use a generic OAuth Spotify state
  entry, route, or callback

#### Scenario: WhatsApp recovery opens Passport pairing

- **WHEN** a `needs_reauth` WhatsApp or WhatsApp user-client connector requests recovery
- **THEN** the dashboard SHALL navigate in-app to `/secrets?focus=u:whatsapp`
- **AND** it SHALL NOT construct or request `/api/oauth/whatsapp/start` (or an
  OAuth URL derived from the connector type)

#### Scenario: Unsupported connector recovery is static and truthful

- **WHEN** a `needs_reauth` connector has no registered generic OAuth,
  connector-owned Passport, or Passport-pairing recovery capability
- **THEN** the dashboard SHALL render an unavailable explanation
- **AND** it SHALL render no recovery link or button
- **AND** it SHALL issue no recovery network request

#### Scenario: Non-reauth status is not a recovery action

- **WHEN** a connector auth state is not `needs_reauth`
- **THEN** its roster and detail status remain noninteractive

#### Scenario: Post-recovery connector state reflects new credential

- **WHEN** a generic Google OAuth callback redirects back to
  `/ingestion/connectors`, or the owner later returns there after a successful
  Spotify connector callback
- **THEN** the connectors roster and the previously-reauthorizing connector detail
  both reflect the updated auth state within the standard TanStack Query refresh
  interval
- **AND** the reauth callout is no longer rendered (auth state is now `ok`)

### Requirement: Filters Pipeline

The `/ingestion/filters` route SHALL explain how events earn dispatch through
the ingestion pipeline.

It SHALL include:

- header with event count and range;
- five-gate diagram for `accept`, `dedupe`, `tier`, `route`, and `execute`;
- honest proportional funnel that distinguishes drops from preserved events;
- one gate section per pipeline stage;
- rule rows grouped under the appropriate gate;
- code-resident behavior notes for stages without rules;
- priority senders data block;
- channel defaults data block;
- archived or disabled rules section;
- add-rule and open-DSL actions.

#### Scenario: Gate diagram explains losses and preserved events

- **WHEN** pipeline stats are available
- **THEN** each gate displays input count, output count, and any drop or
  preserve delta
- **AND** the route gate distinguishes preserved-without-dispatch events from
  hard drops
- **AND** the funnel proportions correspond to the returned counts

#### Scenario: Priority senders are data, not hidden rules

- **WHEN** priority contacts exist
- **THEN** the route renders them in a first-class priority senders block
- **AND** each row shows contact, channel, target butler, added timestamp, last
  seen state, and edit/remove controls
- **AND** mutations emit audit entries

#### Scenario: Channel defaults are explicit

- **WHEN** channel-default data exists
- **THEN** the route renders each channel's unmatched-event policy and note
- **AND** edits validate the per-channel schema before mutation
- **AND** mutation failures are visible and do not optimistically hide the
  previous policy

### Requirement: Data States and Robustness

Every ingestion redesigned surface SHALL have explicit loading, empty,
partial-error, and unavailable states. Skeletons may only be transient loading
states. A surface SHALL NOT be considered complete if it remains a skeleton or
fake fixture when live data is unavailable.

#### Scenario: Partial backend failure preserves usable sections

- **WHEN** the Timeline events endpoint succeeds but replay history fails for
  one expanded event
- **THEN** the ledger remains usable
- **AND** only the replay-history tab shows an error or unavailable state
- **AND** the error state identifies the failed surface

#### Scenario: Metrics unavailable is distinct from zero

- **WHEN** aggregate metrics cannot be loaded
- **THEN** KPI, sparkline, and pipeline surfaces render an unavailable state
- **AND** they do not render zero values unless the API explicitly reports zero

### Requirement: Visual and Route Verification

The ingestion redesign SHALL NOT be accepted without committed verification
evidence.

Verification SHALL include:

- route smoke coverage for all ingestion routes;
- legacy `?tab=` redirect coverage;
- component or DOM assertions that old card/tab shells are absent from the
  redesigned primary routes;
- desktop and mobile screenshots of the live implementation;
- prototype reference screenshots or a documented deterministic fallback if
  the prototype bundle cannot render in headless automation;
- an epic report mapping each prototype obligation to pass, deliberate
  deviation, or follow-up.

#### Scenario: Final reconciliation report gates closure

- **WHEN** the implementation beads are complete
- **THEN** a report under `docs/reports/` maps the prototype obligations to live
  evidence
- **AND** the report includes links or paths to screenshot artifacts
- **AND** any deliberate deviation has a spec-backed reason or an open follow-up
  bead
- **AND** the OpenSpec change is not archived until this report exists

### Requirement: Connector Archive Review Queue

The connectors surface SHALL offer a flag-only archive REVIEW QUEUE that
suggests superseded endpoint identities for archiving, without ever
auto-archiving them. `GET /api/ingestion/connectors/summaries` SHALL compute a
read-only `archive_candidate` boolean per connector, `true` only for an active
(non-archived) identity that BOTH:

- last heartbeated strictly more than 30 days ago, AND
- has at least one other identity of the same `connector_type` that is currently
  `online` and not archived (a "newer online sibling").

The queue is a SUGGESTION and SHALL NOT change the fleet signal:

- `archive_candidate` SHALL NOT contribute to the fleet-health rollup
  `GET /api/ingestion/connectors/cross-summary` or to alerting — those exclude
  only `archived` identities.
- A candidate SHALL remain in the active roster with its true (offline) liveness
  and SHALL NOT be filed as merely an archive candidate; a genuinely-failing
  live connector (not offline for 30+ days) SHALL never be flagged.
- The degraded-mode envelope (`aggregates_available` /
  `device_liveness_available` / `hourly_events_available`) SHALL keep its
  existing shape and genuine-failure-only semantics.

The dashboard SHALL surface candidates as a review queue distinct from the
active roster and the archived section, each candidate offering a one-click
archive that reuses the existing audit-logged archive endpoint
(`POST /api/ingestion/connectors/{type}/{identity}/archive`) — archival stays a
human action.

#### Scenario: Offline identity with a newer online sibling is a candidate

- **WHEN** an active identity last heartbeated more than 30 days ago **AND**
  another identity of the same `connector_type` is currently `online`
- **THEN** the `summaries` endpoint flags that identity `archive_candidate: true`
- **AND** the roster lists it in the archive review queue with a one-click
  archive action wired to the archive endpoint
- **AND** the identity still appears in the active roster with its true offline
  liveness

#### Scenario: Quiet identity with no online sibling is not a candidate

- **WHEN** an active identity is offline for more than 30 days but no other
  identity of the same `connector_type` is currently `online`
- **THEN** it is NOT flagged `archive_candidate`, so a merely-quiet connector is
  never suggested for archiving

#### Scenario: Review queue does not affect fleet health

- **WHEN** the fleet-health rollup endpoint aggregates connector liveness
- **THEN** `archive_candidate` has no effect on the online/stale/offline counts
- **AND** the degraded-mode envelope flags are unchanged by the candidate
  computation

#### Scenario: Exactly 30 days offline is not yet a candidate

- **WHEN** an active identity's last heartbeat is exactly 30 days old
- **THEN** it is NOT flagged `archive_candidate` (the offline-age test is strict
  `> 30d`)

### Requirement: Archived Connector Identities

Superseded or dead connector endpoint identities SHALL be archivable via a soft
`archived_at` state on `connector_registry`, distinct from the `deleted_at`
disconnect soft-delete. An archived identity is retained (never deleted, because
ingestion history still references it) but is separated from the active fleet:

- The `/ingestion/connectors` roster SHALL group archived identities into a
  collapsed "archived" section, distinct from the active roster and the dormant
  section, with each archived row linking to that identity's connector detail so
  its history stays reachable.
- Archived identities SHALL NOT contribute to the active roster's attention
  strip or KPI band.
- The fleet-health rollup `GET /api/ingestion/connectors/cross-summary` SHALL
  exclude archived identities from its online/stale/offline counts, so a
  permanently-offline superseded identity stops dragging fleet health down.
- Archiving SHALL be reversible (an unarchive path restores the identity to the
  active roster) and SHALL be a distinct state from `degraded`/`offline`:
  archiving SHALL NOT be applied to, and SHALL NOT mask, a genuinely-failing
  *live* connector, which remains in the active roster.

#### Scenario: Archived identity is grouped, not deleted

- **WHEN** a connector endpoint identity has `archived_at` set and `deleted_at`
  is null
- **THEN** the `summaries` endpoint still returns it, flagged `archived: true`
  with its `archived_at` timestamp
- **AND** the roster renders it in a collapsed "archived" section rather than an
  active row
- **AND** its row links to the connector detail route so events and incidents
  remain reachable

#### Scenario: Archived identities do not drag fleet health down

- **WHEN** the fleet-health rollup endpoint aggregates connector liveness
- **THEN** archived identities are excluded from the online/stale/offline counts
- **AND** a genuinely-failing live connector is NOT archived and still counts
  toward (and surfaces in) the fleet-health signal

#### Scenario: Degraded-mode envelope is unchanged by archiving

- **WHEN** the `summaries` or `cross-summary` endpoints respond
- **THEN** the `aggregates_available` / `device_liveness_available` /
  `hourly_events_available` degraded-mode flags keep their existing shape and
  genuine-failure-only semantics
- **AND** archiving never causes a genuinely-unreachable source to render as an
  honest empty/all-clear result

### Requirement: Fleet health counts executable runtime instances only

The connectors roster, its attention strip, its fleet-liveness KPIs, and the
cross-connector rollups SHALL count rows whose persisted `operational_role` is
`runtime_instance`, and no others.

#### Scenario: Checkpoint rows are not connectors

- **WHEN** the registry holds one online runtime instance and several
  `checkpoint` rows belonging to it
- **THEN** the roster SHALL list one connector
- **AND** the fleet total, online, stale, and offline counts SHALL each reflect
  that single runtime instance
- **AND** no checkpoint SHALL appear as an offline connector, contribute message
  counters to the fleet error rate, or occupy a slot in the attention strip

#### Scenario: A dead runtime instance is still reported

- **WHEN** a `runtime_instance` row has not heartbeated within the offline
  threshold
- **THEN** it SHALL be counted offline

Excluding storage rows SHALL NOT suppress a genuinely dead process.

### Requirement: Checkpoint history is inspectable under its parent

Checkpoint records SHALL be returned nested under the runtime instance that owns
them, labelled by the stream they track, and SHALL carry no liveness, state, or
health of their own.

#### Scenario: Cursors are nested and labelled

- **WHEN** a connector's checkpoints are returned
- **THEN** each record SHALL appear under its parent connector
- **AND** its label SHALL be the part of the cursor key its parent identity does
  not already account for
- **AND** the record SHALL carry no liveness or state field

#### Scenario: Two accounts never collect each other's cursors

- **WHEN** two identities of the same `connector_type` each own checkpoints
- **THEN** grouping SHALL be keyed on
  `(connector_type, parent_endpoint_identity)`
- **AND** each account SHALL show only its own records

#### Scenario: A checkpoint with no resolvable parent stays visible

- **WHEN** a checkpoint records no parent, or names a parent with no registry
  row
- **THEN** it SHALL be returned in a distinct unparented collection
- **AND** the dashboard SHALL surface that collection

An orphaned cursor is a real condition. Dropping it would trade one
invisibility for another.

### Requirement: Unknown classification is a named unavailable state

A row whose `operational_role` is `unknown` SHALL report a distinct
`unclassified` liveness. It SHALL NOT be reported as active or healthy, and
SHALL NOT be inferred into `offline`.

#### Scenario: An unclassified record reports its own state

- **WHEN** a registry row's role has not been established
- **THEN** its `liveness` SHALL be `unclassified`
- **AND** the roster SHALL render that verdict rather than an online, offline,
  or healthy one

Nothing has claimed the row as a process, so there is no heartbeat contract to
measure it against; naming the gap is the only honest verdict.

#### Scenario: Unclassified records are counted apart from the fleet

- **WHEN** unclassified records are present
- **THEN** they SHALL be reported in their own count
- **AND** they SHALL NOT be included in the fleet total, online, stale, or
  offline counts
- **AND** the roster SHALL still list them, so an unclassified record is
  investigated rather than silently dropped

#### Scenario: A degraded source never fabricates a classification

- **WHEN** the registry query itself fails
- **THEN** the response SHALL set `connector_registry_available` to `false`,
  return an empty connector list, and report zero — including a zero
  unclassified count — rather than a fabricated roster

### Requirement: Canonical Connector Dashboard API Namespace

Every dashboard connector read or settings update SHALL use the
`/api/ingestion/connectors` namespace. The role-aware `summaries` response is
the sole connector-list source for the Timeline, roster, and System topology;
detail, statistics, and settings use the corresponding canonical connector
resource routes. The dashboard SHALL NOT fall back to or request
`/api/switchboard/connectors`.

#### Scenario: Timeline attention uses runtime-authoritative summaries

- **WHEN** the Timeline, its channel picker, or its verdict needs connector
  state
- **THEN** it reads `GET /api/ingestion/connectors/summaries`
- **AND** checkpoint rows and archived identities do not contribute to its
  attention list or channel choices
- **AND** an unavailable summaries source is rendered as unavailable rather
  than replaced by a raw-registry fallback

#### Scenario: Connector detail uses canonical subresources

- **WHEN** the owner opens a connector detail route
- **THEN** its detail reads use
  `GET /api/ingestion/connectors/{type}/{identity}`
- **AND** its histogram reads
  `GET /api/ingestion/connectors/{type}/{identity}/stats`
- **AND** a settings update uses
  `PATCH /api/ingestion/connectors/{type}/{identity}/settings`
- **AND** the detail, statistics, and settings responses retain their existing
  envelope, credential-masking, and archived-history semantics

#### Scenario: Legacy connector namespace is absent

- **WHEN** a client requests any `/api/switchboard/connectors` path after the
  migration
- **THEN** the dashboard API does not expose a route, redirect, alias, or
  compatibility wrapper at that path
- **AND** clients use the canonical ingestion connector routes instead

### Requirement: Bounded Timeline Read Work

Timeline reads SHALL share a bounded admission limit per API application,
with finite admission and execution deadlines. Exhausted admission or an
execution deadline SHALL return HTTP 503 with a retry hint. Disconnected
readers SHALL release their in-flight read work. Replay and other mutations
SHALL retain their existing transaction and audit lifecycle.

#### Scenario: Timeline readers saturate their admission limit

- **WHEN** concurrent Timeline reads fill the admission limit
- **THEN** additional readers wait only for the bounded admission interval
- **AND** exhausted readers receive HTTP 503 with `Retry-After`
- **AND** unrelated dashboard routes do not queue on the Timeline admission limit

#### Scenario: Abandoned reads release capacity

- **WHEN** a reader disconnects or a read exceeds its execution deadline
- **THEN** the in-flight read is cancelled and its admission slot is released
- **AND** categorical outcome, admission-wait and execution-duration metrics are recorded
- **AND** metrics contain no event IDs, payloads or filter values

### Requirement: Timeline Refresh Does Not Multiply Historical Reads

The live head SHALL refresh independently of already loaded historical pages.
Paging into history SHALL retain a stable snapshot and retry cursor, while
new head arrivals remain discoverable. Superseded HTTP work SHALL receive
cancellation signals. Speculative row hover or focus SHALL NOT invoke an
audited event-detail read; activating the drawer retains its normal access.

#### Scenario: A reader has loaded several pages

- **WHEN** polling or an ingestion notification refreshes the ledger
- **THEN** only the live head is automatically fetched
- **AND** loaded historical pages remain in place
- **AND** new arrivals can be revealed through an explicit return-to-live action

#### Scenario: A burst of ingestion notifications arrives

- **WHEN** several ingestion notifications arrive in a short fixed window
- **THEN** the ledger and aggregate refreshes are coalesced
- **AND** unrelated historical details, replay history and audited payloads are not refetched
- **AND** session lifecycle notifications still refresh session-dependent evidence
- **AND** reconnect replay and fallback polling preserve eventual freshness

#### Scenario: Drawer reads only consumed data

- **WHEN** the owner opens the event drawer
- **THEN** it reads session lineage without an unused duplicate rollup request
- **AND** changing filters or leaving the view cancels superseded reads

### Requirement: Passive Timeline Refresh Is Non-Disruptive
The Timeline ledger SHALL distinguish stale placeholder rows during a changed
filter from a same-query live background refresh.

#### Scenario: Stream-triggered refresh retains ledger focus
- **WHEN** an active Timeline query is invalidated by a live ingestion event or
  periodic refresh while it already has current-key data
- **THEN** the ledger remains fully usable and at normal opacity
- **AND** the existing freshness/status surface continues to communicate live
  state without stealing focus or blocking input

#### Scenario: Filter transition marks placeholder rows
- **WHEN** a changed Timeline filter retains prior rows as placeholder data
- **THEN** the ledger MAY visibly distinguish those stale rows until the new
  query resolves
- **AND** pagination loading remains independently visible without dimming the
  existing ledger

### Requirement: Replay Controls Respect Server Policy
Timeline replay controls SHALL require both a replayable status and
server-derived replay-safety evidence.

#### Scenario: Unsafe event remains visible but cannot be selected
- **WHEN** a filtered, error, or failed row has a non-actionable replay policy
- **THEN** its explanatory state remains visible
- **AND** it is excluded from select-all and bulk replay
- **AND** row and drawer replay actions are disabled or absent with a concise
  reason

#### Scenario: Stale replay policy rejection recovers selection
- **WHEN** a bulk replay request receives a replay-safety HTTP 409 after the
  selection was made
- **THEN** the Timeline offers the existing one-click action to deselect
  exactly the ineligible events

### Requirement: Timeline Row Replay Lifecycle

A Timeline row's replay control SHALL follow the row through its replay
lifecycle, in addition to the eligibility rules of Requirement: Replay
Controls Respect Server Policy. Activating replay calls
`POST /api/ingestion/events/{id}/replay`. A `replay_failed` row offers the
same action labelled as a retry.

#### Scenario: Accepted replay updates the row optimistically

- **WHEN** the owner replays an eligible row and the API accepts the request
- **THEN** the row immediately shows `replay pending`
- **AND** its replay control is replaced by a non-interactive pending indicator
  until the server reports a new status

#### Scenario: Pending and settled rows expose no replay control

- **WHEN** a row's status is `replay_pending`
- **THEN** it shows a pending indicator and no clickable replay control
- **WHEN** a row's status is `ingested` or `replay_complete`
- **THEN** it renders no replay control

#### Scenario: Rejected replay leaves the row unchanged

- **WHEN** the replay request returns HTTP 409 or another error
- **THEN** a toast states the error message
- **AND** the row's status remains unchanged

### Requirement: Timeline Merges Ingested and Filtered Events

The Timeline ledger SHALL present events from `public.ingestion_events` and
`connectors.filtered_events` as one list ordered by `received_at` descending,
with no visual distinction by source table.

#### Scenario: Unified ordering

- **WHEN** the Timeline loads
- **THEN** events from both sources are interleaved by `received_at DESC`
- **AND** the row treatment does not reveal which table an event came from

#### Scenario: Filtered events map onto ledger fields

- **WHEN** a row comes from `connectors.filtered_events`
- **THEN** its identifier is the filtered event's id, its channel is
  `source_channel`, and its sender is `sender_identity`
- **AND** tier, tokens, and cost render as an em dash because no ingestion tier
  was assigned and no session was spawned

#### Scenario: Status filter chips select the ledger statuses

- **WHEN** the owner toggles Timeline status chips
- **THEN** the request carries the selected statuses as a comma-separated
  `statuses=` parameter (a single `status=` value is also accepted)
- **AND** the ledger resets to its first page

### Requirement: Connector aggregate availability is rendered as a data state

The ingestion dashboard SHALL preserve the connector aggregate API's
availability state.  A response with `meta.aggregates_available=false` SHALL
render an explicit unavailable/degraded state for the affected aggregate
surface and SHALL NOT be presented as an empty or zero-valued connector
summary.  A measured zero SHALL remain renderable only when the API explicitly
reports that the aggregate source is available.

#### Scenario: Unavailable connector counters are not rendered as zero

- **WHEN** the connector aggregate response reports
  `meta.aggregates_available=false` because no usable `*_total` sample exists
- **THEN** the dashboard names the aggregate source as unavailable or degraded
- **AND** it does not render the affected count as `0` or use it in an
  all-clear KPI

#### Scenario: A measured empty aggregate remains distinct from unavailable

- **WHEN** the aggregate source is available and reports no matching events
- **THEN** the dashboard may render the measured empty state or zero count
- **AND** it does not replace that state with an unavailable error

#### Scenario: An absent fanout metric is unavailable

- **WHEN** the exact-family availability probe finds no live
  `butlers_switchboard_subroute_dispatched_total` series with bounded
  `source="connector"` provenance and a non-empty `destination_butler`
- **THEN** the API reports `meta.aggregates_available=false`
- **AND** the dashboard renders the routing distribution as unavailable rather
  than a measured empty state

#### Scenario: Exact endpoint fanout stays out of metric labels

- **WHEN** the fanout endpoint returns per-connector and per-endpoint rows
- **THEN** those exact dimensions come from the sessions-to-ingestion-events DB
  projection
- **AND** raw connector or endpoint identities do not become OTel metric labels
- **AND** a failed DB fan-out leg reports `meta.aggregates_available=false`

#### Scenario: A routing distribution requires queried DB targets

- **WHEN** the producer is live but no DB target was queried
- **THEN** the API reports `meta.aggregates_available=false`, not a measured empty distribution
- **AND** one or more successful target queries returning zero rows, with no failed targets, reports a measured empty distribution
- **AND** a failed target query reports `meta.aggregates_available=false` while preserving rows from successful targets

### Requirement: Filter control contract on sub-routes

Filter controls that write their selection into the URL SHALL do so through the
query string so a link can be shared and reloaded to the same view. The
parameter name `tab` SHALL NOT be reused for any filter, sort, or pagination
control; it is reserved for the legacy compatibility shim.

On the Timeline route the URL SHALL carry the time range, the free-text search
term, the selected channel set, the scoped-minute selection with its bucket
width, and the expanded event. Each SHALL be read back from the URL on mount so
a reload restores the same view. The free-text term SHALL be debounced before
being written so that typing does not produce a history entry per keystroke;
every other control SHALL write immediately. An empty search term SHALL remove
its parameter rather than write an empty value.

Changing the range, committing a settled debounced search (including clearing
it), changing the channel set, selecting or clearing a minute scope, and
opening or closing an event drawer SHALL push a URL history entry. Explicitly
clearing the trace filter SHALL also push an entry. Browser back SHALL return
to the preceding URL selection; mount or reload SHALL hydrate its controls as
specified above. This does not assert additional same-mounted popstate
synchronization for local range or search state.

The status-chip and active saved-view mirroring effect SHALL replace the
current entry. That mirroring creates no back step for the immediately prior
mirrored statuses or view identity. A custom saved view may separately apply
range, search or channels through the push interactions above; its subsequent
statuses/view mirror still replaces that resulting entry. Legacy route/tab
normalization and consumed OAuth markers SHALL likewise replace the current
entry, rather than add a redirect or one-shot-marker back step.

The Timeline SHALL also carry `statuses` and `view` in the URL, parse them on
mount, and mirror subsequent changes with replacement history. Default
statuses and the default `all` view SHALL be omitted from the canonical URL.
Unknown statuses SHALL be named and ignored, never expanded into invented
known statuses. A link to an unresolved custom saved-view id SHALL retain its
explicit filters and expose the unresolved view honestly; the id does not
transfer the other owner's saved-view contents. The Connectors roster,
connector detail and Filters pipeline routes have no additional URL-backed
filter state specified here.

#### Scenario: Filter state preserved in URL

- **WHEN** the owner changes the range, search term, channel set, or minute
  scope on the Timeline
- **THEN** the URL query string is updated with the selected value
- **AND** reloading the page restores the same selection

#### Scenario: Tab key is not reused for filter state

- **WHEN** any filter, sort, or pagination control writes to the URL
- **THEN** the parameter name `tab` is not used

#### Scenario: Search term is debounced

- **WHEN** the owner types continuously into the Timeline search box
- **THEN** the URL is written once after the input settles, not once per
  keystroke

#### Scenario: Empty search removes its parameter

- **WHEN** the owner clears the search box
- **THEN** the search parameter is removed from the URL rather than set empty

#### Scenario: Filter changes are navigable

- **WHEN** the owner changes the range, commits a settled debounced search,
  changes channels, selects or clears minute scope, opens or closes an event
  drawer, or explicitly clears trace, and then presses back
- **THEN** the pushed history entry returns to the preceding URL selection
- **AND** mounting or reloading that URL hydrates its specified controls
- **AND** this push-navigation species excludes replacement-only statuses/view
  mirroring, legacy normalization and consumed OAuth markers

#### Scenario: One-shot parameter strips replace

- **WHEN** an inbound OAuth error marker is consumed and removed
- **THEN** the history entry is replaced rather than pushed
- **WHEN** the owner explicitly clears the trace filter
- **THEN** the history change pushes so back can restore the trace

#### Scenario: URL-backed status and view identity are restored honestly

- **WHEN** a Timeline link carries `statuses` and `view`
- **THEN** the recipient restores the supported statuses and view identity,
  alongside range, search, channels, scope and open event
- **AND** an unresolved custom view is named without fabricating its contents
- **WHEN** the status-chip or active saved-view mirroring effect updates
  `statuses` or `view`
- **THEN** it replaces the current history entry rather than pushes a new one
- **AND** back does not restore the immediately prior mirrored statuses or
  view identity through an entry that mirroring did not create

### Requirement: Connector roster list summary-only polling

The Connectors roster SHALL populate its list from a single summary endpoint
and SHALL NOT mount a per-connector detail query for any row. A roster of N
connectors SHALL therefore cost one request per poll, not N. The summary
endpoint SHALL be database-sourced with no Prometheus dependency, so the roster
still renders when the metrics backend is down. Polling SHALL be on a fixed
interval; the roster SHALL NOT poll faster than once per 30 seconds.

The available-connector catalogue, which describes connector types rather than
live state, SHALL NOT use a refetch interval. Its query SHALL use the existing
60-second stale time and 120-second garbage-collection time. This is absence of
polling, not a prohibition on the query library's focus/remount/invalidation
refetches once data is stale.

#### Scenario: Roster loads from the summary endpoint

- **WHEN** the Connectors roster mounts
- **THEN** it issues one request for the connector summaries
- **AND** it issues no per-connector detail request

#### Scenario: Roster polling interval

- **WHEN** the roster is left open
- **THEN** the summary query refetches on a fixed interval no faster than once
  per 30 seconds

#### Scenario: Roster renders without Prometheus

- **WHEN** the metrics backend is unavailable
- **THEN** the roster still renders, because every summary field is
  database-sourced

#### Scenario: Catalogue is fetched, not polled

- **WHEN** the available-connector catalogue is loaded
- **THEN** it uses the query cache with no refetch interval
- **AND** ordinary stale-query refetch semantics remain supported

### Requirement: Connector routing-rule deep-link fidelity

Every connector-detail routing-rule row SHALL link to `/ingestion/filters?rule=<URL-encoded id>` for that exact rule. Filters SHALL interpret `rule` only as a navigational focus target and SHALL NOT mutate connector or rule state while resolving it. The target SHALL be compared by exact decoded id against complete successful non-archived (including disabled) and archived reads. Filters SHALL reveal, visibly highlight, scroll into view and accessibly focus only that exact row once per target change, following dashboard-design-language Interaction Affordances. This requirement composes with Connector Detail, Filters Pipeline and the active restore-ingestion-console-spec-coverage change.

#### Scenario: Active rule target is exact

- **WHEN** the owner follows a connector rule link and both rule reads complete successfully
- **THEN** Filters decodes the id once and reveals, highlights, scrolls to and focuses that exact non-archived rule row, including a disabled rule
- **AND** other rows do not receive the target highlight or focus
- **AND** the row has an accessible name and visible focus and selection affordances
- **AND** no rule or connector mutation is issued

#### Scenario: Archived target arrives asynchronously

- **WHEN** the exact target exists in an archived response that finishes after the active read
- **THEN** Filters waits for the complete successful reads, expands the archived section and highlights, scrolls to and focuses that exact row
- **AND** the rule remains archived and no restore is issued

#### Scenario: Target is verified absent

- **WHEN** both complete rule reads succeed and neither contains the target id
- **THEN** Filters announces that the rule no longer exists
- **AND** no different rule is selected or focused

#### Scenario: Rule reads are pending or unavailable

- **WHEN** either rule read is pending, incomplete or failed, including a failed refresh that retains stale rows
- **THEN** Filters does not declare the rule missing and does not focus a stale match
- **AND** pending reads show a loading status and failed or incomplete reads show an unavailable status with retry
- **AND** successful retry resolves the exact target or verified absence

#### Scenario: Focus follows target changes without interrupting the owner

- **WHEN** the owner changes the decoded target id, or removes and later re-adds it
- **THEN** Filters permits one reveal, scroll and focus move for the new target after complete successful reads
- **AND** repeated links to the same target, query refetches and archived re-expansion do not steal focus after that move
- **AND** no filter or server state is changed by navigation

### Requirement: Timeline bearer scrub estimates

The /ingestion Timeline SHALL show a compact optional bearer scrub section
following its existing selected 1h/24h/7d range. It SHALL read the flat pipeline
response through the existing getPipelineStats/usePipelineStats path and render
stable Auth codes, Reset links and Magic links labels with finite non-negative
operation estimates. A measured zero is valid only when bearer_scrub_available
is true and all three counts are readable. The section SHALL use Dispatch
eyebrow styling, tabular numerals and accessible source text naming Prometheus
and fresh Switchboard scrub estimates, including attempts rather than unique
accepted messages or false positives. No new route, control or write is required.

Loading SHALL be acknowledged without blocking the ledger or range control.
Request errors, unavailable scrub fields and absent legacy fields SHALL render
a named unavailable source state, never zero counts or an all-clear. Existing
funnel, backlog, verdict, freshness and ledger behavior SHALL remain independent.

#### Scenario: Selected range controls scrub estimates

- **WHEN** the owner changes the Timeline's existing range
- **THEN** the scrub section requests the matching pipeline window and displays its three estimates
- **AND** the existing ledger, freshness and verdict behavior remains usable

#### Scenario: Unavailable scrub source is explicit

- **WHEN** loading, request failure, source unavailability or legacy missing fields prevent reading counts
- **THEN** the section acknowledges loading or names Prometheus scrub metrics as unavailable
- **AND** it does not substitute zero or an all-clear

#### Scenario: Readable zero is an operation measurement

- **WHEN** the API confirms available zero scrub estimates
- **THEN** the section renders zero for each closed kind with its operation-estimate explanation

### Requirement: OAuth reauth lifecycle authority

The `/ingestion/connectors` recovery resolver SHALL assign each `reauth`
interaction to the durable authority path defined by
`connector-oauth-scope-surface/spec`. Only generic OAuth reauth SHALL invoke
the Approvals module and emit the generic reauth audit sequence. Spotify and
non-OAuth recovery SHALL remain outside that generic approval path.

Before the typed recovery resolver runs, the API SHALL normalize stored scope
status `expired | rotation-needed` → `needs_reauth` and preserve the stored
cause as `auth.recovery_reason`. The typed recovery resolver therefore retains
one interactive state: generic OAuth selects the Approvals-gated generic flow,
Spotify selects its connector-owned Passport/PKCE flow, and `unsupported`
non-OAuth connectors remain non-interactive.

#### Scenario: Generic OAuth reauth is Approvals-gated

- **WHEN** an owner invokes reauth for a generic OAuth-bound connector other
  than Spotify
- **THEN** the reauth handler SHALL submit the generic OAuth request to the
  Approvals module before it delegates to the generic OAuth flow defined by
  `connector-oauth-scope-surface/spec`
- **AND** the generic reauth audit sequence SHALL be emitted only for that
  generic OAuth request
- **AND** the production generic OAuth provider registry SHALL remain
  Google-only

#### Scenario: Spotify reauth stays connector-owned

- **WHEN** the recovery resolver identifies a Spotify connector
- **THEN** it SHALL navigate to `/secrets?focus=u:spotify`
- **AND** the Passport projection's action SHALL call
  `POST /api/connectors/spotify/oauth/start`
- **AND** Spotify access and refresh tokens SHALL remain RFC 0006 Tier 2
  credentials stored in `public.entity_info` on the owner entity and resolved
  via `resolve_owner_entity_info()`; the content-blind Passport projection is
  not a secret authority
- **AND** it SHALL NOT submit the recovery to the Approvals module, construct
  a generic OAuth URL, or create a generic OAuth Spotify state or callback

#### Scenario: Non-OAuth reauth is rejected before approval

- **WHEN** a connector's `auth_status = unsupported` reaches the recovery
  resolver
- **THEN** the handler SHALL return the structured unsupported response defined
  by `connector-oauth-scope-surface/spec`
- **AND** the response SHALL be produced before approval submission
- **AND** the request SHALL NOT pass through the Approvals module

### Requirement: Time-keyed connector throughput buckets

The connector stats route SHALL return dense, time-keyed buckets: exactly 24 hourly rows for `24h`, 7 daily rows for `7d` and 30 daily rows for `30d`, oldest first. Each row SHALL carry its bucket start. The last bucket SHALL be the UTC hour or day that contains the database's `NOW()`, so the detail histogram and the roster summary's `hourly_events` cover the same window and place one event in the same bucket. A bucket with no ingested, failed or filtered events SHALL be returned as a measured zero; a measured zero SHALL NOT be read as evidence of connector liveness. The connector detail histogram SHALL place each bucket by its bucket start, never by array position. A slot that no returned row covers SHALL render as not reported, distinct in shape from a measured zero. The histogram SHALL label its columns relative to now (for example `-24h`, `-12h`, `now`) rather than with clock hours.

ID: REQ-dashboard-ingestion-dispatch-console-004
Source: bu-s11n0s.5 (JARVIS pursuit run 16, slice S1)
Scope: v1-mandatory

#### Scenario: Sparse history lands at its real hours

- **WHEN** a connector has events 21 hours and 3 hours before the current hour, and in the current hour
- **THEN** the stats route SHALL return 24 rows whose bucket starts are the 24 consecutive UTC hours ending at the current hour
- **AND** the counts SHALL sit at slots 2, 20 and 23, with every other slot a measured zero

#### Scenario: Detail histogram keys by time, not position

- **WHEN** the detail page receives rows for slots 2 and 20 only, in any order
- **THEN** the histogram SHALL draw bars in columns 2 and 20
- **AND** every other column SHALL render as not reported rather than as a zero bar

#### Scenario: Labels are relative

- **WHEN** the detail histogram renders
- **THEN** its axis labels SHALL read relative hours ending at `now`
- **AND** no clock-hour label such as `00` or `23` SHALL appear

### Requirement: Heartbeat-derived per-bucket listening state

Every connector stats bucket, and every slot of the roster summary's `hourly_events`, SHALL carry a listening state of `live`, `deaf` or `unknown`, derived only from the Switchboard heartbeat history of that exact `(connector_type, endpoint_identity)`. A bucket SHALL be `live` when at least one heartbeat from the endpoint was recorded in it. A bucket SHALL be `deaf` only when it is closed, starts at or after the endpoint's oldest recorded heartbeat, has no recorded heartbeat, and has no ingested, failed or filtered events. Every other bucket SHALL be `unknown`, including the still-open current bucket, buckets before recorded history begins, and every bucket when the heartbeat-history read fails. A sibling endpoint's heartbeat SHALL NOT make a bucket `live`. A failed heartbeat-history read SHALL be reported through its own availability flag (`meta.listening_available` on stats, `listening_available` on summaries) and SHALL NOT suppress the counts. The stats contract SHALL NOT carry default-zero liveness counters (`heartbeat_count`, `healthy_count`, `degraded_count`, `error_count`). The roster sparkline and the detail histogram SHALL draw a `deaf` slot as a hatched cell, distinct in shape from a measured zero, and SHALL describe the deaf hours accessibly as `not listening <N>h`. `deaf` means no heartbeat was recorded, not a proven provider outage.

ID: REQ-dashboard-ingestion-dispatch-console-005
Source: bu-s11n0s.5 (JARVIS pursuit run 16, slice S2)
Scope: v1-mandatory

#### Scenario: Missing heartbeats read as not listening

- **WHEN** a connector has events at slots 2 and 20 and heartbeats in every closed hour except slots 5 to 7
- **THEN** the stats route SHALL return `deaf` at slots 5, 6 and 7
- **AND** the current open hour without a heartbeat SHALL be `unknown`, not `deaf`

#### Scenario: Deaf slots are hatched and described

- **WHEN** the detail histogram or roster sparkline receives three `deaf` slots
- **THEN** it SHALL draw those slots as hatched cells rather than zero bars
- **AND** its accessible description SHALL include `not listening 3h`

#### Scenario: A failed heartbeat read is not deafness

- **WHEN** the heartbeat-history read fails
- **THEN** every bucket SHALL be `unknown` and the listening availability flag SHALL be false
- **AND** the counts SHALL still be returned

## Source References

- Non-Negotiable Rule 3 (MCP-only inter-butler communication)
- Non-Negotiable Rule 7 (transport and connectors are responsible for external APIs)
- RFC 0003 (Switchboard routing and ingestion)
- `about/heart-and-soul/design-language.md`
- `docs/redesigns/ingestion-handoff.md`
- `openspec/specs/dashboard-design-language/spec.md`
- `openspec/specs/dashboard-api/spec.md` (generic Google OAuth callback and
  `page_of_origin` routing) and `openspec/specs/butler-secrets/spec.md`
  (cross-page reauth bookkeeping)
- Live code: `frontend/src/router-config.tsx` (ingestion routes),
  `frontend/src/components/ingestion/` (Timeline, Connectors, Filters),
  `src/butlers/api/routers/ingestion_events.py` and
  `src/butlers/api/routers/ingestion_connectors.py`
- `openspec/specs/dashboard-spotify-setup/spec.md` and
  `openspec/specs/butler-secrets/spec.md` (connector-owned Spotify Passport
  recovery and content-blind projection boundary)
