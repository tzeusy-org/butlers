/**
 * Conflict and overcommitment radar above the time grid. An overlap's offered options
 * (bu-5ii4gj.11) post to the resolve route bound to the digest the owner saw.
 */

import { toast } from "sonner";

import { ConflictRadarBanner } from "@/components/calendar/ConflictRadarBanner";
import { conflictReceiptText, optionLabel } from "@/components/calendar/conflict-option-label.ts";
import { ApiError } from "@/api/client.ts";
import { useResolveCalendarConflict } from "@/hooks/use-calendar-workspace";
import type { useCalendarConflicts } from "@/hooks/use-calendar-workspace";
import type { ConflictScanResponse } from "@/api/types.ts";

interface CalendarConflictRadarProps {
  issues: ConflictScanResponse["issues"];
  available: boolean;
  conflictsQuery: ReturnType<typeof useCalendarConflicts>;
  /** The scanned window: a resolve must name the one its digest was read under. */
  scanWindow: { start: string; end: string };
  /** A Needs-you overlap is selected: the banner gives up digits 1-9 to it. */
  yieldDigits?: boolean;
}

export function CalendarConflictRadar({
  issues,
  available,
  conflictsQuery,
  scanWindow,
  yieldDigits = false,
}: CalendarConflictRadarProps) {
  const resolve = useResolveCalendarConflict();

  return (
    <ConflictRadarBanner
      issues={issues}
      available={available}
      isFetching={conflictsQuery.isFetching && !conflictsQuery.isLoading}
      isError={conflictsQuery.isError}
      error={conflictsQuery.error instanceof Error ? conflictsQuery.error : null}
      className="mb-2"
      isResolving={resolve.isPending}
      yieldDigits={yieldDigits}
      onResolve={(issue, option) => {
        const digest = issue.issue_digest;
        const pairId = issue.pair_id;
        if (!digest || !pairId) return;
        resolve.mutate(
          {
            pair_id: pairId,
            option_id: option.id,
            issue_digest: digest,
            start: scanWindow.start,
            end: scanWindow.end,
          },
          {
            onSuccess: (response) =>
              response.data.response_outcome === "rejected"
                ? toast.info(conflictReceiptText(response.data))
                : toast.success(conflictReceiptText(response.data)),
            onError: (error) =>
              toast.error(
                error instanceof ApiError && error.status === 409
                  ? "That overlap changed. Review it again."
                  : `Could not ${optionLabel(issue, option).toLowerCase()}.`,
              ),
          },
        );
      }}
    />
  );
}
