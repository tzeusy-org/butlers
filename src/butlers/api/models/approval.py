"""Pydantic models for the approvals API domain.

Provides response/request models for the approvals dashboard API endpoints.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TargetContact(BaseModel):
    """Compact target object resolved from an entity_id in action constraints.

    Included in ApprovalAction when ``tool_args`` contains an ``entity_id`` that
    resolves to a known entity in public.entities. ``id`` carries the entity_id.
    """

    id: str
    name: str
    roles: list[str] = Field(default_factory=list)


class EntityRef(BaseModel):
    """Human-readable resolution of an entity UUID referenced by a pending action.

    Pending actions such as ``relationship_assert_fact`` carry raw
    ``public.entities`` UUIDs in their ``tool_args`` (e.g. ``subject``,
    ``object``). Resolving those to ``canonical_name`` lets the Dispatch
    dossier explain *who/what* a fact references instead of showing bare UUIDs.
    """

    id: str
    name: str
    entity_type: str | None = None
    roles: list[str] = Field(default_factory=list)


class ApprovalEvidence(BaseModel):
    """A typed reference supporting a proposed approval action."""

    type: Literal["fact", "entity", "url", "text"]
    ref: str
    note: str


DeliveryPresentationState = Literal[
    "ready",
    "claimed",
    "handoff_started",
    "retry_wait",
    "delivered",
    "collapsed",
    "cancelled",
    "superseded",
    "ambiguous",
]


class ApprovalDeliveryCohort(BaseModel):
    """Safe state of the shared digest associated with one action."""

    eligible: bool
    state: DeliveryPresentationState | None = None
    generation: int | None = None
    attempt_count: int = 0
    next_eligible_at: datetime | None = None
    stuck: bool = False
    ambiguous: bool = False


class ApprovalDeliveryTruth(BaseModel):
    """Content-blind durable or legacy notification evidence."""

    source: Literal["durable", "legacy", "unknown"]
    state: DeliveryPresentationState | None = None
    mode: Literal["single", "burst_digest", "collapsed"] | None = None
    generation: int | None = None
    last_reason_code: str | None = None
    attempt_count: int = 0
    next_eligible_at: datetime | None = None
    stuck: bool = False
    ambiguous: bool = False
    legacy_outcome: Literal["delivered", "deferred", "collapsed", "duplicate", "failed"] | None = (
        None
    )
    cohort: ApprovalDeliveryCohort | None = None


class ApprovalExecutionFailure(BaseModel):
    """A failed or provider-rejected approved send: a closed code and fixed prose only.

    Never carries a message body, recipient or provider text (bu-dhloi1.184).
    """

    code: str
    label: str
    terminal: bool = Field(
        default=False,
        description="True when the provider proved it rejected the send (not retryable).",
    )


class ApprovalAction(BaseModel):
    """Approval action representation for dashboard API.

    Maps to PendingAction from the approvals module with frontend-friendly
    field names and types.
    """

    id: str
    butler: str
    tool_name: str
    tool_args: dict[str, Any]
    status: str
    requested_at: datetime
    agent_summary: str | None = None
    session_id: str | None = None
    expires_at: datetime | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    execution_result: dict[str, Any] | None = None
    approval_rule_id: str | None = None
    target_contact: TargetContact | None = None
    why: str | None = None
    evidence: list[ApprovalEvidence] = Field(default_factory=list)
    blast_radius: Literal["none", "self", "contact", "external"] | None = None
    reversibility: Literal["reversible", "compensable", "irreversible"] | None = None
    origin: Literal["prepared"] | None = Field(
        default=None,
        description=(
            "Exact stored 'prepared' classification; null means origin unknown. "
            "Origin is independent from notification and execution evidence."
        ),
    )
    dispatched: bool = Field(
        default=False,
        description=(
            "True when the approved action was actually dispatched and executed "
            "(status 'executed'). False when it was approved but not yet run "
            "(e.g. no reachable butler daemon); such actions remain in 'approved' "
            "state and can be retried."
        ),
    )
    push_outcome: Literal["delivered", "deferred", "collapsed", "duplicate", "failed"] | None = (
        Field(
            default=None,
            description=(
                "Terminal outcome of the owner-facing approval push for this action, "
                "or null if no push was ever attempted."
            ),
        )
    )
    push_failed: bool = Field(
        default=False,
        description=(
            "True when this action is still pending AND the owner was never actually "
            "notified (push_outcome is null or 'failed'). Never fabricate calm: a "
            "true value here means this row must not render as an ordinary pending "
            "action (bu-mda0r)."
        ),
    )
    execution_failure: ApprovalExecutionFailure | None = Field(
        default=None,
        description=(
            "Content-free reason an approved outbound send failed or was rejected by the "
            "provider; null when the send did not fail."
        ),
    )
    delivery: ApprovalDeliveryTruth | None = None
    goal: ApprovalGoalLineage | None = Field(
        default=None,
        description=(
            "RFC 0038 goal lineage of a broker-parked effect; null for an action "
            "no goal parked (including pre-cutover 'legacy' rows)."
        ),
    )


class ApprovalLineageFact(BaseModel):
    label: str
    value: str


class ApprovalGoalLineage(BaseModel):
    """The goal, invocation, depth, exposure and origin that parked an action."""

    goal_id: str
    invocation_id: str
    depth: int
    exposed: bool
    origin: Literal["owner", "obligation", "third_party", "staffer"]
    # Why it was exposed (closed S1 cause), null when unknown; and whether a standing rule could
    # ever match the call (explanation only, never authority), null when unknown.
    exposure_cause: str | None = None
    rule_possible: bool | None = None
    # The labelled lines both the dashboard and the Telegram card show, from one server builder.
    facts: list[ApprovalLineageFact] = []


ApprovalAction.model_rebuild()


class OwnerDeliveryCard(BaseModel):
    """One dashboard presentation of an owner-delivery subject (bu-dhloi1.13)."""

    subject_id: str
    generation: int
    approve_token: str
    reject_token: str
    #: The timer-wait terms this card shows and the owner's approve is bound to (bu-dhloi1.305.2).
    envelope: list[str] | None = None
    #: The digest of those terms; the client echoes it back only after rendering ``envelope``.
    envelope_digest: str | None = None


class ApprovalDetail(BaseModel):
    """Full dossier for a single approval — returned by GET /api/approvals/{id}.

    Includes all ApprovalAction fields plus the dossier-specific fields:
    ``title`` (human-readable headline), ``proposed_action`` (summary of the
    tool call being approved), and the Dispatch-language ``why`` / ``evidence``
    rationale block.
    """

    id: str
    title: str
    butler: str
    created_at: datetime
    expires_at: datetime | None = None
    why: str | None = None
    evidence: list[ApprovalEvidence] = Field(default_factory=list)
    blast_radius: Literal["none", "self", "contact", "external"] | None = None
    reversibility: Literal["reversible", "compensable", "irreversible"] | None = None
    proposed_action: dict[str, Any]
    call_preview: ApprovalCallPreview | None = None
    rule_eligible: bool = Field(
        default=True,
        description=(
            "False when the tool is always_per_event: every call is its own owner decision, "
            "so no standing rule may approve it and the dashboard offers no 'always allow'."
        ),
    )
    external_proposal_review: ExternalProposalReview | None = Field(
        default=None,
        description=(
            "Typed review of an external MCP fact proposal (deduplication key "
            "'external_mcp:'); null for any other action. Its proposed_action carries "
            "no tool_args."
        ),
    )
    entity_merge_review: EntityMergeReview | None = Field(
        default=None,
        description=(
            "Typed review of a pending memory_entity_merge or legacy Relationship "
            "entity_merge with a showable call; null otherwise. Approval requires its "
            "displayed_call after the dashboard renders the structural comparison."
        ),
    )
    goal: ApprovalGoalLineage | None = Field(
        default=None,
        description=(
            "RFC 0038 goal lineage facts of a broker-parked effect, built server-side once for "
            "the dashboard and the Telegram card; null for any other action."
        ),
    )
    status: str
    decided_by: str | None = None
    decided_at: datetime | None = None
    denial_reason: str | None = None
    execution_result: dict[str, Any] | None = None
    target_contact: TargetContact | None = None
    session_id: str | None = Field(
        default=None,
        description=(
            "Originating session UUID that produced this action, when known. "
            "Lets the dossier link back to the session/trace that proposed the "
            "action so the owner can scrutinize the evidence before deciding."
        ),
    )
    referenced_entities: list[EntityRef] = Field(
        default_factory=list,
        description=(
            "Entity UUIDs found in the proposed action's tool_args, resolved to "
            "public.entities canonical names. Lets the dossier name who/what a "
            "fact references (e.g. subject/object of relationship_assert_fact)."
        ),
    )
    origin: Literal["prepared"] | None = Field(
        default=None,
        description="Exact stored 'prepared' classification, or null for unknown origin.",
    )
    owner_delivery: OwnerDeliveryCard | None = Field(
        default=None,
        description=(
            "Canonical owner-delivery presentation of a pending action for the owner's "
            "dashboard session: single-use tokens for POST /api/owner-delivery/actions. "
            "Null while owner delivery is off, for connector reads, or when unavailable."
        ),
    )
    push_outcome: Literal["delivered", "deferred", "collapsed", "duplicate", "failed"] | None = (
        Field(
            default=None,
            description=(
                "Terminal outcome of the owner-facing approval push for this action, "
                "or null if no push was ever attempted."
            ),
        )
    )
    push_failed: bool = Field(
        default=False,
        description=(
            "True when this action is still pending AND the owner was never actually "
            "notified. Never fabricate calm (bu-mda0r)."
        ),
    )
    execution_failure: ApprovalExecutionFailure | None = Field(
        default=None,
        description=(
            "Content-free reason an approved outbound send failed or was rejected by the "
            "provider; null when the send did not fail."
        ),
    )
    delivery: ApprovalDeliveryTruth | None = None


class ApprovalAbandonRequest(BaseModel):
    """Explicit accountable reason for dashboard-only stalled-action abandonment."""

    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def require_non_blank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason must not be blank")
        return value.strip()


class ApprovalSummary(BaseModel):
    """Compact approval item for the flat-list and history endpoints."""

    id: str
    butler: str
    tool_name: str
    status: str
    created_at: datetime
    expires_at: datetime | None = None
    why: str | None = None
    execution_result: dict[str, Any] | None = None
    blast_radius: Literal["none", "self", "contact", "external"] | None = None
    reversibility: Literal["reversible", "compensable", "irreversible"] | None = None
    origin: Literal["prepared"] | None = Field(
        default=None,
        description="Exact stored 'prepared' classification, or null for unknown origin.",
    )
    push_outcome: Literal["delivered", "deferred", "collapsed", "duplicate", "failed"] | None = (
        Field(
            default=None,
            description=(
                "Terminal outcome of the owner-facing approval push for this action, "
                "or null if no push was ever attempted."
            ),
        )
    )
    push_failed: bool = Field(
        default=False,
        description=(
            "True when this action is still pending AND the owner was never actually "
            "notified. Never fabricate calm (bu-mda0r)."
        ),
    )
    delivery: ApprovalDeliveryTruth | None = None


class UnroutableAttentionItem(BaseModel):
    """Replayable dashboard routing failure shown on the Command surface."""

    id: str
    question: str
    failure_reason: str
    created_at: datetime


class UnroutableRetryResult(BaseModel):
    """Durable result of re-enqueueing one unroutable dashboard message."""

    dead_letter_id: str
    replayed_request_id: str
    status: Literal["queued"] = "queued"


class ApprovalsPolicy(BaseModel):
    """Owner Attention Policy singleton — GET/PUT /api/approvals/policy."""

    quiet_start_hour: int | None = Field(default=None, ge=0, le=23)
    quiet_end_hour: int | None = Field(default=None, ge=0, le=23)
    timezone: str = "UTC"


class ApprovalsPolicyUpdate(ApprovalsPolicy):
    """Write-boundary validation for the stable Owner Attention Policy payload."""

    @model_validator(mode="after")
    def validate_owner_attention_policy(self) -> ApprovalsPolicyUpdate:
        """Reject partial windows and timezone values that runtime cannot honor."""
        if (self.quiet_start_hour is None) != (self.quiet_end_hour is None):
            raise ValueError("quiet_start_hour and quiet_end_hour must be supplied together")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a recognized IANA timezone") from exc
        return self


class DisplayedApprovalCall(BaseModel):
    """The call shown to the owner; never a source of actor authority."""

    model_config = ConfigDict(extra="forbid", strict=True)
    tool_name: str = Field(min_length=1)
    args_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ApprovalCallPreview(BaseModel):
    """Complete deterministic facts of a call safe for one-tap approval."""

    title: str
    facts: list[dict[str, str]]
    displayed_call: DisplayedApprovalCall


class ExternalProposalEntity(BaseModel):
    """One entity a stored external proposal names, as it stands now."""

    id: str
    name: str | None = None
    entity_type: str | None = None
    status: Literal["live", "missing", "merged", "deleted"]


class ExternalProposalReview(BaseModel):
    """Typed review of an external MCP fact proposal (REQ-dashboard-approvals-904).

    Returned in place of a generic ``call_preview``, which stays null so an older
    dashboard or a summary surface keeps approval disabled. ``note`` and
    ``evidence_url`` are outside-authored text read from
    ``relationship.external_fact_proposals``; the dashboard renders them as inert
    plain text. ``displayed_call`` is the exact call Approve must echo; it is null
    whenever approval is unavailable, and ``approve_unavailable_reason`` says why.
    """

    proposal_id: str | None = None
    client_label: str | None = None
    subject: ExternalProposalEntity | None = None
    predicate: str | None = None
    object: ExternalProposalEntity | None = None
    note: str | None = None
    evidence_url: str | None = None
    authority_statement: str
    unresolvable_entity: bool = False
    approve_unavailable_reason: str | None = None
    displayed_call: DisplayedApprovalCall | None = None


class EntityMergeReview(BaseModel):
    """Typed review context of a pending entity merge (REQ-dashboard-approvals-902).

    Returned in place of a generic ``call_preview``, which stays null so an older
    dashboard or a summary surface without merge review keeps approval disabled. The
    direction is fixed: ``source_entity_id`` is absorbed (tombstoned) into the surviving
    ``target_entity_id``, which keeps its own type. The dashboard loads the structural
    comparison for exactly this pair and echoes ``displayed_call`` (the stored tool name
    and argument digest, never rewritten) to approve.
    """

    source_entity_id: str
    target_entity_id: str
    displayed_call: DisplayedApprovalCall


class ApprovalApproveRequest(BaseModel):
    """Request body for POST /api/approvals/{id}/approve."""

    edits: dict[str, Any] | None = Field(default=None, description="Optional edits to tool args")
    displayed_call: DisplayedApprovalCall | None = None


class ApprovalDenyRequest(BaseModel):
    """Request body for POST /api/approvals/{id}/deny."""

    reason: str | None = Field(default=None, description="Reason for denial")


class ApprovalDeferRequest(BaseModel):
    """Request body for POST /api/approvals/{id}/defer."""

    hours: int = Field(..., ge=1, le=168, description="Hours to defer (1–168 inclusive)")


class ApprovalRule(BaseModel):
    """Approval rule representation for dashboard API.

    Maps to ApprovalRule from the approvals module with frontend-friendly
    field names and types.
    """

    id: str
    tool_name: str
    arg_constraints: dict[str, Any]
    description: str
    created_from: str | None = None
    created_at: datetime
    expires_at: datetime | None = None
    max_uses: int | None = None
    use_count: int = 0
    active: bool = True


class ApprovalGatedTool(BaseModel):
    """Configured approval gate and the active rules that narrow it.

    A configured gate remains present even when ``active_rules`` is empty.
    That empty state is the dashboard's truthful "always ask" baseline,
    rather than an absence that can be mistaken for an ungated tool.
    """

    butler: str
    tool_name: str
    risk_tier: Literal["low", "medium", "high", "critical"]
    expiry_hours: int
    active_rules: list[ApprovalRule] = Field(default_factory=list)


class RuleConstraintSuggestion(BaseModel):
    """Suggested constraints for creating a rule from an action."""

    action_id: str
    tool_name: str
    tool_args: dict[str, Any]
    suggested_constraints: dict[str, Any]


class ApprovalMetrics(BaseModel):
    """Aggregate metrics for the approvals dashboard.

    ``ApiResponse.meta`` carries availability per independently aggregated
    family: ``pending_actions_sources_degraded`` and
    ``approval_rules_sources_degraded``. A zero in either metric is truthful
    only when its matching metadata key is absent.
    """

    total_pending: int = 0
    total_approved_today: int = 0
    total_rejected_today: int = 0
    total_auto_approved_today: int = 0
    total_expired_today: int = 0
    avg_decision_latency_seconds: float | None = None
    auto_approval_rate: float = 0.0
    rejection_rate: float = 0.0
    failure_count_today: int = 0
    active_rules_count: int = 0
    callback_secret_configured: bool | None = Field(
        default=None,
        description=(
            "Whether APPROVAL_CALLBACK_SECRET resolves via the shared credential "
            "store. False means every approval push is structurally disabled "
            "(each attempt will resolve 'failed') until it is provisioned. Null "
            "when this could not be determined (e.g. no approvals pool available)."
        ),
    )
    delivery_due_count: int = 0
    delivery_retry_wait_count: int = 0
    delivery_expired_lease_count: int = 0
    delivery_ambiguous_count: int = 0
    delivery_stuck_count: int = 0
    delivery_oldest_due_age_seconds: float | None = None
    delivery_by_state: dict[str, int] = Field(default_factory=dict)
    delivery_by_reason: dict[str, int] = Field(default_factory=dict)
    delivery_sources_complete: bool = False
    owner_delivery_retractions_given_up: int = 0


class ApprovalActionApproveRequest(BaseModel):
    """Request body for approving an action."""

    create_rule: bool = Field(default=False, description="Create a standing rule from this action")
    displayed_call: DisplayedApprovalCall | None = None


class ApprovalActionRejectRequest(BaseModel):
    """Request body for rejecting an action."""

    reason: str | None = Field(default=None, description="Reason for rejection")


class ApprovalRuleCreateRequest(BaseModel):
    """Request body for creating a new approval rule."""

    butler: str
    tool_name: str
    arg_constraints: dict[str, Any]
    description: str
    expires_at: str | None = None
    max_uses: int | None = None


class ApprovalRuleFromActionRequest(BaseModel):
    """Request body for creating a rule from an action."""

    action_id: str
    constraint_overrides: dict[str, Any] | None = None


class StandingReplyTemplateDraftCreateRequest(BaseModel):
    """Owner request to save an inactive standing-reply template draft.

    ``extra="forbid"`` refuses any activation field (such as ``active``): a draft
    has no active state and this API can never create one.
    """

    model_config = ConfigDict(extra="forbid")

    butler: str
    tool_name: str
    templates: dict[str, str]
    recipient_entity_ids: list[UUID] = Field(min_length=1)
    description: str = Field(default="", max_length=500)
    idempotency_key: str = Field(min_length=1, max_length=200)


class StandingReplyTemplateDraftEditRequest(BaseModel):
    """Owner edit of a draft's content; ``expected_revision`` guards against races."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    templates: dict[str, str]
    recipient_entity_ids: list[UUID] = Field(min_length=1)
    description: str = Field(default="", max_length=500)


class StandingReplyTemplateDraftRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)


class StandingReplyTemplatePreviewRequest(BaseModel):
    """A hypothetical send call to test against a draft.  Nothing is sent or approved."""

    model_config = ConfigDict(extra="forbid")

    tool_name: str
    tool_args: dict[str, Any]


class StandingReplyTemplateDraft(BaseModel):
    """An inactive draft.  ``state`` is ``draft`` or ``revoked``; never active."""

    id: str
    butler: str
    tool_name: str
    templates: dict[str, str]
    recipient_entity_ids: list[str]
    description: str
    state: Literal["draft", "revoked"]
    revision: int
    created_at: datetime
    updated_at: datetime
    revoked_at: datetime | None = None


class StandingReplyTemplatePreview(BaseModel):
    """Preview-only match result.  ``authority`` is always ``none``."""

    draft_id: str
    revision: int
    matched: bool
    eligible: bool
    reasons: list[str]
    slots: dict[str, dict[str, str]]
    authority: Literal["none"]


class ExpireStaleActionsResponse(BaseModel):
    """Response from expiring stale actions."""

    expired_count: int
    expired_ids: list[str]


class AutonomySuggestionVelocity(BaseModel):
    """Approval velocity data for an autonomy suggestion."""

    avg_seconds: float | None = None
    sample_count: int = 0
    fast_approval: bool = False
    updated_at: datetime | None = None


