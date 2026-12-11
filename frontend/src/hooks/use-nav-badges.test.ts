// ---------------------------------------------------------------------------
// use-nav-badges — unit tests for sidebar badge count hooks
//
// Coverage:
//   useApprovalsPendingBadge:
//     - loading state (data undefined): returns a quiet zero count state
//     - success with count > 0: returns total_pending
//     - success with count == 0: returns a truthful zero count state
//     - query or pending-actions aggregate failure: returns unavailable
//   useBadgeCounts:
//     - includes only approvals-pending key
// ---------------------------------------------------------------------------

import { describe, expect, it, vi, beforeEach } from "vitest"

// Mocks must be declared before the module under test is imported.
vi.mock("./use-approvals", () => ({
  useApprovalMetrics: vi.fn(() => ({ data: undefined })),
  pendingApprovalMetricSourcesDegraded: (
    response: { meta?: { pending_actions_sources_degraded?: string[] } } | undefined,
  ) => response?.meta?.pending_actions_sources_degraded ?? [],
}))

import { useApprovalMetrics } from "./use-approvals"
import {
  useApprovalsPendingBadge,
  useBadgeCounts,
} from "./use-nav-badges"

function mockApprovalMetrics(
  totalPending: number | undefined,
  pendingActionsSourcesDegraded: string[] = [],
  isError = false,
) {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const result: any =
    totalPending === undefined
      ? { data: undefined, isError }
      : {
          data: {
            data: {
              total_pending: totalPending,
              total_approved_today: 0,
              total_rejected_today: 0,
              total_auto_approved_today: 0,
              total_expired_today: 0,
              avg_decision_latency_seconds: null,
              auto_approval_rate: 0,
              rejection_rate: 0,
              failure_count_today: 0,
              active_rules_count: 0,
            },
            meta: { pending_actions_sources_degraded: pendingActionsSourcesDegraded },
          },
          isError,
        }
  vi.mocked(useApprovalMetrics).mockReturnValue(result)
}

describe("useApprovalsPendingBadge", () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it("returns a quiet zero count state when data is still loading (undefined)", () => {
    mockApprovalMetrics(undefined)
    expect(useApprovalsPendingBadge()).toEqual({ kind: "count", count: 0 })
  })

  it("returns the pending count when count is greater than 0", () => {
    mockApprovalMetrics(5)
    expect(useApprovalsPendingBadge()).toEqual({ kind: "count", count: 5 })
  })

  it("returns a truthful zero count state when count is 0", () => {
    mockApprovalMetrics(0)
    expect(useApprovalsPendingBadge()).toEqual({ kind: "count", count: 0 })
  })

  it("returns unavailable when pending-actions metrics are partial", () => {
    mockApprovalMetrics(0, ["home"])
    expect(useApprovalsPendingBadge()).toEqual({ kind: "unavailable" })
  })

  it("returns unavailable when the metrics query errors directly", () => {
    mockApprovalMetrics(undefined, [], true)
    expect(useApprovalsPendingBadge()).toEqual({ kind: "unavailable" })
  })
})

describe("useBadgeCounts", () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it("includes approvals-pending key in the returned map", () => {
    mockApprovalMetrics(3)
    const counts = useBadgeCounts()
    expect(Object.keys(counts)).toEqual(["approvals-pending"])
    expect(counts["approvals-pending"]).toEqual({ kind: "count", count: 3 })
  })

  it("approvals-pending keeps a quiet zero count state while loading", () => {
    mockApprovalMetrics(undefined)
    expect(useBadgeCounts()["approvals-pending"]).toEqual({ kind: "count", count: 0 })
  })
})
