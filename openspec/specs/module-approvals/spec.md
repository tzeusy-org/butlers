# Approval Gating Module

## Purpose

The Approvals module is a reusable execution-control module that butlers load locally to intercept configured high-impact tool invocations before execution, park unapproved invocations as durable pending actions, support manual approve/reject/expire workflows, and auto-approve matching invocations through standing approval rules.

The approval-recovery protocol is owned by [approval-delivery-intent-recovery](../approval-delivery-intent-recovery/spec.md); this spec binds its integration seam to that canonical contract.

## Requirements

### Requirement: Gate Wrapper Interception

The module MUST wrap configured MCP tools at FastMCP registration time so that gated tool calls are serialized into pending actions before the original handler executes. Unknown configured gated tools MUST be skipped during wrapping with warning logs.

#### Scenario: Gated tool is called with no matching standing rule

- **WHEN** a gated tool is invoked by an LLM session
- **THEN** the wrapper serializes the call into a PendingAction with status `pending` and a computed `expires_at`
- **AND** a structured `{"status":"pending_approval","action_id":"...","message":"...","risk_tier":"..."}` response is returned to the caller
- **AND** an `action_queued` audit event is recorded with path `pending`

#### Scenario: Gated tool is called with a matching standing rule

- **WHEN** a gated tool is invoked and a standing rule matches the tool name and arguments
- **THEN** the action is persisted with status `approved` and `approval_rule_id` set to the matching rule
- **AND** the original tool function is executed immediately via the shared executor
- **AND** `action_queued` and `action_auto_approved` audit events are recorded
- **AND** the rule's `use_count` is incremented

#### Scenario: Unknown gated tool configured

- **WHEN** a tool name in `gated_tools` config is not found in registered MCP tools
- **THEN** the gate wrapper skips wrapping for that tool with a warning log
- **AND** remaining valid gated tools are still wrapped

### Requirement: Pending Actions Queue
The `pending_actions` table MUST provide a durable queue and audit log for approval-gated tool invocations. It stores `id`, `tool_name`, `tool_args` (JSONB), `status`, `requested_at`, and optional fields `agent_summary`, `session_id`, `expires_at`, `decided_by`, `decided_at`, `execution_result`, `approval_rule_id`, `why`, `evidence`, and producer-opt-in `deduplication_key`. When durable admission is enabled under the canonical additive rollout contract, every newly admitted `pending` row SHALL commit in the same transaction as one unique, schema-local approval delivery-intent root whose immutable logical action key and admission classification are safe for end-to-end notification recovery. The first three ordinary actions receive direct presentations; the fourth `cohort_anchor` joins and creates the cohort-owned digest; later ordinary `collapsed` actions record a terminal non-sendable local presentation and join that cohort. A digest-only `origin='prepared'` action uses the same durable representation with one standalone terminal `collapsed` action presentation, no cohort membership, no burst-count effect, and no provider or defer activation.

ID: REQ-module-approvals-001
Source: RFC-0021,RFC-0023
Scope: v1-mandatory

#### Scenario: Pending action rationale fields

- **WHEN** the `pending_actions` table is migrated or created fresh
- **THEN** nullable column `why TEXT` is available for human-readable rationale
- **AND** non-null column `evidence JSONB DEFAULT '[]'::jsonb` is available for cited evidence
- **AND** legacy rows without rationale data remain readable with `why = NULL` and `evidence = '[]'::jsonb`

#### Scenario: Semantic key serializes active equivalent actions

- **WHEN** concurrent producers park actions with the same non-null
  `deduplication_key`
- **THEN** a partial unique constraint MUST allow at most one row with that
  key in `pending`, `approved`, `rejected`, or `abandoned` status
- **AND** null historic keys MUST remain allowed, while an `expired` action
  MUST not block a newly surfaced action with the same key

#### Scenario: Atomic pending admission creates one intent
- **WHEN** a producer admits a new action with status `pending` and durable admission enabled
- **THEN** the pending row and one foreign-keyed intent with the action's immutable logical key plus its required direct presentation, cohort anchor/digest, or collapsed terminal presentation and membership commit together or both roll back
- **AND** an unavailable notification runtime does not permit a pending row without its intent

#### Scenario: Prepared action admission stays durable and silent
- **WHEN** a relationship or travel producer admits a digest-only action with `origin='prepared'`
- **THEN** the pending row, intent, and standalone terminal `collapsed` presentation commit atomically when admission is enabled
- **AND** it creates no cohort membership, due work, legacy emission, provider call, or defer successor
- **AND** default-off admission commits only the established prepared pending row

#### Scenario: List pending actions with status filter
- **WHEN** `list_pending_actions` is called with an optional status filter and limit
- **THEN** matching rows are returned ordered by `requested_at DESC`
- **AND** an invalid status value returns an error dict

#### Scenario: Show pending action detail
- **WHEN** `show_pending_action` is called with an action_id
- **THEN** the full PendingAction row is returned as a serialized dict
- **AND** its safe delivery projection is included without unsafe recovery detail
- **AND** an invalid UUID or missing action returns an error dict

#### Scenario: Count pending actions by status

- **WHEN** `pending_action_count` is called
- **THEN** a dict with `total` and `by_status` counts is returned
- **AND** delivery backlog metrics remain a separate safe aggregation rather than action payload data

### Requirement: Status Transition Contract

The approval lifecycle MUST allow `pending -> approved|rejected|expired`,
`approved -> executed|abandoned`, and no transition from
`rejected|expired|executed|abandoned`. Invalid transitions raise
`InvalidTransitionError`. Every transition out of `pending` SHALL atomically fence or cancel its nonterminal approval-delivery presentations without granting the notification worker domain-action mutation authority. Each authenticated dashboard defer remains a pending-state operation and appends exactly one bounded successor presentation generation through its own shared transaction path.

ID: REQ-module-approvals-002
Source: RFC-0021,RFC-0023
Scope: v1-mandatory

#### Scenario: Approve a pending action

- **WHEN** `approve_action` is called with a valid action_id and authenticated
  human actor context
- **THEN** a compare-and-set UPDATE transitions status from `pending` to
  `approved`
- **AND** an `action_approved` audit event is recorded
- **AND** an available owning executor MAY then run the original tool function
- **AND** status advances to `executed` only after that execution persists its
  result and success audit event.
- **AND** the same transaction atomically cancels its sendable delivery presentations

#### Scenario: Approve with concurrent race
- **WHEN** two concurrent approve calls target the same pending action
- **THEN** the compare-and-set ensures only one succeeds with `WHERE status = 'pending'`
- **AND** the losing call receives a transition error with the current status and cannot revive a cancelled presentation

#### Scenario: Dashboard abandons a stalled approved action

- **WHEN** a dashboard actor supplies a non-blank reason for an action whose
  status is `approved` and whose `execution_result` is null
- **THEN** a compare-and-set update transitions that action to `abandoned`
- **AND** an immutable `action_abandoned` event stores the actor and reason in
  the same transaction
- **AND** no MCP, Telegram callback, automatic, bulk, or scheduled path can
  invoke abandonment
- **AND** an action outside that exact predicate remains unchanged.

#### Scenario: Reject a pending action

- **WHEN** `reject_action` is called with a valid action_id and authenticated
  human actor
- **THEN** status transitions from `pending` to `rejected` with `decided_by`
  set to `human:<actor_id> (reason: <escaped_reason>)`
- **AND** an `action_rejected` audit event is recorded.
- **AND** the same transaction atomically cancels delivery recovery; a started handoff may only append late evidence and never changes the rejected action

#### Scenario: Expire stale actions

- **WHEN** `expire_stale_actions` is called
- **THEN** all pending actions where `expires_at < now()` are transitioned to
  `expired`
- **AND** an `action_expired` audit event is recorded for each.
- **AND** the same transaction cancels each action’s sendable presentations and marks its cohort membership ineligible without cancelling a shared eligible digest
- **AND** a worker that merely observes an expired action cannot perform the domain expiry transition itself

#### Scenario: Send-start and decision race
- **WHEN** a worker and a terminal decision contend for the same pending action
- **THEN** the committed fenced handoff-start marker is the final cancellation-safe boundary under a fixed action-then-intent-presentation lock order
- **AND** whichever transaction loses cannot send or revive future recovery, while a decision after send-start stops only future recovery

