/**
 * ApprovalsPage — /approvals and /approvals/:id
 *
 * One Trust Console (JARVIS audit move 9): the queue, the decision dossier,
 * and the standing-autonomy ledger live on one screen so trust is never an
 * orphaned URL.
 *
 * Three-column body:
 *   - Left rail: pending approval summaries, ranked by expiry urgency +
 *     blast radius (not arrival order) — rule-separated rows.
 *   - Center pane: dossier for the selected approval
 *     - title headline (sans 500, 22px)
 *     - why: serif paragraph (max-width 50ch)
 *     - evidence: mono lines (rule-separated)
 *     - proposed_action summary
 *     - primary Approve button, secondary Deny / Defer pill buttons
 *   - Right pane: Autonomy panel — always-visible ledger of standing
 *     autonomy rules (formerly the orphaned /approvals/rules CRUD page),
 *     with live use counts and inline revoke.
 *   - Policy section: Owner Attention Policy editor
 *   - Standing-reply drafts: author/edit/revoke/preview inactive reply
 *     templates; previews report authority none, no activation (bu-jv1moa.42)
 *   - History section: last 30 decided approvals — each row opens its
 *     (read-only) dossier via /approvals/:id.
 *   - Attention Ledger section: delivery-vs-suppression per source, with any
 *     suppressed-but-never-delivered source flagged loudly (bu-tdd4k.4).
 *   - Unroutable messages: typed routing failures with an idempotent Retry.
 *
 * Every approval has a URL (/approvals/:id) so a notification, a history
 * row, or a bookmark can land the owner directly on the decision.
 *
 * No Kanban columns. No charts. No cards.
 *
 * bu-5xiu9 — Phase 6: /approvals replacement
 * bu-86c4c.12 — One Trust Console: Autonomy panel, /approvals/:id, ranking
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";

import {
  getApprovalDetail,
  getApprovalsFlat,
  getApprovalsHistory,
  getApprovalsPolicy,
  abandonApproval,
  retryApproval,
  updateApprovalsPolicy,
} from "@/api/index.ts";
import type { DisplayedApprovalCall, OwnerDeliveryCard } from "@/api/types";
import { useDocumentVisible } from "@/hooks/use-document-visible";
import { useListTriage, type ListTriageVerb } from "@/hooks/use-list-triage";
import { ListTriageFooterHint } from "@/components/ui/list-triage-footer";
import { POLL_BUS_RECONCILE_MS } from "@/lib/poll-policy";
import type {
  ApprovalDeliveryTruth,
  ApprovalDetail,
  ApprovalSummary,
  ApprovalsPolicy,
} from "@/api/index.ts";
import {
  approvalRuleMetricSourcesDegraded,
  pendingApprovalMetricSourcesDegraded,
  useApprovalMetrics,
  useAutonomySuggestions,
  useConfirmAutonomySuggestion,
  useDismissAutonomySuggestion,
} from "@/hooks/use-approvals.ts";
import {
  useApprovalDecisionMutations,
  UNDO_WINDOW_MS,
  type DecisionVerb,
  type ViewedApproval,
} from "@/hooks/use-approval-decisions.ts";
import { AutonomySuggestionsBanner } from "@/components/approvals/autonomy-suggestions-banner.tsx";
import { RulePromotionBanner } from "@/components/approvals/rule-promotion-banner.tsx";
import { RulePromotionStatsTile } from "@/components/approvals/rule-promotion-stats.tsx";
import {
  useRulePromotions,
  useRulePromotionStats,
  useConfirmRulePromotion,
  useDismissRulePromotion,
  useSetRulePromotionRuleEnabled,
} from "@/hooks/use-rule-promotions.ts";
import { AutonomyPanel } from "@/components/approvals/autonomy-panel.tsx";
import { ApprovalTeachingDigest } from "@/components/approvals/approval-teaching-digest.tsx";
import {
  EXTERNAL_REVIEW_REASON_ID,
  ExternalProposalReviewPanel,
} from "@/components/approvals/external-proposal-review.tsx";
import {
  EntityMergeConfirmDialog,
  EntityMergeReviewPanel,
} from "@/components/approvals/entity-merge-review.tsx";
import { useEntityMergeComparison, validMergeReview } from "@/hooks/use-entity-merge-review";
import { AttentionLedgerPanel } from "@/components/approvals/attention-ledger-panel.tsx";
import { ReplyTemplateDraftsPanel } from "@/components/approvals/reply-template-drafts-panel.tsx";
import { UnroutableAttentionPanel } from "@/components/approvals/unroutable-attention-panel.tsx";
import { ApprovalsVerdictOpener } from "@/components/approvals/approvals-verdict-opener.tsx";
import { QueryBoundary, SourceDegradedNote } from "@/components/ui/query-boundary.tsx";
import { TONE_COLORS } from "@/components/ui/StateDot";
import { Time } from "@/components/ui/time";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const PENDING_PAGE_SIZE = 100;
type ApprovalLane = "waiting" | "stalled";

// Keyboard-triage decision timing (bu-86c4c.14 — Act loop / hot queue).
// Keyboard verbs (a/d/x) are the fast, blind-fire path — a slip of the key is
// cheap to make during rapid triage — so they route through a short
// delay-then-fire window with an undo toast rather than calling the mutation
// immediately. Mouse clicks on the dossier's own Approve/Deny/Defer buttons
// stay instant (bu-approvals-fast-deny's one-click design), since those are
// deliberate, already-read-the-dossier actions.
//
// The scheduling machinery itself (DecisionVerb, UNDO_WINDOW_MS, the
// module-scoped scheduled-decisions store, scheduleDecision/cancelDecision)
// now lives in useApprovalDecisionMutations (bu-qvnce.4) so DashboardPage's
// one-click attention-list rows share the IDENTICAL undo-window contract
// instead of firing irreversibly.
//
// Keyboard defer has no UI to pick an hour count -- match the dossier's own
// default (see Dossier's deferHours state below).
const KEYBOARD_DEFER_HOURS = 24;

// ---------------------------------------------------------------------------
// Query keys
// ---------------------------------------------------------------------------

const Q = {
  flat: (state: ApprovalLane, limit: number) => ["approvals", "flat", state, limit] as const,
  detail: (id: string) => ["approvals", "detail", id] as const,
  // An unlisted Stalled deep link needs an eligibility check that is wholly
  // independent from the ordinary dossier cache. Include the settled flat
  // response generation so a newly received rail result triggers a new
  // verification rather than reusing an older direct-link result.
  stalledRouteVerification: (id: string, flatDataUpdatedAt: number) =>
    ["approvals", "stalled-route-verification", id, flatDataUpdatedAt] as const,
  history: () => ["approvals", "history"] as const,
  policy: () => ["approvals", "policy"] as const,
};

const APPROVAL_LANE_PILL_BASE = [
  "inline-flex items-center justify-center rounded-[3px] border px-2.5 py-1",
  "font-mono text-[11px] leading-none transition-colors max-md:min-h-11 max-md:min-w-11",
  "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus",
].join(" ");

/** The envelope digest to echo: set only when the dossier rendered the card's terms. */
function renderedEnvelopeDigest(card: OwnerDeliveryCard | null | undefined): string | undefined {
  return card?.envelope?.length && card.envelope_digest ? card.envelope_digest : undefined;
}

function approvalLaneHref(lane: ApprovalLane, actionId?: string): string {
  const path = actionId ? `/approvals/${actionId}` : "/approvals";
  return lane === "stalled" ? `${path}?state=stalled` : path;
}

