/**
 * Shared approve/deny/defer mutations for pending approvals (JARVIS audit
 * move 6, bu-86c4c.14 — Act loop / hot queue).
 *
 * Extracted from ApprovalsPage's inline mutation block so the exact same
 * optimistic cache-eviction + rollback-on-error + toast behavior can be
 * reused by any surface that renders actionable pending approvals — today
 * that's ApprovalsPage (the full dossier), DashboardPage's Needs-attention
 * list, and ButlerOverviewTab's awaiting-action preview.
 *
 * Cache eviction matches on the `["approvals", "flat", "waiting"]` KEY
 * PREFIX, which react-query's setQueriesData/getQueriesData treat as a
 * partial match — every cached "waiting" list, regardless of its `limit`
 * (ApprovalsPage's 100/200/... vs. the dashboard's top-3), updates together
 * from a single decision made on either surface.
 *
 * Built on {@link useOptimisticMutation} (bu-86c4c.13) — no hand-rolled
 * onMutate/onError/onSettled here.
 *
 * Also owns the shared undo-window grace contract (bu-qvnce.4): scheduling a
 * decision (rather than firing it immediately) is what makes an approve/deny/
 * defer click undoable. This was previously hand-rolled inside ApprovalsPage
 * for its keyboard-triage (a/d/x) path only; extracting it here lets
 * DashboardPage's one-click attention-list rows share the IDENTICAL grace
 * window instead of firing irreversibly the moment they're clicked.
 *
 * The scheduling/storage/timer plumbing itself is consolidated onto the
 * shared useUndoWindow hook (bu-ep4ks.11 / bu-3dp0c) under the
 * "approval-decision" namespace -- this module keeps its OWN public contract
 * (`scheduledDecisions` as an id → { verb } map, `scheduleDecision`,
 * `cancelDecision`) unchanged for ApprovalsPage/DashboardPage, since both read
 * back the pending VERB (approve/deny/defer) to render a per-row
 * pending/undo label, not just a boolean. useUndoWindow's generic `meta`
 * payload is what carries that verb through the shared store.
 */
import { createElement, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  ApiError,
  approveApproval,
  deferApproval,
  denyApproval,
  getApprovalDetail,
  redeemOwnerDeliveryAction,
} from "@/api/index.ts";
import type { ApiResponse, ApprovalAction, ApprovalSummary } from "@/api/index.ts";
import type {
  ApprovalCallPreview,
  DisplayedApprovalCall,
  EntityMergeReview,
  OwnerDeliveryCard,
} from "@/api/types";
import { toast } from "sonner";

import { useOptimisticMutation } from "@/hooks/use-optimistic-mutation.ts";
import { useUndoWindow } from "@/hooks/use-undo-window";

import { Dialog, DialogContent, DialogTitle, DialogDescription } from "@/components/ui/dialog";
import { EntityMergeSummaryReview } from "@/components/approvals/entity-merge-review";
import { validMergeReview } from "@/hooks/use-entity-merge-review";
import { Button } from "@/components/ui/button";

export interface ViewedApproval {
  id: string;
  displayed_call: DisplayedApprovalCall;
  /** The shown dossier's single-use tokens; absent while the rollout is off. */
  owner_delivery?: OwnerDeliveryCard | null;
  /** An external MCP proposal: never offered as a standing rule. Not sent to the API. */
  external_proposal?: boolean;
  /** A parked entity merge: approved only through its final confirmation. Not sent to the API. */
  entity_merge?: boolean;
  /** False for an always_per_event tool (every call is its own decision): no "always allow". */
  rule_eligible?: boolean;
  /**
   * The envelope digest of the timer-wait terms the SURFACE rendered, set only by a site that
   * rendered them (the dossier). Never derived from the card: a surface that shows no terms
   * leaves it unset and so echoes nothing, which keeps the wait held.
   */
  shown_envelope?: string | null;
}

type ApprovalReview = {
  id: string;
  owner_delivery?: OwnerDeliveryCard | null;
} & (
  | { preview: ApprovalCallPreview; merge?: undefined }
  /** A parked entity merge: reviewed structurally, never from a generic preview. */
  | { merge: EntityMergeReview; preview?: undefined }
);

function isOwnerDeliveryRefusal(error: unknown): boolean {
  return error instanceof ApiError
    && (error.detail as { error?: unknown } | undefined)?.error === "owner_delivery_refused";
}