#### Scenario: Dashboard defer schedules a guarded re-presentation
- **WHEN** an authenticated dashboard actor defers a still-pending action for `1 ≤ hours ≤ 168`
- **THEN** the same action/intent transaction extends expiry, supersedes an unstarted current presentation, and appends the next presentation generation for `now + hours`
- **AND** the new expiry is that time plus the action's original decision window, so the re-sent card can still decide; an action with no expiry keeps none
- **AND** the same transaction stales every owner-delivery token minted so far, so the old card is retracted and the re-sent card carries fresh tokens and its own provider reference
- **AND** it keeps the logical action key, cannot route through generic notifications, and does not grant the worker ability to defer or schedule future presentations

#### Scenario: Already-executed action is replayed

- **WHEN** the executor is called for an action that is already `executed`
- **THEN** the stored `execution_result` is returned (idempotent replay)
- **AND** no second execution occurs.
- **AND** no second notification delivery occurs

#### Scenario: Abandon an approved unexecuted action

- **WHEN** an authenticated dashboard actor requests abandonment with a
  non-blank reason for an action whose status is `approved` and execution
  result is null
- **THEN** a compare-and-set UPDATE transitions it to `abandoned`
- **AND** an immutable `action_abandoned` event records the actor and exact
  reason in the same transaction
- **AND** the action cannot subsequently execute or return to an eligible
  recovery state.

#### Scenario: Invalid abandonment source state is rejected

- **WHEN** abandonment targets an action that is pending, rejected, expired,
  executed, abandoned, or has a non-null execution result
- **THEN** no action state or event is written
- **AND** the caller receives a transition error describing the durable current
  state.

#### Scenario: Retry and abandonment race

- **WHEN** retry dispatch and abandonment concurrently target the same approved
  action with a null execution result
- **THEN** the executor acquires a database row lock before any handler is
  invoked, and abandonment's compare-and-set waits for that lock
- **AND** only the winning terminal outcome is durably recorded
- **AND** the loser returns the current durable state without appending another
  terminal event.

### Requirement: Standing Rules CRUD and Matching

Standing approval rules MUST enable auto-approval of repeatable safe invocations. Each rule has `id`, `tool_name`, `arg_constraints` (JSONB), `description`, `created_at`, `active`, and optional `created_from`, `expires_at`, `max_uses`, `use_count`. A rule's `created_from` is historical action provenance rather than a deletion-blocking foreign key, so action retention does not mutate or delete a retained rule.

ID: REQ-module-approvals-003
Source: RFC-0021; bu-s11n0s.17 bounded standing-rule uses
Scope: v1-mandatory

#### Scenario: Create a standing rule

- **WHEN** `create_approval_rule` is called with authenticated human actor, tool name, constraints, and description
- **THEN** a new active rule is persisted
- **AND** a `rule_created` audit event is recorded
- **AND** high-risk tools require at least one `exact` or `pattern` constraint and bounded scope

#### Scenario: Create rule from pending action

- **WHEN** `create_rule_from_action` is called with an action_id
- **THEN** sensitivity classification generates suggested constraints (sensitive args get `exact`, others get `any`)
- **AND** optional `constraint_overrides` are merged on top
- **AND** the rule is persisted with `created_from` linking to the source action

#### Scenario: Rule matching precedence

- **WHEN** multiple standing rules match a tool invocation
- **THEN** the most specific rule wins using deterministic precedence: (1) higher constraint specificity, (2) bounded scope before unbounded, (3) newer rule before older, (4) lexical rule ID tie-breaker

#### Scenario: Rule constraint evaluation

- **WHEN** a rule's `arg_constraints` are checked against tool args
- **THEN** typed constraints (`exact`, `pattern`, `any`) are evaluated
- **AND** legacy formats (`"*"` wildcard, plain exact values) remain supported
- **AND** empty constraints `{}` match any invocation of the tool
- **AND** `pattern` type uses fnmatch-style glob matching

#### Scenario: Rule eligibility filtering

- **WHEN** rules are fetched for matching
- **THEN** only active rules are considered
- **AND** expired rules (`expires_at < now`) are excluded
- **AND** exhausted rules (`use_count >= max_uses`) are excluded

#### Scenario: Concurrent use of a bounded rule

- **WHEN** several gated invocations race for a rule that has fewer remaining uses than callers (`max_uses` minus `use_count`)
- **THEN** each use is claimed atomically with the insert of its `approved` action, so exactly the remaining uses are admitted
- **AND** the remaining invocations are parked as `pending` actions
- **AND** `use_count` never exceeds `max_uses`
- **AND** an inactive, expired, or exhausted rule claims nothing and parks the invocation

#### Scenario: A rule use is consumed at admission

- **WHEN** a rule-matched invocation is admitted
- **THEN** the rule's `use_count` is incremented by the admission claim, before the tool executes
- **AND** the executor does not increment `use_count` again
- **AND** a failed execution leaves the use consumed, because an approved action was issued
- **AND** the email recipient guard claims its rule use through the same helper and parks when the rule cannot be claimed

#### Scenario: Dashboard rule creation names its butler and is validated like the MCP tool

- **WHEN** `POST /api/approvals/rules` is called
- **THEN** `butler` is required (missing returns 422), an unknown butler returns 404, and a butler whose approvals pool is unavailable returns 503
- **AND** the rule is written into that butler's schema
- **AND** the same risk-tier validation as `create_approval_rule` runs first, so a high-risk tool without an `exact` or `pattern` constraint, or without `expires_at` or `max_uses`, returns 400 with the same message

#### Scenario: Revoke a standing rule

- **WHEN** `revoke_approval_rule` is called with authenticated human actor
- **THEN** the rule's `active` flag is set to `false`
- **AND** a `rule_revoked` audit event is recorded
- **AND** already-revoked rules return an error

#### Scenario: Suggest rule constraints

- **WHEN** `suggest_rule_constraints` is called for a pending action
- **THEN** the sensitivity classifier returns per-arg constraints without creating a rule
- **AND** sensitive args (heuristic or module-declared) suggest `exact` pinned to current value
- **AND** non-sensitive args suggest `any`

### Requirement: Inactive Standing-Reply Template Drafts

The owner MUST be able to save, edit, inspect and revoke typed standing-reply template drafts through the dashboard, and a draft MUST carry no approval authority. A draft is stored in `standing_reply_template_drafts`, outside `approval_rules`, with the send tool, one canonical typed template per content-bearing argument, the resolved recipient entities it is pinned to, a `revision` and audit timestamps. A template matches a whole argument value: fixed text plus typed slots (`date`, `time`, `datetime`, `duration`, `amount`, `count`) only; free-text, identifier, URL and recipient slots are refused (`REQ-capability-authorization-006`). Personal WhatsApp and Telegram user-client send tools are refused (owner decision bu-bup68v); a Telegram bot or email draft does not imply permission to send. A draft has three distinguishable stages, of which this slice implements two: drafted (saved, inactive), previewed (a hypothetical call reported as matching or ineligible, with `authority: "none"`), and activated. There is no activation path, no promotion into `approval_rules` and no caller-controlled active flag; activation, broker enforcement, per-window limits and receipts are deferred to a separately adopted contract (bu-jv1moa.28). Third-party-fillability and category choices are not persisted until their contract is adopted (bu-dhloi1.19).

ID: REQ-module-approvals-007
Source: security.md Approval Gates; RFC 0038 D4 and D13; owner decisions bu-o3638f and bu-bup68v; bu-jv1moa.10
Scope: v1-mandatory

#### Scenario: Only the owner's dashboard session authors drafts

- **WHEN** a caller without a verified owner dashboard session (an API key, connector callback or runtime session) calls any `/api/approvals/reply-templates` route
- **THEN** it is refused with 403 `owner_dashboard_session_required` before any draft is read or written
- **AND** no MCP tool exposes draft authoring

#### Scenario: Draft writes are revisioned and idempotent

- **WHEN** two edits race with the same `expected_revision`
- **THEN** exactly one commits and the other returns 409 `stale_revision`
- **AND** a create replayed with the same `idempotency_key` and the same create request returns the draft that key created, in its current state, even after it was edited or revoked; the key is bound to a digest of the original create request, so the same key with a different request returns 409 `idempotency_key_reused`
- **AND** an edit carries no idempotency key, so retrying an edit that already committed returns 409 `stale_revision`
- **AND** an invalid template, an unresolved recipient or an unsupported send tool is refused without persistence
- **AND** revoke marks the draft `revoked` and retains it

#### Scenario: A draft never approves or executes a call

