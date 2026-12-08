# QA Dashboard

## Purpose

Dashboard pages and API endpoints that make QA staffer activity, progress, and usefulness visible to operators. Covers the QA overview page (a per-case dossier in the Dispatch design language), patrol detail views, investigation detail views with linked PR status, the case dossier layout, an investigations case-index page, a home page summary widget, and all supporting REST API endpoints. Deployed at the existing dashboard URL (https://butlers.example.ts.net/butlers-dev/).

## Requirements

### Requirement: QA Overview Page
The dashboard SHALL have a top-level QA page at route `/qa` that presents the QA staffer's work as a per-case dossier in the Dispatch design language. The page narrates what the staff caught and what it fixed; it is not a pipeline dashboard.

#### Scenario: Overview page layout
- **WHEN** a user navigates to `/qa`
- **THEN** the page renders, in vertical order:
  - **Sticky top bar**: severity filter (all / high / medium / low) and theme toggle, shared with `/overview` and `/butlers`
  - **Page header**: title "What the staff caught and fixed", clock (mono, `HH:MM` 24h, tabular nums), and a mono eyebrow "QA Staffer · dossier" plus "port :<N> · model <M> · patrol every <P>m" caption, where `P` is `[modules.qa].patrol_interval_minutes`
  - **KPI strip**: five hairline-divided cells in this exact order:
    - `prs landed · 24h`
    - `mttr · 24h`
    - `self-resolved · 7d`
    - `active cases · now`
    - `failed · 24h`
  - **Two-pane body** (320 px case-list rail on the left + dossier body on the right):
    - **Case list rail**: rule-separated rows; each row shows severity glyph (square, high/medium/low), short case id (e.g. `#218`), butler name, headline (one line), `detected` + `age` mono sub-line, a PR-state dot on the right, and a compact session-trace door when linked session evidence exists
    - **Dossier body** for the selected case (see Case Dossier Layout requirement)
- **AND** the page uses Inter Tight (sans), JetBrains Mono (mono), Source Serif 4 (serif), and the OKLCH palette tokens already shipped in `frontend/src/index.css` — no new tokens are introduced
- **AND** the page contains no card chrome, no drop shadows, no gradients, and no recharts components
- **AND** when no case is selected via `?case=`, the dossier body defaults to the most recent case in the rail (the rail's first row); when the rail is empty, the dossier body is hidden per the Empty case list scenario

#### Scenario: Empty case list
- **WHEN** the QA staffer has not produced any cases in the last 7 days
- **THEN** the case list rail renders a single serif-italic line "Nothing in the dossier." and the dossier body is hidden
- **AND** the KPI strip continues to render with zero values

#### Scenario: Case-list session trace door
- **WHEN** a case-list row has a non-null `healing_session_id` and/or a non-empty `session_ids[]`
- **THEN** it renders a compact, labeled navigation door to `/sessions/:id`, targeting the investigation session when present and otherwise the first failing session
- **AND** the door visibly states the number of distinct linked session traces and remains a sibling control to the row-selection button, so both controls have independent keyboard and screen-reader semantics
- **AND** when `healing_session_id` is null and `session_ids` is empty, no session-trace door is rendered

#### Scenario: Patrol pulse strip degraded source
- **WHEN** the overview page's recent-patrols pulse strip queries `GET /api/qa/patrols` and that query errors (network failure or non-2xx)
- **THEN** the strip renders a single-line `role="alert"` degraded note naming the patrols source inline with an em-dash qualifier (e.g. "Recent patrols: patrol source unreachable — recent patrols unavailable"), never vanishing into the same nothing as a genuinely clear stream
- **AND** a reachable-but-empty patrols source (no error, zero patrols) legitimately hides the strip, as does the still-loading state (no fabricated strip before the first response)

#### Scenario: KPI strip values
- **WHEN** the KPI strip renders
- **THEN** each cell shows:
  - A mono uppercase eyebrow label (`prs landed · 24h`, `mttr · 24h`, `self-resolved · 7d`, `active cases · now`, `failed · 24h`)
  - A large sans-500 tabular-nums numeric value
  - A mono sub-label describing context (`+2 vs prior 24h`, `−12m vs 7d`, `+4pp vs prior week`, `N awaiting CI · M escalated`, where N = `active_breakdown.awaiting_ci` and M = `active_breakdown.escalated_open_cases`)
- **AND** when MTTR is computed over an empty sample (no `pr_merged` closures in the window), the cell shows `—` and the sub-label reads `no repairs merged in 24h`
- **AND** the `failed · 24h` cell renders `kpis.failed_24h` with a destructive (red) tint on the numeric value only when the count is greater than zero — a zero-crash 24h stays neutral, never manufacturing alarm

#### Scenario: Force-patrol control surfaces the honest outcome
- **WHEN** a user activates the "Force patrol" control in the sticky top bar and confirms the prompt
- **THEN** the dashboard calls `POST /api/qa/force-patrol` and branches the toast on the response's `triggered` flag, not on the HTTP 202 accept alone (the endpoint accepts the request even when no patrol runs):
  - `triggered: true` → a success toast carrying the response `message`
  - `triggered: false` or absent → a warning toast carrying the response `message`, which names why no patrol ran (e.g. the QA daemon is unreachable, or a cycle is already in progress) — never a success toast
- **AND** a transport error (non-2xx / network failure) renders an error toast naming the failure

#### Scenario: Circuit-breaker control renders an honest tri-state
- **WHEN** the sticky top bar renders the QA circuit-breaker control, deriving its state from the `/api/qa/summary` query that feeds it
- **THEN** the control renders exactly one of three states, never defaulting a dead or in-flight feed to the calm "closed":
  - **closed** — the summary loaded and `circuit_breaker.tripped` is `false`: a muted, disabled "Circuit breaker closed" control (aria-label `QA circuit breaker closed`)
  - **tripped** — the summary loaded and `circuit_breaker.tripped` is `true`: an enabled destructive "Reset breaker" control (aria-label `Reset QA circuit breaker`)
  - **unknown** — the summary query is loading or errored: an amber, disabled "Circuit breaker unknown" control (aria-label `QA circuit breaker state unknown`); reset is withheld because trippedness is not proven
- **AND** the same tri-state (closed / tripped / **unknown** on `isError`) governs the butler-detail QA tab's `CircuitBreakerChip`, which derives from `GET /api/qa/circuit-breaker`

#### Scenario: Reset confirm shows the failing attempts as evidence
- **WHEN** a user activates the "Reset breaker" control while the breaker is tripped
- **THEN** the dashboard opens a confirm dialog (not a bare browser prompt) that lists the failing attempts from `GET /api/qa/circuit-breaker` (`recent_attempts` — id, status, relative close time), the evidence the breaker tripped on, before any reset is issued
- **AND** confirming issues `POST /api/qa/circuit-breaker/reset` and reports the outcome via toast; cancelling (or dismissing) issues no request
- **AND** when the circuit-breaker source is unreachable, the dialog names the missing evidence inline rather than presenting an empty confirm as calm

#### Scenario: Verdict opener names overdue patrols, pre-trip failure streaks, and watcher-death
- **WHEN** the page opener (`QaVerdictOpener`, composed from `GET /api/qa/summary` via the shared `DispatchVerdict` primitive) renders
- **THEN**, in addition to the existing breaker-tripped / last-patrol-failed / no-patrol-history / credential-presence clauses, it evaluates three more, all independent of each other and of the breaker-tripped state:
  - **Pre-trip failure streak** — when `circuit_breaker.consecutive_failures > 0` AND the breaker is not yet tripped, a clause names the streak and the trip threshold (`"N consecutive failures — breaker opens at <threshold>"`), naming the problem before it becomes a full trip rather than only after
  - **Overdue patrol** — when `last_patrol_at` is older than `2 × patrol_interval_minutes` (both already present on the summary response), a clause reads `"patrol overdue — last patrol <relative time>"`; entirely client-computable, no backend change
  - **Runtime-credential alert** — when `runtime_credential_alert` is non-null, a clause reads `"runtime CLI credential may be unhealthy — <alert text>"` — the watcher-death signal: `staffer_status` can read `healthy` while the QA staffer's own model dispatch is dying on a revoked/expired credential, since `staffer_status` only ever inspects patrol-run status and the healing circuit breaker

#### Scenario: Reset is a command-palette verb while tripped
- **WHEN** the QA overview page is mounted and the breaker is tripped
- **THEN** a "Reset circuit breaker" command is registered in the command palette's Actions group (alongside the always-present "Force patrol" verb), opening the same evidence-bearing confirm dialog
- **AND** the command is NOT registered while the breaker is closed or unknown — trippedness must be proven before the reset verb is offered

### Requirement: Patrol Detail Page
The dashboard SHALL have a drill-down page at `/qa/patrols/:patrolId` rendered in the Dispatch design language. It narrates a single patrol cycle as a rule-separated list with mono eyebrows, not as a tabular dashboard.

#### Scenario: Patrol detail layout
- **WHEN** a user navigates to `/qa/patrols/:patrolId`
- **THEN** the page renders:
  - **Header**: mono eyebrow "QA Patrol", H2 sans-500 22 px title containing the patrol's started-at timestamp, and a mono caption with duration, status, sources polled, and `log_lookback_minutes`
  - **Findings list**: rule-separated rows (no table), one per finding. Each row uses the grid `mark / id+butler / 1fr summary / meta`: severity glyph, mono fingerprint prefix + butler, anonymized `event_summary`, and a right-aligned mono "novel" badge or `dedup_reason`
  - **Dispatch summary**: rule-separated rows listing the findings that were dispatched as investigations, each linking to `/qa/investigations/:attemptId`
- **AND** the page reuses the same eyebrow / hairline / mono-numeral vocabulary as `/qa`

#### Scenario: Patrol not found
- **WHEN** the patrol ID does not exist
- **THEN** the page renders a single serif-italic line "Patrol not found." with the same chrome as the rest of `/qa/*`

### Requirement: Investigation Detail Page
The dashboard SHALL have a drill-down page at `/qa/investigations/:attemptId` that renders the same case dossier as `/qa?case=:attemptId`. The two routes mount the same `CaseDossier` component with no UX divergence.

#### Scenario: Investigation detail layout matches Case Dossier
- **WHEN** a user navigates to `/qa/investigations/:attemptId`
- **THEN** the page renders the Case Dossier layout (header + two-column diagnosis/PR + patrol journal) as defined by the Case Dossier Layout requirement
- **AND** the page includes a top eyebrow "QA Investigation · #<short_id>" and a back-link to `/qa`
- **AND** Dismiss and remove-dismissal remain available in their eligible states; no Retry action, client helper or mutation hook is exposed

#### Scenario: Investigation not found
- **WHEN** the attempt ID does not exist or has no `qa_patrol_id`
- **THEN** the page renders a serif-italic "Investigation not found." with the same chrome as the rest of `/qa/*`

### Requirement: Home Page QA Widget
The main dashboard page (`/`) SHALL include a compact QA staffer summary surface alongside existing status cards. The widget uses the same Dispatch primitives.

#### Scenario: QA widget content
- **WHEN** the dashboard home page loads
- **THEN** the QA widget displays:
  - QA staffer status (mono caption: `running`, `tripped`, `stopped`)
  - Last patrol timestamp + outcome
  - `active cases · now` count
  - Click-through to `/qa`
- **AND** the widget contains no Kanban-style columns and no charts

#### Scenario: QA staffer not deployed
- **WHEN** the QA staffer is not running or has no patrol records
- **THEN** the widget shows a single serif-italic line "QA staffer not active"

### Requirement: QA API Endpoints
The dashboard API SHALL expose endpoints under `/api/qa/` to support the frontend pages and provide state persistence for deduplication tracking. All endpoints SHALL use the standard response envelopes from RFC 0007: `ApiResponse<T>` for single-item responses, `PaginatedResponse<T>` for lists, `ErrorResponse` for errors.

#### Scenario: GET /api/qa/summary
- **WHEN** `GET /api/qa/summary` is called
- **THEN** it returns: `{ staffer_status, last_patrol_at, next_patrol_at, stats_24h: { patrols, findings, novel, dispatched, prs_opened }, stats_all_time: { prs_merged, prs_failed, success_rate }, circuit_breaker: { tripped, consecutive_failures }, active_sources: [str] }`

#### Scenario: GET /api/qa/patrols
- **WHEN** `GET /api/qa/patrols` is called with optional `limit` and `offset`
- **THEN** it returns a paginated list of patrol records ordered by `started_at` descending
- **AND** each record includes `sources_polled` array

#### Scenario: GET /api/qa/patrols/:patrolId
- **WHEN** `GET /api/qa/patrols/:patrolId` is called
- **THEN** it returns the full patrol record including nested findings

#### Scenario: GET /api/qa/patrols/:patrolId/findings
- **WHEN** `GET /api/qa/patrols/:patrolId/findings` is called
- **THEN** it returns all findings for that patrol cycle with dedup reasons, source types, and linked attempt IDs

#### Scenario: GET /api/qa/investigations
- **WHEN** `GET /api/qa/investigations` is called with optional `status` filter
- **THEN** it returns a paginated list of QA-originated healing attempts (those with non-null `qa_patrol_id`)
- **AND** each record includes `pr_url`, `pr_number`, and current status

#### Scenario: GET /api/qa/known-issues
- **WHEN** `GET /api/qa/known-issues` is called
- **THEN** it returns all active/open issues: healing attempts with status in (`dispatch_pending`, `investigating`, `pr_open`)
- **AND** grouped by fingerprint with occurrence count, affected butlers, and PR info where available

#### Scenario: POST /api/qa/known-issues/{fingerprint}/dismiss
- **WHEN** `POST /api/qa/known-issues/{fingerprint}/dismiss` is called with the fingerprint in the path and an optional body `{ dismissed_until, dismissed_by }`
- **THEN** the fingerprint is added to the dismissal cache in `public.qa_dismissals` (`dismissed_until` defaults to a year-9999 sentinel when omitted; `dismissed_by` defaults to `"dashboard_user"`)
- **AND** returns `ApiResponse[QaDismissal]`

#### Scenario: POST /api/qa/force-patrol
- **WHEN** `POST /api/qa/force-patrol` is called
- **THEN** the endpoint accepts the request (HTTP 202) and attempts to trigger a patrol cycle immediately, regardless of the schedule
- **AND** returns `ApiResponse` wrapping `{ triggered, message }`:
  - `triggered` is the honest signal for whether a cycle was actually kicked off (in-process or via the QA daemon MCP tool); it is `false` when no patrol could be started (no in-process callable AND no reachable daemon, or a cycle is already running)
  - `message` names the outcome (why a patrol did or did not run)

#### Scenario: GET /api/qa/circuit-breaker
- **WHEN** `GET /api/qa/circuit-breaker` is called
- **THEN** it returns `{ tripped, threshold, recent_statuses, recent_attempts }` derived from the last `threshold` (default 5) real launched QA investigation attempts (`healing_session_id IS NOT NULL`) that closed **after** the latest recorded reset

#### Scenario: POST /api/qa/circuit-breaker/reset
- **WHEN** `POST /api/qa/circuit-breaker/reset` is called while the breaker is tripped
- **THEN** it records one auditable row in `public.breaker_resets` (`breaker='qa'`, `reset_by`, `reset_at`, optional `reason`) and returns `{ reset: true, message }`
- **AND** it SHALL NOT fabricate history — no synthetic `qa_patrols` row and no synthetic `healing_attempts` row are created
- **AND** the dispatch-admission gate and every dashboard breaker query count only attempts that closed after the latest reset, so the breaker admits new dispatches while the real failure history (patrols, attempts, all-time stats, and the derived `staffer_status`) remains visible and un-fabricated
- **WHEN** `POST /api/qa/circuit-breaker/reset` is called while the breaker is **not** tripped
- **THEN** it is a no-op and returns `{ reset: false, message }` without writing a `breaker_resets` row

#### Scenario: GET /api/qa/trends
- **WHEN** `GET /api/qa/trends` is called with `days` parameter (default: 7)
- **THEN** it returns daily aggregated stats: `[{ date, patrols, findings, novel, dispatched, prs_opened, prs_merged, success_rate, by_source: { source_type: count } }]`

#### Scenario: GET /api/qa/dismissals
- **WHEN** `GET /api/qa/dismissals` is called
- **THEN** it returns all active dismissals (dismissed_until > now()) for management

#### Scenario: DELETE /api/qa/dismissals/{fingerprint}
- **WHEN** `DELETE /api/qa/dismissals/{fingerprint}` is called
- **THEN** the dismissal for that fingerprint is removed
- **AND** subsequent patrol cycles will treat findings with that fingerprint as novel again

### Requirement: QA Settings Surface
The dashboard settings page SHALL expose the operator-managed configuration needed for QA investigations to clone, commit, and open PRs successfully.

#### Scenario: QA Staffer settings card
- **WHEN** the user opens `/settings`
- **THEN** the "QA Staffer" card shows repository configuration, GitHub token status, git author identity status, and the allowed-repositories whitelist
- **AND** the configuration badge is only "Configured" when repository settings exist, `BUTLERS_QA_GH_TOKEN` is present, and both `BUTLERS_QA_GIT_AUTHOR_NAME` and `BUTLERS_QA_GIT_AUTHOR_EMAIL` are present

#### Scenario: Git author identity is editable
- **WHEN** the operator edits the QA Staffer card's git author identity fields
- **THEN** the dashboard stores `BUTLERS_QA_GIT_AUTHOR_NAME` and `BUTLERS_QA_GIT_AUTHOR_EMAIL` via the shared secrets/settings backend
- **AND** those values are treated as the commit identity for QA-generated commits
- **AND** they are validated and surfaced independently from the GitHub token because git commit identity and GitHub authentication are separate requirements

### Requirement: Navigation Integration
The QA page SHALL be accessible from the dashboard's main navigation. The nav-config entry already exists; the redesign does not change its position.

#### Scenario: Sidebar navigation entry
- **WHEN** the dashboard sidebar is rendered
- **THEN** a "QA" navigation item links to `/qa`
- **AND** it is grouped with other infrastructure items as configured in `frontend/src/components/layout/nav-config.ts`
- **AND** it shows a badge with the count of open QA escalations when > 0 (red variant; `badgeKey: 'qa-escalations'`, sourced from `active_breakdown.escalated_open_cases` in `GET /api/qa/summary`)

#### Scenario: Router registration
- **WHEN** the frontend router is configured
- **THEN** routes `/qa`, `/qa/patrols/:patrolId`, `/qa/investigations`, and `/qa/investigations/:attemptId` are registered
- **AND** all routes render within the `RootLayout`

### Requirement: Backward Compatibility with Healing API
The existing `/api/healing/` router SHALL continue to function unchanged. QA-originated investigations appearing in `healing_attempts` (with non-null `qa_patrol_id`) will be visible in existing healing endpoints — this is intentional and provides a unified view.

#### Scenario: Existing healing API shows QA investigations
- **WHEN** `GET /api/healing/attempts` is called
- **THEN** QA-originated investigations (qa_patrol_id IS NOT NULL) appear alongside per-butler self-healing attempts
- **AND** the `qa_patrol_id` field distinguishes them
- **AND** no changes to the existing healing API response schema are required (qa_patrol_id is an additive nullable field)

### Requirement: Case Dossier Layout
The QA dashboard SHALL render any single case (either as the right-pane on `/qa?case=` or as the full body of `/qa/investigations/:attemptId`) using a shared Case Dossier component composed of a header, a two-column diagnosis/PR body, and a full-width patrol journal.

#### Scenario: Dossier header
- **WHEN** the Case Dossier renders
- **THEN** the header row shows: severity glyph, mono `#<short_id>`, mono `· <butler>`, mono `· detected <HH:MM>`, and a right-aligned state track ("detect — diagnose — pr — landed" with an `escalated` variant and a `failed` variant)
- **AND** the `escalated` variant renders an amber `· escalated` suffix with `pr`/`landed` shown in amber (handed to the user, no fix); the `failed` variant renders a destructive (red) `· failed` suffix with `pr`/`landed` shown in the destructive color (the investigation crashed before ever reaching a fix) — the two terminal stops are visually distinct so a dead investigation is never mistaken for a deliberate escalation
- **AND** below the row, an H2 sans-500 22 px headline renders the case's `headline` (or `event_summary` as a fallback when `investigation_notes.headline` is null)
- **AND** the case-list rail marks a `failed`-state row with a destructive `· failed` suffix on its detected/age sub-line, alongside the existing severity glyph and PR-state dot

#### Scenario: Active dismissal display
- **WHEN** the Case Dossier renders a case whose fingerprint has an active dismissal record (`qa_dismissals` row with `dismissed_until > now()`)
- **THEN** the header renders a mono caption "dismissed until <dismissed_until>" beneath the sev/id/butler row
- **AND** a "remove dismissal" pill action is rendered alongside the eligible Dismiss action, without a Retry control
- **AND** clicking "remove dismissal" calls `DELETE /api/qa/dismissals/{fingerprint}` and triggers a re-fetch of the case so the caption and pill disappear

#### Scenario: Terminal history has neither Retry nor Dismiss
- **WHEN** the case's derived `stage` is terminal (`landed`, `escalated`, or `failed`)
- **THEN** neither Retry nor Dismiss is rendered; terminal history is not a false-positive dismissal candidate
- **AND** every other stage (`detect`, `diagnose`, `pr`) offers Dismiss when a fingerprint is linked and no dismissal is active
- **AND** every stage withholds Retry, while existing dismissal removal and history remain available

#### Scenario: Failure banner quotes the crash
- **WHEN** the Case Dossier renders a case whose `state_track_stage` is `failed`
- **THEN** the diagnosis column opens with a destructive (red) serif-italic banner and a bounded raw `error_detail` block
- **AND** a failed case with `proposal_state = "unpublished"` says that a local proposal was produced but publication failed; other failed cases use the generic crash copy
- **AND** the Diagnosis/Hypothesis/Evidence/Considered sections beneath it fall back to "No investigation notes were captured for this case." (the same fallback `pr`/`landed`/`escalated` use) rather than the in-flight "Diagnosing…" copy, since a `failed` case is terminal, not still working
- **AND** a failed case with no retained proposal renders "No PR. Investigation failed." in the destructive color (not the calm "No PR yet." reserved for in-flight, pr-less stages, and not "No PR. Escalated to user.", which asserts a human hand-off that never happened for a crash)

#### Scenario: Diagnosis column
- **WHEN** the Case Dossier renders the left column
- **THEN** it renders these sections in order, each preceded by a mono uppercase eyebrow:
  - **Diagnosis** — serif paragraph rendered from `investigation_notes.blurb_segments`. Plain strings render as-is; anchored segments render the inner text plus a mono superscript `[N]` matching the claim's number-in-order-of-appearance
  - **Hypothesis** — single mono line rendered from `investigation_notes.hypothesis`
  - **Evidence · log fragments** — mono grid rows rendered from `investigation_notes.evidence_lines[]`; each row shows ts, level, butler, msg, and the bracketed claim numbers `[N]` it supports
  - **Considered & ruled out** — rendered from `investigation_notes.counter_evidence[]`; one row per entry showing hypothesis + reason + verdict
- **AND** for `proposal_state = "unpublished"`, the diagnosis uses the root-cause `hypothesis` and does not render agent-authored `blurb_segments` that may describe proposed code in present tense
- **AND** when the user hovers a claim segment in the Diagnosis paragraph, every evidence row whose id appears in that claim's `evidence_ids[]` is visually highlighted; when the user hovers an evidence row, the claim segments referencing that row's id are highlighted (bidirectional linkage)

#### Scenario: Proposed fix column
- **WHEN** the Case Dossier renders the right column
- **THEN** it renders a PR panel (when `pr` is non-null) containing:
  - State chip (drafted/open/merged/closed) with appropriate state color from the Dispatch palette
  - A neutral `PR state unknown` chip when a known PR has nullable lifecycle; its Open PR link remains available, without a no-PR, closed, merged or success claim
  - Mono `pr #<number> · <state>`
  - Sans-500 14 px PR title
  - Mono caption with branch name, CI status, `+<additions> −<deletions>`
  - "Why this fix" eyebrow followed by a serif-italic 13 px line rendered from `investigation_notes.why_this_fix`
  - "Diff preview" eyebrow followed by a line-kind-aware diff renderer for `investigation_notes.diff_snapshot[]`
  - Mono footer caption with `opened <HH:MM>` and optional `· merged <HH:MM>`
- **AND** when `pr` is null, the column renders a single serif-italic line "No PR — escalated to user."
- **AND** when `proposal_state = "unpublished"`, the column instead labels the artifact `Local proposal`, explains that publication failed and no PR was created, and retains `why_this_fix` plus the diff under proposal-specific labels

#### Scenario: Session trace doors
- **WHEN** the Case Dossier renders a case whose attempt carries a `healing_session_id` and/or a non-empty `session_ids[]`
- **THEN** it renders a "Session trace" section with a real navigation door (a react-router `<Link>` to `/sessions/:id`, not a dead onClick) for the investigation session (`healing_session_id`) and one door per failing session in `session_ids[]`
- **AND** when `healing_session_id` is null AND `session_ids` is empty, the section is not rendered at all — no empty header and no broken link

#### Scenario: Patrol journal section
- **WHEN** the Case Dossier renders the full-width patrol journal section
- **THEN** the section renders a mono row for each event from `/api/qa/cases/:id/journal`, in chronological order: ts (`HH:MM`), step name in step color (flagged/opened amber, sampled/cross-checked/drafted neutral, considered/wait/tick dim, concluded/merged green, escalated amber), text, and an optional dim detail line beneath
- **AND** an eyebrow above the section reads "Patrol journal · every QA decision on this case" with a right-aligned `<count> entries · patrol every <P>m` caption
- **AND** when `proposal_state = "unpublished"`, a `concluded` event's agent-authored proposal detail is replaced with the factual projection `Proposal remained unpublished.` so proposed behavior cannot read as deployed
- **AND** when the case has no journal events yet, the section is hidden entirely

### Requirement: QA Cases API
The dashboard API SHALL expose case-shaped resources under `/api/qa/cases` for the dossier renderer. The resources join `qa_findings`, `healing_attempts`, and `qa_investigation_events` into a per-case shape; they do not replace `/api/qa/investigations` (which retains its existing semantics).

#### Scenario: GET /api/qa/cases
- **WHEN** `GET /api/qa/cases` is called with optional `limit` (default 25), `sev` (`high|medium|low|all`), and `since` (`24h`, `7d`, `30d`, `all`; default `7d`)
- **THEN** it returns a paginated list of cases ordered by most recent first
- **AND** each case includes: `id` (UUID, the canonical attempt id), `short_id` (`#NNN` derived from id), `sev` (high/medium/low mapped from severity int), `butler`, `headline` (from `investigation_notes.headline` or fallback to the linked finding's `event_summary`), `detected` (earliest `qa_findings.first_seen`), `age_seconds`, `state` (one of: `detect`, `diagnose`, `pr`, `landed`, `escalated`, `failed`), `pr_state` (drafted/open/merged/closed or null), `pr_url` (or null), `healing_session_id` (or null), and `session_ids[]` (empty when no failing sessions were captured)
- **AND** `?state=failed` filters to terminal-crash attempts (`status IN ('timeout', 'anonymization_failed')`, or `status = 'failed'` without a human-action marker) — the same precedence `state_of_case()` uses, so the filter and the rendered badge never disagree

#### Scenario: GET /api/qa/cases/:id
- **WHEN** `GET /api/qa/cases/:id` is called with an attempt UUID
- **THEN** it returns the full dossier payload: the case summary, `state_track_stage`, derived `proposal_state` (`none`, `unpublished`, or `published`), `proposal_diff_snapshot` (validated independently so a diff-only fallback remains visible), `investigation_notes` (or null when no notes have been emitted yet), `verification_receipt` (the dispatcher-executed `VerificationReceipt` when present and valid, or null), a `pr` summary block (or null), the most recent 50 journal events, the attempt's `healing_session_id` (or null), its `session_ids[]` (empty when none), and `error_detail` (the raw `healing_attempts.error_detail` text, or null — populated regardless of state, but only rendered by the UI's failure banner in the `failed` state)
- **AND** when the attempt id does not exist, it returns the standard 404 envelope from RFC 0007
- **AND** known PR identity is independent of nullable PR lifecycle: terminal attempt outcomes never imply a closed PR, and unavailable lifecycle metadata retains the PR summary/link and published classification
- **AND** read-only dossier metadata may supersede a positive local PR state with explicit GitHub open/draft/closed/merged evidence; only a positively merged observation supplies the merge timestamp, never the attempt's closure time
- **AND** missing, malformed or unavailable provider observations do not synthesize lifecycle; an unavailable checks observation does not discard valid PR lifecycle metadata, and case-list reads perform no provider lookup

#### Scenario: GET /api/qa/cases/:id/journal
- **WHEN** `GET /api/qa/cases/:id/journal` is called with optional `cursor` and `limit` (default 50, max 500)
- **THEN** it returns a paginated chronological stream of `qa_investigation_events` for that case
- **AND** the response envelope is `PaginatedResponse[QaJournalEvent]`

#### Scenario: Cases API uses the standard envelopes
- **WHEN** any `/api/qa/cases*` endpoint responds
- **THEN** it uses the response envelopes defined by RFC 0007 (`ApiResponse<T>` for single, `PaginatedResponse<T>` for lists)

### Requirement: QA Summary KPI Extension
The `/api/qa/summary` endpoint SHALL include a `kpis` block computed from `healing_attempts` for the redesigned KPI strip. The block is additive — all pre-existing fields on the summary response remain unchanged.

#### Scenario: Summary KPI block
- **WHEN** `GET /api/qa/summary` is called
- **THEN** the response includes `kpis: { prs_landed_24h, mttr_24h_seconds, self_resolved_7d_pct, active_cases_now, failed_24h, prs_landed_prior_24h, mttr_prior_24h_seconds, self_resolved_prior_7d_pct, failed_prior_24h }`
- **AND** `prs_landed_24h` is the count of `healing_attempts` rows with `status = 'pr_merged'` AND `closed_at >= now() - 24 hours`
- **AND** `mttr_24h_seconds` ("time to repair") is the average `closed_at - created_at` in seconds across `healing_attempts` rows with `closed_at >= now() - 24 hours` AND `status = 'pr_merged'` ONLY; `null` when the sample is empty. Terminal crashes are deliberately excluded from this average — mixing them in previously let a day of 100% crashes and zero repairs read as a fast MTTR, the number improving the faster the staffer crashed
- **AND** `failed_24h` is the count of `healing_attempts` rows with `status IN ('failed','timeout','anonymization_failed')` AND `closed_at >= now() - 24 hours` (mirrors `CIRCUIT_BREAKER_FAILURE_STATUSES`; `unfixable` is excluded — it is a design decision, not a crash), rendered beside MTTR with a destructive tint when greater than zero
- **AND** `self_resolved_7d_pct` is the float percentage `pr_merged / (pr_merged + unfixable + failed)` over `closed_at >= now() - 7 days`
- **AND** `active_cases_now` is the count of `healing_attempts` rows with `status IN ('dispatch_pending','investigating','pr_open')`
- **AND** the summary response also exposes an `active_breakdown` field: `{ awaiting_ci: int, escalated_open_cases: int }`. `awaiting_ci` is the count of `active_cases_now` rows with `status='pr_open'`. `escalated_open_cases` is the count of `healing_attempts` rows with `status IN ('unfixable','failed') AND failed_with_human_action(attempt) AND (closed_at IS NULL OR closed_at >= now() - 7 days)` — it is NOT a subset of `active_cases_now`; it counts terminal-but-unresolved cases that still need operator action
- **AND** the helper `failed_with_human_action(attempt) -> bool` is the single canonical detector of an "escalated" case (checks `attempt.status IN ('unfixable','failed')` plus a documented human-action substring on the TEXT `error_detail` column: any of `"human action"`, `"operator"`, `"escalat"` via case-insensitive match); both the KPI sub-label and the `state_of_case()` mapping use this helper
- **AND** `state_of_case()` maps every terminal crash NOT caught by `failed_with_human_action()` (i.e. `status IN ('failed','timeout','anonymization_failed')` without a human-action marker) to the `failed` case state — never to `detect`, which would render a dead investigation identically to a brand-new, still-in-flight one

#### Scenario: Circuit breaker threshold and runtime-credential-alert on the wire
- **WHEN** `GET /api/qa/summary` is called
- **THEN** `circuit_breaker` includes a `threshold` field (the consecutive-failure count that trips the breaker; defaults to 5, matching `_CIRCUIT_BREAKER_THRESHOLD`)
- **AND** the response includes `runtime_credential_alert: string | null` — non-null when a workhorse-tier `model_catalog` entry the QA butler is eligible to dispatch on (per the same effective-`enabled`/`complexity_tier='workhorse'` resolution `_fetch_model_from_catalog` uses) has an open dispatch-outcome circuit breaker (`butlers.core.model_routing.get_breaker_state`, fully derived from `public.model_dispatch_attempts` — no live CLI probe) whose most recent `runtime_failure` text matches a provider auth/credential marker (the same vocabulary `butlers.core.failover_classifier.is_provider_auth_marker` uses); `null` otherwise, including on query failure (best-effort, non-fatal)

### Requirement: Investigations List Page
The dashboard SHALL render the case index at `/qa/investigations` using the Dispatch case index pattern: a rule-separated list of `QaCaseSummary` rows. The page does not render a Kanban or a tabular dashboard.

#### Scenario: Investigations list layout
- **WHEN** a user navigates to `/qa/investigations`
- **THEN** the page renders a sticky filter bar (state, severity, butler, time range) and a rule-separated list of cases
- **AND** each row uses the same grid as the `/qa` rail (severity glyph, mono short id, butler, headline, detected/age, PR-state dot)
- **AND** clicking a row navigates to `/qa/investigations/:attemptId` (which renders the same dossier as `/qa?case=`)

#### Scenario: Empty list
- **WHEN** no cases match the active filters
- **THEN** the page renders a single serif-italic line "Nothing matches." with no other chrome

### Requirement: QA Patrol Status Semantics

The QA dashboard SHALL treat the existing `public.qa_patrols.status` vocabulary
as an explicit cross-layer contract. The canonical accepted values are `running`,
`clean`, `findings_dispatched`, `error`, `skipped_overlap`, `suppressed`, and `halted`;
`halted` marks a patrol whose novel findings were not dispatched because a halting gate stopped
remediation (open circuit breaker, no executor model, full concurrency cap) and is recorded with a
`halt_reason`. An open breaker or a full cap queue their findings; with no model they are not
dispatched and a later patrol rediscovers them.

#### Scenario: Canonical patrol-status filter validation

- **WHEN** an operator requests `GET /api/qa/patrols` with `status` equal to one of
  the seven canonical values
- **THEN** the API accepts the filter and returns matching patrol records
- **AND** when `status` is any other value, the API returns HTTP 422 naming the
  rejected value and the canonical vocabulary

#### Scenario: Persisted unknown status remains observable

- **WHEN** a patrol list or patrol-detail read returns a persisted status outside
  the canonical vocabulary
- **THEN** the API preserves that raw response value for read-only presentation
- **AND** it SHALL NOT coerce that value to `clean`, reject the whole response, or
  mutate the patrol record

#### Scenario: Summary derives an explicit unknown-status condition

- **WHEN** `GET /api/qa/summary` selects a latest completed patrol whose persisted
  `status` is outside the canonical vocabulary
- **THEN** `last_patrol.status` preserves that raw value for forensic API consumers
- **AND** `staffer_status` is `unknown_patrol_status`, not `healthy`, `unknown`, or
  `error`
- **AND** the endpoint SHALL NOT add or normalize a persisted patrol status or change
  patrol-dispatch policy

#### Scenario: Total overview status presentation

- **WHEN** the QA overview renders a recent patrol
- **THEN** its status dot and accessible patrol-link name use these semantics:
  - `clean`: label `clean`, healthy green
  - `findings_dispatched`: label `findings dispatched`, amber attention
  - `suppressed`: label `findings suppressed`, amber warning
  - `halted`: label `dispatch halted`, amber warning
  - `error`: label `patrol error`, destructive red
  - `running`: label `patrol running`, explicit muted non-success
  - `skipped_overlap`: label `patrol skipped due to overlap`, explicit muted
    non-success
- **AND** no supported non-clean status uses the healthy green token

#### Scenario: Unknown patrol status fails closed in the overview

- **WHEN** the QA overview receives a future, malformed, or corrupt patrol-status
  value
- **THEN** it renders the label `unknown patrol status` with a destructive status
  dot
- **AND** it SHALL NOT render healthy green or a clean label

#### Scenario: Patrol detail uses the same human status label

- **WHEN** an operator opens a QA patrol detail
- **THEN** its metadata caption renders the same human-readable status label as
  the overview mapping for every canonical value
- **AND** an unknown persisted value renders `unknown patrol status`, not the raw
  storage identifier or a clean label

#### Scenario: QA butler patrol cadence uses the total status presentation

- **WHEN** an operator opens the QA butler detail's recent-patrol cadence stripe
- **THEN** each status badge renders the same human-readable label as the shared
  patrol-status mapping for every canonical value
- **AND** only `clean` is green; `findings_dispatched`, `suppressed` and `halted` use amber
  attention semantics; `error` and an unknown persisted value are destructive; and
  `running` and `skipped_overlap` remain explicit muted non-success states
- **AND** an unknown persisted value renders `unknown patrol status`, never its raw
  storage identifier or a healthy presentation

#### Scenario: Status meaning is accessible without motion

- **WHEN** an operator reaches a recent-patrol link by keyboard or assistive
  technology
- **THEN** its accessible name contains the human status label and finding count,
  while the visual dot remains decorative
- **AND** status changes use no added animation or pulse, so reduced-motion users
  receive the same immediate state information

#### Scenario: Polling remains presentation-only

- **WHEN** dashboard polling returns a newer patrol row while another patrol is
  running or completing
- **THEN** the overview and detail render the latest returned status through the
  same mapping
- **AND** neither view changes patrol status, dispatches work, or changes
  suppression policy

### Requirement: QA summary and case rail source honesty

The QA overview SHALL distinguish an unavailable summary or case source from a successful empty result.

#### Scenario: Summary unavailable

- **WHEN** the QA summary is loading or errors without cached data
- **THEN** KPI context names the summary as unavailable and MUST NOT claim no repairs or a calm zero

#### Scenario: Case rail unavailable

- **WHEN** the case rail query errors
- **THEN** it renders a named degraded note with retry
- **AND** a successful empty query continues to render "Nothing in the dossier."

### Requirement: Circuit Breaker Names Its Cause And Next Probe

The QA circuit-breaker route and the summary's breaker SHALL name why the breaker tripped and when
it next probes. `dominant_cause` SHALL be the one cause every counted failure shares and `mixed`
when they differ, with `cause_counts` carrying the per-cause counts; `opened_at` and
`next_probe_at` SHALL come from the same derivation dispatch admission uses. Each counted attempt
SHALL carry its `reason_class` and the first line of its own error text as `reason_text`. An
unrecognised error text SHALL be an `execution_failure`, never a structural cause. Patrol reads
SHALL carry `halt_reason`, the gate that stopped dispatch when the status is `halted`.

ID: REQ-qa-dashboard-902
Source: bu-ejow5p.3 (run 25 move 3), slice S3; owner decision on bu-ejow5p.3 adopting the bead design
Scope: v1-mandatory

#### Scenario: A uniform structural cause is named

- **WHEN** five consecutive failures all carry `publication_unavailable`
- **THEN** `dominant_cause` is `publisher_unconfigured` and `cause_counts` is `{"publisher_unconfigured": 5}`
- **AND** `next_probe_at` is 15 minutes after the newest failure

#### Scenario: Mixed failures are labelled mixed

- **WHEN** the counted failures have more than one cause
- **THEN** `dominant_cause` is `mixed` and `cause_counts` lists each cause with its count

#### Scenario: A closed breaker names nothing

- **WHEN** the breaker is closed
- **THEN** `dominant_cause` and `next_probe_at` are null

#### Scenario: Failed probes push the next probe out

- **WHEN** the streak holds two failures beyond the threshold
- **THEN** `next_probe_at` is 60 minutes after the newest failure

#### Scenario: A halted patrol names its gate

- **WHEN** a patrol read returns status `halted`
- **THEN** `halt_reason` is `circuit_breaker`, `no_model` or `concurrency_cap`

### Requirement: QA Surfaces Name The Breaker Cause And Halting Gate

The `/qa` verdict opener SHALL name the open breaker's cause and next probe time when the API supplies them, and SHALL link a halted last patrol with the gate that halted it. A patrol's status label SHALL carry the gate for a `halted` status wherever patrol status is shown. The dashboard briefing's QA attention item and the Overview attention row SHALL name the same cause when it is known. The breaker reset dialog SHALL show the dominant cause, each counted attempt's reason text and a forecast of what a reset will do; the forecast SHALL be withheld when the cause is `mixed` or unknown, because a prediction over unlike failures is a guess.

ID: REQ-qa-dashboard-903
Source: bu-ejow5p.3 (run 25 move 3), slice S3b; owner decision on bu-ejow5p.3 adopting the bead design
Scope: v1-mandatory

#### Scenario: The opener names the cause and the next probe

- **WHEN** the breaker is open with a single cause and a next probe time
- **THEN** the opener reads that the breaker is open for that cause with its next probe time

#### Scenario: A halted patrol is linked with its gate

- **WHEN** the last patrol's status is `halted`
- **THEN** the opener links the patrol and names its `halt_reason`

#### Scenario: A mixed cause gets no forecast

- **WHEN** the reset dialog opens while `dominant_cause` is `mixed`
- **THEN** it states that no forecast is available and makes no claim about a reset's outcome

#### Scenario: The briefing and the Overview name the same cause

- **WHEN** the breaker is open with a known single cause
- **THEN** the briefing's QA attention description and the Overview attention row title both name that cause in the same words

### Requirement: Case Dossier API Surfaces Dispatcher Verification Receipt

`GET /api/qa/cases/:id` (`QaCaseDossier`) SHALL expose an additive nullable `verification_receipt`
field sourced exclusively from `qa_findings.structured_evidence.verification_receipt` and validated
against `VerificationReceipt`. When present and valid, the dossier SHALL return the
dispatcher-recorded receipt fields (`schema_version`, `diagnosis_outcome`, `reason`, `base_sha`,
`head_sha`, `base_tree_digest`, `head_tree_digest`, `reproducer_nodes`, `infra_touched`,
`infra_touched_files`, `red`, `green`, `ruff`, `reused`, and `verified_at`) without rewriting
verdicts or synthesizing execution results from agent-authored `investigation_notes`. When the
stored receipt is absent or fails schema validation, `verification_receipt` SHALL be returned as
`null` without failing the dossier read or implying that the patch was verified.

ID: REQ-qa-dashboard-906
Source: bu-ejow5p.14 (run 25 move 14), PR #6297; bu-ejow5p.25; owner decision on bu-l34qcx adopting run 25 moves
Scope: v1-mandatory

#### Scenario: Dossier returns dispatcher verification receipt when present

- **WHEN** `GET /api/qa/cases/:id` reads a case whose finding stores a valid `structured_evidence.verification_receipt`
- **THEN** `QaCaseDossier.verification_receipt` contains the validated `VerificationReceipt` including `diagnosis_outcome` (`patch_ready` or `patch_unverified`), `reason`, `infra_touched`, `infra_touched_files`, `reproducer_nodes`, and the `red`, `green`, and `ruff` run receipts

#### Scenario: Dossier returns null when receipt is absent or malformed

- **WHEN** `GET /api/qa/cases/:id` reads a case with no stored `verification_receipt` or an unparseable payload in `structured_evidence.verification_receipt`
- **THEN** the endpoint returns HTTP 200 with `verification_receipt = null`
- **AND** agent-authored `investigation_notes` are never promoted into `verification_receipt`