/** A real stored-call review, shared by summary-only surfaces. No raw args. */
export function ApprovalCallReview({ review, onConfirm, onCancel }: {
  review?: ApprovalReview | null;
  onConfirm: (view: ViewedApproval) => void;
  onCancel: () => void;
}) {
  if (!review) return null;
  if (review.merge) {
    return createElement(EntityMergeSummaryReview, {
      id: review.id, review: review.merge, ownerDelivery: review.owner_delivery, onConfirm, onCancel,
    });
  }
  return createElement(Dialog, { open: true, onOpenChange: (open) => { if (!open) onCancel(); } },
    createElement(DialogContent, { className: "max-h-[85vh] overflow-y-auto" },
      createElement(DialogTitle, null, review.preview.title),
      createElement(DialogDescription, null, "Review the complete stored call before approving."),
      ...review.preview.facts.map((fact, index) => createElement("div", { key: index },
        createElement("strong", null, fact.label),
        createElement("p", { className: "whitespace-pre-wrap break-words" }, fact.value))),
      createElement(Button, { onClick: () => onConfirm({
        id: review.id, displayed_call: { ...review.preview.displayed_call }, owner_delivery: review.owner_delivery,
      }) }, "Approve reviewed call"),
      createElement(Button, { variant: "outline", onClick: onCancel }, "Cancel")));
}

const WAITING_KEY_PREFIX = ["approvals", "flat", "waiting"] as const;
const HISTORY_KEY = ["approvals", "history"] as const;
const ACTIONS_KEY_PREFIX = ["approvals", "actions"] as const;

type PendingSnapshot = [readonly unknown[], unknown][];

export type DecisionVerb = "approve" | "deny" | "defer";

/** Grace window between scheduling a decision and it actually firing. */
export const UNDO_WINDOW_MS = 5_000;

export interface ScheduledDecision {
  verb: DecisionVerb;
}

/** Namespace scoping this hook's ids within the shared useUndoWindow store. */
const NAMESPACE = "approval-decision";

export interface UseApprovalDecisionMutationsOptions {
  /**
   * Called synchronously, inside `onMutate`, the moment an id is optimistically
   * removed from every cached "waiting" list — before the network call
   * resolves. Lets a page-level caller react to the decision immediately
   * (e.g. ApprovalsPage advances its URL selection to the next pending item).
   */
  onDecided?: (id: string) => void;
  /**
   * Opt into the shared undo-window contract (bu-qvnce.4). When true,
   * `scheduleDecision()` delays the real mutation by UNDO_WINDOW_MS (instead
   * of running it immediately) and the hook exposes `scheduledDecisions` +
   * `cancelDecision` so a caller can render an inline pending/undo state and
   * skip already-scheduled ids from its own selection. Off by default:
   * calling `scheduleDecision` without opting in just runs `run()` right
   * away, matching every pre-existing one-click surface unchanged.
   */
  undoWindow?: boolean;
}

/**
 * Returns three ready-to-`.mutate()` mutations (approve/deny/defer) sharing
 * one optimistic-drop + rollback-on-error + reconcile-on-settle cache
 * contract. Each already carries its own success/error toast — callers don't
 * need to add their own for the common path.
 */