- **WHEN** a gated send matches a saved draft exactly
- **THEN** the approval gate parks it as it would with no draft
- **AND** no standing rule is created or claimed and the executor is not reached
- **AND** a request carrying `active`, or a call naming a draft id, gains no authority

#### Scenario: Preview reports eligibility without authority

- **WHEN** the owner previews a hypothetical call against a draft
- **THEN** the result reports `matched`, `eligible` and reasons, and `authority` is always `none`
- **AND** an unresolved or unpinned recipient, a missing content argument or an unknown parameter makes the preview ineligible

### Requirement: Risk Tier Enforcement

The module MUST classify tools into explicit risk tiers (`low`, `medium`, `high`, `critical`) via policy metadata in `[modules.approvals]` config. Default risk tier is `medium`.

#### Scenario: High-risk rule creation requires narrow constraints

- **WHEN** a standing rule is created for a `high` or `critical` risk-tier tool
- **THEN** at least one `exact` or `pattern` arg constraint is required
- **AND** bounded scope via `expires_at` or `max_uses` is required
- **AND** validation fails with a descriptive error if either is missing

#### Scenario: Low/medium risk rules allow broad constraints

- **WHEN** a standing rule is created for a `low` or `medium` risk-tier tool
- **THEN** empty constraints and unbounded scope are permitted

### Requirement: Shared Executor Path

All actual execution — auto-approved actions and manually approved actions dispatched by their owning butler — MUST go through `execute_approved_action()`. The executor calls the original tool function, normalizes non-dict return values to `{"value": ...}`, and only then persists a successful `execution_result`, `executed` status, and immutable success audit event. An auto-approval `use_count` increment is not made here: the use is claimed at admission. The terminal state and audit append are atomic when the runtime provides a transaction.

Direct non-Messenger producers covered by the executable-command contract MUST
persist a declared executable command: the owning daemon, registered original
tool name, and exact handler kwargs are validated before the row can be
parked. The owning daemon validates its declared command contracts against the
registered MCP surface during startup.

ID: REQ-module-approvals-004
Source: RFC-0021; bu-s11n0s.17 bounded standing-rule uses
Scope: v1-mandatory

#### Scenario: Tool execution succeeds

- **WHEN** the executor calls the original tool function successfully
- **THEN** the result is persisted as `{"success": true, "result": {...}, "executed_at": "..."}`
- **AND** status transitions from `approved` to `executed`
- **AND** an `action_execution_succeeded` audit event is recorded
- **AND** the successful result is not reported until the persisted result and audit transition complete

#### Scenario: Tool execution fails with exception

- **WHEN** the tool function raises an exception
- **THEN** the error is returned to the caller and an `action_execution_failed` audit event is recorded
- **AND** status remains `approved` with `execution_result = null`
- **AND** no automatic replay occurs; an operator may retry the approved action or reject it explicitly

#### Scenario: A send that may have gone out is recorded, not left retryable

- **WHEN** the tool returns a failure whose transport outcome is uncertain, or carries a Telegram effect-uncertain or partial-delivery marker (REQ-runtime-attention-outbox-002)
- **THEN** the executor persists `{"status": "outcome_unknown", "delivery_confirmed": false}` as the execution result, with status `executed` and an `action_execution_succeeded` event whose metadata marks the outcome unknown
- **AND** neither the provider's text nor the recipient is persisted
- **AND** Retry does not run the tool again, so a non-owner never receives a second message
- **AND** a failure proven not attempted stays `approved` and retryable as before

#### Scenario: A provider-rejected send is recorded as a distinct failed outcome

- **WHEN** an approved outbound send fails with a transport outcome of `rejected` (the provider proved it refused the send, so nothing was delivered)
- **THEN** the executor persists `{"status": "delivery_rejected", "delivery_confirmed": false, "failure_code": "provider_rejected"}` as the execution result, with status `executed` and an `action_execution_succeeded` event whose metadata carries `outcome: "rejected"` and the failure code
- **AND** the outcome is distinct from success and from `outcome_unknown`, and Retry does not run the tool again
- **AND** neither the provider's text, the recipient nor the message body is persisted

#### Scenario: A failed approved send records a closed, content-free failure code

- **WHEN** an approved outbound send (`notify`, or a Telegram, email or WhatsApp send tool) fails without a proven provider rejection
- **THEN** the returned error and the `action_execution_failed` event reason are `send_failed:<code>`, or just `send_failed` when unclassified, where `<code>` is drawn from a closed vocabulary (`recipient_unavailable` or `policy_denied`), and the event metadata carries `failure_code`
- **AND** no recipient, message body or provider description appears in the error, event or any API field
- **AND** status remains `approved` and retryable
- **AND** an uncertain or partial send is never in this vocabulary: it is recorded executed with `outcome_unknown` and is not retryable

#### Scenario: Manual approval without executor wired

- **WHEN** `approve_action` is called but no tool executor is wired
- **THEN** status remains `approved` with `execution_result = null`
- **AND** the action remains eligible for the owning-butler dispatch/retry seam

#### Scenario: Declared direct command dispatches through its owner

- **WHEN** an approved direct non-Messenger action has a declared command and a null execution result
- **THEN** `dispatch_approved_action` invokes the owning daemon's registered original handler with exactly the persisted declared kwargs
- **AND** it does not re-enter the approval gate or use a different butler

#### Scenario: Approved dispatch recovery is deliberately narrow

- **WHEN** `dispatch_approved_action` receives an `approved` action with `execution_result = null`
- **THEN** it invokes the owning daemon's registered original tool handler without re-entering the gate
- **AND** a legacy `relationship` action named `entity_merge` is resolved as the registered `memory_entity_merge` callable without rewriting the stored row
- **AND** actions in any other status, or approved actions with a non-null result, are not replayed

#### Scenario: Approved notify executes in its owning daemon with a single-use proof

- **WHEN** an owner approves a parked `notify` action from the dashboard or a Telegram approval tap
- **THEN** the dashboard API dispatches it through the owning butler's `dispatch_approved_action`, never by calling Switchboard `deliver` from the API process
- **AND** the owning daemon's executor, while it holds the approved row with a null result, sends the stored call's canonical `notify.v1` envelope without re-running `notify()`
- **AND** where the trusted cohost approval hop exists, the source mints an in-memory proof bound to the action id, the stored-call digest and the exact envelope digest, valid for at most ten seconds and consumed by its first verification
- **AND** Switchboard accepts that proof only from the kernel-admitted caller that is the source, has the source verify it against the live approved, unexecuted row, and forwards an attestation over the protected Messenger hop
- **AND** a replayed, expired, mismatched or foreign proof, or an action that is no longer approved and unexecuted, is refused and the row stays approved for retry
- **AND** if Switchboard consumed the proof but no reply arrives before the hop deadline (which outlasts its nested verifier and Messenger calls), the action is recorded executed with an unknown outcome and is not retried, so a non-owner never receives a second message
- **AND** this operation is separate from the `approval_request` admission, which it does not widen
- **AND** without the trusted hop the delivery is ordinary, so Messenger's recipient gate applies and parks a native, previewable command

#### Scenario: One shared matcher recognises approved execution

- **WHEN** an egress gate asks whether a call is already approved
- **THEN** it consults one shared matcher that accepts only the executor's task-bound context, a verified broker `approval_ref` lineage, or a source-verified approved-notify attestation bound to the handling task and covering the exact routed payload
- **AND** a bare flag, a caller origin, or an action id without a proof grants nothing

#### Scenario: Historic malformed command remains unchanged

- **WHEN** a historic approved action has an unregistered name or incompatible stored arguments
- **THEN** dispatch records the failure and leaves the action approved with a null execution result
- **AND** it does not infer replacement arguments or rewrite the stored action provenance

#### Scenario: At-most-once execution with concurrency lock

- **WHEN** concurrent execution attempts target the same action
- **THEN** a per-action asyncio lock (WeakValueDictionary-based) serializes attempts within one daemon process
- **AND** a persisted `executed` result is replayed without invoking the tool again

### Requirement: Immutable Audit Events

The `approval_events` table MUST be an append-only audit log. Events include
`event_type`, `action_id`, `rule_id`, `actor`, `reason`, `event_metadata`
(JSONB), and `occurred_at`. A database trigger prevents UPDATE and DELETE
operations. An event's `action_id` and `rule_id` are immutable historical
provenance rather than deletion-blocking foreign keys, so terminal-action and
inactive-rule retention do not mutate or delete the event. A newly inserted
non-null action or rule reference MUST still resolve to its live row when the
event is written.