function invalidateRetryApprovalReads(qc: ReturnType<typeof useQueryClient>, actionId: string): void {
  // The flat prefix covers every active lane and page size, including both
  // waiting and stalled results. This only runs after the retry request has
  // completed successfully; retry never removes a server-authoritative row
  // optimistically.
  qc.invalidateQueries({ queryKey: ["approvals", "flat"] });
  qc.invalidateQueries({ queryKey: Q.history() });
  qc.invalidateQueries({ queryKey: Q.detail(actionId) });
  // An unlisted (including 101st+) Stalled dossier is authorized only by its
  // isolated verifier, never its ordinary detail cache. Invalidate every
  // generation for this id so a successful retry cannot leave an old
  // approved/null verifier payload exposing Retry until the flat rail settles.
  qc.invalidateQueries({ queryKey: ["approvals", "stalled-route-verification", actionId] });
  qc.invalidateQueries({ queryKey: ["approvals", "metrics"] });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function fmtTs(iso: string | null | undefined, preserveDateTime = false) {
  if (!iso) return "—";
  return <Time value={iso} mode="absolute" precision="minute" compact dateTime={preserveDateTime ? iso : undefined} />;
}

// "approved" ALWAYS means approved-but-not-yet-dispatched here (the backend
// only reaches "executed" once the tool call actually ran — see dispatched
// handling below). Rendering it green would claim a success that did not
// happen; it must read as a stalled, actionable amber state, never success
// green (JARVIS audit move 9 — "approved-but-never-dispatched renders amber,
// never success-green").
function statusColor(status: string): string {
  switch (status) {
    case "pending":
      return "text-[var(--amber-text)]";
    case "approved":
      return "text-[var(--amber-text)]";
    case "executed":
      return "";
    case "rejected":
      return "text-[var(--red-text)]";
    case "abandoned":
      return "text-muted-foreground";
    case "expired":
      return "text-muted-foreground";
    default:
      return "text-foreground";
  }
}

function statusStyle(status: string) {
  return status === "executed" ? { color: TONE_COLORS.green } : undefined;
}

// Human label for a status badge. "approved" reads as "stalled" — it is an
// approval that never dispatched, not a settled success state.
function statusLabel(status: string): string {
  return status === "approved" ? "stalled" : status;
}

// ---------------------------------------------------------------------------
// Queue ranking — expiry urgency + blast radius, not arrival order
//
// summary.expires_at previously drove nothing: an approval about to expire
// looked identical to one that just arrived. Rank the pending rail by a
// combination of (1) how soon it expires and (2) how consequential the tool
// call is, so the first screenful is what most needs the owner's attention.
// ---------------------------------------------------------------------------

const HOUR_MS = 3_600_000;

// Coarse blast-radius tiers by tool-name keyword. Outbound/irreversible
// actions (message a human, delete/revoke something) outrank internal data
// writes (assert/store a fact). Unclassified tools default to the middle
// tier rather than silently sorting last.
const HIGH_BLAST_RADIUS = /notify|send|message|email|telegram|delete|revoke/i;
const LOW_BLAST_RADIUS = /assert|store|write|update|create/i;

function blastRadius(summary: ApprovalSummary): number {
  const declaredRadius = {
    none: 0,
    self: 1,
    contact: 2,
    external: 3,
  } as const;
  if (summary.blast_radius) return declaredRadius[summary.blast_radius];
  if (HIGH_BLAST_RADIUS.test(summary.tool_name)) return 3;
  if (LOW_BLAST_RADIUS.test(summary.tool_name)) return 1;
  return 2;
}

function expiryUrgency(expiresAt: string | null | undefined): number {
  if (!expiresAt) return 0;
  const expiresDate = new Date(expiresAt);
  if (Number.isNaN(expiresDate.getTime())) return 0;
  const msLeft = expiresDate.getTime() - Date.now();
  if (msLeft <= 0) return -1; // stale sweep missed it; do not bury live decisions
  if (msLeft <= HOUR_MS) return 3;
  if (msLeft <= 6 * HOUR_MS) return 2;
  if (msLeft <= 24 * HOUR_MS) return 1;
  return 0;
}

function rankScore(summary: ApprovalSummary): number {
  // Expiry dominates the sort (it is time-bounded and irreversible once
  // missed); blast radius breaks ties among similarly-urgent items.
  return expiryUrgency(summary.expires_at) * 10 + blastRadius(summary);
}

/** Countdown chip text + whether it should render in warning color (<=1h). */
function expiryCountdown(
  expiresAt: string | null | undefined,
): { text: string; warn: boolean } | null {
  if (!expiresAt) return null;
  const expiresDate = new Date(expiresAt);
  if (Number.isNaN(expiresDate.getTime())) return null;
  const msLeft = expiresDate.getTime() - Date.now();
  const warn = msLeft <= HOUR_MS;
  if (msLeft <= 0) return { text: "expired", warn: true };
  const mins = Math.round(msLeft / 60_000);
  if (mins < 60) return { text: `expires in ${mins}m`, warn };
  const hours = Math.round(msLeft / HOUR_MS);
  if (hours < 24) return { text: `expires in ${hours}h`, warn };
  const days = Math.round(msLeft / (24 * HOUR_MS));
  return { text: `expires in ${days}d`, warn };
}

// ---------------------------------------------------------------------------
// Predicate digest
//
// Many approvals are a single subject-predicate-object assertion (e.g.
// relationship_assert_fact: tool_args {subject, predicate, object}, where
// subject/object are entity UUIDs resolved in referenced_entities). When the
// action has that shape, we can render a one-line, human-readable summary —
// "Tze How Lee knows Yustynn Panicker" — instead of making the reviewer parse
// UUIDs out of the evidence block. Returns null for any non-predicate action.
// ---------------------------------------------------------------------------

// Subject/object UUIDs live under different keys depending on the tool
// (relationship_assert_fact uses subject/object; memory_store_fact edge-facts
// use entity_id/object_entity_id). Probe both conventions, first match wins.
const PREDICATE_SUBJECT_KEYS = ["subject", "entity_id", "subject_entity_id"];
const PREDICATE_OBJECT_KEYS = ["object", "object_entity_id"];

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function pickStr(
  args: Record<string, unknown>,
  keys: string[],
): string | undefined {
  for (const k of keys) {
    const v = args[k];
    if (typeof v === "string" && v) return v;
  }
  return undefined;
}

function humanizePredicate(p: string): string {
  return p.replace(/[_-]/g, " ").trim();
}

interface PredicateDigest {
  subject: string;
  predicate: string;
  object: string;
}

/**
 * The exact call Approve may submit for this dossier, or null when approval is
 * unavailable. An external MCP proposal approves only from its typed review,
 * never from a generic preview (REQ-dashboard-approvals-904).
 */
function approvableCall(detail: ApprovalDetail): DisplayedApprovalCall | null {
  if (detail.external_proposal_review) return detail.external_proposal_review.displayed_call ?? null;
  return detail.call_preview?.displayed_call ?? null;
}

function predicateDigest(detail: ApprovalDetail): PredicateDigest | null {
  const args = detail.proposed_action?.tool_args ?? {};
  const predicate = args.predicate;
  if (typeof predicate !== "string" || !predicate) return null;

  const byId = new Map(
    (detail.referenced_entities ?? []).map(
      (e) => [e.id.toLowerCase(), e.name] as const,
    ),
  );

  const subjectId = pickStr(args, PREDICATE_SUBJECT_KEYS);
  const subjectName = subjectId ? byId.get(subjectId.toLowerCase()) : undefined;
  if (!subjectName) return null;

  // Object is usually another entity; fall back to a literal value (object_kind
  // != "entity") when it is not a bare UUID we'd otherwise show raw.
  const objectId = pickStr(args, PREDICATE_OBJECT_KEYS);
  let objectName = objectId ? byId.get(objectId.toLowerCase()) : undefined;
  if (!objectName) {
    const rawObject = args.object;
    if (
      typeof rawObject === "string" &&
      rawObject &&
      !UUID_RE.test(rawObject)
    ) {
      objectName = rawObject;
    }
  }
  if (!objectName) return null;

  return {
    subject: subjectName,
    predicate: humanizePredicate(predicate),
    object: objectName,
  };
}

// ---------------------------------------------------------------------------
// Rail item
// ---------------------------------------------------------------------------

// Present-tense verb label for a scheduled (undo-window) decision.
function pendingVerbLabel(verb: DecisionVerb): string {
  switch (verb) {
    case "approve":
      return "Approving…";
    case "deny":
      return "Denying…";
    case "defer":
      return "Deferring…";
  }
}

function deliverySummary(delivery: ApprovalDeliveryTruth): string {
  if (delivery.source === "unknown") return "Legacy delivery evidence unavailable";
  if (delivery.source === "legacy") {
    return delivery.legacy_outcome
      ? `Legacy push evidence: ${delivery.legacy_outcome}`
      : "Legacy delivery evidence unavailable";
  }
  if (delivery.ambiguous) return "Delivery uncertain; automatic resend is blocked";
  if (delivery.stuck) return `Delivery ${delivery.state ?? "work"} needs attention`;
  switch (delivery.state) {
    case "delivered":
      return "Notification handoff confirmed";
    case "ready":
      return "Notification waiting for its eligible time";
    case "retry_wait":
      return "Notification retry scheduled";
    case "claimed":
    case "handoff_started":
      return "Notification handoff in progress";
    case "collapsed":
      return "Direct notification folded into the shared digest";
    case "cancelled":
      return "Notification recovery cancelled";
    case "superseded":
      return "Notification generation superseded";
    default:
      return "Durable delivery evidence recorded";
  }
}

function DeliveryTruth({ delivery }: { delivery: ApprovalDeliveryTruth }) {
  const attention = delivery.ambiguous || delivery.stuck;
  return (
    <section
      data-testid="approval-delivery-truth"
      aria-labelledby="approval-delivery-truth-heading"
      role={attention ? "alert" : undefined}
      className={[
        "border-t border-border pt-4",
        attention ? "text-[var(--red-text)]" : "text-muted-foreground",
      ].join(" ")}
    >
      <h3
        id="approval-delivery-truth-heading"
        className="text-[10px] font-mono uppercase tracking-widest mb-2"
      >
        Delivery evidence
      </h3>
      <p className="text-sm text-foreground">{deliverySummary(delivery)}</p>
      {delivery.source === "durable" && (
        <dl className="mt-2 grid grid-cols-1 gap-1 text-[11px] font-mono sm:grid-cols-2">
          <div>
            <dt className="inline">Generation </dt>
            <dd className="inline">
              {delivery.generation ?? "unknown"} · {delivery.mode ?? "unknown"}
            </dd>
          </div>
          <div>
            <dt className="inline">Attempts </dt>
            <dd className="inline">{delivery.attempt_count}</dd>
          </div>
          {delivery.next_eligible_at && (
            <div>
              <dt className="inline">Next eligible </dt>
              <dd className="inline">{fmtTs(delivery.next_eligible_at, true)}</dd>
            </div>
          )}
          {delivery.last_reason_code && (
            <div>
              <dt className="inline">Reason </dt>
              <dd className="inline">{delivery.last_reason_code.replace(/_/g, " ")}</dd>
            </div>
          )}
          {delivery.cohort && (
            <div>
              <dt className="inline">Shared digest </dt>
              <dd className="inline">
                {delivery.cohort.eligible ? "eligible" : "not eligible"} ·{" "}
                {delivery.cohort.state ?? "unavailable"}
              </dd>
            </div>
          )}
        </dl>
      )}
    </section>
  );
}

function ApprovalOrigin({ origin }: { origin?: "prepared" | null }) {
  const label = origin === "prepared" ? "Prepared" : "Origin unknown";
  return (
    <span
      aria-label={`Approval origin: ${label}`}
      className="font-mono text-[10px] uppercase tracking-wide text-muted-foreground"
    >
      {label}
    </span>
  );
}

function RailItem({
  summary,
  selected,
  onSelect,
  pendingVerb,
  onUndo,
}: {
  summary: ApprovalSummary;
  selected: boolean;
  onSelect: (id: string) => void;
  /**
   * Set while a keyboard-triage decision (a/d/x) is scheduled but not yet
   * fired -- the row renders dimmed with a present-tense verb + inline undo
   * instead of its normal status/countdown, and clicking it undoes the
   * decision instead of selecting it (bu-86c4c.14 -- per-item pending state).
   */
  pendingVerb?: DecisionVerb | null;
  onUndo?: (id: string) => void;
}) {
  const countdown = expiryCountdown(summary.expires_at);
  const isPending = !!pendingVerb;
  // Owner was never actually notified about this pending decision -- a
  // genuine finding (not infra-unreachable), so it renders red like the
  // attention ledger's flagged-source banner, never as an ordinary amber
  // pending row (bu-mda0r, bu-p5sg6).
  const pushFailed = summary.push_failed === true;
  const handleClick = useCallback(() => {
    if (isPending) {
      onUndo?.(summary.id);
      return;
    }
    onSelect(summary.id);
  }, [isPending, onSelect, onUndo, summary.id]);
  return (
    <button
      onClick={handleClick}
      data-testid="rail-item"
      data-approval-id={summary.id}
      data-pending-verb={pendingVerb ?? undefined}
      data-push-failed={pushFailed || undefined}
      aria-label={isPending ? `${pendingVerbLabel(pendingVerb!)} Undo` : undefined}
      className={[
        "w-full text-left px-3 py-3 border-b border-border last:border-b-0",
        "transition-colors focus-visible:outline focus-visible:outline-2",
        "focus-visible:outline-offset-[-2px] focus-visible:outline-focus",
        pushFailed && !isPending ? "border-l-2 border-l-[var(--red)] bg-[var(--red)]/[0.04]" : "",
        isPending
          ? "opacity-50 hover:opacity-70"
          : selected
            ? "bg-foreground/5"
            : "hover:bg-foreground/[0.03]",
      ].join(" ")}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-xs text-muted-foreground truncate">
          {summary.butler}
        </span>
        <span
          className={`font-mono text-[10px] uppercase tracking-wider ${statusColor(summary.status)}`}
          style={statusStyle(summary.status)}
        >
          {statusLabel(summary.status)}
        </span>
      </div>
      <div className="mt-0.5 text-sm font-medium truncate">
        {summary.tool_name.replace(/_/g, " ")}
      </div>
      <div className="mt-0.5">
        <ApprovalOrigin origin={summary.origin} />
      </div>
      {pushFailed && (
        <div
          data-testid="rail-item-push-failed"
          className="mt-0.5 flex items-center gap-1 text-[10px] font-mono uppercase tracking-wide text-[var(--red-text)]"
        >
          <span
            className="inline-block h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--red)]"
            aria-hidden="true"
          />
          Legacy push failed
        </div>
      )}
      {summary.why && (
        <div className="mt-0.5 text-xs text-muted-foreground line-clamp-1 italic">
          {summary.why}
        </div>
      )}
      {summary.delivery && (summary.delivery.ambiguous || summary.delivery.stuck) && (
        <div className="mt-1 text-[10px] font-mono text-[var(--red-text)]">
          {deliverySummary(summary.delivery)}
        </div>
      )}
      {isPending ? (
        <div className="mt-1 flex items-center gap-2 text-[10px] font-mono uppercase tracking-wide">
          <span>{pendingVerbLabel(pendingVerb!)}</span>
          <span className="underline underline-offset-2">Undo</span>
        </div>
      ) : (
        <div className="mt-1 flex items-center gap-2 text-[10px] font-mono text-muted-foreground">
          <span>{fmtTs(summary.created_at)}</span>
          {countdown && (
            <span
              className={
                countdown.warn
                  ? "text-[var(--red-text)] font-medium"
                  : "text-muted-foreground"
              }
            >
              · {countdown.text}
            </span>
          )}
        </div>
      )}
    </button>
  );
}

// ---------------------------------------------------------------------------
// Dossier pane
// ---------------------------------------------------------------------------

function Dossier({
  actionId,
  verifiedDetail,
  reviewSource,
  allowAbandon,
  allowPendingDecisionControls,
  onApprove,
  onCallShown,
  onDeny,
  onDefer,
  approvePending,
  denyPending,
  deferPending,
  pendingVerb,
  onCancelPending,
  phoneFirst,
  focusHeadingOnLoad,
  onHeadingFocused,
  mergeConfirmOpen = false,
  onMergeConfirmOpenChange = () => {},
}: {
  actionId: string;
  /** Deep link: below the md band the dossier leads the stacked workspace, above the rail. */
  phoneFirst: boolean;
  /** Deep link entry: move focus to the dossier heading once the detail has rendered. */
  focusHeadingOnLoad: boolean;
  onHeadingFocused: () => void;
  /**
   * A freshly verified unlisted Stalled deep link. It must take precedence
   * over the ordinary dossier cache so stale prefetch data cannot expose an
   * action after the verifier has established the current eligibility.
   */
  verifiedDetail?: ApprovalDetail;
  reviewSource?: string;
  /** Stalled is a Retry-only lane; waiting/history keeps the existing abandon flow. */
  allowAbandon: boolean;
  /** A Stalled flat row must never reopen ordinary pending decision controls. */
  allowPendingDecisionControls: boolean;
  onApprove: (
    displayedCall: DisplayedApprovalCall,
    ownerDelivery: OwnerDeliveryCard | null | undefined,
    externalProposal: boolean,
    /** A parked entity merge: never offered as a standing rule afterwards. */
    entityMerge?: boolean,
    /** False for an always_per_event tool: no standing rule, so no "always allow". */
    ruleEligible?: boolean,
    /** The envelope digest of terms this dossier rendered; none when it rendered none. */
    shownEnvelope?: string,
  ) => void;
  onCallShown: (view: ViewedApproval | null) => void;
  onDeny: (reason?: string, ownerDelivery?: OwnerDeliveryCard | null) => void;
  onDefer: (hours: number) => void;
  approvePending: boolean;
  denyPending: boolean;
  deferPending: boolean;
  /**
   * Set when a keyboard-triage decision for this exact approval is scheduled
   * but not yet fired -- the decision cluster is replaced by a single undo
   * affordance so a stale bookmark/back-navigation can't fire a second,
   * conflicting decision on top of the one already counting down
   * (bu-86c4c.14).
   */
  pendingVerb?: DecisionVerb | null;
  onCancelPending?: () => void;
  /**
   * The final merge confirmation for this dossier's parked entity merge. Owned
   * by the page so the keyboard `a` verb opens the same confirmation as the
   * Approve button (REQ-dashboard-approvals-902).
   */
  mergeConfirmOpen?: boolean;
  onMergeConfirmOpenChange?: (open: boolean) => void;
}) {
  const [deferHours, setDeferHours] = useState("24");
  const [showDefer, setShowDefer] = useState(false);
  const [denyReason, setDenyReason] = useState("");

  // This GET mints card tokens and records a delivery, so it waits until the
  // owner can see the tab, however this row came to be selected (bu-dhloi1.95).
  const documentVisible = useDocumentVisible();
  const { data, isLoading, isFetching, error } = useQuery({
    queryKey: reviewSource === undefined ? Q.detail(actionId) : [...Q.detail(actionId), "review-source", reviewSource],
    queryFn: () => reviewSource === undefined ? getApprovalDetail(actionId) : getApprovalDetail(actionId, reviewSource),
    enabled: !!actionId && !verifiedDetail && documentVisible,
    refetchOnMount: reviewSource !== undefined ? "always" : true,
    retry: reviewSource !== undefined ? false : undefined,
  });

  const shownDetail = verifiedDetail ?? data?.data;
  const dossierLoading = !verifiedDetail &&
    (isLoading || (!documentVisible && !data) || (reviewSource !== undefined && isFetching));
  const dossierUnavailable = (!verifiedDetail && !!error) || !shownDetail;
  const canApproveShownCall = !dossierLoading && !dossierUnavailable &&
    shownDetail?.id === actionId && shownDetail.status === "pending" && allowPendingDecisionControls;
  // A parked entity merge is approvable only once the comparison of exactly its
  // stored pair has rendered here; a loading, failed or refetching read never is.
  const mergeReview = shownDetail?.id === actionId && shownDetail.status === "pending"
    ? validMergeReview(shownDetail.entity_merge_review)
    : null;
  const mergeComparison = useEntityMergeComparison(actionId, mergeReview);
  const mergeReady = !!mergeReview && mergeComparison.isSuccess && !mergeComparison.isFetching;
  const shownApprovableCall = !shownDetail
    ? null
    : mergeReview
      ? (mergeReady ? mergeReview.displayed_call : null)
      : approvableCall(shownDetail);
  useLayoutEffect(() => {
    // Query data can survive a hidden loading/error pane. Only hand the
    // keyboard a call whose safe preview is actually rendered in this pane,
    // clearing it before a newly hidden pane can receive another keypress.
    onCallShown(canApproveShownCall && shownDetail && shownApprovableCall
      ? {
          id: actionId,
          displayed_call: { ...shownApprovableCall },
          owner_delivery: shownDetail.owner_delivery,
          shown_envelope: renderedEnvelopeDigest(shownDetail.owner_delivery),
          external_proposal: !!shownDetail.external_proposal_review,
          entity_merge: !!mergeReview,
          rule_eligible: shownDetail.rule_eligible,
        }
      : null);
    return () => onCallShown(null);
  }, [actionId, shownDetail, canApproveShownCall, shownApprovableCall, mergeReview, onCallShown]);
  useEffect(() => {
    // Losing eligibility (refetch, error, decided) closes a pending confirmation.
    if (mergeConfirmOpen && !(mergeReady && canApproveShownCall)) onMergeConfirmOpenChange(false);
  }, [mergeConfirmOpen, mergeReady, canApproveShownCall, onMergeConfirmOpenChange]);

  function handleDefer() {
    const h = parseInt(deferHours, 10);
    if (isNaN(h) || h < 1 || h > 168) {
      toast.error("Hours must be 1–168");
      return;
    }
    onDefer(h);
  }

  const paneOrder = phoneFirst ? " max-md:-order-1" : "";

  if (dossierLoading) {
    return (
      <div
        className={`flex-1 flex items-center justify-center text-muted-foreground text-sm font-mono${paneOrder}`}
        data-testid="approval-dossier-pane"
      >
        loading…
      </div>
    );
  }

  const detail = verifiedDetail ?? data?.data;
  if ((!verifiedDetail && error) || !detail) {
    return (
      <div
        className={`flex-1 flex items-center justify-center text-muted-foreground text-sm font-mono${paneOrder}`}
        data-testid="approval-dossier-pane"
      >
        failed to load dossier
      </div>
    );
  }

  const isPending = detail.status === "pending";
  const showPendingDecisionControls = isPending && allowPendingDecisionControls;
  const canRetryDispatch =
    detail.status === "approved" && detail.execution_result === null;
  // A keyboard-triage decision for THIS exact approval is scheduled but not
  // yet fired (bu-86c4c.14). Guards against a stale bookmark/back-navigation
  // firing a second, conflicting decision on top of the one already counting
  // down -- the decision cluster below is replaced by a single undo bar.
  const isScheduled = !!pendingVerb;
  const digest = predicateDigest(detail);
  const externalReview = detail.external_proposal_review ?? null;
  const approvable = shownApprovableCall;
  const approveUnavailableReason =
    isPending && externalReview && !approvable ? externalReview.approve_unavailable_reason : null;
  const refEntities = detail.referenced_entities ?? [];
  const expiryChip = expiryCountdown(detail.expires_at);

  return (
    <div
      className={`flex-1 min-w-0 min-h-[20rem] md:min-h-0 overflow-y-auto p-6 relative${paneOrder}`}
      data-testid="approval-dossier-pane"
    >
      {externalReview ? (
        <ExternalProposalReviewPanel review={externalReview} pending={isPending} />
      ) : mergeReview ? (
        <>
          <EntityMergeReviewPanel comparison={mergeComparison} />
          <EntityMergeConfirmDialog
            open={mergeConfirmOpen && mergeReady}
            diff={mergeComparison.data}
            submitting={approvePending}
            onOpenChange={onMergeConfirmOpenChange}
            onConfirm={() => {
              if (approvePending || !mergeReady || detail.id !== actionId) return;
              // Closing first means a second activation has nothing to click.
              onMergeConfirmOpenChange(false);
              onApprove({ ...mergeReview.displayed_call }, detail.owner_delivery, false, true);
            }}
          />
        </>
      ) : <section aria-label="Stored call preview" className="mb-6 whitespace-pre-wrap break-words">
        {detail.call_preview ? <>
          <h3 className="font-medium">{detail.call_preview.title}</h3>
          {detail.call_preview.facts.map((fact, index) => <div key={index}>
            <strong>{fact.label}</strong><p>{fact.value}</p>
          </div>)}
        </> : <p>Open only: an exact safe preview is unavailable. Approval is disabled.</p>}
      </section>}
      {detail.goal ? (
        <section
          aria-labelledby="approval-goal-lineage-title"
          className="mb-6"
          data-testid="approval-goal-lineage"
        >
          <h3 id="approval-goal-lineage-title" className="font-medium">
            Parked by a goal
          </h3>
          <dl className="mt-1 grid grid-cols-1 gap-x-6 gap-y-1 text-sm sm:grid-cols-[max-content_1fr]">
            {detail.goal.facts.map((fact) => (
              <div key={fact.label} className="contents">
                <dt className="text-muted-foreground">{fact.label}</dt>
                <dd className="whitespace-pre-wrap break-words">{fact.value}</dd>
              </div>
            ))}
          </dl>
        </section>
      ) : null}
      {/* Floating decision cluster — a zero-height sticky overlay so it floats
          over the top-right corner without reserving flow space (the body is
          not pushed down). Stays pinned on scroll; the wrapper is click-through
          (pointer-events-none) so content beneath stays interactive. */}
      {showPendingDecisionControls && (
        <div className="sticky top-0 z-20 h-0 pointer-events-none">
          <div className="absolute right-0 top-0 flex flex-col items-end gap-2">
            {isScheduled ? (
              /* A keyboard-triage decision is already counting down for this
                 approval -- offer only Undo, not a second competing decision. */
              <div className="pointer-events-auto flex items-center gap-3 rounded-lg border border-border bg-background/85 backdrop-blur-sm px-3 py-2 shadow-sm">
                <span className="font-mono text-xs uppercase tracking-wide text-muted-foreground">
                  {pendingVerbLabel(pendingVerb!)}
                </span>
                <button
                  onClick={onCancelPending}
                  className="py-1 px-3 rounded text-sm border border-border hover:border-foreground/40 transition-colors max-md:min-h-11 max-md:min-w-11"
                >
                  Undo
                </button>
              </div>
            ) : (
              <>
                <div className="pointer-events-auto flex items-center gap-2 rounded-lg border border-border bg-background/85 backdrop-blur-sm px-2 py-2 shadow-sm">
                  <button
                    onClick={() => {
                      if (detail.id !== actionId || !approvable) return;
                      if (mergeReview) onMergeConfirmOpenChange(true);
                      else
                        onApprove(
                          { ...approvable },
                          detail.owner_delivery,
                          !!externalReview,
                          false,
                          detail.rule_eligible,
                          renderedEnvelopeDigest(detail.owner_delivery),
                        );
                    }}
                    disabled={approvePending || detail.id !== actionId || !approvable}
                    aria-describedby={approveUnavailableReason ? EXTERNAL_REVIEW_REASON_ID : undefined}
                    className={[
                      "py-1.5 px-4 rounded font-medium text-sm max-md:min-h-11 max-md:min-w-11",
                      "bg-foreground text-background",
                      "hover:opacity-90 disabled:opacity-50 transition-opacity",
                    ].join(" ")}
                  >
                    {approvePending ? "Approving…" : mergeReview ? "Approve merge…" : "Approve"}
                  </button>
                  <button
                    onClick={() => onDeny(denyReason.trim() || undefined, detail.owner_delivery)}
                    disabled={denyPending}
                    className={[
                      "py-1.5 px-3 rounded text-sm border transition-colors max-md:min-h-11 max-md:min-w-11",
                      "border-border text-foreground",
                      "hover:border-destructive/60 hover:text-destructive",
                      "disabled:opacity-50",
                    ].join(" ")}
                  >
                    {denyPending ? "Denying…" : "Deny"}
                  </button>
                  <button
                    onClick={() => setShowDefer(!showDefer)}
                    className={[
                      "py-1.5 px-3 rounded text-sm border transition-colors max-md:min-h-11 max-md:min-w-11",
                      "border-border text-foreground hover:border-foreground/40",
                      showDefer ? "border-foreground/40 bg-foreground/5" : "",
                    ].join(" ")}
                  >
                    Defer
                  </button>
                </div>

                {/* Optional deny reason — always available, never gates the click.
                  Leave it blank for a one-tap deny, or jot a note that rides along
                  with the Deny button. Approve/Defer ignore it. */}
                <input
                  value={denyReason}
                  onChange={(e) => setDenyReason(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !denyPending) {
                      onDeny(denyReason.trim() || undefined, detail.owner_delivery);
                    }
                  }}
                  placeholder="Deny reason (optional)"
                  className={[
                    "pointer-events-auto w-72 max-w-[80vw] px-2 py-1 text-xs rounded",
                    "border border-border bg-background/85 backdrop-blur-sm shadow-sm",
                    "focus:outline-none focus:ring-focus focus:border-destructive/50",
                  ].join(" ")}
                />
              </>
            )}

            {/* Digest + referenced entities — pinned under the buttons so the
              "who/what" of the decision stays visible without scrolling. */}
            {(digest || refEntities.length > 0) && (
              <div className="pointer-events-auto w-80 max-w-[80vw] max-h-[50vh] overflow-y-auto space-y-2 p-3 rounded-lg border border-border bg-background/95 backdrop-blur-sm shadow-sm">
                {digest && (
                  <div className="text-sm leading-snug break-words">
                    <span className="text-muted-foreground">Approve: </span>
                    <span className="font-medium text-foreground">
                      {digest.subject}
                    </span>{" "}
                    <span className="italic text-muted-foreground">
                      {digest.predicate}
                    </span>{" "}
                    <span className="font-medium text-foreground">
                      {digest.object}
                    </span>
                  </div>
                )}
                {refEntities.length > 0 && (
                  <div className={digest ? "border-t border-border pt-2" : ""}>
                    <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-1">
                      Referenced Entities
                    </div>
                    {refEntities.map((ent) => (
                      <div
                        key={ent.id}
                        className="flex items-baseline gap-2 py-0.5 min-w-0"
                      >
                        <span className="text-sm text-foreground font-medium truncate">
                          {ent.name}
                        </span>
                        <span className="text-[10px] font-mono text-muted-foreground truncate shrink-0">
                          {[ent.entity_type, ...(ent.roles ?? [])]
                            .filter(Boolean)
                            .join(" · ")}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            {/* Defer expansion — drops down under the cluster */}
            {!isScheduled && showDefer && (
              <div className="pointer-events-auto w-72 space-y-2 p-3 rounded-lg border border-border bg-background shadow-md">
                <label htmlFor="approvals-defer-hours" className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
                  Hours to defer (1–168)
                </label>
                <input
                  id="approvals-defer-hours"
                  type="number"
                  min={1}
                  max={168}
                  value={deferHours}
                  onChange={(e) => setDeferHours(e.target.value)}
                  className={[
                    "w-full px-2 py-1.5 text-sm border border-border rounded",
                    "bg-background focus:outline-none focus:ring-focus focus:border-focus",
                  ].join(" ")}
                />
                <button
                  onClick={handleDefer}
                  disabled={deferPending}
                  className="w-full py-1.5 px-3 rounded text-sm border border-border hover:border-foreground/40 transition-colors"
                >
                  {deferPending ? "Deferring…" : "Confirm Defer"}
                </button>
              </div>
            )}
          </div>
        </div>
      )}

      {/* Body — wrapped so the floating overlay above does not participate in
          this column's vertical rhythm (no phantom gap above the title). */}
      <div className="space-y-6">
        {/* Title — right padding (when pending) keeps the headline clear of the
          floating decision cluster that overlays the top-right corner. */}
        <div className={showPendingDecisionControls ? "pr-56" : undefined}>
          <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-1">
            {detail.butler} · {fmtTs(detail.created_at)}
            {detail.session_id && (
              <>
                {" · "}
                <Link
                  to={`/sessions/${encodeURIComponent(detail.session_id)}`}
                  className="hover:text-foreground hover:underline normal-case tracking-normal"
                >
                  originating session
                </Link>
              </>
            )}
            {expiryChip && (
              <span
                className={
                  expiryChip.warn
                    ? "ml-2 text-[var(--red-text)] font-medium"
                    : "ml-2"
                }
              >
                {expiryChip.text}
              </span>
            )}
          </div>
          <h2
            ref={(node) => {
              if (node && focusHeadingOnLoad) {
                node.focus();
                onHeadingFocused();
              }
            }}
            tabIndex={-1}
            className="text-[22px] font-medium leading-tight outline-none focus-visible:ring-[3px] focus-visible:ring-focus"
          >
            {detail.title}
          </h2>
          <span
            className={`text-xs font-mono uppercase tracking-wide ${statusColor(detail.status)}`}
            style={statusStyle(detail.status)}
          >
            {statusLabel(detail.status)}
          </span>
          <div className="mt-1">
            <ApprovalOrigin origin={detail.origin} />
          </div>
          {detail.push_failed && (
            <div
              role="alert"
              data-testid="dossier-push-failed"
              className="mt-2 flex items-center gap-2 rounded-sm border border-[var(--red)]/40 bg-[var(--red)]/10 px-3 py-2 text-xs text-[var(--red-text)]"
            >
              <span
                className="inline-block h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--red)]"
                aria-hidden="true"
              />
              <span className="font-medium">
                Legacy approval push reported {detail.push_outcome ?? "failed"}. Durable
                attempt evidence is unavailable.
              </span>
            </div>
          )}
        </div>

        {detail.delivery && <DeliveryTruth delivery={detail.delivery} />}

        {(detail.decided_by || detail.decided_at) && (
          <section
            data-testid="approval-decision-provenance"
            aria-labelledby="approval-decision-provenance-heading"
            className="border-t border-border pt-4"
          >
            <h3
              id="approval-decision-provenance-heading"
              className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2"
            >
              Decision provenance
            </h3>
            <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-3">
              {detail.decided_by && (
                <div>
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Decided by
                  </dt>
                  <dd className="mt-0.5 text-sm text-foreground">{detail.decided_by}</dd>
                </div>
              )}
              {detail.decided_at && (
                <div>
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Decided at
                  </dt>
                  <dd className="mt-0.5 text-sm text-foreground">
                    {fmtTs(detail.decided_at, true)}
                  </dd>
                </div>
              )}
            </dl>
          </section>
        )}

        {(detail.denial_reason ||
          detail.execution_result ||
          detail.execution_failure ||
          canRetryDispatch) && (
          <section
            data-testid="approval-decision-outcome"
            aria-labelledby="approval-decision-outcome-heading"
            className="border-t border-border pt-4"
          >
            <h3
              id="approval-decision-outcome-heading"
              className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2"
            >
              Decision outcome
            </h3>
            <dl className="space-y-3">
              {detail.denial_reason && (
                <div>
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Denial reason
                  </dt>
                  <dd className="mt-0.5 text-sm text-foreground">{detail.denial_reason}</dd>
                </div>
              )}
              {detail.execution_failure && (
                <div data-testid="approval-execution-failure">
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Send failed
                  </dt>
                  <dd className="mt-0.5 text-sm text-destructive">
                    {detail.execution_failure.label}
                    {detail.execution_failure.terminal
                      ? ". It was not delivered; send it again deliberately if you still want it."
                      : ". You can retry the send."}
                  </dd>
                </div>
              )}
              {detail.execution_result && (
                <div>
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Execution outcome
                  </dt>
                  <dd>
                    <pre className="mt-1 text-[11px] bg-muted/30 rounded px-3 py-2 overflow-x-auto whitespace-pre-wrap">
                      {JSON.stringify(detail.execution_result, null, 2)}
                    </pre>
                  </dd>
                </div>
              )}
              {canRetryDispatch && (
                <div>
                  <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                    Execution outcome
                  </dt>
                  <dd className="mt-1 flex flex-wrap items-center gap-3 text-sm text-foreground">
                    <span>Approved, awaiting dispatch.</span>
                    <RetryDispatchButton actionId={detail.id} />
                    {allowAbandon && <AbandonAction actionId={detail.id} />}
                  </dd>
                </div>
              )}
            </dl>
          </section>
        )}

        {/* Timer-wait terms this approval is bound to: server-built text, rendered as given. */}
        {detail.owner_delivery?.envelope?.length ? (
          <section
            data-testid="dossier-timer-envelope"
            className="border-t border-border pt-4"
          >
            <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2">
              Follow-up this approval allows
            </div>
            <ul className="text-sm text-foreground space-y-1">
              {detail.owner_delivery.envelope.map((line, index) => (
                <li key={`${index}:${line}`}>{line}</li>
              ))}
            </ul>
          </section>
        ) : null}

        {/* Why — serif paragraph, max-width 50ch */}
        <div className="border-t border-border pt-4">
          <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2">
            Why
          </div>
          {detail.why ? (
            <p
              className="text-base leading-relaxed text-foreground"
              style={{
                fontFamily: "Georgia, 'Times New Roman', serif",
                maxWidth: "50ch",
              }}
            >
              {detail.why}
            </p>
          ) : (
            <p
              className="text-sm text-muted-foreground italic"
              style={{
                fontFamily: "Georgia, 'Times New Roman', serif",
                maxWidth: "50ch",
              }}
            >
              No rationale provided.
            </p>
          )}
        </div>

        <section
          data-testid="approval-dossier-risk"
          aria-labelledby="approval-decision-impact-heading"
          className="border-t border-border pt-4"
        >
          <h3
            id="approval-decision-impact-heading"
            className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2"
          >
            Decision impact
          </h3>
          <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-3">
            <div>
              <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                Blast radius
              </dt>
              <dd className="mt-0.5 text-sm text-foreground">
                {detail.blast_radius ?? "Not classified"}
              </dd>
            </div>
            <div>
              <dt className="text-[10px] font-mono uppercase tracking-wider text-muted-foreground">
                Reversibility
              </dt>
              <dd className="mt-0.5 text-sm text-foreground">
                {detail.reversibility ?? "Not classified"}
              </dd>
            </div>
          </dl>
        </section>

        {/* Referenced entities — resolve UUIDs in the action to canonical names.
          For pending approvals these are surfaced in the floating cluster above;
          here we keep the fuller list (with id prefixes) for decided actions. */}
        {!isPending &&
          detail.referenced_entities &&
          detail.referenced_entities.length > 0 && (
            <div className="border-t border-border pt-4">
              <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2">
                Referenced Entities
              </div>
              <div>
                {detail.referenced_entities.map((ent, i) => (
                  <div
                    key={ent.id}
                    className={[
                      "flex items-baseline gap-2 py-1.5",
                      i > 0 ? "border-t border-border/50" : "",
                    ].join(" ")}
                  >
                    <span className="text-sm text-foreground font-medium">
                      {ent.name}
                    </span>
                    <span className="text-[11px] font-mono text-muted-foreground">
                      {[ent.entity_type, ...(ent.roles ?? [])]
                        .filter(Boolean)
                        .join(" · ")}
                      {ent.entity_type || (ent.roles && ent.roles.length > 0)
                        ? " · "
                        : ""}
                      {ent.id.slice(0, 8)}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}

        {/* Evidence — type, reference, and human context stay together so a
            reviewer can audit why the action was proposed without inference. */}
        {detail.evidence && detail.evidence.length > 0 && (
          <section className="border-t border-border pt-4" aria-labelledby="approval-evidence-heading">
            <h3
              id="approval-evidence-heading"
              className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2"
            >
              Evidence
            </h3>
            <div>
              {detail.evidence.map((entry, i) => (
                <div
                  key={`${entry.type}:${entry.ref}:${i}`}
                  data-testid="approval-evidence-item"
                  className={[
                    "py-1.5 text-xs text-foreground",
                    i > 0 ? "border-t border-border/50" : "",
                  ].join(" ")}
                >
                  <div className="flex items-baseline gap-2 min-w-0">
                    <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] uppercase tracking-wide text-muted-foreground">
                      {entry.type}
                    </span>
                    <code className="min-w-0 break-all font-mono text-xs text-foreground">
                      {entry.ref}
                    </code>
                  </div>
                  {entry.note && (
                    <p className="mt-1 text-sm leading-snug text-muted-foreground">
                      {entry.note}
                    </p>
                  )}
                </div>
              ))}
            </div>
          </section>
        )}

        {/* Proposed action */}
        <div className="border-t border-border pt-4">
          <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2">
            Proposed Action
          </div>
          <div className="font-mono text-sm">
            <span className="text-foreground font-medium">
              {detail.proposed_action.tool_name}
            </span>
            {detail.proposed_action.agent_summary && (
              <div className="mt-1 text-xs text-muted-foreground">
                {detail.proposed_action.agent_summary}
              </div>
            )}
            {/* An external proposal has no raw arguments here: its typed review
                above is the only view of the call (REQ-dashboard-approvals-904). */}
            {!externalReview && detail.proposed_action.tool_args !== undefined && (
              <pre className="mt-2 text-[11px] bg-muted/30 rounded px-3 py-2 overflow-x-auto whitespace-pre-wrap">
                {JSON.stringify(detail.proposed_action.tool_args, null, 2)}
              </pre>
            )}
          </div>
        </div>

        {/* Target contact — resolved from contact_id; the id is a person entity id */}
        {detail.target_contact && (
          <div className="border-t border-border pt-4">
            <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-2">
              Target Contact
            </div>
            <div className="flex items-center gap-2 flex-wrap text-sm">
              <Link
                to={`/entities/${encodeURIComponent(detail.target_contact.id)}`}
                className="font-medium text-foreground hover:underline"
              >
                {detail.target_contact.name || detail.target_contact.id}
              </Link>
              {detail.target_contact.roles?.map((role) => (
                <span
                  key={role}
                  className="font-mono text-[10px] uppercase tracking-wide text-muted-foreground border border-border rounded px-1.5 py-0.5 capitalize"
                >
                  {role}
                </span>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Policy section
// ---------------------------------------------------------------------------

function policyDraftValidationError(draft: ApprovalsPolicy): string | null {
  const hasStart = draft.quiet_start_hour != null;
  const hasEnd = draft.quiet_end_hour != null;
  if (hasStart !== hasEnd) {
    return "Set both start and end hours, or leave both blank.";
  }

  const configuredHours = [draft.quiet_start_hour, draft.quiet_end_hour].filter(
    (hour): hour is number => hour != null,
  );
  if (
    configuredHours.some(
      (hour) => !Number.isInteger(hour) || hour < 0 || hour > 23,
    )
  ) {
    return "Hours must be whole numbers from 0 through 23.";
  }

  if (typeof draft.timezone !== "string" || draft.timezone.trim() === "") {
    return "Enter a valid IANA timezone, such as Asia/Singapore or UTC.";
  }

  try {
    // The API remains authoritative, but this catches ordinary typos before a
    // failed request. Intl implements the browser's IANA timezone registry.
    new Intl.DateTimeFormat(undefined, { timeZone: draft.timezone });
  } catch {
    return "Enter a valid IANA timezone, such as Asia/Singapore or UTC.";
  }
  return null;
}

function PolicySection() {
  const qc = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<ApprovalsPolicy>({
    quiet_start_hour: null,
    quiet_end_hour: null,
    timezone: "UTC",
  });

  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: Q.policy(),
    queryFn: getApprovalsPolicy,
  });

  const policy = data?.data;

  const saveMut = useMutation({
    mutationFn: () => updateApprovalsPolicy(draft),
    onSuccess: () => {
      toast.success("Policy saved");
      qc.invalidateQueries({ queryKey: Q.policy() });
      setEditing(false);
    },
    onError: (e: Error) => toast.error(`Save failed: ${e.message}`),
  });

  function startEdit() {
    setDraft(
      policy ?? {
        quiet_start_hour: null,
        quiet_end_hour: null,
        timezone: "UTC",
      },
    );
    setEditing(true);
  }

  function save() {
    const validationError = policyDraftValidationError(draft);
    if (validationError) {
      toast.error(validationError);
      return;
    }
    saveMut.mutate();
  }

  return (
    <div className="border-t border-border mt-8 pt-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
            Owner Attention Policy
          </div>
          <div className="text-sm text-muted-foreground mt-0.5">
            Suppress routine owner attention during these hours
          </div>
        </div>
        {!editing && (
          <button
            onClick={startEdit}
            className="text-xs font-mono px-2 py-1 border border-border rounded hover:border-foreground/40 transition-colors max-md:min-h-11 max-md:min-w-11"
          >
            Edit
          </button>
        )}
      </div>

      {!editing && (
        <QueryBoundary
          isLoading={isLoading}
          isError={isError}
          error={error}
          isEmpty={!policy}
          onRetry={() => void refetch()}
          sourceLabel="the Owner Attention Policy"
          loadingFallback={
            <div className="font-mono text-sm text-muted-foreground">loading…</div>
          }
          emptyFallback={
            <div className="font-mono text-sm text-muted-foreground">
              No policy configured yet.
            </div>
          }
        >
          {policy && (
            <div className="font-mono text-sm space-y-1">
              <div>
                <span className="text-muted-foreground">Start:</span>{" "}
                {policy.quiet_start_hour != null
                  ? `${policy.quiet_start_hour}:00`
                  : "—"}
              </div>
              <div>
                <span className="text-muted-foreground">End:</span>{" "}
                {policy.quiet_end_hour != null
                  ? `${policy.quiet_end_hour}:00`
                  : "—"}
              </div>
              <div>
                <span className="text-muted-foreground">Timezone:</span>{" "}
                {policy.timezone}
              </div>
            </div>
          )}
        </QueryBoundary>
      )}

      {editing && (
        <div className="space-y-3">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="approvals-quiet-start-hour" className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground block mb-1">
                Start hour (0–23)
              </label>
              <input
                id="approvals-quiet-start-hour"
                type="number"
                min={0}
                max={23}
                value={draft.quiet_start_hour ?? ""}
                onChange={(e) =>
                  setDraft((d) => ({
                    ...d,
                    quiet_start_hour:
                      e.target.value === ""
                        ? null
                        : parseInt(e.target.value, 10),
                  }))
                }
                placeholder="None"
                className="w-full px-2 py-1.5 text-sm border border-border rounded bg-background focus:outline-none focus:ring-focus focus:border-focus"
              />
            </div>
            <div>
              <label htmlFor="approvals-quiet-end-hour" className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground block mb-1">
                End hour (0–23)
              </label>
              <input
                id="approvals-quiet-end-hour"
                type="number"
                min={0}
                max={23}
                value={draft.quiet_end_hour ?? ""}
                onChange={(e) =>
                  setDraft((d) => ({
                    ...d,
                    quiet_end_hour:
                      e.target.value === ""
                        ? null
                        : parseInt(e.target.value, 10),
                  }))
                }
                placeholder="None"
                className="w-full px-2 py-1.5 text-sm border border-border rounded bg-background focus:outline-none focus:ring-focus focus:border-focus"
              />
            </div>
          </div>
          <div>
            <label htmlFor="approvals-quiet-timezone" className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground block mb-1">
              Timezone (IANA)
            </label>
            <input
              id="approvals-quiet-timezone"
              value={draft.timezone}
              onChange={(e) =>
                setDraft((d) => ({ ...d, timezone: e.target.value }))
              }
              placeholder="UTC"
              className="w-full px-2 py-1.5 text-sm border border-border rounded bg-background focus:outline-none focus:ring-focus focus:border-focus"
            />
          </div>
          <div className="flex gap-2">
            <button
              onClick={save}
              disabled={saveMut.isPending}
              className="px-3 py-1.5 text-sm bg-foreground text-background rounded hover:opacity-90 disabled:opacity-50 transition-opacity"
            >
              {saveMut.isPending ? "Saving…" : "Save"}
            </button>
            <button
              onClick={() => setEditing(false)}
              className="px-3 py-1.5 text-sm border border-border rounded hover:border-foreground/40 transition-colors"
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// History section
// ---------------------------------------------------------------------------

function RetryDispatchButton({ actionId }: { actionId: string }) {
  const qc = useQueryClient();
  const retryMut = useMutation({
    mutationFn: () => retryApproval(actionId),
    onSuccess: (res) => {
      const action = res?.data;
      const ran = action?.dispatched === true || action?.status === "executed";
      if (ran) {
        toast.success("Dispatched");
      } else {
        toast.warning("Still not run");
      }
      invalidateRetryApprovalReads(qc, actionId);
    },
    onError: (e: Error) => toast.error(`Retry failed: ${e.message}`),
  });

  return (
    <button
      type="button"
      onClick={() => retryMut.mutate()}
      disabled={retryMut.isPending}
      aria-busy={retryMut.isPending || undefined}
      className={[
        "shrink-0 py-0.5 px-2 rounded text-[10px] font-mono uppercase tracking-wide border",
        "border-border text-foreground transition-colors",
        retryMut.isPending
          ? "opacity-50 cursor-not-allowed"
          : "hover:border-foreground/40",
      ].join(" ")}
    >
      {retryMut.isPending ? "retrying…" : "Retry dispatch"}
    </button>
  );
}

function AbandonAction({ actionId }: { actionId: string }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const abandonMut = useMutation({
    mutationFn: () => abandonApproval(actionId, { reason }),
    onSuccess: () => {
      toast.success("Abandoned");
      setOpen(false);
      setReason("");
      qc.invalidateQueries({ queryKey: Q.history() });
      qc.invalidateQueries({ queryKey: ["approvals", "flat"] });
      qc.invalidateQueries({ queryKey: Q.detail(actionId) });
    },
    onError: (e: Error) => toast.error(`Abandon failed: ${e.message}`),
  });

  if (!open) {
    return (
      <button
        onClick={() => setOpen(true)}
        className="shrink-0 py-0.5 px-2 rounded text-[10px] font-mono uppercase tracking-wide border border-[var(--red)]/50 text-[var(--red-text)] hover:border-[var(--red)] transition-colors"
      >
        Abandon
      </button>
    );
  }

  return (
    <span className="flex items-center gap-2">
      <input
        aria-label="Abandon reason"
        value={reason}
        onChange={(event) => setReason(event.target.value)}
        placeholder="Reason required"
        className="w-48 rounded border border-border bg-background px-2 py-1 text-xs"
      />
      <button
        disabled={!reason.trim() || abandonMut.isPending}
        onClick={() => abandonMut.mutate()}
        className="py-0.5 px-2 rounded text-[10px] font-mono uppercase tracking-wide border border-[var(--red)]/50 text-[var(--red-text)] disabled:opacity-50"
      >
        {abandonMut.isPending ? "abandoning…" : "Confirm"}
      </button>
      <button onClick={() => setOpen(false)} className="text-xs text-muted-foreground hover:underline">
        Cancel
      </button>
    </span>
  );
}

function HistorySection() {
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: Q.history(),
    queryFn: () => getApprovalsHistory(undefined, 30),
  });

  const items = data?.data ?? [];

  return (
    <div className="border-t border-border mt-8 pt-6">
      <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-4">
        History (last 30)
      </div>
      <QueryBoundary
        isLoading={isLoading}
        isError={isError}
        error={error}
        isEmpty={items.length === 0}
        onRetry={() => void refetch()}
        sourceLabel="approval history"
        loadingFallback={
          <div className="text-sm text-muted-foreground font-mono">loading…</div>
        }
        emptyFallback={
          <div className="text-sm text-muted-foreground font-mono">
            No decided approvals yet.
          </div>
        }
      >
        {items.map((item, i) => (
          <div
            key={item.id}
            className={[
              "py-2 flex items-center gap-3",
              i > 0 ? "border-t border-border/50" : "",
            ].join(" ")}
          >
            <span
              className={`font-mono text-[10px] uppercase w-16 shrink-0 ${statusColor(item.status)}`}
              style={statusStyle(item.status)}
            >
              {statusLabel(item.status)}
            </span>
            {/* Auditability: every decided approval opens its (read-only)
                dossier via /approvals/:id — the Dossier pane already renders
                a decided state (no decision cluster, decided_by/decided_at
                shown) when status !== "pending". */}
            <Link
              to={`/approvals/${item.id}`}
              data-testid="history-row-link"
              className="text-sm truncate flex-1 hover:underline"
            >
              {item.tool_name.replace(/_/g, " ")}
            </Link>
            {/* Only the exact approved/null-result state is retryable. An
                abandoned row is terminal and intentionally read-only. */}
            {item.status === "approved" && item.execution_result === null && (
              <RetryDispatchButton actionId={item.id} />
            )}
            <span className="font-mono text-xs text-muted-foreground shrink-0">
              {item.butler}
            </span>
            <span className="font-mono text-[10px] text-muted-foreground shrink-0">
              {fmtTs(item.created_at)}
            </span>
          </div>
        ))}
      </QueryBoundary>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Autonomy suggestions section
//
// Surfaces pending promotion/demotion suggestions above the two-pane dossier
// body (spec dashboard-approvals: "Autonomy Suggestions section displayed above
// the existing actions table when pending suggestions exist"). The legacy
// actions table has graduated to the Dispatch dossier layout, so the banner now
// sits between the page header and the two-pane body. The banner renders null
// when no pending suggestions exist; this wrapper also returns null so its
// padding and border do not reserve empty space on the page.
// ---------------------------------------------------------------------------

function AutonomySuggestionsSection() {
  const { data, isError, refetch } = useAutonomySuggestions({ status: "pending" });
  const confirmMut = useConfirmAutonomySuggestion();
  const dismissMut = useDismissAutonomySuggestion();

  const suggestions = data?.data ?? [];

  // Mark in-flight suggestions so their card buttons disable while the mutation
  // resolves (the banner reads pendingIds to set per-card disabled state).
  const pendingIds = new Set<string>();
  if (confirmMut.isPending && typeof confirmMut.variables === "string") {
    pendingIds.add(confirmMut.variables);
  }
  if (dismissMut.isPending && dismissMut.variables?.suggestionId) {
    pendingIds.add(dismissMut.variables.suggestionId);
  }

  if (suggestions.length === 0 && !isError) return null;

  return (
    <div className="px-6 pt-4 pb-2 border-b border-border shrink-0">
      {isError && (
        <SourceDegradedNote
          label="Autonomy suggestions"
          onRetry={() => void refetch()}
          testId="autonomy-suggestions-unavailable"
        />
      )}
      {suggestions.length > 0 && (
        <AutonomySuggestionsBanner
          suggestions={suggestions}
          pendingIds={pendingIds}
          onConfirm={(id) =>
            confirmMut.mutate(id, {
              onSuccess: () => toast.success("Standing rule created"),
              onError: (e: Error) => toast.error(`Confirm failed: ${e.message}`),
            })
          }
          onDismiss={(id) =>
            dismissMut.mutate(
              { suggestionId: id },
              {
                onSuccess: () => toast.success("Suggestion dismissed"),
                onError: (e: Error) =>
                  toast.error(`Dismiss failed: ${e.message}`),
              },
            )
          }
        />
      )}
    </div>
  );
}

function RulePromotionSection() {
  const { data, isError, refetch } = useRulePromotions();
  const confirmMut = useConfirmRulePromotion();
  const dismissMut = useDismissRulePromotion();
  const enabledMut = useSetRulePromotionRuleEnabled();

  const pending = data?.data?.pending ?? [];
  const autoApplied = data?.data?.auto_applied ?? [];

  const pendingIds = new Set<string>();
  if (confirmMut.isPending && typeof confirmMut.variables === "string") {
    pendingIds.add(confirmMut.variables);
  }
  if (dismissMut.isPending && dismissMut.variables?.suggestionId) {
    pendingIds.add(dismissMut.variables.suggestionId);
  }
  if (enabledMut.isPending && enabledMut.variables?.suggestionId) {
    pendingIds.add(enabledMut.variables.suggestionId);
  }

  if (pending.length === 0 && autoApplied.length === 0 && !isError) return null;

  return (
    <div className="px-6 pt-4 pb-2 border-b border-border shrink-0">
      {isError && (
        <SourceDegradedNote
          label="Rule promotion suggestions"
          onRetry={() => void refetch()}
          testId="rule-promotion-suggestions-unavailable"
        />
      )}
      {(pending.length > 0 || autoApplied.length > 0) && (
        <RulePromotionBanner
          pending={pending}
          autoApplied={autoApplied}
          pendingIds={pendingIds}
          onConfirm={(id) =>
            confirmMut.mutate(id, {
              onSuccess: () => toast.success("Routing rule created"),
              onError: (e: Error) => toast.error(`Confirm failed: ${e.message}`),
            })
          }
          onDismiss={(id) =>
            dismissMut.mutate(
              { suggestionId: id },
              {
                onSuccess: () => toast.success("Suggestion dismissed"),
                onError: (e: Error) => toast.error(`Dismiss failed: ${e.message}`),
              },
            )
          }
          onSetEnabled={(id, enabled) =>
            enabledMut.mutate(
              { suggestionId: id, enabled },
              {
                onSuccess: () => toast.success(enabled ? "Rule re-enabled" : "Rule disabled"),
                onError: (e: Error) => toast.error(`Update failed: ${e.message}`),
              },
            )
          }
        />
      )}
    </div>
  );
}

/**
 * Rule-promotion metrics tile (bead 6). Renders below the promotion banner when
 * there is any promotion history to measure, or whenever a source is degraded
 * (so a failed query surfaces instead of the section silently vanishing).
 */
function RulePromotionStatsSection() {
  const { data, isError, refetch } = useRulePromotionStats();
  const stats = data?.data;
  const degraded = data?.meta?.sources_degraded ?? [];

  if (!stats && !isError) return null;

  const hasActivity =
    stats !== undefined &&
    (stats.promoted_rules_active > 0 ||
      // Keep historical savings visible even after the rules were disabled.
      stats.promoted_rule_matches > 0 ||
      stats.suggestions_pending > 0 ||
      stats.suggestions_confirmed > 0 ||
      stats.suggestions_dismissed > 0 ||
      stats.suggestions_superseded > 0 ||
      stats.demotion_pending > 0);
  if (!hasActivity && degraded.length === 0 && !isError) return null;

  return (
    <div className="px-6 pt-4 pb-2 border-b border-border shrink-0">
      {isError && (
        <SourceDegradedNote
          label="Rule promotion metrics"
          onRetry={() => void refetch()}
          testId="rule-promotion-stats-unavailable"
        />
      )}
      {stats && (hasActivity || degraded.length > 0) && (
        <RulePromotionStatsTile
          stats={stats}
          degraded={degraded}
          onRetry={() => void refetch()}
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main page
// ---------------------------------------------------------------------------

export default function ApprovalsPage() {
  // Every approval has a URL (/approvals/:id) so a notification, a history
  // row, or a bookmark can land the owner directly on the decision. The
  // route param is the source of truth for an EXPLICIT selection; with no
  // :id in the URL the rail falls back to the top-ranked pending item
  // (see effectiveSelected below) without forcing a redirect.
  const { id: routeId } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const reviewSource = searchParams.get("review_source") ?? undefined;
  const activeLane: ApprovalLane = searchParams.get("state") === "stalled" ? "stalled" : "waiting";
  const [pendingLimit, setPendingLimit] = useState<number>(PENDING_PAGE_SIZE);
  // A deep link (notification, bookmark) lands focus on the targeted dossier once; later j/k
  // selection must not pull focus off the rail.
  const [entryFocusPending, setEntryFocusPending] = useState(routeId !== undefined);
  const [teachingActionId, setTeachingActionId] = useState<string | null>(null);

  // Live updates come from the shared fleet event bus (bu-86c4c.8, wired
  // app-wide via RootLayout's EventBusProvider, bu-qvnce.14) — its
  // event-cache-registry.ts approvalPatch invalidates this page's flat /
  // history / detail / metrics keys on every approval state-transition
  // event. The bespoke useApprovalsStream WebSocket that used to live here
  // was deleted (bu-qvnce.14 slice 1): it duplicated that exact invalidation
  // (approvalPatch is a strict superset) and never used its own onEvent
  // callback for anything else. refetchInterval below is a reconciliation
  // sweep — a safety net for the rare case the bus is down, not the primary
  // update path.
  const {
    data,
    isLoading,
    isFetching,
    isError,
    isSuccess,
    isFetchedAfterMount,
    dataUpdatedAt,
    error,
    refetch,
  } = useQuery({
    queryKey: Q.flat(activeLane, pendingLimit),
    queryFn: () => getApprovalsFlat(activeLane, pendingLimit),
    refetchInterval: POLL_BUS_RECONCILE_MS,
    // Keep prior rows while pagination expands within the same lane, but
    // never relabel a Waiting result as Stalled (or vice versa) while the
    // new lane is loading. Without this query-key guard, the old dossier and
    // its decision controls remain actionable under the wrong lane heading.
    placeholderData: (prev, previousQuery) =>
      previousQuery?.queryKey[2] === activeLane ? prev : undefined,
  });

  // Same queryKey as HistorySection's own useQuery below -- react-query
  // dedupes by key, so this does not add a second network request. It remains
  // lifted for source-health honesty in the opener; stalled actions themselves
  // come from the pending flat endpoint's whole-population metadata instead
  // of this bounded history window.
  const { data: historyData, isLoading: historyLoading, isError: historyIsError } = useQuery({
    queryKey: Q.history(),
    queryFn: () => getApprovalsHistory(undefined, 30),
  });

  // Module-level degraded signal (bu-p5sg6): callback_secret_configured
  // false means every approval push is structurally disabled -- the queue
  // may look calm while the owner is never actually being notified. null
  // means undetermined (e.g. no approvals pool answered) and must not read
  // as either a false all-clear or a hard error; only render the note on a
  // genuine false.
  const {
    data: metricsData,
    isError: metricsIsError,
    refetch: refetchMetrics,
  } = useApprovalMetrics();
  const callbackSecretConfigured = metricsData?.data?.callback_secret_configured;
  const pendingMetricSourcesDegraded = pendingApprovalMetricSourcesDegraded(metricsData);
  const ruleMetricSourcesDegraded = approvalRuleMetricSourcesDegraded(metricsData);

  // `pending` may still carry stale cached rows from before a failed refetch
  // (react-query keeps the last good `data` around). QueryBoundary below
  // checks `isError` BEFORE `isEmpty`, so a fetch failure with zero cached
  // rows renders the distinct "Approvals queue unavailable" state rather than
  // the calm "No pending approvals." -- the exact truth-amnesty defect named
  // in the JARVIS audit (ApprovalsPage.tsx:913-926).
  // Rank by expiry urgency + blast radius rather than arrival order (JARVIS
  // audit move 9): summary.expires_at previously drove nothing, so an
  // approval about to expire looked identical to one that just arrived.
  const rankedPending = useMemo(() => {
    const rows = data?.data ?? [];
    return activeLane === "waiting"
      ? [...rows].sort((a, b) => rankScore(b) - rankScore(a))
      : rows;
  }, [activeLane, data]);
  const pending = rankedPending;
  const waitingVerdictRows = activeLane === "waiting" ? pending : [];
  const stalledVerdictCount = Math.max(
    data?.meta?.stalled_count ?? 0,
    activeLane === "stalled" ? pending.length : 0,
  );

  // The stalled flat rail is bounded, while every approval URL remains a
  // first-class deep link. Once a current Stalled rail response has resolved,
  // check an unlisted route id with a dedicated, forced-fresh detail query
  // before rendering its dossier. This deliberately never reuses Q.detail:
  // its ordinary dossier cache can be prefetched or stale, and must not make
  // an approval actionable after it has left the Stalled predicate.
  const stalledRouteIsListed =
    activeLane === "stalled" &&
    isSuccess &&
    isFetchedAfterMount &&
    routeId !== undefined &&
    data?.data?.some((summary) => summary.id === routeId) === true;
  const shouldVerifyStalledRoute =
    activeLane === "stalled" &&
    isSuccess &&
    isFetchedAfterMount &&
    routeId !== undefined &&
    !stalledRouteIsListed;
  const documentVisible = useDocumentVisible();
  const {
    data: stalledRouteVerification,
    isSuccess: isStalledRouteVerificationSuccess,
    isFetchedAfterMount: isStalledRouteVerificationFetchedAfterMount,
    isFetching: isStalledRouteVerificationFetching,
    isError: isStalledRouteVerificationError,
  } = useQuery({
    queryKey: [...Q.stalledRouteVerification(routeId ?? "", dataUpdatedAt), reviewSource],
    // Status only: this verifier never renders the card, so it must not mint one.
    queryFn: () => getApprovalDetail(routeId ?? "", reviewSource, { statusOnly: true }),
    // The same GET as the dossier's, so it waits for a visible tab too.
    enabled: shouldVerifyStalledRoute && documentVisible,
    // A direct stalled URL is an authorization boundary, not a prefetch hint:
    // never inherit data from the ordinary dossier key and always make a new
    // request when this verifier mounts. The rail-generation key above also
    // starts a new verification after a later flat response arrives.
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnMount: "always",
  });

  // Degraded fan-out (bu-jad4j.4): both approvals list endpoints fan across
  // each butler's pool and, rather than failing the request, drop any pool
  // that errors and name it in `meta.sources_degraded`. A non-empty list means
  // the queue/history undercounts, so neither the opener's "No approvals
  // waiting." verdict nor the rail's "No pending approvals." empty state may
  // read as an all-clear — they name the dropped pools instead (CLAUDE.md
  // degraded-envelope convention). An absent/empty flag with zero rows keeps
  // the honest empty state.
  const pendingSourcesDegraded = data?.meta?.sources_degraded ?? [];
  const historySourcesDegraded = historyData?.meta?.sources_degraded ?? [];

  // Single source of truth for the rail's degraded note — rendered in the empty
  // fallback (in place of "No pending approvals.") when zero rows survived the
  // fan-out, and above the rows when some did. Both branches are mutually
  // exclusive, so the shared testId never appears twice.
  const queueDegradedNote =
    pendingSourcesDegraded.length > 0 ? (
      <div className="p-4">
        <SourceDegradedNote
          label={activeLane === "stalled" ? "Stalled approvals" : "Approvals queue"}
          detail={`${pendingSourcesDegraded.join(", ")} unreachable. ${
            activeLane === "stalled" ? "Stalled lane" : "Queue"
          } may be incomplete.`}
          onRetry={() => void refetch()}
          testId="approvals-queue-degraded"
        />
      </div>
    ) : null;

  // Advance the URL selection past a just-decided item, skipping any ids in
  // `skipIds` (other items already scheduled mid-triage). Shared by the
  // instant dossier-button path (via onDecided below) and the keyboard
  // schedule path (called immediately at schedule time, since the real
  // mutation -- and its own onDecided call -- doesn't fire until later).
  const advanceSelectionPast = useCallback(
    (id: string, skipIds: Set<string> = new Set()) => {
      if (routeId !== id) return;
      const idx = rankedPending.findIndex((a) => a.id === id);
      const isUsable = (a: ApprovalSummary) => a.id !== id && !skipIds.has(a.id);
      const nextId =
        rankedPending.slice(idx + 1).find(isUsable)?.id ??
        rankedPending
          .slice(0, idx)
          .reverse()
          .find(isUsable)?.id;
      navigate(approvalLaneHref(activeLane, nextId), { replace: true });
    },
    [activeLane, navigate, rankedPending, routeId],
  );

  // Optimistic decision flow (bu-approvals-fast-deny): a decision drops the
  // row from every "waiting" cache immediately, with rollback-on-error --
  // shared with DashboardPage's inline attention-list actions via
  // useApprovalDecisionMutations (bu-86c4c.14, built on useOptimisticMutation
  // from bu-86c4c.13). `undoWindow: true` also gives this page the shared
  // scheduleDecision/cancelDecision/scheduledDecisions undo-window contract
  // (bu-qvnce.4) instead of a page-local copy of the same machinery.
  const {
    approveMut,
    denyMut,
    deferMut,
    scheduledDecisions,
    scheduleDecision: scheduleHookDecision,
    cancelDecision,
  } = useApprovalDecisionMutations({
    onDecided: advanceSelectionPast,
    undoWindow: true,
  });
  const [shownCall, setShownCall] = useState<ViewedApproval | null>(null);
  const [mergeConfirmFor, setMergeConfirmFor] = useState<string | null>(null);
  const approve = useCallback(
    (view: ViewedApproval) => {
      const actionId = view.id;
      approveMut.mutate(view, {
        // An external MCP proposal never becomes a standing rule, so it gets no
        // "always allow" prompt (REQ-dashboard-approvals-904, REQ-module-approvals-010).
        // Neither an outside proposal nor a merge may become a standing rule.
        // A per-event tool (calendar_respond) is its own decision every time, so it gets none
        // either (RFC 0038 D13).
        onSuccess: () => {
          if (!view.external_proposal && !view.entity_merge && view.rule_eligible !== false) {
            setTeachingActionId(actionId);
          }
        },
      });
    },
    [approveMut],
  );
  const deny = denyMut.mutate;
  const defer = deferMut.mutate;

  // The implicit default selection (no :id in the URL) must skip scheduled
  // items -- otherwise triaging the top-ranked item via keyboard would keep
  // re-selecting the very item just decided until its undo window elapses.
  const actionablePending = useMemo(
    () => rankedPending.filter((a) => !scheduledDecisions.has(a.id)),
    [rankedPending, scheduledDecisions],
  );
  const firstId = actionablePending[0]?.id;
  const effectiveSelected = routeId ?? firstId ?? null;
  // A Stalled direct URL must not use its route id as independent authority
  // until either the flat page or a post-page detail check proves the exact
  // approved/null-result predicate. Waiting keeps its historical deep-link
  // behavior (including decided/history records that are not in the current
  // rail).
  const stalledSelectionConfirmed =
    activeLane === "stalled" &&
    isSuccess &&
    isFetchedAfterMount &&
    effectiveSelected !== null &&
    (data?.data?.some((summary) => summary.id === effectiveSelected) === true ||
      (routeId === effectiveSelected &&
        isStalledRouteVerificationSuccess &&
        isStalledRouteVerificationFetchedAfterMount &&
        !isStalledRouteVerificationFetching &&
        !isStalledRouteVerificationError &&
        stalledRouteVerification?.data.id === effectiveSelected &&
        stalledRouteVerification.data.status === "approved" &&
        stalledRouteVerification.data.execution_result === null));
  const verifiedStalledRouteDetail =
    routeId === effectiveSelected &&
    isStalledRouteVerificationSuccess &&
    isStalledRouteVerificationFetchedAfterMount &&
    !isStalledRouteVerificationFetching &&
    !isStalledRouteVerificationError &&
    stalledRouteVerification?.data.id === effectiveSelected &&
    stalledRouteVerification.data.status === "approved" &&
    stalledRouteVerification.data.execution_result === null
      ? stalledRouteVerification.data
      : undefined;
  const dossierSelected =
    activeLane === "stalled"
      ? (stalledSelectionConfirmed ? effectiveSelected : null)
      : effectiveSelected;
  // Show "Load more" only when the last response was full (may be more results).
  const hasMore = pending.length === pendingLimit;

  // ---------------------------------------------------------------------
  // Keyboard-triage scheduling (bu-86c4c.14 -- a/d/x, undo-toast)
  //
  // Keyboard verbs are the fast, blind-fire path used while rapidly triaging
  // with j/k -- a slip of the key is cheap to make, so instead of firing the
  // mutation immediately they schedule it UNDO_WINDOW_MS in the future and
  // surface it as an undoable, per-item pending state. Nothing reaches the
  // backend unless the window elapses without an undo.
  // ---------------------------------------------------------------------
  const summaryLabel = useCallback(
    (id: string): string => {
      const summary = rankedPending.find((a) => a.id === id);
      return summary ? summary.tool_name.replace(/_/g, " ") : "approval";
    },
    [rankedPending],
  );

  // Page-specific wrapper around the hook's shared scheduleDecision: adds
  // this page's own toast-with-undo-action + URL-selection-advance behavior.
  // (DashboardPage's rows render their own inline "Approving in 5s" state via
  // AttentionList instead of a toast -- same underlying schedule, different
  // page-level presentation.)
  const scheduleDecision = useCallback(
    (id: string, verb: DecisionVerb, run: () => void) => {
      const scheduled = scheduleHookDecision(id, verb, run);
      if (!scheduled) return; // already scheduled -- ignore repeat verbs

      advanceSelectionPast(id, new Set(scheduledDecisions.keys()));

      toast(`${pendingVerbLabel(verb)} ${summaryLabel(id)}`, {
        action: { label: "Undo", onClick: () => cancelDecision(id) },
        duration: UNDO_WINDOW_MS,
      });
    },
    [advanceSelectionPast, cancelDecision, scheduleHookDecision, scheduledDecisions, summaryLabel],
  );

  const selectApproval = useCallback(
    (id: string) => navigate(approvalLaneHref(activeLane, id), { replace: true }),
    [activeLane, navigate],
  );

  // j/k roving focus + a/d/x decision verbs + u=undo, active anywhere on the
  // page (not just while a rail item has DOM focus) -- built on the shared
  // useListTriage hook (bu-qvnce.11 slice 4, extracted from this page's own
  // former hand-rolled moveSelection/shortcutBindings). useListTriage itself
  // registers through the shared page-scoped shortcut registry, which
  // publishes these to the '?' help sheet's "On this page" section
  // (previously zero hints existed anywhere in the product for the
  // approvals triage keys, the fleet's best interaction) and centrally
  // guards against a pending g-chord / editable fields / open overlays.
  const pendingIds = useMemo(() => pending.map((p) => p.id), [pending]);

  const approvalVerbs = useMemo<ListTriageVerb[]>(() => {
    if (!effectiveSelected || activeLane !== "waiting") return [];
    const id = effectiveSelected;
    if (scheduledDecisions.has(id)) {
      return [{
        key: "u",
        description: "Undo scheduled decision",
        handler: () => cancelDecision(id),
        command: {
          id: "undo-approval-decision",
          label: "Undo selected scheduled decision",
          keywords: ["undo", "approval"],
        },
      }];
    }
    return [
      {
        key: "a",
        description: "Approve selected",
        handler: () => {
          if (shownCall?.id !== id) {
            toast.error("Review the stored call before approving.");
            return;
          }
          if (shownCall.entity_merge) {
            // A merge never schedules from the rail: it opens the same final
            // confirmation as the dossier's Approve button.
            setMergeConfirmFor(id);
            return;
          }
          const view = {
            id,
            displayed_call: { ...shownCall.displayed_call },
            owner_delivery: shownCall.owner_delivery,
            external_proposal: shownCall.external_proposal,
            rule_eligible: shownCall.rule_eligible,
            shown_envelope: shownCall.shown_envelope,
          };
          scheduleDecision(id, "approve", () => approve(view));
        },
        command: {
          id: "approve-next",
          label: "Approve selected approval",
          keywords: ["approval", "queue"],
        },
      },
      {
        key: "d",
        description: "Deny selected",
        handler: () => {
          const ownerDelivery = shownCall?.id === id ? shownCall.owner_delivery : undefined;
          scheduleDecision(id, "deny", () => deny({ id, owner_delivery: ownerDelivery }));
        },
        command: {
          id: "deny-selected-approval",
          label: "Deny selected approval",
          keywords: ["deny", "approval"],
        },
      },
      {
        key: "x",
        description: "Defer selected",
        handler: () =>
          scheduleDecision(id, "defer", () => defer({ id, hours: KEYBOARD_DEFER_HOURS })),
        command: {
          id: "defer-selected-approval",
          label: "Defer selected approval",
          keywords: ["defer", "approval"],
        },
      },
    ];
  }, [activeLane, approve, cancelDecision, defer, deny, effectiveSelected, scheduleDecision, scheduledDecisions, shownCall]);

  const { hints: triageHints } = useListTriage({
    ids: pendingIds,
    selectedId: effectiveSelected,
    // replace: true -- j/k roves the rail one keypress at a time, and a
    // default push here would spam one history entry per keypress, the same
    // "N Back-clicks to leave the page" defect PR #2928's follow-up
    // (bu-k14bg) fixed for free-text filter inputs and bu-wlku1 fixed for
    // SessionsPage's ?selected= mirroring. RailItem's click-select below
    // gets the same treatment for the same reason (bu-2nnhj).
    onSelect: selectApproval,
    verbs: approvalVerbs,
  });

  // Keep DOM focus in sync with the current selection so the browser's
  // native focus-visible ring (RailItem's focus-visible:outline classes)
  // visibly tracks j/k roving focus, not just which dossier is shown.
  useEffect(() => {
    if (!effectiveSelected) return;
    const nodes = document.querySelectorAll<HTMLButtonElement>('[data-testid="rail-item"]');
    for (const node of nodes) {
      if (node.getAttribute("data-approval-id") === effectiveSelected) {
        node.focus({ preventScroll: true });
        break;
      }
    }
  }, [effectiveSelected]);

  function handleLoadMore() {
    setPendingLimit((prev) => prev + PENDING_PAGE_SIZE);
  }

  return (
    <div className="flex flex-col h-full min-h-0">
      {/* Page header */}
      <div className="px-6 pt-6 pb-4 border-b border-border shrink-0">
        <div className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground mb-1">
          system · approvals
        </div>
        <h1 className="text-2xl font-medium">Approvals</h1>
      </div>

      {/* Verdict opener — synthesizes the queue, whole-population stalled
          radar, and history source health this page already fetches into one
          line (JARVIS pursuit move 9). */}
      <div className="px-6 py-3 border-b border-border shrink-0">
        <ApprovalsVerdictOpener
          lane={activeLane}
          pending={waitingVerdictRows}
          pendingLoading={isLoading}
          pendingError={isError}
          pendingSourcesDegraded={pendingSourcesDegraded}
          stalledCount={stalledVerdictCount}
          historyLoading={historyLoading}
          historyError={historyIsError}
          historySourcesDegraded={historySourcesDegraded}
        />
      </div>

      <UnroutableAttentionPanel />

      {(metricsIsError ||
        pendingMetricSourcesDegraded.length > 0 ||
        ruleMetricSourcesDegraded.length > 0) && (
        <div className="px-6 py-3 border-b border-border shrink-0 space-y-2">
          {metricsIsError ? (
            <SourceDegradedNote
              label="Approval metrics"
              onRetry={() => void refetchMetrics()}
              testId="approvals-metrics-unavailable"
            />
          ) : (
            <>
              {pendingMetricSourcesDegraded.length > 0 && (
                <SourceDegradedNote
                  label="Pending approval metrics"
                  detail={`${pendingMetricSourcesDegraded.join(", ")} unavailable. Count may be incomplete.`}
                  onRetry={() => void refetchMetrics()}
                  testId="approvals-pending-metrics-degraded"
                />
              )}
              {ruleMetricSourcesDegraded.length > 0 && (
                <SourceDegradedNote
                  label="Active approval rules"
                  detail={`${ruleMetricSourcesDegraded.join(", ")} unavailable. Count may be incomplete.`}
                  onRetry={() => void refetchMetrics()}
                  testId="approvals-rules-metrics-degraded"
                />
              )}
            </>
          )}
        </div>
      )}

      {/* Callback secret degraded note (bu-p5sg6) -- only a genuine false
          renders this; undetermined (null) stays silent rather than
          fabricating either calm or alarm. */}
      {callbackSecretConfigured === false && (
        <div className="px-6 py-3 border-b border-border shrink-0">
          <SourceDegradedNote
            label="Approval pushes"
            detail="disabled, callback secret not configured. The owner will not be notified of new pending approvals."
            testId="approvals-callback-secret-degraded"
          />
        </div>
      )}

      {/* Autonomy suggestions — rendered above the two-pane body when pending
          promotion/demotion suggestions exist (returns null otherwise). */}
      <AutonomySuggestionsSection />
      <RulePromotionSection />
      <RulePromotionStatsSection />
      {teachingActionId && (
        <ApprovalTeachingDigest
          actionId={teachingActionId}
          onDismiss={() => setTeachingActionId(null)}
        />
      )}

      {/* Two-pane body */}
      <div
        className="flex flex-col md:flex-row shrink-0 min-h-[32rem] border-b border-border overflow-hidden"
        data-testid="approvals-workspace"
      >
        {/* Left rail */}
        <div className="w-full md:w-72 shrink-0 border-b md:border-b-0 md:border-r border-border flex flex-col min-h-0 max-h-64 md:max-h-none">
          <nav
            aria-label="Approval lanes"
            className="flex items-center gap-1 border-b border-border p-2"
          >
            <Link
              to="/approvals"
              aria-current={activeLane === "waiting" ? "page" : undefined}
              className={[
                APPROVAL_LANE_PILL_BASE,
                activeLane === "waiting"
                  ? "border-foreground bg-foreground text-background"
                  : "border-border bg-transparent text-muted-foreground hover:border-foreground hover:text-foreground",
              ].join(" ")}
            >
              Waiting
            </Link>
            <Link
              to="/approvals?state=stalled"
              aria-current={activeLane === "stalled" ? "page" : undefined}
              className={[
                APPROVAL_LANE_PILL_BASE,
                activeLane === "stalled"
                  ? "border-foreground bg-foreground text-background"
                  : "border-border bg-transparent text-muted-foreground hover:border-foreground hover:text-foreground",
              ].join(" ")}
            >
              Stalled
            </Link>
          </nav>
          <div className="px-3 py-2 border-b border-border">
            <h2 className="text-[10px] font-mono uppercase tracking-widest text-muted-foreground">
              {activeLane === "stalled" ? "Stalled approvals" : "Waiting approvals"}
            </h2>
          </div>
          <div className="flex-1 overflow-y-auto">
            <QueryBoundary
              isLoading={isLoading}
              isError={isError}
              error={error}
              isEmpty={pending.length === 0}
              onRetry={() => void refetch()}
              sourceLabel={activeLane === "stalled" ? "the stalled approvals lane" : "the approvals queue"}
              loadingFallback={
                <div className="p-4 text-sm text-muted-foreground font-mono">
                  loading…
                </div>
              }
              emptyFallback={
                // Degraded before empty: a non-empty `sources_degraded` means the
                // queue is empty because pools dropped out of the fan-out, not
                // because nothing is waiting. Name the dropped pools instead of
                // the calm "No pending approvals." all-clear (bu-jad4j.4). A
                // reachable-but-empty queue keeps the honest empty state.
                queueDegradedNote ?? (
                  <div className="p-4 text-sm text-muted-foreground font-mono">
                    {activeLane === "stalled" ? "No stalled approvals." : "No pending approvals."}
                  </div>
                )
              }
            >
              {/* Partial fan-out with rows present: the rail still shows its
                  (incomplete) rows, but a named note above them keeps the list
                  from reading as the whole truth (bu-jad4j.4). */}
              {queueDegradedNote}
              {pending.map((summary) => (
                <RailItem
                  key={summary.id}
                  summary={summary}
                  selected={summary.id === effectiveSelected}
                  onSelect={selectApproval}
                  pendingVerb={scheduledDecisions.get(summary.id)?.verb ?? null}
                  onUndo={cancelDecision}
                />
              ))}
              {/* Load more — shown only when the previous response was full */}
              {hasMore && (
                <div className="p-3 border-t border-border">
                  <button
                    onClick={handleLoadMore}
                    disabled={isFetching}
                    className={[
                      "w-full py-1.5 px-3 rounded text-xs font-mono border border-border",
                      "text-muted-foreground transition-colors",
                      isFetching
                        ? "opacity-50 cursor-not-allowed"
                        : "hover:border-foreground/40 hover:text-foreground",
                    ].join(" ")}
                  >
                    {isFetching ? "loading…" : "Load more"}
                  </button>
                </div>
              )}
            </QueryBoundary>
          </div>
          {/* Shared footer hint strip (bu-qvnce.11 slice 4) -- advertises the
              EXACT j/k/a/d/x/u bindings useListTriage just registered, so the
              rail's keyboard triage is discoverable without opening '?'. */}
          <ListTriageFooterHint bindings={triageHints} />
        </div>

        {/* Right dossier pane */}
        {dossierSelected ? (
          <Dossier
            key={dossierSelected}
            actionId={dossierSelected}
            verifiedDetail={reviewSource === undefined ? verifiedStalledRouteDetail : undefined}
            reviewSource={reviewSource}
            allowAbandon={activeLane !== "stalled"}
            allowPendingDecisionControls={activeLane !== "stalled"}
            onApprove={(displayed_call, owner_delivery, external_proposal, entity_merge, rule_eligible, shown_envelope) => approve({ id: dossierSelected, displayed_call, owner_delivery, external_proposal, entity_merge, rule_eligible, shown_envelope })}
            onCallShown={setShownCall}
            onDeny={(reason, owner_delivery) => denyMut.mutate({ id: dossierSelected, reason, owner_delivery })}
            onDefer={(hours) => deferMut.mutate({ id: dossierSelected, hours })}
            // Scoped to THIS approval's id, not just "some mutation of this
            // kind is in flight" -- approving item A no longer mislabels the
            // very next dossier (item B) as already approving (JARVIS audit
            // move 9's page-global-pending finding).
            approvePending={approveMut.isPending && approveMut.variables?.id === dossierSelected}
            denyPending={denyMut.isPending && denyMut.variables?.id === dossierSelected}
            deferPending={deferMut.isPending && deferMut.variables?.id === dossierSelected}
            pendingVerb={scheduledDecisions.get(dossierSelected)?.verb ?? null}
            onCancelPending={() => cancelDecision(dossierSelected)}
            mergeConfirmOpen={mergeConfirmFor === dossierSelected}
            onMergeConfirmOpenChange={(open) => setMergeConfirmFor(open ? dossierSelected : null)}
            phoneFirst={routeId !== undefined}
            focusHeadingOnLoad={entryFocusPending && routeId === dossierSelected}
            onHeadingFocused={() => setEntryFocusPending(false)}
          />
        ) : (
          <div className="flex-1 flex items-center justify-center text-sm text-muted-foreground font-mono">
            {activeLane === "stalled"
              ? "Select a stalled approval to review."
              : "Select a pending approval to review."}
          </div>
        )}

        {/* Autonomy panel — always-visible ledger of standing autonomy
            grants (replaces the orphaned /approvals/rules page, which had
            zero inbound links anywhere in the product). */}
        <AutonomyPanel />
      </div>

      {/* Bottom sections — policy, history, and the attention ledger */}
      <div className="px-6 pb-8 border-t border-border overflow-y-auto shrink-0 max-h-[40vh]">
        <PolicySection />
        <ReplyTemplateDraftsPanel />
        <HistorySection />
        <AttentionLedgerPanel />
      </div>
    </div>
  );
}
