# Old contract dispositions

Each row is one requirement of the canonical dashboard specs at commit `1c4c1714f87eb798032148c56cbf02c977dc8478`,
with the disposition first recorded for it. The 147 rows marked `REMOVED-at-M6` are
withdrawn: `retained-contracts.md` gives each of them a KEEP disposition (design.md,
"Complete contract migration and active ownership"). The requirement and scenario bodies are not
copied here; read them in `openspec/specs/<capability>/spec.md`, or at that commit with
`git show 1c4c1714f87e:openspec/specs/<capability>/spec.md`. A disposition is an
account for review, not a release of any gate; the semantic successor account is subject
to fresh independent review.

504 requirements, 1850 scenarios.

| Capability | Requirement | Scenarios | Disposition | Successor | Note | Scenario dispositions |
|---|---|---|---|---|---|---|
| dashboard-api | FastAPI Application Factory | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Standard Response Envelopes | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-008 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-008 (N2) |
| dashboard-api | Error Handling Middleware | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | API Client (Frontend) | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | DatabaseManager (Per-Butler Pool Management) | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Cross-Butler Fan-Out | 7 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-001 | N3 | Fan-out across all butlers; Fan-out with butler filter; Partial failure resilience; Sessions cross-butler merge; Sessions degraded pools are named, not rendered as an all-clear; Session detail splits not-found from source-degraded: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-001 (N3) / Fan-out failure reporting for degraded envelopes: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-008 (N3) |
| dashboard-api | Session Trigger-Breakdown Degradation Is Distinct from Scalar Degradation | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-001 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-001 (N3) |
| dashboard-api | Sessions Owner-Timezone Day-Window Date Filters | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Cross-Butler Search Degraded-Source Honesty | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-001 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-001 (N3) |
| dashboard-api | MCP Client Proxy | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N2 | Lazy client connection; Client reconnection; Tool invocation proxy; State write via MCP; Module runtime states degrade gracefully when module_mgmt is gated; Schedule CRUD via MCP: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N2) / Butler unreachable; State write/delete to a group-gated butler returns 409; Module toggle to a group-gated butler returns 409: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N3) |
| dashboard-api | Butler-Specific Route Auto-Discovery | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Butler Discovery and Status Probing | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | SSE Real-Time Streaming | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | OAuth Bootstrap Flow | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Generic Secrets Management | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Secrets Inventory and Per-Credential Read Endpoints | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Spotify exclusion from generic Secrets authority | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Spotify exclusion from generic Relationship entity-info authority | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Secrets Mutation Endpoints | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Secrets Audit-History and Breaks-Catalogue Endpoints | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | OAuth Per-Provider Generalisation | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Response Envelope Conformance for Secrets and OAuth Namespaces | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Pricing and Cost Estimation | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Workspace | 9 | kept-as-is | kept | N4 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Memory Endpoints (Cross-Butler Fan-Out) | 12 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Consolidation Run Audit Table (additive-only) | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Issues Aggregation | 12 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Butler Eligibility Control | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Overlay Projection | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Day-Briefing Card Read | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Quick-Add Parse Endpoint | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Meeting-Prep Rail Endpoint | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar ICS Export | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar ICS Subscribe Feed | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar ICS Import With Dedup | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Prep Rail Surfaces Merged Message Context | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Duplicate-Cluster Review | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Dedup Rules | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Keep-Separate Override | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Mutation Audit-Trail Read Endpoint | 5 | kept-as-is | kept | N5 | all: kept-as-is; successor unchanged (N5) |
| dashboard-api | Calendar Mutation Undo Endpoint | 11 | kept-as-is | kept | N6 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Workspace Single-Entry Lookup | 2 | kept-as-is | kept | N7 | all: kept-as-is; successor unchanged (N7) |
| dashboard-api | Calendar Butler-Event Recurrence Preview | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Reminder Dismiss and Snooze | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Calendar Workspace Linked-People Hydration | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Decisions Digest Endpoint | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Scheduled Decision-Convention Lint Uses Live Candidates | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Memory stats expose typed graph-health coverage | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Content-Blind Secrets Probe and Reauthorize Mutations | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Session List Owner-Cancellation Discriminator | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-006 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-006 (N3) |
| dashboard-api | Approval metrics identify partial source families | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Canonical Calendar Workspace Operational Ownership | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Queued Calendar Workspace Sync Acknowledgement | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Memory APIs Expose Truthful Source Episode State | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Snapshot-backed Bead detail endpoint | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Exact Audit-To-Issues Evidence Door | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Canonical CLI Authority Projection | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Dashboard Query Defaults and Refresh | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Audit Log Credential-Key Filter | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Cross-Domain API Route Rules | 10 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-008 | N2 | Single-session detail is served only by the cross-butler route: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-008 (N3) / Ingestion-events list uses the cursor envelope and channels filter; Schedule Execution Semantics; Dashboard conversation stream and Stop semantics; Notifications degraded source is named, not rendered as an all-clear; Manual retry re-sends a failed notification and links the new attempt; Manual retry rejects a non-failed notification; Concurrent or replayed retry/escalate never double-delivers; Manual escalate re-sends on the owner's alternate channel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-008 (N2) / Approvals degraded pools are named, not rendered as an empty queue: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-api | Explicit Unanswered Calendar Invitations | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-api | Approval origin survives list and detail projection | 5 | kept-as-is | kept | N8 | all: kept-as-is; successor unchanged (N8) |
| dashboard-api | Approved Calendar Invitation Response Surface | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Cross-Butler Session Explorer | 8 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) |
| dashboard-visibility | Sessions Verdict Withholds Partial Trigger Attribution | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-001 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-001 (N3) |
| dashboard-visibility | Session Table Visual Treatment | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Session Detail Drawer | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N3 | Metadata section; Tool call timeline; Tool call outcome inference; Tool name fallback from result text; Token usage breakdown; Cost breakdown; Trace ID link; Copyable text feedback: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) / Prompt and result display: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N3) |
| dashboard-visibility | Session Detail Full Page | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) |
| dashboard-visibility | Unified Timeline | 11 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N2 | Timeline event stream; Event type variants; Heartbeat event collapsing; Event data expansion; Cursor-based pagination (Load More); Auto-refresh control; Human-readable event summary derivation; Failed-delivery row honesty; Errors lens includes failed deliveries: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N2) / Butler and event type filters; Trace-scoped session drill-down: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) |
| dashboard-visibility | Notification Audit Trail | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N2 | Notification stats bar; Notification filter bar; Terminal-failure filter and stats breakdown; Notification feed table; Notification status badges; Inline retry and escalate verbs on a failed row; Retry and escalate outcomes are reported to the operator; Empty state with filter hint: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N2) / Notification-to-session and trace cross-links: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N3) |
| dashboard-visibility | System Topology Visualization | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Pagination Consistency | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Cross-Surface Navigation and Linking | 7 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N2 | Session to trace navigation; Session detail to butler navigation; Topology to butler navigation: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) / Notification to session navigation: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N3) / Notification to trace navigation; Dashboard to notification list navigation: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N2) / Issue view link: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N2) |
| dashboard-visibility | End-to-End Request Trace Story | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N2) |
| dashboard-visibility | Loading and Error States | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Data Model Contracts for Visibility Surfaces | 8 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N2 | SessionSummary contract (list views); SessionDetail contract (drill-down views): future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) / Owner-cancelled list status is distinct from a failure; TimelineEvent contract; AuditEntry contract; Issue contract: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N2) / NotificationSummary contract; NotificationStats contract: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N2) |
| dashboard-visibility | Timeline minute density and historical interval selection | 10 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Timeline bounded recent failures strip | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Timeline keyboard row traversal and existing-view actions | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Machine-class Timeline presentation | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N2 | Exact maintenance taxonomy classifies a maintenance session: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N3) / Unknown or owner-value schedule remains owner activity; Existing heartbeat compatibility remains intact: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N2) |
| dashboard-visibility | Internal maintenance Timeline lens | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Timeline partial-source evidence | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Pinned session error excerpt states | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Pending-approvals visibility follows pending-actions availability | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Issues page presents grouped issues | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Protected effective-prompt session door | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-003 | N3 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N3) |
| dashboard-visibility | Purpose lane visibility | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-visibility | Parked notification review doors preserve action and source identity | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-conversations | Conversation Data Model | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Message Data Model | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation List API | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation Creation | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | Create conversation with first message; Auto-generated title: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) / Retry initial conversation before its SSE response is received: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-conversations | Continue Conversation | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Durable Dashboard Turn Control | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-conversations | Conversation Lifecycle Management | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation Messages List | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation Search | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Message-Level Search | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | SSE Response Streaming | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-conversations | Real-Time Processing Phase Events | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-conversations | Dashboard Ingestion Envelope Construction | 7 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | Envelope structure for dashboard messages; Dashboard messages bypass discretion; Per-butler conversation envelope carries a routing pin; Sticky follow-up pinning for classification-routed conversations; Optional page context on dashboard messages; A retry reuses the originally-captured page context: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) / Switchboard-addressed conversations are unpinned until routed: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-conversations | Conversation Summary Queries | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation Pydantic Response Models | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Conversation Reply Channel | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | conversation_reply persists the confirm-loop message; conversation_reply rejects an unknown conversation_id; conversation_reply is available to every butler; conversation_reply is unaffected when sources is omitted; conversation_reply rejects empty or blank source names: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) / conversation_reply accepts an optional sources list for an answer-lane reply: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-004 (N9) |
| dashboard-conversations | Dashboard Message Intent Lanes | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-004 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-004 (N9) |
| dashboard-conversations | Channel-Agnostic Conversation Anchor | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-conversations | Provider Resume Ledger | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N10 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N10) |
| dashboard-conversations | Assistant Citation Normalization and Trust | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | Structured internal source is accepted by server authority: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-001 (N9) / Structured external source is accepted safely; Legacy source string remains compatible but unlinked; Invalid structured targets are removed content-blindly; Empty blank or over-budget sources are rejected: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) / Omitted sources preserve refusal and non-answer semantics: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-004 (N9) |
| dashboard-conversations | Assistant Message Author Attribution | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-001 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-001 (N9) |
| dashboard-conversations | Assistant Message Compatibility Lifecycle | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Chat Panel on Butler Detail Page | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Global Chat Postures | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Full-Page Chat Route | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | Bare /chat starts or resumes composing for the Switchboard butler: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N10) / /chat/:conversationId resolves cross-butler; Unknown conversation id renders an explicit not-found state; A `#m-{messageId}` fragment scrolls to and focuses that message; Copy-link produces a full-page deep link: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Recent-Thread Recall (Command Palette) | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Conversation List Sidebar | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Message Thread Display | 13 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-002 | N9 | User message rendering; Assistant message rendering; Streaming markdown remains safe and stable; Per-message butler attribution; Secondary details are disclosed accessibly; Narrow viewport contains wide answers; Auto-scroll to latest message; Tool call visibility; Error message rendering: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-002 (N9) / Internal citation navigation; External citation navigation; Unlinked legacy citation remains honest: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N9) / Unknown message author is not guessed: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-chat-ui | Message Input Area | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Typing Indicator | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-chat-ui | Cost Indicator | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-005 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-005 (N9) |
| dashboard-chat-ui | Conversation Quick-Switch | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Conversation Search UI | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | SSE Client Integration | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-003 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-003 (N9) |
| dashboard-chat-ui | Conversation React Query Hooks | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Cross-Butler Conversation Lookup | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-002 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-002 (N9) |
| dashboard-chat-ui | Session Linkage Navigation | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-007 | N9 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-007 (N9) |
| dashboard-butler-management | Butler List Page | 14 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | Header strip; Unified cell grid sorted by activity; Butler cell composition; Activity stripe is its own nested door (bu-27dxl.8.3); Activity verb derivation; Load percentage; Footer KPI band; Error resilience with stale data; Initial request failure does not fabricate board context; Auto-refresh polling: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) / Canonical cadence labels: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N11) / Eligibility state rail; Loading state; Empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Butler detail page outer chrome uses status-board archetype | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) |
| dashboard-butler-management | Overview Tab | 8 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | Status KPI panel; Awaiting KPI panel; 24-hour activity stripe panel; Recent events panel; Awaiting-your-action panel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) / Sessions KPI panel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N11) / Spend KPI panel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-005 (N11) / Config panel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Sessions Tab | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-003 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N11) |
| dashboard-butler-management | Config Tab | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N12 | Config 2x2 panel grid; Config markdown accordion collapsed by default; Config error and null states: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) / Schedule panel relative timestamps: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N12) |
| dashboard-butler-management | Schedules Tab (CRUD) | 11 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-003 | N11 | Schedule table columns; Create schedule; Edit schedule; Delete schedule with confirmation; Server-observed toggle receipt is visible; Schedule toggle audit distinguishes actor from target; Managed or missing toggle refusal remains an error; Overlapping row toggles settle independently; Auto-refresh: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N11) / Toggle schedule enabled state; Repeated requested state does not double-flip: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N12) |
| dashboard-butler-management | MCP Debug Tab | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N12 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N12) |
| dashboard-butler-management | State Tab (CRUD) | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N12 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Activity tab | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-003 | N11 | Activity tab KPI quartet; Activity stripe for 24h range; Day bars for 7d or 30d range; Kind breakdown panel: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N11) / Activity tab empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Logs tab | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | Log level filter chips; Log line column widths; Log level color tokens; Logs tab auto-scroll: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) / Logs tab empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Approvals tab | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N11 | Approvals list with pending items; Approvals age rendering: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N11) / Approvals empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Spend tab | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-005 | N11 | Spend KPI quartet; Spend trend bar chart; Model breakdown KV list: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-005 (N11) / Spend tab empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Health Tab (Butler-Specific) | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Switchboard Registry Tab | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N12 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Switchboard Routing Log Tab | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Butler Detail Page — Dispatch Fold-In | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) |
| dashboard-butler-management | System Prompt Versioning API | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N12 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Tools & Scope API | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Memory Access Tiles API | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Butler detail header schedule facts are truthful | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-003 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N11) |
| dashboard-butler-management | Truthful Status-Board Summary and Error Composition | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Canonical Status-Board Cadence Labels | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-003 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N11) |
| dashboard-butler-management | Butler Detail Tab Set | 8 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | URL-driven tab routing; Reload from the command palette: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N11) / Base tabs for every butler; Domain tabs precede System; Section sub-navigation is URL-driven; Deep link into a sub-section; Lazy-loaded tab bodies; Keyboard tab navigation: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) |
| dashboard-butler-management | Butler Domain Tabs | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) |
| dashboard-butler-management | Butler Detail Command Bar | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N12 | Empty prompt fires the scheduled tick: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-003 (N12) / Custom prompt starts a session; Run failure and in-flight state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) / Run navigates to the new session: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-003 (N12) |
| dashboard-butler-management | Skills Section | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | Skill card grid; Skill detail dialog: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) / Use a skill from the command bar: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Butler Memory Tab Surface | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | Memory KPI quartet with "+N today" sub-lines; Recent-writes feed: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) / Memory tab empty state: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N12) |
| dashboard-butler-management | Non-Butler Page Tab Structures | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-001 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-001 (N11) |
| dashboard-butler-management | Composed prompt preview and roster drift truth | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-butler-management | Prompt preview does not expand authoring authority | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-002 | N11 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-002 (N11) |
| dashboard-model-settings | Model Catalog Settings API | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-model-settings | Butler Model Override API | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N13 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N13) |
| dashboard-model-settings | Model Catalog Settings UI | 10 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-model-settings | Per-Butler Model Override UI | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N13 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N13) |
| dashboard-model-settings | Complexity Selection in Trigger UI | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N13 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N13) |
| dashboard-model-settings | Catalog Priority Stepper API | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-model-settings | Catalog Verify-All API | 1 | kept-as-is | kept | N14 | all: kept-as-is; successor unchanged (N14) |
| dashboard-model-settings | Hourly Automated Verification Sweep | 2 | kept-as-is | kept | N15 | all: kept-as-is; successor unchanged (N15) |
| dashboard-model-settings | Catalog Failures Tail API | 1 | kept-as-is | kept | N16 | all: kept-as-is; successor unchanged (N16) |
| dashboard-model-settings | Routing Selection Contract | 3 | kept-as-is | kept | N17 | all: kept-as-is; successor unchanged (N17) |
| dashboard-model-settings | Models Page Dispatch Language | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-permissions | Permissions Page | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N18 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N18) |
| dashboard-permissions | Permissions Matrix API | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N18 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N18) |
| dashboard-permissions | Data Operations API | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-permissions | Webhooks Registry API | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-permissions | Inherited defaults have no legacy persisted seed | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N18 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N18) |
| dashboard-spend-dashboard | Spend API | 14 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goals-005 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goals-005 (N2) |
| dashboard-spend-dashboard | Spend Live Stream | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spend-dashboard | Spend Rules Savings Job | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spend-dashboard | Schedule Cadence Forecast | 4 | kept-as-is | kept | N19 | all: kept-as-is; successor unchanged (N19) |
| dashboard-spend-dashboard | Routing Rule Deletion Safety | 5 | kept-as-is | kept | N20 | all: kept-as-is; successor unchanged (N20) |
| dashboard-spend-dashboard | Fleet-Halt Visibility | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N2) |
| dashboard-spend-dashboard | Canonical Spend Dashboard Page | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-approvals | Approvals action list API | 10 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Approvals Page in Dispatch Language | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Every Approval Has a URL | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Queue Ranked by Expiry and Blast Radius | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Keyboard-Driven Triage with Undo | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | j/k roving focus moves the selection; a/d/x schedule a decision instead of firing immediately; Keyboard shortcuts do not fire while typing: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) / Undo cancels a scheduled decision before it reaches the backend: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Approved-but-Undispatched Renders Amber, Never Success-Green | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Autonomy Panel | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Approvals Flat List API | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Whole-population stalled approval radar | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | Stalled filter selects only approved actions without execution; Stalled metadata is independent of the page window; Degraded approval sources cannot imply an all-clear: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) / History retry uses the durable eligibility predicate; Dashboard abandons an eligible stalled action: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Trust Console verdict uses stalled radar metadata | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Approval Detail API | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Approval Verbs | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-004 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Post-Approval Teaching Digest | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Owner Attention Policy | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | Read policy; Update complete policy; Reject incomplete or invalid policy; Approval-request pushes retain their dedicated behavior: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) / Quiet hours defer a routine owner-default notification: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Approvals Live Stream | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Promotion Suggestions API Endpoint | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N2) |
| dashboard-approvals | Suggestion Confirmation API Endpoint | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N2) |
| dashboard-approvals | Suggestion Dismissal API Endpoint | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N2) |
| dashboard-approvals | Autonomy Suggestions Dashboard Section | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N2) |
| dashboard-approvals | Rule Promotion Suggestions API Endpoint | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N21 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N21) |
| dashboard-approvals | Rule Promotion Metrics Endpoint and Tile | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N21 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N21) |
| dashboard-approvals | Decision and execution outcome in approval dossier | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | Rejection reason comes from the latest immutable event; Legacy or unavailable rejection event does not break detail; Execution outcome is redacted before presentation: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) / Retry is offered only to an approved unexecuted action; Retry is absent after an execution record or a non-approved decision: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Retry Reports Dispatch Failure Class Truthfully | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-004 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Approval readers preserve unavailable source evidence | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | Pending metrics are partial; Rule metrics are partial without affecting action metrics: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) / A suggestions reader fails before returning data; A promotion reader retains cached evidence on refresh failure: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N2) |
| dashboard-approvals | URL-backed stalled approvals lane | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-006 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-006 (N2) |
| dashboard-approvals | Safe retry refreshes confirmed approval state | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-004 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Unroutable command recovery | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | Unroutable question appears as a command row; Unroutable recovery read is unavailable: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) / First retry queues one replay; Repeated or concurrent retry is idempotent: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) |
| dashboard-approvals | Rule Promotion Suggestion Confirm, Dismiss, and Rule-Enabled Endpoints | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N21 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N21) |
| dashboard-approvals | Rule Promotion Approvals Banner | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-005 | N21 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-005 (N21) |
| dashboard-approvals | Truthful approval-delivery recovery projection | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | Retry and quiet-hours state render honestly: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-004 (N2) / Ambiguous state is visible without unsafe detail; Legacy emission data remains explicitly legacy: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Safe delivery-recovery observability | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-approvals | Prepared approval presentation is deliberate digest truth | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-approvals-001 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-approvals-001 (N2) |
| dashboard-overview | Home Page Information Hierarchy | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Briefing Voice Surface | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Needs Attention List | 12 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Inline Approve/Deny/Defer on Attention Rows | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Operations Index | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Now List | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Page Archetype Compliance | 2 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Internal maintenance rollup in Dashboard Now | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Overview does not derive approval all-clear signals from partial metrics | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Runtime KPI Strip Cells and Doors | 5 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Spend widget for dashboard overview | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-overview | Top sessions table | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-mind-overview-001 | N22 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-mind-overview-001 (N22) |
| dashboard-briefing | Briefing Response Schema | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | Attention Item Sources | 7 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | State Classification | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | Time-of-Day Greeting | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | LLM Elaboration | 4 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-004 | N23 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-004 (N23) |
| dashboard-briefing | Voice Enforcement | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | Per-Owner Caching | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | Owner-Only Access | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-briefing | Endpoint Robustness | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-api | Pending reviews endpoint | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-api | Mastery summary endpoint | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-api | Mind map status update endpoint | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-api | Curriculum request submission endpoint | 7 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-education-api | Curriculum request receipt lifecycle | 11 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-education-api | Curriculum request status read | 6 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-education-api | Source material registry endpoint | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Education page route and sidebar entry | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Education page layout with tab panels | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Mind map graph visualization in Curriculum tab | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Curriculum management actions | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Curriculum request outcome receipt | 9 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-education-ui | Spaced repetition review timeline in Reviews tab | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Mastery analytics in Analytics tab | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Quiz interaction history | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Frontend API client and type definitions | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-education-ui | Education butler-detail Reviews tab | 1 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-ingestion-dispatch-console | Ingestion Dispatch Route Architecture | 8 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Dispatch Visual Language | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Timeline Ledger | 7 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| dashboard-ingestion-dispatch-console | Connectors Roster | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector Detail | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Ingestion-Originated OAuth page_of_origin Contract | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector-owned Spotify recovery | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Filters Pipeline | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Data States and Robustness | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Visual and Route Verification | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector Archive Review Queue | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Archived Connector Identities | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Fleet health counts executable runtime instances only | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Checkpoint history is inspectable under its parent | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Unknown classification is a named unavailable state | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Canonical Connector Dashboard API Namespace | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Bounded Timeline Read Work | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Timeline Refresh Does Not Multiply Historical Reads | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Passive Timeline Refresh Is Non-Disruptive | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Replay Controls Respect Server Policy | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Timeline Row Replay Lifecycle | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Timeline Merges Ingested and Filtered Events | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector aggregate availability is rendered as a data state | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Filter control contract on sub-routes | 7 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector roster list summary-only polling | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-ingestion-dispatch-console | Connector routing-rule deep-link fidelity | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA Overview Page | 10 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| qa-dashboard | Patrol Detail Page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Investigation Detail Page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Home Page QA Widget | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA API Endpoints | 13 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA Settings Surface | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Navigation Integration | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Backward Compatibility with Healing API | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Case Dossier Layout | 8 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-goal-continuity-006 | N24 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-goal-continuity-006 (N24) |
| qa-dashboard | QA Cases API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA Summary KPI Extension | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | Investigations List Page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA Patrol Status Semantics | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| qa-dashboard | QA summary and case rail source honesty | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Health read surfaces distinguish a failing source from calm absence | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Medications page with adherence tracking | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Conditions page with status badges | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Symptoms page with severity visualization | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Meals page with day-grouped display | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Research page with expandable content | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Health data hooks with auto-refresh | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Entity browser for general butler data | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Recursive JSON viewer component | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar workspace page with dual-view architecture | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar user view with grid and list layouts | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar butler view with lane-based display | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar event creation and editing dialogs | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar source freshness indicators | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Calendar workspace hooks | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory page band layout | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory overture band | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory pipeline band | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory registers — three shapes | 7 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Belief typography | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory unified search | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory attention rail and recent activity | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | MemoryBrowser is the /memory house-ledger registers host | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory hooks (house-ledger) | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Fact detail page | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Fact detail page conforms to the detail-page archetype | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Rule detail page | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Rule detail page conforms to the detail-page archetype | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Episode detail page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Episode detail page conforms to the detail-page archetype | 3 | kept-as-is | kept | N25 | all: kept-as-is; successor unchanged (N25) |
| dashboard-domain-pages | Memory hooks | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Cross-butler global search | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Consistent loading and empty states | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Memory Overture renders graph-health coverage honestly | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Relationship overdue surfaces expose unmeasurable cadence honestly | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Health and General retain distinct Butler identity slots | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Health measurements page at the canonical route | 8 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Health Overview landing page | 10 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Expired Episode Provenance Has No Dangling Door | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-domain-pages | Medications page exposes honest supply quantity | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| runtime-config-dashboard-ui | Runtime config card displays runtime config from DB | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| runtime-config-dashboard-ui | Config tab supports inline editing | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| runtime-config-dashboard-ui | Core groups editor supports array input | 3 | kept-as-is | kept | N26 | all: kept-as-is; successor unchanged (N26) |
| system-overview-page | System Route and Navigation | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Instance Identity Facts | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Deployment Ledger Facts | 8 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Database State Facts | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Backup State Facts | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Weekly Restore Drill | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Data Egress Catalog | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | System Verdict Source Settlement | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Per-Butler Heartbeat Facts | 3 | REMOVED-at-M6-replaced-by-named-successor | REQ-dashboard-regions-004 | N2 | all: future-successor-with-explicit-mechanics-retired; successor REQ-dashboard-regions-004 (N2) |
| system-overview-page | Standing Infrastructure Conditions | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | System Page Privacy Contract | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Backup Run Outcome | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| system-overview-page | Standing Conditions Panel Spans Both Ledgers | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Secrets and Credentials Management | 13 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Google OAuth Bootstrap Flow | 10 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Frontend-Gated Operation Safety | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | No Raw Secret Reveal on the Legacy Butler-Scoped Router | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Defense-in-Depth API-Key Authentication (Opt-In, Not Fail-Closed) | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Honest Auth-Status Health Indicator | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-admin-gateway | Export Signer Refuses the Insecure Default | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Audit Log Primitive | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Audit Log Read API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Audit Log Retention | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Direct Producer Outcome Attribution | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Failure-Semantic Audit Outcomes | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Owner-Timezone Audit Day Bounds | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Credential-Target Audit Free Text Is Withheld On Read | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Credential-Target Audit Groups Are Identified Without Free Text | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Credential-Target Audit Group Identity Includes The Persisted Failure Category | 7 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-audit-log | Audit Log Page | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-bead-detail | Bounded snapshot-only Bead detail reader | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-bead-detail | Same-origin Bead detail page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Chronicles Frontend Route | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Sidebar Placement and Discrimination | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Page-Level Invariants | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Editorial Briefing Endpoint | 9 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Editorial Attention Endpoint | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Editorial KPI Endpoint | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Category Taxonomy Mapping | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Disabled Lane Affordances | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Map Render Privacy Contract | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Per-Recipient Masking Toggle | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Day-Close Cache Invalidation | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Auto-Refresh Adoption | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Map Widget Style-Load Resilience | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Page Telemetry | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Archive Date Navigation | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Day Ribbon With Ghost Intent Track | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Balance Rings Vs Usual | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Who-You-Were-With Panel | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Where-You-Went Map Trail | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Low-Confidence Correction Prompts | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Work Schedule Evidence Review | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Zoom-Out Trends Lens | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | MapLibre and CARTO Raster Basemap Contract | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-chronicles | Missing Day-Close Recovery | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-connector-batch-settings | Batch Settings Card on Connector Detail Page | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-connector-batch-settings | Batch Settings Apply Without Connector Restart | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-decisions | Decisions Page Route and Navigation | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-decisions | Decisions Verdict Opener | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-decisions | Read-Only Decision Detail and Selection | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-decisions | Export As-Of Plaque | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-decisions | Decision and blocker drill-downs stay same-origin | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Composure Doctrine | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Surface Palette | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | State Color Discipline | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Butler Category Hues | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Non-butler Categorical and Decorative Hue Ramp | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Semantic Visual Role Matrix | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Type System | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Tabular Numerals | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Eyebrow Section Titles | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Page Shell and Layout | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Density and Spacing | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | List Primitive | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | KPI Strip | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Button Forms | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Kind Tags | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Status Indicators | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Butler Letter-Mark | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Voice Surface | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Process Status Pill | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Iconography | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Motion Vocabulary | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Interaction Affordances | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Interface Copy | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Anti-Pattern Prohibitions | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Page Conformance | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Token Source and Theme Mapping | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Primitive Component Library | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Ruled Panel Grid | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Time Range Toggle | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Time-True Trend Grammar | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Page Primitive and Archetypes | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-design-language | Viewport and Modality Contract | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Google Accounts Management API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Per-Account Credential Status | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Account-Aware Credential Status Endpoint | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Google Health Scope Surface Route Binding | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Multi-Account Leak Prevention | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Per-Account Scope Set Picker | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Google Health Connector Status Card | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-google-accounts | Test-Mode Pre-Verification Warning | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Contact detail API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Contact channel preference is entity-keyed | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Contact detail page | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Secured contact info reveal API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Connector-managed Spotify Tier 2 exclusion from generic entity-info authority | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Owner identity and credential management | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Owner identity setup banner | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Dashboard roles management API | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Memory entity page links to relationship activity | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity detail page | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Tombstoned entity detail navigation is safe and explicit | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Merge review requires final accessible confirmation | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity-level tab APIs | 12 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Owner-only authorization for entity endpoints | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity index page (`/entities/index`) | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity Plex view (`/entities`) | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity Concentration view (`/entities/concentration`) | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity detail Editorial / Workbench mode toggle | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity curation queue (Index right rail) | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | App-wide Cmd-K Finder | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Dispatch design language token discipline | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Provenance contract — every fact carries its origin | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity activity aggregator (cross-butler read surface) | 11 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Detail-page voice gloss source — canned strings only | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Finder is deterministic — no LLM ranking | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Contact routes are compatibility aliases | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Pending identities queue on the entity index | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity-level tab write endpoints | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Entity operator verb rail | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-relationship | Owner-admitted candidate Adopt door | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-settings-console | Settings Console Page | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-settings-console | Settings Console Aggregator API | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-settings-console | Settings Console Deltas On The Unified Fleet Event Bus | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Application Entry Point and Provider Hierarchy | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Owner Timezone Resolution (cross-cutting shell contract) | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Root Layout Composition | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Shell Layout Structure | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Chat Dock Rail (>= xl breakpoint) | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Sidebar Navigation (56px Icon Rail) | 11 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Page Header with Breadcrumbs | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Command Palette (Global Search) | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Dark Mode and Theme System | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Skeleton Loading Components | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Error Boundary | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Empty State Pattern | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Toast Notification System | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Bus-Aware Poll Architecture | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Utility Infrastructure | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Canonical Keyboard Shortcuts System | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-shell | Route Registry and Compatibility Redirects | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spotify-setup | Connector-Owned Spotify OAuth 2.0 PKCE Authorization Flow | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spotify-setup | Required Spotify API Scopes | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spotify-setup | Scope Mismatch Detection | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spotify-setup | Content-Blind Connector Status Drawer | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-spotify-setup | Dashboard API Endpoints | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Steam Accounts Management API | 5 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Account Status Endpoint | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Play History Storage | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Playtime Analytics API | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Connector Health View | 1 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Steam Connector Configuration | 2 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| dashboard-steam | Steam Credentials in the Secrets Passport | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Device Inventory Endpoint | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Energy Consumption Endpoint | 8 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Maintenance Calendar Endpoint | 6 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Dashboard Response Models | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | HA Source Health on Dashboard Snapshot Reads | 4 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Atmosphere Current Conditions Endpoint | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Atmosphere Location Provisioning Endpoint | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |
| home-dashboard-extensions | Owner Atmosphere Location Panel | 3 | kept-as-is | kept | N1 | all: kept-as-is; successor unchanged (N1) |