#### Scenario: Audit event creation for all state transitions

- **WHEN** any approval state transition occurs (queued, auto-approved,
  approved, rejected, expired, abandoned, execution succeeded, execution
  failed, rule created, rule revoked)
- **THEN** an immutable event row is inserted with the corresponding
  `ApprovalEventType` value
- **AND** actor, action_id/rule_id, reason, and metadata are captured.

#### Scenario: Audit event types

- **WHEN** events are recorded
- **THEN** the following canonical event types are used: `action_queued`,
  `action_auto_approved`, `action_approved`, `action_rejected`,
  `action_expired`, `action_abandoned`, `action_execution_succeeded`,
  `action_execution_failed`, `rule_created`, `rule_revoked`.

#### Scenario: Audit event immutability

- **WHEN** an UPDATE or DELETE is attempted on `approval_events`
- **THEN** the database trigger rejects the operation
- **AND** the row remains unchanged.

#### Scenario: Historical audit references preserve new-write validation

- **WHEN** a new event is inserted with a non-null `action_id` or `rule_id`
- **THEN** that identifier must reference a live pending action or approval
  rule when the event is written
- **AND** a retained event may continue to expose that identifier after its
  referenced terminal action or inactive rule is cleaned under the shorter
  retention policy.

### Requirement: Redaction

Sensitive fields in tool arguments and execution results MUST be redacted before persistence or presentation. Redaction uses sensitivity classification (module metadata, heuristic arg name matching, default).

#### Scenario: Sensitive tool args redaction

- **WHEN** tool args are redacted for safe exposure
- **THEN** args matching sensitive heuristic names (`to`, `recipient`, `email`, `password`, `token`, `secret`, `key`, `api_key`, `auth`, `credential`, `credentials`, `url`, `uri`, `amount`, `price`, `cost`, `account`) are replaced with `***REDACTED***`
- **AND** module-declared `ToolMeta.arg_sensitivities` take precedence over heuristics

#### Scenario: Execution result error redaction

- **WHEN** an execution result contains an `error` field
- **THEN** the error message is replaced with `***REDACTED***` (may contain secrets in stack traces)
- **AND** result values are preserved (controlled by tool implementation)

#### Scenario: Viewer-based redaction for presentation

- **WHEN** approval details are presented to a viewer
- **THEN** only the action owner sees unredacted sensitive details
- **AND** all other viewers see redacted values

### Requirement: Retention Policy

The module MUST support configurable retention windows for approvals data:
`pending_actions_retention_days` (default 90),
`approval_rules_retention_days` (default 180), and
`approval_events_retention_days` (default 365).

#### Scenario: Cleanup old actions

- **WHEN** `cleanup_old_actions` runs
- **THEN** only terminal-status actions (`rejected`, `expired`, `executed`,
  `abandoned`) older than the retention window are deleted
- **AND** `approved` actions remain retained and retryable, including old rows
  with a null `execution_result`
- **AND** related immutable action events remain unchanged with their historical
  `action_id` until their own event-retention window
- **AND** standing rules created from those terminal actions remain unchanged
  with their historical `created_from` until their separate rule-retention
  policy applies
- **AND** pending actions are never cleaned up automatically
- **AND** a dry-run mode returns counts without deleting.

#### Scenario: Cleanup old rules

- **WHEN** `cleanup_old_rules` runs
- **THEN** only inactive rules (`active=false`) older than the retention window
  are deleted
- **AND** immutable rule events remain unchanged with their historical `rule_id`
  until their separate 365-day event-retention window
- **AND** rerunning the cleanup after an eligible rule is deleted returns no
  additional rule deletion and never mutates or deletes the retained event.

#### Scenario: Cleanup old events requires privilege

- **WHEN** `cleanup_old_events` is called without `privileged=True`
- **THEN** a `PermissionError` is raised
- **AND** no events are deleted
- **WHEN** `cleanup_old_events` is called with `privileged=True`
- **THEN** events older than the retention window are deleted (bypasses
  immutability trigger).

### Requirement: MCP Tool Surface (17 Tools)

The module MUST register exactly 17 stable MCP tools when enabled (8 queue tools + 6 rule tools + 3 autonomy suggestion tools).

#### Scenario: Queue management tools (8)

- **WHEN** the approvals module is registered
- **THEN** the following 8 queue tools are available: `list_pending_actions`, `show_pending_action`, `approve_action`, `dispatch_approved_action`, `reject_action`, `pending_action_count`, `expire_stale_actions`, `list_executed_actions`
- **AND** `dispatch_approved_action` executes an eligible already-approved action through its owning daemon's original registered tool handler, without re-entering the approval gate
- **AND** an already-executed replay returns its stored result without invoking the tool again

#### Scenario: Rule management tools (6)

- **WHEN** the approvals module is registered
- **THEN** the following 6 rule tools are available: `create_approval_rule`, `create_rule_from_action`, `list_approval_rules`, `show_approval_rule`, `revoke_approval_rule`, `suggest_rule_constraints`

#### Scenario: Autonomy suggestion tools (3)

- **WHEN** the approvals module is registered
- **THEN** the following 3 suggestion tools are available: `list_promotion_suggestions`, `confirm_promotion_suggestion`, `dismiss_promotion_suggestion`

#### Scenario: List executed actions with filters

- **WHEN** `list_executed_actions` is called with optional `tool_name`, `rule_id`, `since`, `limit` filters
- **THEN** only executed actions matching the filters are returned ordered by `decided_at DESC`

### Requirement: Configuration Contract

Module config MUST be declared under `[modules.approvals]` in `butler.toml`.

#### Scenario: Valid config with gated tools

- **WHEN** `[modules.approvals]` is configured with `enabled = true`, `default_expiry_hours`, `default_risk_tier`, and `gated_tools` mapping
- **THEN** the module applies gate wrappers to configured tools with per-tool expiry and risk tier overrides

#### Scenario: Missing or disabled config

- **WHEN** `[modules.approvals]` is absent or `enabled = false`, with `domain_producers` omitted or empty
- **THEN** the module does not wrap any tools and no approval gates are active
- **AND** a missing configuration declares no domain producers

#### Scenario: Explicit domain producer capability

- **WHEN** configuration declares `domain_producers`
- **THEN** it MUST be a unique typed list containing only `calendar` and/or `google_drive`, defaulting to empty
- **AND** only those owning domain enqueuers MAY be wired when generic `enabled` is false
- **AND** wiring MUST require the actual active owning approvals module, callable executor and owning pool
- **AND** this declaration MUST NOT grant approval authority, create a standing rule or bypass any domain gate
- **AND** generic `enabled = true` MUST retain its full existing gated-tool completeness validation
- **AND** unrelated tools MUST retain their existing gating behavior

#### Scenario: Gated tools completeness for outbound butlers

- **WHEN** a butler registers outbound communication tools (send, reply, or delivery tools for any channel)
- **THEN** ALL such tools MUST be listed in the butler's `gated_tools` config
- **AND** omitting any registered outbound tool from `gated_tools` is a spec violation

#### Scenario: Autonomy tracker config keys

- **WHEN** `[modules.approvals]` includes `promotion_threshold`, `velocity_window`, or `suggestion_cooldown_days`
- **THEN** the module MUST pass these values to the autonomy tracker
- **AND** default values MUST apply for any absent keys (threshold=5, velocity_window=10, cooldown_days=30)

### Requirement: Defense-in-Depth at the Delivery Layer

The approval gate operates at two layers. Both MUST enforce gating independently.

**Layer 1 - MCP tool wrapping** (gate.py): Intercepts gated tool calls at the MCP
boundary before the tool handler runs. This is the primary gate for direct tool
invocations.

**Layer 2 (inline delivery gate)** (`core_tools/_notifications.py` and
`core_tools/_routing.py`): Outbound delivery paths call module methods directly
(e.g., `_send_email()`, `_send_message()`), bypassing MCP tool wrappers entirely.
An inline approval gate MUST re-enforce role-based gating at this layer for every
outbound channel. `notify()` (`_notifications.py`) enforces the gate on all channels:
the email channel via `check_email_recipient` and every non-email channel via the
channel-general `check_recipient` guard. Messenger `route.execute` synchronous
delivery (`_routing.py`) likewise gates email via `check_email_recipient` and
Telegram, WhatsApp, and future non-email channels via `check_recipient`.

