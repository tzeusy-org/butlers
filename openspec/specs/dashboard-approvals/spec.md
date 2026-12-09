## Purpose

The dashboard-approvals capability defines the API surface and dashboard UX for
the human-in-the-loop approvals queue: listing approval actions, viewing action
detail, deciding actions (approve/deny/defer), managing notification policy
(quiet hours), streaming lifecycle events, and surfacing autonomy promotion/
demotion suggestions.

The approval-recovery protocol is owned by [approval-delivery-intent-recovery](../approval-delivery-intent-recovery/spec.md); this spec binds its integration seam to that canonical contract.

## Requirements

### Requirement: Approvals action list API

The dashboard API SHALL expose `GET /api/approvals/actions` which returns a paginated list of approval actions.

The endpoint SHALL accept the following query parameters:
- `offset` (integer, optional, default 0) -- pagination offset
- `limit` (integer, optional, default 50) -- maximum number of actions to return
- `status` (string, optional) -- filter by action status: `pending`, `approved`, `rejected`, `expired`, `executed`, or `abandoned`
- `tool_name` (string, optional) -- filter by the tool that requested the action
- `since` (ISO 8601 timestamp, optional) -- include only actions created on or after this timestamp
- `until` (ISO 8601 timestamp, optional) -- include only actions created on or before this timestamp

The response MUST be a `PaginatedResponse<ApprovalAction>` where each `ApprovalAction` object contains:
- `id` -- string UUID identifying the action
- `tool_name` -- string name of the tool requesting approval
- `butler` -- string name of the butler that owns the action
- `status` -- one of `"pending"`, `"approved"`, `"rejected"`, `"expired"`, `"executed"`, `"abandoned"`
- `description` -- string human-readable description of the action
- `why` -- string | null serif paragraph explaining why human input is needed
- `evidence` -- string[] | null array of mono evidence lines
- `constraints` -- object mapping constraint names to their values (tool-specific structure)
- `created_at` -- ISO 8601 timestamp when the action was created
- `expires_at` -- ISO 8601 timestamp when the action will expire if not decided
- `decided_at` -- ISO 8601 timestamp when the action was approved/rejected (null if pending)
- `decided_by` -- string identifier of who decided (user, rule ID, auto-expired) (null if pending)
- `rule_id` -- string UUID of the rule that auto-approved (null if manual or not approved)
- `execution_count` -- integer count of times this action has been executed (0 if not executed)
- `target_contact` -- object (nullable) containing resolved target contact info: `id` (UUID), `name` (string), `roles` (string array). Null if the action does not target a specific contact.

#### Scenario: List with new fields populated

- **WHEN** `GET /api/approvals/actions` is called and the underlying `pending_actions` rows have `why` and `evidence` populated
- **THEN** the response includes the `why` paragraph and `evidence` array on each `ApprovalAction` row.

#### Scenario: List with legacy rows

- **WHEN** `GET /api/approvals/actions` is called and the underlying `pending_actions` rows have `why = NULL` and `evidence = []` (pre-migration data)
- **THEN** the response includes `why: null` and `evidence: []` on those rows; the rest of the row is unchanged.

#### Scenario: Fetch pending approval actions

- **WHEN** `GET /api/approvals/actions?status=pending` is called
- **THEN** the API MUST return all actions with `status = "pending"` sorted by `created_at` descending
- **AND** each action MUST include all required fields including `constraints` and `target_contact`
- **AND** the response status MUST be 200

#### Scenario: Target contact populated for notify actions

- **WHEN** a pending `notify` action has `contact_id='abc-123'` in its constraints
- **THEN** the `target_contact` field MUST include the contact's `id`, `name`, and `roles`

#### Scenario: Target contact null for non-contact actions

- **WHEN** a pending action has no contact_id in its constraints
- **THEN** the `target_contact` field MUST be `null`

#### Scenario: Filter actions by tool name

- **WHEN** `GET /api/approvals/actions?tool_name=notify` is called
- **THEN** the API MUST return only actions where `tool_name = "notify"`
- **AND** the results MUST include all statuses unless further filtered

#### Scenario: Filter actions by date range

- **WHEN** `GET /api/approvals/actions?since=2026-02-10T00:00:00Z&until=2026-02-17T23:59:59Z` is called
- **THEN** the API MUST return only actions with `created_at` between the specified timestamps (inclusive)

#### Scenario: Pagination with default limit

- **WHEN** `GET /api/approvals/actions` is called
- **THEN** the API MUST return at most 50 actions (default limit)
- **AND** the response MUST include a `meta` object with `total`, `offset`, and `limit` fields

#### Scenario: Pagination with custom offset

- **WHEN** `GET /api/approvals/actions?offset=50&limit=25` is called
- **THEN** the API MUST return actions 50-74 (25 actions starting at offset 50)

#### Scenario: No pending actions

- **WHEN** `GET /api/approvals/actions?status=pending` is called and no pending actions exist
- **THEN** the API MUST return an empty array
- **AND** the response status MUST be 200

---

### Requirement: Approvals Page in Dispatch Language

The dashboard SHALL render `/approvals` in the Dispatch design language as a replacement (not a duplicate) for the legacy approvals page. `/approvals` is the One Trust Console: the single surface for the pending decision queue, the decision dossier, and the standing autonomy ledger.

#### Scenario: Approvals page layout

- **WHEN** a user navigates to `/approvals`
- **THEN** the page renders, in vertical order:
  - **Page header**: title "Approvals", mono eyebrow "system · approvals", clock.
  - **Three-pane body**: left rail of pending approvals (rule-separated rows, ranked per the Queue ranking scenario below), center pane dossier of the selected approval, right pane Autonomy panel (always visible — see the Autonomy Panel requirement below).
  - **Dossier body**: `title` headline (sans 500, 22px), `why` serif paragraph (`max-width: 50ch`), `evidence` mono lines (rule-separated), `proposed_action` summary, primary `Approve` commit button, secondary `Deny` and `Defer` pill buttons.
  - **Policy section** below the body: quiet-hours editor (`start_hour`, `end_hour`, `timezone`).
  - **History section** at the bottom: last 30 decided approvals from `GET /api/approvals/history`; each row links to `/approvals/{id}` and opens the same dossier read-only.
- **AND** the page contains no Kanban-style columns, no charts, no cards.

#### Scenario: Legacy page deleted in same PR

- **WHEN** the new `ApprovalsPage` lands
- **THEN** the legacy approvals component (the prior `ApprovalsPage` content) is REMOVED in the same PR
- **AND** no parallel `/approvals/legacy` route exists.

#### Scenario: Target contact shown in approval dossier

- **WHEN** a pending `notify` action targets contact "Chloe" with `roles = []`
- **THEN** the dossier MUST display "Chloe" as the target contact
- **AND** the role badges MUST be empty (non-owner)

#### Scenario: Owner-targeted action shows owner badge

- **WHEN** a pending action targets the owner contact with `roles = ['owner']`
- **THEN** the dossier MUST display the owner's name with an "owner" role badge

#### Scenario: Expiring action countdown

- **WHEN** an action's expiration time is within 1 hour
- **THEN** the expiration countdown MUST display in a warning color (e.g., red or orange)

#### Scenario: Empty state when no actions

- **WHEN** a user navigates to `/approvals` with no pending or recent approvals
- **THEN** the page MUST display an empty state message (e.g., "No pending approvals")

### Requirement: Every Approval Has a URL

The dashboard SHALL expose `/approvals/:id` as a first-class route rendering the same `ApprovalsPage`, with the URL selecting the dossier.

#### Scenario: Deep link selects the named approval

