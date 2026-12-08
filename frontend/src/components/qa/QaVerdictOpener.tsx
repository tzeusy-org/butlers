// ---------------------------------------------------------------------------
// QaVerdictOpener -- QA staffer masthead opener for /qa (bu-qvnce.9, JARVIS
// pursuit move 9, slice 2)
//
// GET /api/qa/summary already returns staffer_status / last_patrol_at /
// next_patrol_at / circuit_breaker / credentials_status (types.ts:5048-5071)
// but QaOverviewPage never rendered them (they were fetched only to feed the
// KPI strip). This composes them into the page opener via the shared
// DispatchVerdict primitive instead of leaving them on the wire unused.
// ---------------------------------------------------------------------------

import type { QaSummary } from "@/api/types";
import { DispatchVerdict, type VerdictClause } from "@/components/ui/dispatch-verdict";
import { formatRelativeCompact } from "@/components/ui/time";
import {
  breakerCauseLabel,
  breakerProbeIsDue,
  haltReasonLabel,
  isPublicationDisabledCause,
} from "@/lib/qa-breaker-cause";
import type { useQaSummary } from "@/hooks/use-qa";

// Mirrors qa.py's _CIRCUIT_BREAKER_THRESHOLD default (5), used only as a
// fallback for fixtures/callers that predate the wire-level threshold field.
const DEFAULT_CIRCUIT_BREAKER_THRESHOLD = 5;

// staffer_status values per src/butlers/api/routers/qa.py: only
// "circuit_breaker_tripped", "unknown_patrol_status", "error", and
// "unknown" name a real problem. Arbitrary unrecognized values still fall
// through as fine for wire forward-compatibility; the API derives the explicit
// unknown-patrol condition from persisted patrol data instead.
function buildClauses(summary: QaSummary): VerdictClause[] {
  const clauses: VerdictClause[] = [];
  const pub = summary.publication;
  const pubPaused = pub != null && (pub.state === "paused" || pub.enabled === false);
  const pubUnknown = pub != null && pub.state === "unknown";
  const isPubOnlyTrip =
    summary.circuit_breaker.tripped &&
    pubPaused &&
    isPublicationDisabledCause(summary.circuit_breaker.dominant_cause);
  const hasGenuineBreakerTrip = summary.circuit_breaker.tripped && !isPubOnlyTrip;

  if (hasGenuineBreakerTrip) {
    const cause = breakerCauseLabel(summary.circuit_breaker.dominant_cause);
    const probeAt = summary.circuit_breaker.next_probe_at;
    const probe =
      probeAt && !Number.isNaN(new Date(probeAt).getTime())
        ? `, ${
            breakerProbeIsDue(probeAt)
              ? "probe due"
              : `next probe ${formatRelativeCompact(new Date(probeAt))}`
          }`
        : "";
    clauses.push({
      key: "breaker-tripped",
      className: "text-destructive",
      text: cause
        ? `circuit breaker open: ${cause}${probe}`
        : `circuit breaker tripped after ${summary.circuit_breaker.consecutive_failures} consecutive failures`,
    });
  } else if (!isPubOnlyTrip) {
    // A pre-trip streak is worth naming BEFORE the breaker actually opens --
    // "the breaker is about to trip" is itself an early-warning verdict, not
    // just a post-mortem after it already has (bu-hmdqz.9).
    if (summary.circuit_breaker.consecutive_failures > 0) {
      const n = summary.circuit_breaker.consecutive_failures;
      const threshold = summary.circuit_breaker.threshold ?? DEFAULT_CIRCUIT_BREAKER_THRESHOLD;
      clauses.push({
        key: "pre-trip-failure-streak",
        text: `${n} consecutive failure${n === 1 ? "" : "s"}, breaker opens at ${threshold}`,
      });
    }
    const haltLabel =
      summary.last_patrol?.status === "halted"
        ? haltReasonLabel(summary.last_patrol.halt_reason)
        : null;
    if (summary.last_patrol?.status === "halted") {
      clauses.push({
        key: "last-patrol-halted",
        text: `last patrol halted${haltLabel ? `: ${haltLabel}` : ""}`,
        href: `/qa/patrols/${summary.last_patrol.id}`,
      });
    }
    if (summary.staffer_status === "unknown_patrol_status") {
      clauses.push({
        key: "unknown-patrol-status",
        text: "latest patrol reported an unknown status",
        href: summary.last_patrol ? `/qa/patrols/${summary.last_patrol.id}` : undefined,
      });
    } else if (summary.staffer_status === "error") {
      clauses.push({
        key: "last-patrol-failed",
        text: "last patrol failed",
        href: summary.last_patrol ? `/qa/patrols/${summary.last_patrol.id}` : undefined,
      });
    } else if (summary.staffer_status === "unknown" && !summary.last_patrol) {
      // With an unreadable condition ledger, "unknown" is the ledger's doing and the patrol
      // history may be fine: the ledger clause below says so instead of this one.
      if (summary.loop_conditions_known !== false) {
        clauses.push({ key: "no-patrol-history", text: "no patrol history yet" });
      }
    }
  }

  if (pubPaused) {
    const held = pub.held_proposals ?? 0;
    const blocker = pub.blocker ?? "bu-mc01y5.7";
    const heldClause =
      held > 0 ? `${held} ${held === 1 ? "fix" : "fixes"} drafted and held; ` : "";
    clauses.push({
      key: "publication-paused",
      className: "text-[var(--amber-text)]",
      text: `publication disabled: ${heldClause}fixes are committed, not published (pending ${blocker})`,
      href: "/qa?state=unpublished&since=all",
    });
  } else if (pubUnknown) {
    clauses.push({
      key: "publication-unknown",
      className: "text-[var(--amber-text)]",
      text: "publication capability state unknown",
    });
  }

  if (summary.loop_conditions_known === false) {
    clauses.push({
      key: "loop-ledger-unreadable",
      text: "can't read the QA condition ledger right now",
    });
  }
  for (const [index, condition] of (summary.loop_conditions ?? []).entries()) {
    clauses.push({
      // One source (capability) can carry several causes; the cause keeps keys unique.
      key: `loop-${condition.source}-${condition.cause ?? index}`,
      text: condition.summary ?? `remediation loop degraded (${condition.cause ?? condition.source})`,
    });
  }

  const overdueClause = buildOverduePatrolClause(summary);
  if (overdueClause) clauses.push(overdueClause);

  // The watcher's own runtime-CLI credential health -- staffer_status can
  // read 'healthy' while the QA staffer's own model dispatch is dying on a
  // revoked token (bu-hmdqz.9, live-confirmed: "refresh token was revoked").
  if (summary.runtime_credential_alert) {
    clauses.push({
      key: "runtime-credential-alert",
      text: `runtime CLI credential may be unhealthy: ${summary.runtime_credential_alert}`,
    });
  }

  const creds = summary.credentials_status;
  if (creds.gh_token_present === false) {
    clauses.push({
      key: "gh-token-missing",
      text: creds.provisioning_hint ?? "GitHub token missing",
    });
  }
  if (creds.git_author_name_present === false || creds.git_author_email_present === false) {
    clauses.push({ key: "git-author-missing", text: "git author identity missing" });
  }

  return clauses;
}