Both layers MUST apply one channel-uniform owner predicate: the normalized
candidate identifier set must resolve through active literal facts to exactly
one live, non-merged, non-deleted entity with the `owner` role. Primary and
secondary identifiers are equivalent for outbound authorization. External,
unknown, ambiguous, inactive, merged, deleted, malformed, and lookup-error
identifiers MUST NOT receive the owner bypass.

#### Scenario: route.execute enforces approval gate for email delivery

- **WHEN** the Messenger's `route.execute` handler processes a `notify.v1` envelope with `channel="email"`
- **THEN** it MUST resolve the normalized email candidate set through active literal `relationship.entity_facts`
- **AND** if exactly one live owner entity matches, it MUST deliver without a rule regardless of identifier primacy
- **AND** otherwise it MUST check standing approval rules
- **AND** if no standing rule matches, delivery MUST be blocked with a descriptive error
- **AND** if the target is an owner, delivery proceeds without rule check

#### Scenario: route.execute enforces approval gate for telegram delivery

- **WHEN** the Messenger's `route.execute` handler processes a `notify.v1` envelope with `channel="telegram"` and `intent` of `"send"` or `"reply"`
- **THEN** it MUST resolve the normalized Telegram candidate set through active literal `relationship.entity_facts`
- **AND** if exactly one live owner entity matches, it MUST deliver without a rule regardless of identifier primacy
- **AND** otherwise it MUST check standing approval rules
- **AND** if no standing rule matches, delivery MUST be blocked with a descriptive error
- **AND** if the target is an owner, delivery proceeds without rule check

#### Scenario: route.execute enforces approval gate for WhatsApp delivery

- **WHEN** the Messenger's `route.execute` handler processes a `notify.v1` envelope with `channel="whatsapp"` and `intent` of `"send"` or `"reply"`
- **THEN** it MUST resolve the normalized WhatsApp candidate set through active literal `relationship.entity_facts`
- **AND** if exactly one live owner entity matches, it MUST deliver without a rule regardless of identifier primacy
- **AND** otherwise it MUST check standing approval rules
- **AND** if no standing rule matches, delivery MUST be blocked with a descriptive error
- **AND** if the target is an owner, delivery proceeds without rule check

#### Scenario: route.execute skips gate for emoji reactions

- **WHEN** the Messenger's `route.execute` handler processes a `notify.v1` envelope with `channel="telegram"` and `intent="react"`
- **THEN** the inline approval gate is NOT applied (reactions are low-risk, non-content operations)

#### Scenario: All channels have parity

- **WHEN** a new outbound channel is added to the Messenger butler
- **THEN** the `route.execute` handler MUST include an inline approval gate using the same unique-active-live-owner predicate as email, Telegram, and WhatsApp
- **AND** it MUST treat primary and secondary owner identifiers equivalently
- **AND** it MUST fail closed for every unsafe association category defined above
- **AND** the absence of an inline gate for any outbound channel is a spec violation

### Requirement: Authorization Model

The approvals module MUST be a single-user control surface. Decision-bearing actions require authenticated human identity.

#### Scenario: Decision action with authenticated human actor

- **WHEN** `approve_action`, `reject_action`, `create_approval_rule`, `create_rule_from_action`, or `revoke_approval_rule` is called
- **THEN** the actor context is extracted from the FastMCP `AccessToken`
- **AND** the actor must have `type` of `human` or `user`, `authenticated = true`, and a non-empty `id`
- **AND** if any check fails, a structured error with `error_code: "human_actor_required"` is returned

#### Scenario: Auto-approval via standing rules

- **WHEN** a standing rule auto-approves an action
- **THEN** the action is treated as pre-approval by the human who created the rule
- **AND** the `decided_by` field is set to `rule:<rule_id>`

### Requirement: [TARGET-STATE] Batch Approve/Reject

The target state MUST support batch approval/rejection for homogeneous low-risk items when explicit user intent is clear.

#### Scenario: Bulk approval of homogeneous actions

- **WHEN** multiple pending actions share the same tool and similar arguments
- **THEN** a batch approve operation processes all in one flow

### Requirement: [TARGET-STATE] Rule Blast Radius Preview

The target state MUST show estimated blast radius before creating broad rules.

#### Scenario: Preview matching actions for a proposed rule

- **WHEN** an operator previews a proposed rule's constraints
- **THEN** the system shows how many historical and pending actions would match

### Requirement: [TARGET-STATE] API Mutation Endpoints

The target state MUST provide REST API write endpoints for approval decisions once the auth subsystem is available.

#### Scenario: API approve/reject/create-rule endpoints

- **WHEN** the auth subsystem is implemented
- **THEN** `POST /api/approvals/actions/{actionId}/approve`, `POST /api/approvals/actions/{actionId}/reject`, `POST /api/approvals/rules`, `POST /api/approvals/rules/from-action`, `POST /api/approvals/rules/{ruleId}/revoke` become functional (currently return 501)

### Requirement: Post-Approval Tracker Hook

After a pending action is manually approved by a human actor (status transitions from `pending` to `approved`), the approvals module MUST invoke the autonomy tracker to record the approval and check for promotion threshold crossings.

#### Scenario: Tracker invoked after manual approval

- **WHEN** `approve_action` successfully transitions an action to `approved`
- **THEN** the autonomy tracker's `record_approval` function MUST be called with the action's `tool_name`, `tool_args`, `action_id`, `requested_at`, and `decided_at`
- **AND** tracker invocation MUST NOT block or delay the approval response to the caller

#### Scenario: Tracker failure does not block approval

- **WHEN** the autonomy tracker raises an exception during `record_approval`
- **THEN** the approval MUST still succeed
- **AND** the tracker error MUST be logged at WARNING level
- **AND** no approval data SHALL be lost

### Requirement: Post-Execution Demotion Hook

After an auto-approved action fails execution (the executor returns `success: false` while the action remains retryable), the approvals module MUST invoke the autonomy suggestion engine to create a demotion suggestion for the standing rule that auto-approved the action.

#### Scenario: Execution failure triggers demotion check

- **WHEN** `execute_approved_action` completes with `success: false`
- **AND** the action has `approval_rule_id` set (was auto-approved)
- **THEN** the suggestion engine's `create_demotion_suggestion` function MUST be called with the action's details and rule ID

#### Scenario: Manual approval execution failure does not trigger demotion

- **WHEN** `execute_approved_action` completes with `success: false`
- **AND** the action has `approval_rule_id` as `null` (was manually approved)
- **THEN** no demotion suggestion SHALL be created

### Requirement: Rule Creation Supersedes Pending Suggestions

When a new standing rule is created (via `create_approval_rule` or `create_rule_from_action`), the module MUST check for and supersede any pending promotion suggestions that the new rule would cover.

#### Scenario: New rule supersedes matching suggestion

- **WHEN** `create_approval_rule` is called and succeeds
- **THEN** the module MUST query for pending suggestions where `tool_name` matches and `representative_args` would be matched by the new rule's constraints
- **AND** any matching pending suggestions MUST be transitioned to `superseded` status

### Requirement: Server-Derived Approved Execution Lineage

While the shared executor invokes an approved tool, it MUST bind trusted
execution lineage containing the pending action id, the action's originating
session id, and its persisted `decided_by` actor. Tool arguments MUST NOT be
able to supply or override this lineage. Authority MUST be bound to the exact
executor task, tool name, and canonical tool arguments, and the binding MUST be
reset after the invocation, including when the handler fails. An asynchronous
child task that inherits context storage MUST receive no approval authority.

#### Scenario: Approved physical action receives trusted lineage

- **WHEN** an approved action is dispatched through `execute_approved_action`
- **THEN** the original handler can read its action id, session id, and decision actor from executor-owned context
- **AND** wrong-tool, wrong-argument, concurrent child-task, and subsequent calls cannot observe that action's lineage

### Requirement: Approval-Request Pushes Share the Owner Attention Policy Anchor
The approvals module SHALL use the shared global Owner Attention Policy's
end-exclusive interval and exact-end UTC anchor when it defers an
owner-targeted `approval_request` push for quiet hours. The pending action's
existing expiry, status transitions, and execution rules
SHALL remain independent of the deferred push.

#### Scenario: Approval push at the final quiet hour
- **WHEN** an approval request is parked one hour before the configured local
  `quiet_end_hour`
- **THEN** its deferred push is scheduled for that exact local end converted to
  UTC