- **WHEN** a user navigates directly to `/approvals/{id}`
- **THEN** the dossier pane fetches and displays that approval's detail via `GET /api/approvals/{id}`, regardless of arrival order in the pending queue
- **AND** this holds for both pending and already-decided approvals (a decided approval renders its read-only dossier).

#### Scenario: Selecting a rail item updates the URL

- **WHEN** a user clicks a pending approval in the left rail
- **THEN** the browser URL becomes `/approvals/{id}` for that approval.

#### Scenario: History rows deep-link into the dossier

- **WHEN** a user clicks a row in the History section
- **THEN** the browser navigates to `/approvals/{id}` for that decided approval and its (read-only) dossier renders.

#### Scenario: Deciding the explicitly-selected item advances the URL

- **WHEN** the approval currently named in the URL is approved, denied, or deferred
- **THEN** the URL advances to the next-ranked pending approval's `/approvals/{id}`, or to `/approvals` if none remain.

### Requirement: Queue Ranked by Expiry and Blast Radius

The pending rail SHALL be ordered by decision urgency, not arrival order.

#### Scenario: Expiring items rank ahead of items with no expiry

- **WHEN** the pending queue contains an approval expiring within the hour and an approval with no `expires_at` that arrived earlier
- **THEN** the expiring approval renders first in the rail.

#### Scenario: Blast radius breaks ties among similarly-urgent items

- **WHEN** two pending approvals have comparable expiry urgency
- **THEN** the approval with the higher blast-radius tool (e.g. an outbound `notify`/`send_*` call) ranks ahead of a lower-radius internal data write (e.g. an `assert`/`store` call).

### Requirement: Keyboard-Driven Triage with Undo

`/approvals` SHALL support fully keyboard-driven triage of the pending rail: `j`/`k` move roving focus (and selection) between rail items, and `a`/`d`/`x` schedule approve/deny/defer on the focused item. These bare-key shortcuts are inactive while focus is inside an input, textarea, or content-editable element, while a modifier key is held, or while a pending `g`-chord (see the global command-menu shortcuts) owns the next keystroke.

Because a rapid keystroke during triage is cheap to mis-press, a decision scheduled via `a`/`d`/`x` SHALL NOT call its approve/deny/defer endpoint immediately. It SHALL instead enter a per-item pending state, held for a fixed undo window, during which the item renders distinctly (dimmed, verb-labeled, e.g. "Approving…") in the rail and an undo toast is shown; only after the window elapses without an undo does the mutation fire. Clicking the pending rail item, or the toast's Undo action, cancels the scheduled decision before it reaches the backend. Mouse clicks on the dossier's own Approve/Deny/Defer buttons are unaffected by this window and continue to fire immediately (the existing one-click optimistic design).

#### Scenario: j/k roving focus moves the selection

- **WHEN** the pending rail has focus (or the page has keyboard focus outside an editable field) and the user presses `j`
- **THEN** selection (and the URL) advances to the next-ranked pending item
- **AND** pressing `k` moves selection to the previous-ranked item.

#### Scenario: a/d/x schedule a decision instead of firing immediately

- **WHEN** the user presses `a`, `d`, or `x` while a pending approval has keyboard focus
- **THEN** the approve/deny/defer endpoint is NOT called immediately
- **AND** the rail item renders a per-item pending state (dimmed, verb-labeled) and an undo toast appears
- **AND** the real mutation fires only after the undo window elapses without the decision being undone.

#### Scenario: Undo cancels a scheduled decision before it reaches the backend

- **WHEN** the user clicks the pending rail item, or the undo toast's action, before the undo window elapses
- **THEN** the scheduled decision is cancelled and no approve/deny/defer request is sent
- **AND** the item returns to its normal (non-pending) rendering.

#### Scenario: Keyboard shortcuts do not fire while typing

- **WHEN** an input, textarea, or content-editable element has focus (e.g. the inline deny-reason field)
- **THEN** `j`, `k`, `a`, `d`, and `x` keystrokes are treated as ordinary text input, not triage shortcuts.

### Requirement: Approved-but-Undispatched Renders Amber, Never Success-Green

An approval whose backend `status` is `"approved"` (approved but not yet dispatched — see the dispatched-vs-approved distinction in Approval Verbs) SHALL never render with the same success-green treatment as `"executed"`.

#### Scenario: Stalled approval reads as a distinct, actionable state

- **WHEN** an approval's status is `"approved"` (dispatch did not run)
- **THEN** the UI renders it with an amber/warning color family, labeled distinctly from a settled decision (e.g. "stalled")
- **AND** an executed action continues to render in its own distinct color, never sharing the amber "stalled" treatment.

### Requirement: Autonomy Panel

`/approvals` SHALL render an always-visible Autonomy panel from `GET /api/approvals/gated-tools`, replacing the standalone rules CRUD route. The endpoint returns every enabled configured gate, including an `active_rules` list that can be empty; each gate also identifies its owning butler, risk tier, and effective expiry.

#### Scenario: Standing rules panel replaces the orphaned rules route

- **WHEN** a user is on `/approvals`
- **THEN** the Autonomy panel is visible without further navigation
- **AND** no separate `/approvals/rules` route exists.

#### Scenario: Live use counts and inline revoke

- **WHEN** the Autonomy panel renders a standing rule
- **THEN** it displays the rule's current `use_count` (and `max_uses` when set)
- **AND** provides an inline revoke action (two-step confirm within the panel, not a native `window.confirm` dialog) that calls `POST /api/approvals/rules/{id}/revoke`.

#### Scenario: Configured zero-rule gate stays visible

- **WHEN** a configured gate has no active standing rules
- **THEN** the panel MUST display that tool with the status "always ask"
- **AND** it MUST NOT infer that unlisted tools are gated or that every action across the fleet requires manual approval.

#### Scenario: No configured gates

- **WHEN** no enabled approvals configuration declares a gated tool
- **THEN** the panel displays that no approval-gated tools are configured.

#### Scenario: Gate-rule source is degraded

- **WHEN** the gate baseline is returned with `meta.sources_degraded`
- **THEN** the panel MUST name the unavailable source
- **AND** MUST NOT label that source's tools "always ask" when their active-rule state is unknown.

### Requirement: Approvals Flat List API

The dashboard SHALL expose `GET /api/approvals?state=waiting|decided|all|stalled`
as a flat-list view complementing the existing `GET /api/approvals/actions`
paginated list.

#### Scenario: Filter by state

- **WHEN** `GET /api/approvals?state=waiting` is called
- **THEN** the response is `ApiResponse[ApprovalSummary[]]` containing only
  actions in `pending` state, ordered `created_at DESC`.
- **WHEN** `GET /api/approvals?state=decided` is called
- **THEN** the response contains actions in `approved | rejected | expired |
  executed | abandoned` states.
- **WHEN** `GET /api/approvals?state=all` is called or `state` is omitted
- **THEN** all states are included.

### Requirement: Whole-population stalled approval radar

The flat `GET /api/approvals` endpoint SHALL accept `state=stalled` in
addition to its existing states. A stalled approval SHALL be derived only when
its persisted `status` is exactly `approved` and its `execution_result` is
`NULL`; stalled SHALL NOT be persisted as a new status or inferred from a time
threshold.

Every flat approvals response, regardless of requested state, offset, or
limit, SHALL include `meta.stalled_count`: the count of all currently stalled
actions across the endpoint's eligible approval-source population. The list
filter and the aggregate SHALL use the same per-pool eligibility and exact
stalled predicate.

#### Scenario: Stalled filter selects only approved actions without execution

- **WHEN** `GET /api/approvals?state=stalled` reads a population containing
  approved actions with null and non-null execution results plus other statuses