/**
 * Overdue-patrol clause: last_patrol_at + 2x patrol_interval_minutes elapsed
 * with no newer patrol. Both fields are already on GET /api/qa/summary
 * (bu-hmdqz.9) -- entirely client-computable, no backend change needed.
 */
function buildOverduePatrolClause(summary: QaSummary): VerdictClause | null {
  if (!summary.last_patrol_at || !summary.patrol_interval_minutes) return null;

  const lastPatrolMs = new Date(summary.last_patrol_at).getTime();
  if (Number.isNaN(lastPatrolMs)) return null;

  const overdueThresholdMs = summary.patrol_interval_minutes * 60_000 * 2;
  if (Date.now() - lastPatrolMs < overdueThresholdMs) return null;

  return {
    key: "overdue-patrol",
    text: `patrol overdue: last patrol ${formatRelativeCompact(new Date(lastPatrolMs))}`,
  };
}

function buildAllClear(summary: QaSummary): string {
  const parts = [
    summary.last_patrol_at ? `last patrol ${formatRelativeCompact(new Date(summary.last_patrol_at))}` : null,
    summary.next_patrol_at ? `next patrol ${formatRelativeCompact(new Date(summary.next_patrol_at))}` : null,
  ].filter((p): p is string => Boolean(p));

  return parts.length > 0 ? `QA staffer healthy: ${parts.join(", ")}` : "QA staffer healthy";
}

export function QaVerdictOpener({ summary }: { summary: ReturnType<typeof useQaSummary> }) {
  const data = summary.data?.data;
  const clauses = data ? buildClauses(data) : [];

  return (
    <DispatchVerdict
      testId="qa"
      landmarkLabel="QA verdict"
      sources={[{ label: "QA summary", isLoading: summary.isLoading, isError: summary.isError }]}
      clauses={clauses}
      allClear={data ? buildAllClear(data) : "QA staffer healthy"}
    />
  );
}