- **AND** the pending action does not gain an hour of expiry from push timing

#### Scenario: Approval push uses its owning daemon identity
- **WHEN** a daemon parks a pending action and dispatches its owner-facing approval push
- **THEN** the push envelope's `origin_butler` MUST be that daemon's configured name
- **AND** Messenger MUST use `messenger` even when the routed request that caused the park originated in another domain butler
- **AND** the routed domain origin MUST remain context on the original request rather than being asserted as the sender of the Messenger-owned push

### Requirement: Pending Actions Store Replayable Executable Commands

An inline approval producer MUST persist the exact registered native tool name and a
`tool_args` object accepted by that tool's handler. Executable arguments MUST NOT
contain routing-only fields, and the same materialized command values MUST be used for
immediate execution when approval is not required.

#### Scenario: Routed delivery is parked

- **WHEN** an outbound routed delivery requires approval
- **THEN** the pending action stores the registered native delivery tool name
- **AND** `tool_args` contains every required handler argument and no routing-only argument
- **AND** the approval card renders that native tool's registered preview
- **AND** approval replays that native tool's handler exactly once, never `route.execute`

#### Scenario: Routed delivery carries a fact the native handler cannot accept

- **WHEN** a parked routed delivery requires inert-link rendering or carries file attachments
- **THEN** no native handler argument can carry that fact, so the pending action stores the
  exact routed `route.execute` envelope instead of a lossy native command
- **AND** its card fails closed to Open only rather than showing a call that would not execute
- **AND** a plain delivery whose native tool the owning daemon does not register (for example email without `send_tools`) also keeps the routed envelope, because its approved executor would have no native handler to replay

#### Scenario: Immediate and deferred execution are equivalent

- **WHEN** equivalent routed deliveries take the immediate and approval-replay paths
- **THEN** both invoke the same native handler with the same normalized argument values

#### Scenario: Stored command is malformed

- **WHEN** an approved historical action cannot be accepted by its registered handler
- **THEN** dispatch MUST fail without rewriting or guessing its executable arguments
- **AND** the action MUST remain `approved` with `execution_result = null`
- **AND** an immutable `action_execution_failed` event MUST be recorded

### Requirement: Approval Cards Show the Exact Stored Call

An owner-targeted `approval_request` card for a single parked action SHALL render
its recipients and content from the stored, unredacted `pending_actions.tool_args`
through a deterministic per-tool preview registry, never from model-written text.
The model-written `why`, `blast_radius` and `reversibility` fields SHALL appear
only under an "Assistant says" label as claims, with URLs defanged and the text
rendered inert. The "Started by" line SHALL come from server rows, not from
message text. The card SHALL offer Approve and Reject only when the whole stored
call is shown and fits within about 3,500 rendered characters; in every other
case it SHALL offer Open only: no registered preview, a renderer error, an
argument or recipient the preview cannot enumerate, a shown value containing a C0/C1
control character (other than a newline) or a Unicode format character, an
over-budget call, and any tool whose effect class is `administer` or protected or
consequential actuation. The budget SHALL be measured in UTF-16 code units.
Card rendering SHALL NOT change the RFC 0023 `presentation_key`, and the Approve
and Reject buttons SHALL carry only the card's single-use owner-delivery tokens.

When the parked action carries RFC 0038 goal lineage, the card and the dashboard approval detail
SHALL show the same authoritative lineage lines, built once from the broker's park record and never
from caller prose, model claims or call arguments: the goal, the origin, who exposed it (the
invocation's closed `exposure_cause`, read under the goal lock when the call was reserved and
written with the park record) and
whether a standing rule could ever match (the broker's park-time `rule_possible`, explanation only).
An exposure cause or standing-rule answer the park record did not capture SHALL read "Unknown";
a record without goal, invocation, origin or exposure shows no lineage lines. These lines explain and SHALL NOT
authorize: admission and rule matching never read them.

A communicating tool whose catalog descriptor declares `content_params` (optional and additive)
SHALL have its exact call rebuilt from the descriptor's `recipient_params` plus `content_params`
and nothing else, in preference to the preview registry. Every non-empty stored argument SHALL be
one of them, every recipient and content value SHALL be present and well-formed, and the tool SHALL
be `communicate`; a tool that declares it SHALL NOT fall back to the registry. A tool that does not
declare it keeps the registry preview unchanged.

Each presentation SHALL record `args_digest`, the SHA-256 of the canonical JSON
(sorted keys, no whitespace) of the stored `tool_args` it rendered, under the
pending action's row lock when the handoff starts. If the stored call no longer
matches the rendered digest, the handoff SHALL NOT start, and a card SHALL NOT be
handed off with a NULL digest. A connector-authenticated card decision SHALL take
the pending action's row lock and refuse with HTTP 409 "changed since shown" when
any recorded presentation digest differs from the digest of the stored call,
executing nothing; a dashboard approval binds to the call the dashboard displayed
and does not use that check. Both dashboard approval routes SHALL compare the
owner-safe displayed tool identity and argument digest against the locked pending
row before edits, approval, audit or dispatch. Summary-only surfaces SHALL show
the complete safe stored-call preview before enabling approval, and delayed undo
callbacks SHALL retain that reviewed snapshot rather than substitute a refreshed
call. Missing, stale, malformed or unshowable snapshots SHALL execute nothing.
Downgrading the migration that adds the digest column
SHALL refuse while any presentation carries a digest.

#### Scenario: Email card shows the call

- **WHEN** an email send is parked and its card is rendered
- **THEN** the card lists every To and Cc address, the subject and the full body from stored `tool_args`
- **AND** the assistant's explanation appears only under "Assistant says"
- **AND** Approve, Reject and Open are offered

#### Scenario: Call cannot be shown whole

- **WHEN** the body exceeds the fit budget, the tool has no registered preview, or the tool is `administer`
- **THEN** the card offers Open only

#### Scenario: Telegram reaction card shows the exact native call

- **WHEN** a `telegram_react_to_message` call is parked with nonempty text `chat_id` and `emoji` and a positive integer `message_id` excluding booleans
- **THEN** Telegram and dashboard previews show all three exact stored arguments through the shared registry
- **AND** a Telegram card that passes the existing safety and fit checks offers Approve, Reject and Open
- **AND** missing or malformed arguments or unknown reaction kwargs, including empty future arguments, offer Open only

#### Scenario: Goal-parked card shows authoritative lineage

- **WHEN** an action parked by the capability broker for a goal invocation exposed to third-party data is rendered on the card and on the dashboard detail
- **THEN** both show the same goal, origin, exposed-by and standing-rule lines from the broker's park record
- **AND** a fact the record did not capture reads "Unknown", and no line is taken from the model's explanation or the call arguments

#### Scenario: Catalog content parameters give the complete exact call

- **WHEN** a `communicate` tool declares `content_params` and is parked with every recipient and content argument present
- **THEN** the card and the dashboard show each recipient and content value from the stored arguments
- **AND** Approve, Reject and Open are offered if the call passes the safety and fit checks

#### Scenario: Declared content parameters that cannot be satisfied

- **WHEN** a tool declares `content_params` and the stored call has an extra non-empty argument, a missing or malformed recipient or content value, or is not a `communicate` tool
- **THEN** the card offers Open only and the registry preview is not used instead

#### Scenario: Exact call unavailable

- **WHEN** no preview is registered, a declared catalog preview fails, a value is oversize or unshowable, or the stored call no longer matches the presented digest
- **THEN** the card offers Open only and nothing executes from it

#### Scenario: Stored call changed after presentation

- **WHEN** the stored `tool_args` change after a card was presented and the owner taps Approve
- **THEN** nothing executes, the action stays pending, and the reply says the call changed since shown

### Requirement: Decision Sets Are Shown Exactly and Decided Whole

A goal's decision set (RFC 0038 M7) SHALL be shown to the owner version by version, and every
decision SHALL be exact or refused whole. The path is dark: no card token is minted or sent until
`OWNER_DECISIONS_LIVE` and the owner-delivery rollout are both on; until a resolver is wired, the
decision routes answer unavailable and nothing is recorded.

The owner view of one version SHALL read each item's exact stored call from its parked
`pending_actions` row, only from the approvals pool of the item's capability domain (a copy in any
other pool SHALL be ignored, and an id found in two pools SHALL make that item changed), SHALL
recompute the item's argument digest, and SHALL rebuild the call through the exact-call preview. An
item whose row is missing or unreadable, no longer pending, belongs to another goal, names another
tool, changed since parking, or has no complete exact preview SHALL be Open-only with a closed
reason and no facts. One Open-only item, a version that is not `open`, an elapsed set or an empty
set SHALL make the whole set not decidable, and the owner SHALL review each call on its own approval
page. Each item SHALL carry the server's own verdict whether it belongs to the default selection
(an exact plain item of a decidable set, never an `explicit_only` administer item), and the
assistant's `why`, `blast_radius` and `reversibility` SHALL appear only as labelled claims. Today an
administer item has no exact preview, so a set that contains one is Open-only as a whole; the
`explicit_only` rules below apply when such an item is shown exactly.