## Notes

- **N1.** Unchanged domain/system/visual contract: it supplies facts, authenticated existing domain operations or Dispatch/shell behavior without establishing an independent reasoning unit. D19 changes neither its domain semantics nor its owner’s active amendment.
- **N2.** No functional guarantee retires; future scope uses the named successor projection. Endpoint/type names and page placement that encode unit ownership change at M6, with exact old evidence retained in this account.
- **N3.** New work is read from one goal ledger and invocation/effect receipts rather than per-butler session aggregation; exact retained historical IDs remain read-only evidence, with no fabricated goal backfill.
- **N4.** Unchanged domain/system/visual contract: it supplies facts, authenticated existing domain operations or Dispatch/shell behavior without establishing an independent reasoning unit. D19 changes neither its domain semantics nor its owner’s active amendment. D19 note (2026-10-22, bu-q11586.7): the kept-as-is disposition still holds for the workspace read, meta, sync, search, single-entry lookup, `PUT /primary`, audit, quick-add parse, butler-event, proposal and invitation-answer routes and for the accounts and source-toggle routes. Owner decision bu-kf3n4i = A (operator view, recorded 2026-10-21T02:59:55Z) narrowed this contract: `POST /api/calendar/workspace/user-events` accepts `action="create"` only (the quick-add confirmation), and the duplicate-review, dedup-rules, keep-separate, find-time, `.ics` export, subscribe and import routes were removed. Every calendar MCP tool is unchanged. This note records only what that decision authorizes and widens nothing.
- **N5.** Read-only domain audit and authorship provenance remain unchanged; stored legacy session IDs are historical facts, not reasoning ownership. New goal links are additive and nullable.
- **N6.** Unchanged domain/system/visual contract: it supplies facts, authenticated existing domain operations or Dispatch/shell behavior without establishing an independent reasoning unit. D19 changes neither its domain semantics nor its owner’s active amendment. D19 note (2026-10-22, bu-q11586.7): the kept-as-is disposition above no longer holds. Owner decision bu-kf3n4i = A (operator view, recorded 2026-10-21T02:59:55Z) removes the `POST /api/calendar/workspace/undo/{action_id}` endpoint and its UI, including the response-inverse use described below, so this contract has no successor. The calendar module's pre-state capture, `calendar_respond` and every other calendar MCP tool are unchanged, and the stored-inverse receipt read (`GET /api/calendar/workspace/responses/{command_id}?inverse=true`) is retained. This note records only what that decision authorizes and widens nothing.
- **N7.** Exact existing calendar record lookup, 404 and degraded fan-out remain domain contracts; no provider call or new authority is introduced.
- **N8.** The exact stored prepared-origin classifier remains additive nullable evidence, distinct from goal producer origin/exposure. Redaction, unknown/unavailable and no-mutation guarantees are unchanged.
- **N9.** Per-butler thread ownership, pinned/classifier routing and per-unit chat postures retire; immutable thread/message identities, history and one assistant voice survive.
- **N10.** Runtime/provider-session resumption retires under D9; durable thread and prior-result continuity survive as a new goal. Per-butler thread ownership, pinned/classifier routing and per-unit chat postures retire; immutable thread/message identities, history and one assistant voice survive.
- **N11.** Butler-unit detail/tab placement retires; named domain facts move to Region, invocation receipts to Goal, and service facts to read-only Operator/System.
- **N12.** Butler-unit detail/tab placement retires; named domain facts move to Region, invocation receipts to Goal, and service facts to read-only Operator/System. Direct invocation and regional edit controls retire; read inspection/provenance remains. No substitute write console or new authoring authority is created.
- **N13.** Per-butler model override and manual unit-trigger controls retire; role/tier resolution is invocation evidence under the existing kernel, not a new dashboard model-routing policy.
- **N14.** Existing finite catalog verification is an already named D18 model-function category. Preserve registered API, concurrency bound, rate limit and results; no new exception.
- **N15.** Existing D18 catalog-verification schedule retains independent rate-limit scope, sleep-first cadence and bad-tick tolerance. It is infrastructure, not a region reasoning actor.
- **N16.** Read-only catalog failure tail remains existing system evidence and does not depend on unit ownership.
- **N17.** Tier priority and disabled/failed-model filtering remain the model catalog resolution contract; future invocation ownership changes no ordering or verification rule.
- **N18.** The legacy permissions cell ceases to be a runtime grant under D7; descriptive capability/broker grant facts replace it. Data export/wipe/webhook contracts are not changed.
- **N19.** Cron-derived monthly repeat-cycle math, deterministic basis and honest absence remain valid for standing obligations. No cadence or budget change is proposed.
- **N20.** Existing system rule deletion/restore confirmation, serialization and limited promises remain; the successor adds no new rule kind or runtime grant.
- **N21.** LLM route_to unit-promotion control and sessions-avoided estimate retire; historical records remain read-only. No replacement deterministic admission policy is invented.
- **N22.** Session-count hero and unit-centric row placement retire; completed-goal evidence, active goals, due obligations and owner decisions replace them.
- **N23.** Synthetic dashboard narration outside a goal retires under D18; elaboration is an admitted read-only goal with real budget/Stop/reply receipts.
- **N24.** Only unit-trigger/session navigation is replaced by admitted goal and invocation lineage; domain receipt lifecycle, validation, idempotency, recovery timing and safe failure evidence remain owned by the existing domain contract.
- **N25.** Domain episode identity, Page state composition and detail archetype remain unchanged; future nullable goal doors are additive.
- **N26.** Existing server configuration editor retains validated array input; core_groups is registration configuration, not future invocation authorization. It is absent from the read-only regional Operator view.

## Owner-note amendment clause supplement

The old contract and scenario bodies listed above are unchanged historical source evidence, read in their source at native1c4c. Current authority is not removed or overwritten by this amendment. The new Hold, Stop-all, research-audit and explicit regional-Pause dispositions and their exact source-owner/gate/case map are in contract-migration.md, active-contract-coordination.md and the complete paired D19 requirement bodies. These are additional future clauses under existing IDs; they do not replace any original (a)-(h), baseline/active guarantee, C1-C3 correction or pending owner adoption. Current per-butler Pause stays unchanged until approved cutover; public4548/4549 and D20 remain proposed, and the existing owner/M6 gates retain authority.