- **THEN** it returns only actions whose status is `approved` and whose
  `execution_result` is null
- **AND** it does not return an `executed`, `pending`, `rejected`, `expired`,
  `abandoned`, or approved action with a non-null execution result.

#### Scenario: History retry uses the durable eligibility predicate

- **WHEN** the bounded history response includes approved actions with null and
  non-null execution results
- **THEN** each `ApprovalSummary` includes its nullable, redacted
  `execution_result`
- **AND** the dashboard renders Retry only for actions whose status is
  `approved` and whose `execution_result` is null.

#### Scenario: Stalled metadata is independent of the page window

- **WHEN** `GET /api/approvals?state=decided&limit=30` returns a bounded
  history page while more than 30 older/newer rows exist
- **THEN** `meta.stalled_count` equals the count of every eligible stalled
  approval, not the count of rows on that page
- **AND** the same count is returned for `state=waiting`, `state=decided`,
  `state=all`, and `state=stalled` requests over the same healthy population.

#### Scenario: Degraded approval sources cannot imply an all-clear

- **WHEN** any eligible approval source cannot supply its list or stalled
  aggregate contribution
- **THEN** the flat response identifies that source in `meta.sources_degraded`
- **AND** any returned `meta.stalled_count` is treated as observed partial
  coverage rather than proof that no stalled approvals exist.

#### Scenario: Dashboard abandons an eligible stalled action

- **WHEN** `POST /api/approvals/{id}/abandon` receives a non-blank reason from
  the dashboard for an action whose status is `approved` and whose execution
  result is null
- **THEN** the response reports terminal `abandoned` status
- **AND** the action immediately leaves stalled results and has no Retry
  affordance.
- **WHEN** a callback, MCP, automatic, bulk, or scheduled path attempts the
  same operation
- **THEN** that path does not expose or invoke abandonment.

### Requirement: Trust Console verdict uses stalled radar metadata

The approvals Trust Console verdict opener SHALL derive its stalled-approval
clause from the flat response's `meta.stalled_count`, never by inspecting the
bounded decided-history rows. When the response names degraded sources, the
opener SHALL visibly name incomplete source coverage and SHALL NOT present zero
as a calm all-clear.

#### Scenario: History-window eviction cannot hide a stalled approval

- **WHEN** the decided-history response contains no stalled row because it is
  limited to its recent history window but its metadata has
  `stalled_count > 0`
- **THEN** the verdict opener reports the stalled count
- **AND** it does not conclude that no approval is stalled from the empty or
  bounded history rows

#### Scenario: Degraded stalled radar remains explicit

- **WHEN** the flat response has `meta.sources_degraded` and a zero or partial
  `meta.stalled_count`
- **THEN** the verdict opener names the unavailable source coverage
- **AND** it does not render a healthy no-stalled-approvals conclusion

### Requirement: Approval Detail API

The dashboard SHALL expose `GET /api/approvals/{id}` returning the full dossier
for one approval.

#### Scenario: Detail response shape

- **WHEN** `GET /api/approvals/{id}` is called
- **THEN** the response is `ApiResponse[ApprovalDetail]` with fields `id`,
  `title`, `butler`, `status`, `created_at` (alias `ts`), `expires_at` (alias
  `expires`), `why` (string | null — serif paragraph), `evidence` (string[] |
  null — mono lines), `proposed_action` (object describing the tool call being
  approved), `session_id` (string | null — the originating session/trace, when
  known), `decided_by` (string | null), `decided_at` (timestamp | null),
  `denial_reason` (string | null), and `execution_result` (object | null).
- **AND** when `why` or `evidence` is null (legacy row), the UI renders a
  serif-italic empty state for the missing section.
- **AND** when `session_id` is present, the dossier header links to
  `/sessions/{session_id}` so the owner can inspect the originating
  session/trace before deciding.

### Requirement: Approval Verbs
The dashboard SHALL expose explicit verb endpoints for approve, deny, defer,
and dashboard-only abandonment. A defer remains an authenticated pending-state
operation: it extends expiry and atomically resets the approval notification
re-presentation timer to `now + hours` through the delivery-intent
presentation-generation protocol, rather than through generic notification
retry or defer controls.

ID: REQ-dashboard-approvals-003
Source: RFC-0021,RFC-0023
Scope: v1-mandatory

#### Scenario: Defer with bounded hours and a later presentation
- **WHEN** `POST /api/approvals/{id}/defer {hours: int}` is called
- **THEN** the call is rejected with `422` unless `1 ≤ hours ≤ 168`
- **AND** on success, one action/intent/presentation transaction extends
  `expires_at`, supersedes an unstarted current presentation, and schedules
  exactly one successor generation for that successful defer at `now + hours`
- **AND** the new `expires_at` is that time plus the action's original decision
  window, so the re-sent card can still decide; an action with no expiry keeps none
- **AND** it retains the logical action key, does not enqueue a generic
  notification/deferred row, and appends
  `audit.append("approval.defer", target=action_id, note=str(hours))`

#### Scenario: Defer races a worker without an unsafe duplicate
- **WHEN** an authenticated defer and a worker handoff-start contend for the
  current presentation
- **THEN** defer-first prevents that generation's provider call, while
  handoff-start-first leaves only historical attempt evidence and schedules
  that successful defer's one successor generation
- **AND** the response/API projection reports only safe timing/state, never a
  key, callback token, recipient, or raw provider result

#### Scenario: Defer preserves other burst-digest members
- **WHEN** an authenticated actor defers a fourth cohort anchor or later
  collapsed member before its shared cohort digest begins handoff
- **THEN** the action's later direct presentation is scheduled for `now + hours`
  and that action's membership is marked ineligible for the unstarted digest
- **AND** other eligible cohort members remain deliverable through their shared
  digest without exposing a recovery key or callback material

#### Scenario: Approve with optional edits

- **WHEN** `POST /api/approvals/{id}/approve {edits?: object}` is called
- **THEN** the action is approved with any supplied `edits` applied to its arguments
- **AND** `audit.append("approval.approve", target=action_id, note=json.dumps(edits))` is invoked
- **AND** the underlying tool is executed via the shared executor (existing module-approvals behavior).

#### Scenario: Deny with reason

- **WHEN** `POST /api/approvals/{id}/deny {reason?: str}` is called
- **THEN** the action transitions to `rejected`
- **AND** `audit.append("approval.deny", target=action_id, note=reason)` is invoked.

#### Scenario: Defer with bounded hours

- **WHEN** `POST /api/approvals/{id}/defer {hours: int}` is called
- **THEN** the call is rejected with `422` unless `1 ≤ hours ≤ 168`
- **AND** on success, the action's `expires_at` is extended by `hours` and the notification re-presentation timer is reset to `now + hours`
- **AND** `audit.append("approval.defer", target=action_id, note=str(hours))` is invoked.

#### Scenario: Dashboard abandons an eligible stalled action

- **WHEN** `POST /api/approvals/{id}/abandon {reason: string}` is called by an
  authenticated dashboard actor for an action whose status is `approved` and
  execution result is null
- **THEN** the action transitions to `abandoned` with an immutable
  `action_abandoned` event carrying the actor and non-blank reason
- **AND** the response reports the terminal status
- **AND** the action is absent from stalled results and has no Retry affordance.

#### Scenario: Dashboard rejects invalid abandonment without mutation

- **WHEN** the abandon endpoint receives a blank reason or an action outside
  the exact approved/null-execution predicate
- **THEN** it returns a validation or transition error without writing an event
  or changing the action.

#### Scenario: Abandonment has no alternate invocation path