The Telegram card SHALL offer exactly Approve, Reject and Open. Approve SHALL decide the default
selection and Reject SHALL reject every item; the selection SHALL NOT be carried in a token or
callback but recomputed from the set at redeem time and bound by the token's action digest, so a
changed version or item refuses `action_changed`. The card SHALL name the items Approve covers, the
items that need the owner's own tick on the dashboard, and what an unticked item comes to, worded
from the producer's `UNTICKED_OUTCOME`. A set that cannot be shown exactly and completely in one
message SHALL offer Open only and mint no token. A Telegram token SHALL be redeemable only from the
connector, and a decision from the dashboard SHALL close the set's owner-delivery subject so the
card's tokens go stale; the resolver's open-state check SHALL still refuse a stale tap if that close
lags. Sending the card SHALL mark the presentation handed off before the provider call, so an
ambiguous result is never resent with fresh tokens.

The dashboard SHALL post only the version, approve or reject, and the ticked items' effect ids with
the item digests it was shown; an `explicit_only` item SHALL be decided only when ticked by itself,
and an unknown or duplicate item or a set that is not decidable SHALL be refused before the resolver.
The page SHALL render the server's view and SHALL NOT compute decidability or the default selection.
The page SHALL offer ticks and Approve/Reject only when the server reports the set decidable and
decisions live; otherwise it SHALL show the view with no decision controls. Refusals SHALL be closed
reasons and SHALL decide nothing.

#### Scenario: Foreign pool copy cannot supply a call

- **WHEN** an item's effect id exists only in an approvals pool other than its capability's domain pool
- **THEN** the item is Open-only as missing and shows no facts or lineage

#### Scenario: Approve decides the default selection

- **WHEN** the owner taps Approve on a set card with two plain items and one `explicit_only` item shown exactly
- **THEN** the two plain items are decided approved and the `explicit_only` item is not
- **AND** if the set changed since the card was sent, nothing is decided and the reply says it changed since shown

#### Scenario: Explicit-only item needs its own tick

- **WHEN** a set contains an `explicit_only` item that is shown exactly
- **THEN** it is never pre-ticked and never decided by Approve, and the dashboard decides it only when the owner ticks it alone

#### Scenario: Decision path is dark

- **WHEN** `OWNER_DECISIONS_LIVE` or the owner-delivery rollout is off
- **THEN** no card token is minted and no card is sent

#### Scenario: No resolver is wired

- **WHEN** no decision resolver is registered
- **THEN** the decision routes answer unavailable with nothing recorded, and the page offers no decision controls

#### Scenario: Ambiguous send is not repeated

- **WHEN** a card's handoff result is unknown
- **THEN** a retry sends nothing and mints no new token for that presentation

#### Scenario: The trigger presents each version once and only when the owner may be reached

- **WHEN** the goal runner sweeps open decidable set versions with the decision path and rollout on
- **THEN** each `(set id, version)` is card-sent once across replays, restarts and concurrent runners
- **AND** while the owner is suppressed no presentation, subject or token is created
- **AND** a set whose card cannot offer a decision is not card-sent

#### Scenario: A version that left open retracts its card

- **WHEN** a version is superseded, cancelled, expired or decided on the dashboard
- **THEN** its owner-delivery subject is closed, with a decided verdict read from the decision receipt, and its card is listed for retraction

#### Scenario: A live set card holds its items' individual cards

- **WHEN** a set card is handed off (sent or unknown) and the set is still unresolved
- **THEN** each covered item's own approval card is not claimed for delivery, and its presentation is left unchanged
- **AND** when the set resolves or its card is proven failed, an item that is still pending has its own card delivered again
- **AND** an item covered by two live set cards is released only when both resolve
- **AND** with no set card handed off nothing is held

### Requirement: Per-Event Tools Never Become Standing Rules

A tool whose approval mode is `always_per_event` (`REQ-capability-authorization-017`) SHALL be a
decision of its own on every call. A standing rule SHALL NOT be created for it: direct creation,
creation from a pending action, approval with a rule, the suggestion preview and the confirmation of a promotion suggestion (including one recorded before this refusal existed) SHALL each refuse
with the typed reason `rule_refused_always_per_event` (HTTP 409 on the dashboard), through the
dashboard routes and the MCP tools alike. The refusal SHALL come before a step-up factor is consumed
and before any rule or `rule_created` event is written, and an approval refused for this reason SHALL
leave the action pending. An ordinary approval of such an action SHALL still complete, SHALL record no
promotion history and SHALL create no promotion suggestion. The approval detail SHALL expose
`rule_eligible: false` for it so the dashboard offers no "always allow" prompt. The mode SHALL be
resolved from the checked-in per-event tool set, which a contract test SHALL keep equal to the
`always_per_event` declarations of every module.

ID: REQ-module-approvals-011
Source: bu-5ii4gj.4.1 (B2 of bu-5ii4gj.4); RFC 0038 D13; bu-p5umi2.4 = A
Scope: v1-mandatory

#### Scenario: A rule for an RSVP is refused

- **WHEN** an owner approves a parked `calendar_respond` with a standing rule, or asks to create a rule for it
- **THEN** the call is refused with `rule_refused_always_per_event`, no `approval_rules` row and no `rule_created` event exist, and the action stays pending

#### Scenario: A legacy promotion suggestion cannot mint a rule

- **WHEN** a pending promotion suggestion for `calendar_respond` is confirmed through the MCP tool or the dashboard
- **THEN** it is refused with `rule_refused_always_per_event` (HTTP 409 on the dashboard), no rule is created and the suggestion stays pending

#### Scenario: An RSVP approval is not promotion evidence

- **WHEN** an owner approves a parked `calendar_respond` without a rule
- **THEN** the action is approved, no approval history row is recorded and no promotion suggestion appears

#### Scenario: An ordinary tool is unaffected

- **WHEN** an owner creates a rule for a tool that is not per-event
- **THEN** the rule is created and its approvals still count toward promotion

#### Scenario: A forgotten declaration fails CI

- **WHEN** a module declares a new `always_per_event` tool that the checked-in set lacks
- **THEN** the contract test fails

### Requirement: Structured Decision Dossier

Every gated, non-owner-target tool invocation SHALL carry a structured decision
dossier sufficient for the owner to judge the action from a push notification:
a required human-readable `why`, an optional `blast_radius` in
`none | self | contact | external`, an optional `reversibility` in
`reversible | compensable | irreversible`, and `evidence` as a list of typed
references `{"type": "fact" | "entity" | "url" | "text", "ref": string,
"note": string}`. `blast_radius` and `reversibility` are stored as nullable
CHECK-constrained columns on `pending_actions`; legacy plain-string evidence
entries MUST be migrated to typed `text` entries by the approvals-chain
migration. New gate/API inputs MUST be strictly validated at the boundary and
MUST NOT use runtime coercion for invalid or legacy-shaped evidence.

#### Scenario: Gated call without why is rejected retryably

- **WHEN** an LLM session invokes a gated tool targeting a non-owner recipient
  without a `_why`/`why` argument
- **THEN** the gate returns a structured error naming the missing `why` field
  and does not create a pending action
- **AND** the same invocation retried with `why` provided parks normally

#### Scenario: Owner-target calls are exempt from the dossier requirement

- **WHEN** a gated tool call's normalized candidates resolve through active
  literal facts to exactly one live owner entity, independent of channel primacy
- **THEN** the call executes without requiring `why`, `blast_radius`, or
  `reversibility`
- **AND** external, unknown, ambiguous, inactive, merged, deleted, malformed, or
  lookup-error identifiers do not receive this exemption

#### Scenario: Dossier fields persist and surface

- **WHEN** a gated call parks with `why`, `blast_radius = "contact"`,
  `reversibility = "irreversible"`, and a typed evidence list
