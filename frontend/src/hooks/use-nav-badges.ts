/**
 * Provides live badge counts for nav items.
 *
 * Returns a map from badgeKey → count or explicit availability state so the
 * Sidebar can render badge indicators without inventing a calm zero.
 */

import {
  pendingApprovalMetricSourcesDegraded,
  useApprovalMetrics,
} from './use-approvals'

/** A sidebar badge with an explicit unavailable state. */
export type AvailabilityBadgeState =
  | { kind: 'count'; count: number }
  | { kind: 'unavailable' }

/** Returns the pending-approval badge state without inventing a zero on partial metrics. */
export function useApprovalsPendingBadge(): AvailabilityBadgeState {
  const { data, isError } = useApprovalMetrics()
  if (isError || pendingApprovalMetricSourcesDegraded(data).length > 0) {
    return { kind: 'unavailable' }
  }
  return { kind: 'count', count: data?.data.total_pending ?? 0 }
}

/** Badge registry — approval badges carry explicit availability. */
export function useBadgeCounts(): Record<string, number | AvailabilityBadgeState> {
  const approvalsPending = useApprovalsPendingBadge()
  return {
    'approvals-pending': approvalsPending,
  }
}