- **WHEN** an approval is surfaced through an MCP tool, Telegram callback,
  automatic workflow, scheduled cleanup, or bulk operation
- **THEN** that path does not expose or invoke abandonment.

### Requirement: Post-Approval Teaching Digest

After a successful approval, `/approvals` SHALL offer a short, inline opportunity to create a standing rule for the approved action. Approval itself has no implicit rule-creation side effect.

#### Scenario: Show a redacted proposed scope after approval

- **WHEN** `POST /api/approvals/{id}/approve` succeeds
- **THEN** the dashboard fetches `GET /api/approvals/rules/suggestions/{id}`
- **AND** displays "Approved. Always allow this shape?" with the redacted proposed constraints.

#### Scenario: A standing rule requires a second confirmation

- **WHEN** the owner selects "Always allow this shape"
- **THEN** the dashboard presents a distinct "Create standing rule" confirmation
- **AND** only that confirmation calls `POST /api/approvals/rules/from-action` with the action ID.

#### Scenario: Keep asking does not mutate autonomy

- **WHEN** the owner selects "Keep asking" or dismisses the digest
- **THEN** no standing-rule mutation is sent.

#### Scenario: Proposed scope is unavailable

- **WHEN** the rule-suggestion preview cannot be fetched
- **THEN** the dashboard reports that no rule was created
- **AND** does not offer a create action based on an unknown scope.

### Requirement: Owner Attention Policy

The dashboard SHALL expose the stable `GET/PUT /api/approvals/policy` endpoint
to manage the global Owner Attention Policy. The policy controls routine
owner-attention suppression; it does not configure per-butler
`delivery_preferences`.

#### Scenario: Read policy

- **WHEN** `GET /api/approvals/policy` is called
- **THEN** the response is `ApiResponse[ApprovalsPolicy]` with
  `quiet_start_hour: int` (0–23), `quiet_end_hour: int` (0–23), and
  `timezone: str` (IANA)
- **AND** its semantics are an end-exclusive
  `[quiet_start_hour, quiet_end_hour)` Owner Attention Policy interval

#### Scenario: Update complete policy

- **WHEN** `PUT /api/approvals/policy` is called with both hour fields in
  0–23 and a recognized IANA timezone
- **THEN** the singleton row is updated and `audit.append("approvals.policy")`
  is invoked

#### Scenario: Reject incomplete or invalid policy

- **WHEN** `PUT /api/approvals/policy` supplies only one quiet hour or an
  unrecognized IANA timezone
- **THEN** validation rejects the request without mutating the singleton row

#### Scenario: Quiet hours defer a routine owner-default notification

- **WHEN** the notification dispatcher handles a routine implicit-owner `send`
  or `insight` call with priority other than `high`
- **AND** the current local time is within the end-exclusive policy interval
- **THEN** it parks the full envelope in the originating schema's
  `deferred_notifications` table for the exact configured quiet end
- **AND** it returns the established `deferred` result rather than silently
  dropping the page
- **AND** high-priority and explicit-target notifications retain their existing
  immediate behavior

#### Scenario: Approval-request pushes retain their dedicated behavior

- **WHEN** an approval gate emits an `approval_request` push during Owner
  Attention Policy quiet hours
- **THEN** its existing decision-loop deferral behavior uses the exact policy
  end while its pending-action expiry semantics remain unchanged
- **AND** it is not reclassified as a routine `send` or `insight` hold

### Requirement: Approvals Live Stream

The dashboard SHALL fan approval lifecycle events onto the unified fleet event bus (`WS /api/events/stream`). There is no dedicated approvals stream route.

#### Scenario: Stream event shape

- **WHEN** an approval transitions state
- **THEN** an event `{type: "approval", data: {kind: "created"|"approved"|"rejected"|"deferred"|"executed"|"expired"|"abandoned", approval_id, ...}}` is broadcast on `WS /api/events/stream`.

### Requirement: Promotion Suggestions API Endpoint

The dashboard API SHALL expose `GET /api/approvals/suggestions` which returns a list of autonomy promotion and demotion suggestions.

The endpoint SHALL accept the following query parameters:
- `status` (string, optional, default `pending`) -- filter by suggestion status: `pending`, `confirmed`, `dismissed`, `superseded`, or `all`
- `suggestion_type` (string, optional) -- filter by type: `promotion` or `demotion`
- `limit` (integer, optional, default 20) -- maximum number of suggestions to return
- `offset` (integer, optional, default 0) -- pagination offset

The response MUST be a `PaginatedResponse<AutonomySuggestion>` where each `AutonomySuggestion` object contains:
- `id` -- string UUID identifying the suggestion
- `action_id` -- optional string UUID of the originating approval action, when retained
- `suggestion_type` -- `"promotion"` or `"demotion"`
- `pattern_fingerprint` -- string hash identifying the action pattern
- `tool_name` -- string name of the tool
- `representative_args` -- object with the exact tool arguments this suggestion covers
- `scope_description` -- string human-readable description of what the proposed rule would auto-approve
- `status` -- one of `"pending"`, `"confirmed"`, `"dismissed"`, `"superseded"`
- `approval_count_at_creation` -- integer number of approvals that triggered this suggestion
- `created_at` -- ISO 8601 timestamp
- `decided_at` -- ISO 8601 timestamp (null if pending)
- `decided_by` -- string identifier (null if pending)
- `resulting_rule_id` -- string UUID of rule created on confirmation (null otherwise)
- `velocity` -- object (nullable) containing `avg_seconds`, `sample_count`, `fast_approval` from the velocity tracker

#### Scenario: Fetch pending promotion suggestions

- **WHEN** `GET /api/approvals/suggestions?status=pending&suggestion_type=promotion` is called
- **THEN** the API MUST return all pending promotion suggestions sorted by `created_at DESC`
- **AND** each suggestion MUST include `scope_description` and `velocity` data
- **AND** the response status MUST be 200

#### Scenario: Fetch pending demotion suggestions

- **WHEN** `GET /api/approvals/suggestions?status=pending&suggestion_type=demotion` is called
- **THEN** the API MUST return all pending demotion suggestions
- **AND** each suggestion MUST include the error details from the failed execution in metadata

#### Scenario: No pending suggestions

- **WHEN** `GET /api/approvals/suggestions?status=pending` is called and none exist
- **THEN** the API MUST return an empty array with response status 200

### Requirement: Suggestion Confirmation API Endpoint

The dashboard API SHALL expose `POST /api/approvals/suggestions/{suggestionId}/confirm` to confirm a promotion or demotion suggestion.

#### Scenario: Confirm a promotion suggestion via API

- **WHEN** `POST /api/approvals/suggestions/{suggestionId}/confirm` is called with authenticated user context
- **THEN** the API MUST invoke `confirm_promotion_suggestion` on the approvals module
- **AND** the response MUST include the created `rule_id` on success
- **AND** the response status MUST be 200

#### Scenario: Confirm without authentication

- **WHEN** `POST /api/approvals/suggestions/{suggestionId}/confirm` is called without authentication
- **THEN** the response status MUST be 401

### Requirement: Suggestion Dismissal API Endpoint

The dashboard API SHALL expose `POST /api/approvals/suggestions/{suggestionId}/dismiss` to dismiss a promotion or demotion suggestion. The request body MAY include an optional `reason` string.

#### Scenario: Dismiss a suggestion via API

- **WHEN** `POST /api/approvals/suggestions/{suggestionId}/dismiss` is called with `{"reason": "Not needed"}` and authenticated user context
- **THEN** the API MUST invoke `dismiss_promotion_suggestion` on the approvals module
- **AND** the response status MUST be 200

#### Scenario: Dismiss without reason