- **THEN** the `pending_actions` row stores all dossier fields
- **AND** the approvals detail API returns them on the action detail

#### Scenario: Invalid dossier enum is rejected

- **WHEN** a gated call supplies `blast_radius` or `reversibility` outside the
  defined enums
- **THEN** the gate returns a structured validation error naming the field and
  allowed values, and does not create a pending action

#### Scenario: Legacy string evidence is migrated, not coerced at runtime

- **WHEN** the approvals-chain migration encounters an existing pending action
  whose `evidence` array contains a plain string
- **THEN** the row is rewritten to a typed evidence entry with `type = "text"`
  before the structured dossier contract is enforced
- **AND** after the migration, any new input containing plain-string evidence
  is rejected with a structured validation error and does not create or update
  a pending action

### Requirement: Approval-Request Push on Park

ID: REQ-module-approvals-006
Source: RFC-0021,RFC-0023; bu-jv1moa.2 S1
Scope: v1-mandatory

When the gate parks a pending action in a schema whose durable approval-delivery
admission and worker are enabled (REQ-approval-delivery-intent-recovery-011;
both are server-held and default off), the module SHALL emit exactly one
deterministic, templated owner notification through the standard delivery plane
(`notify.v1` envelope with `intent = "approval_request"`), rendering the exact
stored call (recipients and content from the stored `tool_args` through the
per-tool preview registry), the model-written decision dossier as labelled
claims, and the action's expiry. The push MUST offer Approve and Reject only
when the whole stored call is shown within the card budget; otherwise it offers
Open only. The push MUST be deterministic daemon
infrastructure — no LLM session composes it. Push delivery MUST respect the
approvals quiet-hours policy by deferring (not dropping) the push, MUST NOT
re-push for the same action on retries or edits, and MUST collapse bursts: when
more than 3 actions park within a 10-minute window, subsequent pushes in the
window are replaced by a single digest message with a dashboard deep link.

#### Scenario: Park emits one approval-request push

- **WHEN** a gated call parks as a pending action outside quiet hours
- **THEN** exactly one `approval_request` notification targeting the owner is
  submitted for delivery, containing the stored call's recipients and content
  (or, when it cannot be shown whole, the tool name and an Open-only notice),
  the `why`, blast radius and reversibility as labelled assistant claims, and
  expiry
- **AND** subsequent lifecycle events for that action (retry, edit, decision)
  emit no further approval-request push

#### Scenario: Quiet hours defer the push without affecting expiry

- **WHEN** a gated call parks during the configured quiet-hours window
- **THEN** the push is deferred and delivered after the window ends
- **AND** the pending action's `expires_at` is unchanged by the deferral

#### Scenario: Burst collapses into a digest

- **WHEN** a fourth action parks within a 10-minute window
- **THEN** the fourth and subsequent pushes in the window are replaced by a
  single digest notification stating the number of actions awaiting review with
  a dashboard deep link

### Requirement: Decision Memory Writeback

The module SHALL upsert a deterministic, templated decision-tally fact into
the owning butler's own memory store on every terminal decision outcome — a
rejection, or an approval once its execution outcome is recorded:
predicate `decision:approval_tally`, keyed per (pattern fingerprint, resolved
target entity), with metadata containing approve/reject counts, the last
outcome, the last `action_id`, and the fingerprint version. The fact MUST be
entity-linked when the action's channel identity resolves to a contact entity.
On standing-rule creation and revocation the module SHALL write a
`decision:standing_rule` fact describing the granted or revoked autonomy scope
with the rule id. Writeback MUST be deterministic (no LLM), MUST write only to
the owning butler's own schema, and MUST fail open (a memory write failure
never blocks or reverses the decision itself).

#### Scenario: Approved and executed action updates the tally fact

- **WHEN** a pending action targeting a resolvable contact is approved and its
  execution outcome is recorded
- **THEN** a `decision:approval_tally` fact for that (fingerprint, entity) pair
  exists in the owning butler's memory store with `approve_count` incremented,
  the last outcome, and the action id in its metadata

#### Scenario: Rejection updates the same tally

- **WHEN** a pending action with the same fingerprint and target is rejected
- **THEN** the same tally fact's `reject_count` increments and its last outcome
  reflects the rejection

#### Scenario: Rule creation writes an autonomy-grant fact

- **WHEN** a standing approval rule is created (directly or by confirming a
  promotion suggestion)
- **THEN** a `decision:standing_rule` fact is written describing the rule's
  tool, pinned constraints, and rule id
- **AND** revoking the rule writes the revocation to the same fact's state

#### Scenario: Memory write failure does not block the decision

- **WHEN** the memory store is unavailable during a terminal decision
- **THEN** the decision transition, audit event, and execution proceed normally
- **AND** the writeback failure is logged

### Requirement: External fact proposals park through a deterministic, push-free, rule-free path
The approvals module SHALL provide a park entry point, `park_external_proposal`, through which the Relationship proposal importer parks a pending `relationship_assert_fact` action outside the gate wrapper, using deduplication key `external_mcp:<proposal_id>`, a server-set expiry and structured template evidence. It SHALL use the same durable admission protocol as the other park paths, and when approval-delivery admission is enabled it SHALL create only one standalone `collapsed` presentation, as `park_prepared_action` does, so the action never reaches a delivery provider. Such an action SHALL match no standing rule, auto-approve under no policy, and emit no approval-request push or digest entry. It SHALL appear on the dashboard approvals list like any pending action. Its `origin` SHALL stay `NULL`, within the existing `NULL | 'prepared'` values; external provenance SHALL live only in the Relationship fact approval context. Approving an action whose deduplication key starts with `external_mcp:` SHALL record no autonomy approval history, SHALL neither count toward nor create a standing-rule promotion suggestion, and SHALL refuse `create_rule=true`. Otherwise approval, rejection, edit, expiry and execution SHALL use the existing status transitions and the shared executor unchanged.

ID: REQ-module-approvals-010
Source: RFC 0039 D13 steps 3 and 4 (no standing rule, no push, no promotion, origin not widened); [Observed] src/butlers/modules/approvals/park.py (`park_pending_action` notifies when admission is enabled) and operations.py (approval feeds promotion and `create_rule`); heart-and-soul/security.md Approval Gates
Scope: v1-mandatory

#### Scenario: A matching standing rule does not approve an external proposal
- **WHEN** an active standing rule would match `relationship_assert_fact` with the proposal's arguments and the importer parks it
- **THEN** the action SHALL remain `pending` with no `approval_rule_id`

#### Scenario: Parking an external proposal sends no push
- **WHEN** the importer parks 5 external proposals in one pass
- **THEN** no `approval_request` notification and no digest message SHALL be submitted for them

#### Scenario: Admission-enabled parking stays collapsed
- **WHEN** approval-delivery admission is enabled and the importer parks an external proposal
- **THEN** the only presentation recorded for the action SHALL be `collapsed`, and no delivery intent SHALL reach a provider

#### Scenario: Deduplication key prevents a second park
- **WHEN** the importer attempts to park a proposal whose deduplication key `external_mcp:<proposal_id>` already exists
- **THEN** no second pending action SHALL be created

#### Scenario: Origin values are unchanged
- **WHEN** an external proposal is parked
- **THEN** its `origin` SHALL be `NULL` and the `pending_actions` origin constraint SHALL be unchanged

#### Scenario: Approving outside proposals never suggests a rule
- **WHEN** the owner approves five external proposals with the same tool and argument shape
- **THEN** no autonomy approval history row and no promotion suggestion SHALL exist for that pattern

#### Scenario: An approve request cannot create a rule from an outside proposal
- **WHEN** an approve request for an external proposal carries `create_rule=true`
- **THEN** the request SHALL be refused, no standing rule SHALL be created, and the action SHALL stay `pending`

#### Scenario: Owner decision uses the shared executor
- **WHEN** the owner approves the action through `POST /api/approvals/actions/{id}/approve` with the exact displayed call
- **THEN** the shared executor SHALL dispatch `relationship_assert_fact` with the stored arguments and no model session

## Source References
- Non-Negotiable Rule 1 (owner sovereignty) and Rule 4 (deterministic infrastructure), `about/heart-and-soul/vision.md`.
- `about/heart-and-soul/security.md`, Approval Gates.
- RFC 0039 (`about/legends-and-lore/rfcs/0039-public-mcp-read-surface.md`), D13.
- RFC 0021 (decision loop), shared executor and status transitions.