export function useApprovalDecisionMutations(
  options: UseApprovalDecisionMutationsOptions = {},
) {
  const qc = useQueryClient();
  const [review, setReview] = useState<ApprovalReview | null>(null);
  const reviewGeneration = useRef(0);
  useEffect(() => () => { reviewGeneration.current += 1; }, []);
  const cancelReview = useCallback(() => {
    reviewGeneration.current += 1;
    setReview(null);
  }, []);
  const requestReview = useCallback(async (id: string) => {
    const generation = ++reviewGeneration.current;
    setReview(null);
    try {
      const response = await getApprovalDetail(id);
      if (generation !== reviewGeneration.current) return;
      const detail = response.data;
      const merge = validMergeReview(detail.entity_merge_review);
      if (detail.id === id && detail.status === "pending" && merge && !detail.call_preview) {
        setReview({ id, merge, owner_delivery: detail.owner_delivery });
        return;
      }
      const preview = detail.call_preview;
      if (detail.id !== id || detail.status !== "pending" || !preview
          || typeof preview.title !== "string" || !Array.isArray(preview.facts)
          || preview.facts.length === 0
          || !preview.facts.every((fact) => typeof fact.label === "string" && typeof fact.value === "string")
          || typeof preview.displayed_call?.tool_name !== "string"
          || !/^[0-9a-f]{64}$/.test(preview.displayed_call.args_digest)) {
        toast.error("Open the approval dossier; this call cannot be approved from a summary.");
        return;
      }
      setReview({ id, preview, owner_delivery: detail.owner_delivery });
    } catch {
      if (generation === reviewGeneration.current) toast.error("Unable to load the stored call. Retry review.");
    }
  }, []);
  const { onDecided, undoWindow = false } = options;
  const undo = useUndoWindow<DecisionVerb>(NAMESPACE);

  // Derived id → { verb } map matching the pre-consolidation public shape
  // (ApprovalsPage/DashboardPage read `.verb`/`.has`/`.get` off this).
  const scheduledDecisions = useMemo(() => {
    const map = new Map<string, ScheduledDecision>();
    for (const id of undo.scheduledIds) {
      const verb = undo.get(id);
      if (verb !== undefined) map.set(id, { verb });
    }
    return map;
  }, [undo]);

  function dropFromPending(id: string): PendingSnapshot {
    const prev = qc.getQueriesData({ queryKey: WAITING_KEY_PREFIX });
    qc.setQueriesData<ApiResponse<ApprovalSummary[]>>(
      { queryKey: WAITING_KEY_PREFIX },
      (old) => (old?.data ? { ...old, data: old.data.filter((a) => a.id !== id) } : old),
    );
    onDecided?.(id);
    return prev;
  }

  function rollback(prev: PendingSnapshot | undefined) {
    prev?.forEach(([key, snap]) => qc.setQueryData(key, snap));
  }

  // Overview's awaiting-action rows use the paged `actions` endpoint rather
  // than the flat waiting list. Reconcile that sibling cache after an inline
  // decision so the row and its pending-count metadata refresh together.
  const reconcileKeys = [WAITING_KEY_PREFIX, HISTORY_KEY, ACTIONS_KEY_PREFIX];

  // A refused token is an answer, never a reason to retry on another route: another
  // surface decided, or the call changed. Say so and re-read the dossier.
  function answerRefusal(id: string): void {
    toast.error("This approval changed or was already decided. Nothing ran from this tap.");
    void qc.invalidateQueries({ queryKey: ["approvals", "detail", id] });
  }

  const approveMut = useOptimisticMutation<ApiResponse<ApprovalAction>, ViewedApproval, PendingSnapshot>({
    mutationFn: ({ id, displayed_call, owner_delivery, shown_envelope }) => owner_delivery
      ? redeemOwnerDeliveryAction({
        token: owner_delivery.approve_token,
        displayed_call,
        // Forward only what the rendering site set; the card alone never earns an echo.
        ...(shown_envelope ? { shown_envelope } : {}),
      })
      : approveApproval(id, { displayed_call }),
    applyOptimisticUpdate: ({ id }) => dropFromPending(id),
    rollback,
    invalidateQueryKeys: () => reconcileKeys,
    onSuccess: (res) => {
      // Honest outcome: the action only ran if the backend dispatched it
      // (status "executed" / dispatched=true). Otherwise it is approved but
      // un-run and stays retry-able — never claim success.
      const action = res?.data;
      const ran = action?.dispatched === true || action?.status === "executed";
      if (ran) {
        toast.success("Approved & dispatched");
      } else {
        toast.warning("Approved. Queued, not yet run. Retry from History.");
      }
    },
    onError: (e, { id }) => {
      if (isOwnerDeliveryRefusal(e)) answerRefusal(id);
      else toast.error(`Approve failed: ${e.message}`);
    },
  });

  const denyMut = useOptimisticMutation<
    ApiResponse<ApprovalAction>,
    { id: string; reason?: string; owner_delivery?: OwnerDeliveryCard | null },
    PendingSnapshot
  >({
    mutationFn: ({ id, reason, owner_delivery }) => owner_delivery
      ? redeemOwnerDeliveryAction({ token: owner_delivery.reject_token, ...(reason ? { reason } : {}) })
      : denyApproval(id, reason ? { reason } : undefined),
    applyOptimisticUpdate: ({ id }) => dropFromPending(id),
    rollback,
    invalidateQueryKeys: () => reconcileKeys,
    onSuccess: () => toast.success("Denied"),
    onError: (e, { id }) => {
      if (isOwnerDeliveryRefusal(e)) answerRefusal(id);
      else toast.error(`Deny failed: ${e.message}`);
    },
  });

  const deferMut = useOptimisticMutation<
    ApiResponse<ApprovalAction>,
    { id: string; hours: number },
    PendingSnapshot
  >({
    mutationFn: ({ id, hours }) => deferApproval(id, { hours }),
    applyOptimisticUpdate: ({ id }) => dropFromPending(id),
    rollback,
    invalidateQueryKeys: () => reconcileKeys,
    onSuccess: () => toast.success("Deferred"),
    onError: (e) => toast.error(`Defer failed: ${e.message}`),
  });

  /**
   * Schedule a decision to fire after UNDO_WINDOW_MS, unless cancelled first
   * via `cancelDecision(id)`. Returns `true` if this call actually scheduled
   * (or immediately ran) the decision, `false` if `id` was already scheduled
   * (a no-op -- ignore repeat verbs on the same id). When `undoWindow` was
   * not opted into, `run()` fires immediately -- same as calling it directly.
   */
  const scheduleDecision = useCallback(
    (id: string, verb: DecisionVerb, run: () => void): boolean => {
      if (undo.isScheduled(id)) return false;

      if (!undoWindow) {
        run();
        return true;
      }

      return undo.schedule(id, run, UNDO_WINDOW_MS, verb);
    },
    [undo, undoWindow],
  );

  return {
    approveMut,
    review,
    requestReview,
    cancelReview,
    denyMut,
    deferMut,
    /** Ids with a decision scheduled but not yet fired (see `scheduleDecision`). */
    scheduledDecisions,
    scheduleDecision,
    cancelDecision: undo.cancel,
  };
}