- **WHEN** `POST /api/approvals/suggestions/{suggestionId}/dismiss` is called with no body
- **THEN** the dismissal MUST proceed with `reason` as `null`

### Requirement: Autonomy Suggestions Dashboard Section

The approvals dashboard page at `/approvals` SHALL include an "Autonomy Suggestions" section displayed above the two-pane approvals body (the pending-approvals rail and dossier) when pending suggestions exist. The prior "actions table" layout referenced here has graduated to the Dispatch two-pane dossier, so the section sits between the page header and that body.

#### Scenario: Promotion suggestion card displayed

- **WHEN** pending promotion suggestions exist
- **THEN** the dashboard MUST display a card for each suggestion containing:
  - The tool name
  - The human-readable scope description (e.g., "Auto-approve send_telegram when chat_id = 'mom_123' AND text = 'Good morning'")
  - The number of times this exact action was manually approved
  - Approval velocity indicator (fast/normal)
  - "Confirm rule" and "Dismiss" action buttons
- **AND** the card MUST visually emphasize that the rule scope is exact-match only

#### Scenario: Demotion suggestion card displayed

- **WHEN** pending demotion suggestions exist
- **THEN** the dashboard MUST display a warning card for each demotion containing:
  - The tool name and rule description
  - The execution error summary
  - "Revoke rule" and "Keep rule" action buttons
- **AND** the card MUST use a warning/alert visual style

#### Scenario: Suggestion links back to its source approval

- **WHEN** an autonomy suggestion includes `action_id`
- **THEN** its card MUST offer a link to `/approvals/{action_id}` so the owner can review the originating dossier.

#### Scenario: No pending suggestions hides section

- **WHEN** no pending suggestions exist
- **THEN** the autonomy suggestions section MUST NOT be rendered

#### Scenario: Confirm suggestion from card

- **WHEN** a user clicks "Confirm rule" on a promotion suggestion card
- **THEN** the dashboard MUST call `POST /api/approvals/suggestions/{id}/confirm`
- **AND** the card MUST be removed from the suggestions section on success
- **AND** a success toast MUST indicate the new standing rule was created

#### Scenario: Dismiss suggestion from card

- **WHEN** a user clicks "Dismiss" on a promotion suggestion card
- **THEN** the dashboard MAY show an optional reason input
- **AND** MUST call `POST /api/approvals/suggestions/{id}/dismiss`
- **AND** the card MUST be removed from the suggestions section on success

### Requirement: Rule Promotion Suggestions API Endpoint

The dashboard API SHALL expose `GET /api/switchboard/rule-promotion-suggestions`, taking no query parameters and returning `ApiResponse[RulePromotionSurface]` with two sections, `pending` and `auto_applied`, drawn from `switchboard.rule_promotion_suggestions`. This is a distinct endpoint namespace from `GET /api/approvals/suggestions` (autonomy tool-call suggestions) — the two suggestion families track different underlying tables and are not merged into one response shape, though both render through the dashboard's approvals-surface visual language.