class AutonomySuggestion(BaseModel):
    """Autonomy promotion/demotion suggestion for dashboard API.

    Represents a suggestion that a frequently-approved tool pattern should
    be promoted to a standing rule (promotion), or a failing auto-approved
    action pattern should be demoted (demotion).
    """

    id: str
    action_id: str | None = None
    suggestion_type: str  # "promotion" or "demotion"
    pattern_fingerprint: str
    fingerprint_version: int = 1
    tool_name: str
    representative_args: dict[str, Any]
    status: str  # "pending", "confirmed", "dismissed", "superseded"
    approval_count_at_creation: int = 0
    scope_description: str
    created_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    resulting_rule_id: str | None = None
    cooldown_until: datetime | None = None
    dismissal_reason: str | None = None
    velocity: AutonomySuggestionVelocity | None = None


class AutonomySuggestionDismissRequest(BaseModel):
    """Request body for dismissing an autonomy suggestion."""

    reason: str | None = Field(default=None, description="Optional reason for dismissal")
    cooldown_days: int = Field(default=30, ge=0, description="Days before suggestion can reappear")


class ApprovalStepUpOptionsRequest(BaseModel):
    """Only existing standing-rule consumers; future D13 consumers stay dark."""

    kind: Literal["create", "from_action", "approve_with_rule", "promotion"]
    parameters: dict[str, Any]