- `pending` holds `pending_review` promotion suggestions that need an owner decision: every `route_to:<butler>` suggestion and any suggestion that is not clearly automated. Clearly-automated suggestions whose action is `skip` or `metadata_only` auto-apply and never appear here. Each item carries `id`, `sender_key`, `source_channel`, `proposed_rule_type`, `proposed_condition`, `proposed_action`, `evidence_count`, `is_clearly_automated`, `first_evidence_at`, `last_evidence_at`, and `created_at`, ordered by `created_at ASC`.
- `auto_applied` holds suggestions confirmed by the auto-apply actor, newest decision first and capped at 50. Each item carries `id`, `sender_key`, `source_channel`, `proposed_action`, `evidence_count`, `created_rule_id`, `rule_enabled` (the minted rule's live `enabled` state), `decided_at`, and `decided_by`.

If either section's query fails, that section MUST be returned empty and its source name (`rule_promotion_pending` or `rule_promotion_auto_applied`) MUST be listed in `meta.sources_degraded`, so a read failure is never shown as a genuinely empty queue.

#### Scenario: Fetch pending rule promotion suggestions

- **WHEN** `GET /api/switchboard/rule-promotion-suggestions` is called and pending suggestions exist
- **THEN** the response status MUST be 200
- **AND** `data.pending` MUST list them oldest first, excluding clearly-automated `skip`/`metadata_only` suggestions
- **AND** `data.auto_applied` MUST list auto-applied promotions with their minted rule's `rule_enabled` state

#### Scenario: No pending suggestions

- **WHEN** `GET /api/switchboard/rule-promotion-suggestions` is called and no pending or auto-applied suggestions exist
- **THEN** the API MUST return empty `pending` and `auto_applied` arrays with response status 200
- **AND** `meta.sources_degraded` MUST NOT name either section

### Requirement: Rule Promotion Metrics Endpoint and Tile

The dashboard SHALL expose a rule-promotion metrics endpoint `GET /api/switchboard/rule-promotion-stats` returning aggregate counts over all time: promotion-suggestion lifecycle counts (`suggestions_pending`, `suggestions_confirmed`, `suggestions_dismissed`, `suggestions_superseded`), live promoted rules (`promoted_rules_active`, meaning `ingestion_rules` with `created_by='promotion'`, `enabled`, not soft-deleted), events those rules routed without an LLM session (`promoted_rule_matches`, meaning `routing_verdict_log` rows with `verdict_source='rule'` matched to a promoted rule), an `llm_sessions_avoided_estimate`, the demotion drift signal (`demotion_pending`, meaning pending `suggestion_kind='demotion'` suggestions), and the spot-check sample count backing the agreement scores (`promoted_rule_spot_checks`).

`llm_sessions_avoided_estimate` SHALL equal `promoted_rule_matches`: one event routed by a promoted rule is one spawned-session LLM round-trip removed. It MUST be labelled an estimate in the UI (it counts matches since promotion, not a counterfactual replay).

The endpoint SHALL compute each block with an independent sub-query and follow the degraded-envelope convention: a failed sub-query leaves its fields at 0 AND adds its source name (`suggestion_counts`, `promoted_rules`, or `verdict_metrics`) to `meta.sources_degraded`, so a failed query never renders as a truthful zero.

The approvals dashboard SHALL render a rule-promotion metrics tile from this endpoint when there is any promotion history to measure, or whenever a source is degraded. A degraded block SHALL render an inline degraded note naming the unavailable source rather than a fabricated zero.

#### Scenario: Metrics reported for promoted rules

- **WHEN** promoted rules have routed events recorded in `routing_verdict_log` with `verdict_source='rule'`
- **THEN** `GET /api/switchboard/rule-promotion-stats` returns `promoted_rule_matches` equal to that count
- **AND** `llm_sessions_avoided_estimate` equals `promoted_rule_matches`

#### Scenario: A failed sub-query is flagged, not zeroed silently

- **WHEN** the verdict-log sub-query raises
- **THEN** the response still returns 200 with the other blocks computed
- **AND** `meta.sources_degraded` contains `verdict_metrics`
- **AND** the tile renders a degraded note for the savings block instead of showing zero sessions avoided

#### Scenario: Sessions-avoided is labelled an estimate

- **WHEN** the metrics tile renders the sessions-avoided figure
- **THEN** the tile MUST label it an estimate rather than an exact measured count

### Requirement: Decision and execution outcome in approval dossier

The dashboard SHALL render an approval's retained decision provenance and safe
terminal outcome from the approval-detail response. It SHALL not add a durable
copy of an audit-event rejection reason or broaden retry behavior.

#### Scenario: Rejection reason comes from the latest immutable event

- **WHEN** a rejected action has one or more immutable `action_rejected`
  `approval_events` with a recorded reason
- **THEN** the detail response includes the reason from the latest such event
  as `denial_reason`
- **AND** the dossier renders that recorded denial reason alongside its existing
  `decided_by` and `decided_at` provenance.

#### Scenario: Legacy or unavailable rejection event does not break detail

- **WHEN** an action has no readable `action_rejected` event, including a legacy
  row or a pool where the optional event lookup is unavailable
- **THEN** the detail response includes `denial_reason: null`
- **AND** the remaining dossier detail remains available without synthesizing a
  reason from presentation text.

#### Scenario: Execution outcome is redacted before presentation

- **WHEN** an action has a persisted `execution_result`
- **THEN** the detail response and dossier render only the result after the
  established approvals redaction contract is applied
- **AND** an execution-result `error` does not expose its raw message or any
  secret-derived text.

#### Scenario: Retry is offered only to an approved unexecuted action

- **WHEN** the dossier detail reports `status = "approved"` and
  `execution_result = null`
- **THEN** the dossier renders its Retry dispatch control.

#### Scenario: Retry is absent after an execution record or a non-approved decision

- **WHEN** the dossier detail has a non-null `execution_result` or a status
  other than `approved`
- **THEN** the dossier does not render Retry dispatch
- **AND** an executed failure is not made retryable by this dashboard surface.

#### Scenario: A failed or provider-rejected approved send is shown with a content-free reason

- **WHEN** an approved outbound send failed, or the provider rejected it
- **THEN** the detail response carries `execution_failure` with a closed `code`, a fixed `label` and `terminal` (true only for a provider-proven rejection), and the dossier renders it under "Send failed"
- **AND** the field never carries a message body, a recipient or provider text
- **AND** the decision response (including a Telegram card redemption) carries the same field when the dispatch it triggered failed, so a card is not rendered as a plain success

### Requirement: Retry Reports Dispatch Failure Class Truthfully

Approval Retry endpoints MUST distinguish failure to reach the owning butler from a
reachable executor or tool rejection. Neither failure class may be presented as
successful execution, and safe actionable detail MUST be returned for a reachable
rejection.

#### Scenario: Owning butler is unreachable

- **WHEN** Retry cannot establish a dispatch path to the owning butler
- **THEN** the API returns an unavailable response identifying that no owning butler is reachable

#### Scenario: Reachable executor rejects stored action

- **WHEN** Retry reaches the owning butler and its executor or native handler rejects the stored action
- **THEN** the API returns a failure response identifying an executor or tool rejection
- **AND** the response includes bounded safe detail suitable for operator diagnosis
- **AND** it MUST NOT claim that no butler was reachable

#### Scenario: Retry execution fails

- **WHEN** either Retry endpoint receives a dispatch failure
- **THEN** the action remains `approved` with `execution_result = null`

### Requirement: Approval readers preserve unavailable source evidence

The `/approvals` surface SHALL distinguish a successful empty metrics,
autonomy-suggestions, or rule-promotion response from a failed or degraded
read. A family-specific approval metrics failure SHALL name the affected pool
and never imply a zero-derived all-clear. A whole suggestions or promotion
query failure SHALL render a named unavailable state with a read-only retry;
an error after cached cards or a cached tile SHALL retain that usable evidence
alongside the unavailable state.

#### Scenario: Pending metrics are partial

- **WHEN** approval metrics include non-empty
  `meta.pending_actions_sources_degraded`
- **THEN** `/approvals` names the unavailable pending-actions source(s) and
  exposes a retry of the metrics read
- **AND** it does not present the partial pending count as a complete empty or
  all-clear result
- **AND** the independently fetched queue remains visible according to its own
  source health.

#### Scenario: Rule metrics are partial without affecting action metrics

- **WHEN** approval metrics include non-empty
  `meta.approval_rules_sources_degraded` but no pending-actions degradation
- **THEN** `/approvals` names the unavailable rule source(s) and exposes a
  retry of the metrics read
- **AND** it does not classify a partial active-rule count as a real zero
- **AND** it does not label a healthy pending-actions result unavailable.

#### Scenario: A suggestions reader fails before returning data

- **WHEN** an autonomy-suggestions or rule-promotion-suggestions query fails
  before a successful response is available
- **THEN** its section renders a named unavailable state and a retry control
- **AND** it does not hide the section by treating the missing response as an
  empty suggestions list.

#### Scenario: A promotion reader retains cached evidence on refresh failure

- **WHEN** a rule-promotion suggestions or statistics query fails after cached
  cards or statistics are available
- **THEN** the cached cards or tile remain visible
- **AND** a named unavailable state and retry control are rendered beside that
  stale evidence
- **AND** an existing per-block `meta.sources_degraded` note continues to hide
  only its affected fabricated-zero block.

### Requirement: URL-backed stalled approvals lane

The Approvals Trust Console SHALL treat its `state` query parameter as the
source of truth for the rail lane. The default rail SHALL read the waiting
flat approvals state, and `/approvals?state=stalled` SHALL read the existing
flat stalled state whose rows satisfy exactly `status = approved` and
`execution_result = null`. The dashboard SHALL NOT persist `stalled` as an
approval status.

The lane control and its rows SHALL use native keyboard-operable elements,
show visible focus, and expose the active lane semantically. Selecting a
dossier from the stalled lane SHALL retain `state=stalled` in its URL.

#### Scenario: Direct stalled deep link opens the stalled rail

- **WHEN** the owner navigates directly to `/approvals?state=stalled`
- **THEN** the Trust Console requests the flat approvals endpoint with
  `state=stalled`
- **AND** the rail labels and displays only the returned stalled rows rather
  than the waiting queue.

#### Scenario: Direct stalled dossier remains reachable beyond the rail page

- **WHEN** the owner navigates to `/approvals/{id}?state=stalled` and the
  approval is stalled but falls outside the current bounded flat-result page
- **THEN** after the current stalled flat result settles, the Trust Console
  verifies that id through a dedicated forced-fresh detail query that does not
  reuse the ordinary dossier cache
- **AND** it displays the dossier only when that current verifier response has
  the exact requested id, `status = approved`, and an explicitly null
  `execution_result`
- **AND** it suppresses the dossier while verification is pending or fails,
  and when the response is pending, has a non-null or missing execution
  result, or names another id.

#### Scenario: Empty stalled lane remains truthful

- **WHEN** the settled stalled flat response has no rows and no degraded
  sources
- **THEN** the Trust Console reports that there are no stalled approvals
- **AND** it does not claim that no approvals are waiting or prompt the owner
  to select a pending approval.

#### Scenario: Stalled radar has a truthful drill-down destination

- **WHEN** the flat response reports one or more stalled actions in
  `meta.stalled_count`
- **THEN** the stalled verdict clause is a keyboard-operable link to
  `/approvals?state=stalled`
- **AND** it does not fabricate a link to a particular approval id from the
  aggregate count.

#### Scenario: Stalled lane does not expose pending-decision shortcuts

- **WHEN** the owner is viewing the stalled lane
- **THEN** its rail remains navigable by the existing keyboard movement
  controls
- **AND** it does not register approval, denial, or defer keyboard verbs for
  the selected stalled row.

### Requirement: Safe retry refreshes confirmed approval state

The dashboard SHALL reuse the existing Retry dispatch action only when an
approval has `status = approved` and an explicitly null `execution_result`.
It SHALL NOT render Retry for an executed failure, any non-approved status, or
an unknown/missing execution result. The Retry control SHALL remain pending
without locally removing the row while its server request is in flight.

After a successful server response, the dashboard SHALL invalidate all flat
approval query variants, the affected approval dossier, every isolated Stalled
direct-link verifier generation for that id, approval history, and approval
metrics so the count, lane, history, and dossier reconcile from
server-authoritative data. It SHALL not optimistically remove the row or
invalidate those views when the retry request fails.

#### Scenario: Retry stays bounded to an approved action without a result

- **WHEN** a stalled row has `status = approved` and
  `execution_result = null`
- **THEN** the dashboard renders the existing Retry dispatch control
- **AND** when the same row has a non-null or missing execution result, or a
  different status, the dashboard renders no Retry control.

#### Scenario: Confirmed retry reconciles every approval read

- **WHEN** the owner activates Retry dispatch and the server returns a
  successful response
- **THEN** the UI reports whether dispatch ran from that response
- **AND** it invalidates the waiting and stalled flat views, history, the
  affected dossier, any isolated Stalled direct-link verifier for that id, and
  metrics after that completion.

#### Scenario: Failed retry leaves the server-authoritative row visible

- **WHEN** the Retry dispatch request fails
- **THEN** the dashboard reports the returned error without claiming a
  dispatch cause
- **AND** it does not optimistically remove the row or invalidate the
  approval read caches.

### Requirement: Unroutable command recovery

The Approvals command surface SHALL expose replay-eligible dashboard dead letters whose routing attempt reached zero targets. This is an owner-visible recovery queue, not a claim that a target accepted the original message.

#### Scenario: Unroutable question appears as a command row
- **WHEN** `GET /api/approvals/unroutable` finds a replay-eligible dashboard dead letter with typed unroutable routing evidence
- **THEN** `/approvals` SHALL render a compact `Unroutable: <question>` row
- **AND** the row SHALL offer a Retry verb without rendering the prior outcome as routed

#### Scenario: First retry queues one replay
- **WHEN** the owner invokes `POST /api/approvals/unroutable/{id}/retry` for an eligible dead letter
- **THEN** exactly one replay request SHALL be durably queued with lineage to the original dead letter
- **AND** the response SHALL identify the queued replay without claiming that routing has already succeeded

#### Scenario: Repeated or concurrent retry is idempotent
- **WHEN** the retry verb is invoked again for the same dead letter while or after its replay is queued
- **THEN** it SHALL return HTTP 409 Conflict
- **AND** it SHALL not enqueue a second replay request

#### Scenario: Unroutable recovery read is unavailable
- **WHEN** the unroutable-command read fails
- **THEN** the command surface SHALL show a named unavailable state
- **AND** it SHALL not substitute an empty all-clear

### Requirement: Rule Promotion Suggestion Confirm, Dismiss, and Rule-Enabled Endpoints

The dashboard API SHALL expose three per-suggestion owner actions under `/api/switchboard/rule-promotion-suggestions/{id}`; there is no bulk-confirm endpoint:

- `POST .../{id}/confirm` mints the `ingestion_rules` row for a `pending_review` suggestion and returns `ApiResponse[IngestionRule]`. It returns 404 when the suggestion does not exist, 409 when it is not `pending_review`, and 422 for an invalid id or a `route_to` target that is not a registered butler. Each confirm is audited as `rule_promotion_confirm`.
- `POST .../{id}/dismiss` accepts an optional body `{reason, cooldown_days}` (`cooldown_days` defaults to 30 and MUST be non-negative), transitions the suggestion to `dismissed`, and records the reason, `cooldown_until`, and `decided_by = 'owner'`. It returns 404 when the suggestion does not exist and 409 when it is not `pending_review`.
- `POST .../{id}/rule-enabled` accepts `{enabled}` and toggles the rule minted from that suggestion, returning `{rule_id, enabled}`. It returns 404 when the suggestion or its rule does not exist and 409 when the suggestion has no minted rule. This is the reversible control for auto-applied promotions.

#### Scenario: Confirm a single suggestion

- **WHEN** `POST /api/switchboard/rule-promotion-suggestions/{id}/confirm` is called on a `pending_review` suggestion
- **THEN** the response status MUST be 200 and the body MUST carry the created ingestion rule
- **AND** a second confirm of the same suggestion MUST return 409

#### Scenario: Dismiss with reason

- **WHEN** `POST /api/switchboard/rule-promotion-suggestions/{id}/dismiss` is called with `{"reason": "Sender's routing target changed"}`
- **THEN** the suggestion MUST transition to `dismissed` with the reason and a cooldown recorded

#### Scenario: Disable an auto-applied rule

- **WHEN** `POST /api/switchboard/rule-promotion-suggestions/{id}/rule-enabled` is called with `{"enabled": false}` for an auto-applied suggestion
- **THEN** the minted rule MUST be disabled and the response MUST report `{rule_id, enabled: false}`
- **AND** calling it with `{"enabled": true}` MUST re-enable the same rule

### Requirement: Rule Promotion Approvals Banner

The approvals dashboard page SHALL render a rule-promotion banner, visually consistent with the Autonomy Suggestions section, fed by `GET /api/switchboard/rule-promotion-suggestions`.

- Each `pending` suggestion MUST render as its own card showing the sender and proposed action, the evidence count, and "Confirm rule" and "Dismiss" actions.
- Each `auto_applied` suggestion MUST render informationally (it needs no confirmation) with its evidence count marked as clearly automated and a reversible "Disable rule" / "Re-enable rule" control backed by the rule-enabled endpoint.
- When the read fails, the banner MUST show a degraded-source note rather than hiding itself.

#### Scenario: Pending suggestion renders as its own card

- **WHEN** a pending `route_to` suggestion exists
- **THEN** the banner MUST display it as its own card, not grouped with other suggestions

#### Scenario: Confirming from the dashboard calls the API

- **WHEN** the owner clicks "Confirm rule" on a pending card
- **THEN** the dashboard MUST call `POST /api/switchboard/rule-promotion-suggestions/{id}/confirm`
- **AND** on success the card MUST leave the banner and a "Routing rule created" toast MUST appear

#### Scenario: Auto-applied promotions are reversible

- **WHEN** an auto-applied promotion is listed
- **THEN** it MUST render without a confirm action
- **AND** clicking "Disable rule" MUST call the rule-enabled endpoint and the control MUST then offer "Re-enable rule"

#### Scenario: Nothing to show hides the banner

- **WHEN** there are no pending items, no auto-applied items, and no read error
- **THEN** the rule-promotion banner MUST NOT be rendered

### Requirement: Truthful approval-delivery recovery projection
The approvals API and dashboard SHALL project a pending action's durable delivery state, mode, safe reason, attempt count, next eligible time, and derived stuck/ambiguous status without exposing recipient identity, callback material, action key, raw provider response, raw error, or a false claim that uncertain delivery was never attempted.

ID: REQ-dashboard-approvals-001
Source: RFC-0023
Scope: v1-mandatory

#### Scenario: Retry and quiet-hours state render honestly
- **WHEN** a pending action has a `ready`, `retry_wait`, or quiet-hours-delayed current delivery presentation
- **THEN** list and detail responses identify its delivery state and safe timing/reason truth
- **AND** the dashboard distinguishes waiting/retrying from confirmed notification delivery

#### Scenario: Ambiguous state is visible without unsafe detail
- **WHEN** an approval delivery presentation is `ambiguous` or derived stuck
- **THEN** the action detail visibly marks notification recovery as uncertain or needing attention
- **AND** neither the API nor UI includes the provider error text, recipient, callback token, secret, or provider payload

#### Scenario: Legacy emission data remains explicitly legacy
- **WHEN** an action predates new intent admission and only has an `approval_push_emissions` outcome
- **THEN** the API identifies that outcome as legacy evidence rather than authoritative recovery state
- **AND** the UI does not claim “never attempted” solely because that legacy outcome is null or failed

### Requirement: Safe delivery-recovery observability
The approvals service SHALL expose aggregate delivery-recovery counts, oldest-due age, expired-lease count, ambiguous count, and safe state/reason dimensions for operator observability without adding a dashboard action that approves, executes, replays, or mutates a parked domain action.

ID: REQ-dashboard-approvals-002
Source: RFC-0023
Scope: v1-mandatory

#### Scenario: Stuck backlog is measurable without sensitive labels
- **WHEN** a schema contains overdue retry work, expired claims, or ambiguous presentations
- **THEN** its metrics/read-model aggregation reports the safe count and age dimensions needed to detect the condition
- **AND** labels and responses exclude tool arguments, message content, recipient, callback material, and raw transport data

#### Scenario: Observability does not create a domain-action bypass
- **WHEN** an operator views delivery-recovery detail or a stuck-presentation aggregate
- **THEN** the surface provides no control that approves, rejects, expires, executes, or replays the parked domain action
- **AND** normal authenticated approval decision endpoints remain the only domain-action path

### Requirement: Prepared approval presentation is deliberate digest truth

The approval rail and selected dossier SHALL present an explicit server-observed `origin="prepared"` as a calm, accessible `Prepared` origin label while retaining the action's actual decision and execution status. Intended absence of a prepared-action push SHALL NOT render a failed-push warning. An ordinary confirmed failed push and independently observed failure or degraded evidence SHALL retain their existing truthful presentation. Unknown origin SHALL remain distinguishable from Prepared and SHALL NOT be inferred from absence or treated as an all-clear. This classification SHALL add no prepare, approve, execute, send, retry or provider authority.

ID: REQ-dashboard-approvals-004
Source: prepared-approval-origin-presentation/design.md; dashboard-design-language Kind Tags and Page Primitive; owner-released run13 S3 (bu-3b6goa)
Scope: v1-mandatory

#### Scenario: Prepared draft is calm in the rail and dossier

- **WHEN** real list and detail responses identify a pending digest-only action with explicit prepared origin and no actual failed push
- **THEN** both the mounted rail item and its selected dossier expose `Prepared` through neutral Dispatch category treatment and accessible text
- **AND** intended non-send does not create a failed-push warning, delivery-success claim or green executed state.

#### Scenario: Ordinary failed delivery remains a real failure

- **WHEN** an ordinary pending action has an explicit confirmed failed push, including a row whose origin classification is unknown
- **THEN** the rail and dossier retain the existing failure warning and safe failure context
- **AND** the Prepared classification rule neither silences real failure nor weakens existing action permissions.

#### Scenario: Unknown and malformed origin remain honest

- **WHEN** a list or detail response omits origin or carries null, malformed or unrecognized origin and lacks confirmed delivery success
- **THEN** the consumer distinguishes unknown classification from Prepared without inventing a prepared badge, a failed push or an all-clear
- **AND** actual decision status and independent delivery evidence remain visible under their existing contracts.

#### Scenario: Loading and degraded reads do not fabricate Prepared

- **WHEN** the list or dossier is loading, fails before data, or fails during refresh with cached data
- **THEN** existing loading, named error, partial-coverage and cached-evidence states remain explicit instead of fabricating a Prepared row or clean empty result
- **AND** any retained cached Prepared evidence is accompanied by its existing unavailable or stale indication and does not certify current delivery health.

#### Scenario: Origin label preserves selection status and decision boundaries

- **WHEN** an explicit prepared action is selected, changes decision or execution status, or the owner selects a different action
- **THEN** the origin label stays bound to that action and remains separate from its actual pending, approved, executed, rejected, expired or abandoned status
- **AND** existing keyboard selection, focus, dossier URL, expiry and server-authorized action controls remain intact
- **AND** no origin label triggers a prepare, approve, execute, send, retry or provider request.

### Requirement: External fact proposals show a typed review
The approvals dossier SHALL render a pending `relationship_assert_fact` action whose deduplication key starts with `external_mcp:` as a typed review rather than a raw tool-call preview. The review SHALL show the subject and object entity names, types and IDs, the predicate, a label stating that an external AI client proposed it and the client label, and the note and evidence URL, read from `relationship.external_fact_proposals`, as inert, non-clickable text. It SHALL state that an approved fact keeps third-party authority. Approve SHALL submit the exact displayed call through the existing approval route and SHALL offer no "create rule" option. Only that owner decision, under the owner's passkey dashboard session with the exact displayed call, SHALL approve the action: an approval from any other path, including a model-driven approvals tool call, SHALL be refused before any status change. The call SHALL be decided as reviewed: an owner edit SHALL be refused without execution, and the owner rejects instead. Reject and Defer SHALL keep their existing semantics. When an entity can no longer be resolved, approval SHALL be unavailable while Reject stays available.

ID: REQ-dashboard-approvals-904
Source: RFC 0039 D13 step 4; review-parked-entity-merge-approvals typed-review precedent (REQ-dashboard-approvals-902); heart-and-soul/security.md Approval Gates
Scope: v1-mandatory

#### Scenario: The owner sees who and what before approving
- **WHEN** the owner opens a pending external proposal
- **THEN** the dossier SHALL show both entities by name, type and ID, the predicate, and an "External AI client" label with the client label
- **AND** it SHALL show no raw `tool_args` dump

#### Scenario: Evidence links are inert
- **WHEN** the proposal carries an evidence URL and a note
- **THEN** both SHALL render as plain text that does not navigate, fetch or preview the URL

#### Scenario: Approval submits the displayed call
- **WHEN** the owner approves from the typed review
- **THEN** the request SHALL carry the exact displayed call, and a call changed since display SHALL be refused without execution

#### Scenario: An owner edit is refused
- **WHEN** the owner submits an approval of a pending external proposal with edited arguments
- **THEN** the approval SHALL be refused without execution and the action SHALL stay pending
- **AND** Reject SHALL still resolve the action

#### Scenario: Only the dashboard review approves
- **WHEN** an approval of a pending external proposal arrives without the dashboard review's exact displayed call, including from the approvals module's model-driven tool
- **THEN** it SHALL be refused before any status change

#### Scenario: No rule can be created from the review
- **WHEN** the owner opens the approve control of a pending external proposal
- **THEN** no "create a standing rule" option SHALL be offered

#### Scenario: Unresolvable entity blocks approval but not rejection
- **WHEN** the subject entity has been merged or deleted since parking
- **THEN** Approve SHALL be unavailable with a stated reason, and Reject SHALL still resolve the action

#### Scenario: Review is keyboard and screen-reader accessible
- **WHEN** the owner reaches the review by keyboard
- **THEN** every field and decision control SHALL be reachable by keyboard and SHALL be named for assistive technology

## Source References

- PLAN.md §5 `/approvals` API surface and §6 Phase 6 implementation order.
- Visual reference: the `ApprovalsPage` redesign prototype (graduated; now shipped in `frontend/`).
- Reuses `audit.append()` from dashboard-audit-log on every mutation.
- Non-Negotiable Rule 1 (owner sovereignty), `about/heart-and-soul/vision.md`.
- `about/heart-and-soul/security.md`, Approval Gates: execute the exact stored call the owner saw.
- RFC 0039 (`about/legends-and-lore/rfcs/0039-public-mcp-read-surface.md`), D13.
- RFC 0021 (decision loop), decision lifecycle; owner edit is withheld for external proposals.
- `openspec/changes/review-parked-entity-merge-approvals`, typed review in place of a generic call preview.
