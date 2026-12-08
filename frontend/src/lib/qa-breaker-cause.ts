// Words for the QA breaker's cause and the gate behind a halted patrol (bu-ejow5p.3).
// Codes come from the API (core/qa/remediation_liveness.py, core/qa/patrol_status.py).

// One word list for the API and the page: ``src/butlers/core/qa/breaker_cause_labels.json`` is
// canonical and this copy is checked against it (tests/core/qa/test_breaker_state.py).
import causeLabels from "./qa-breaker-cause-labels.json";

const CAUSE_LABELS: Record<string, string> = causeLabels;

const HALT_REASON_LABELS: Record<string, string> = {
  circuit_breaker: "circuit breaker open",
  no_model: "no model configured",
  concurrency_cap: "concurrency cap reached",
};

const PUBLICATION_DISABLED_CAUSES = new Set([
  "publisher_unconfigured",
  "publication_disabled",
]);

/** True when a breaker cause reflects deliberately disabled automated publication. */
export function isPublicationDisabledCause(cause: string | null | undefined): boolean {
  return cause != null && PUBLICATION_DISABLED_CAUSES.has(cause);
}

/** Plain-words cause; an unknown code is shown as its own text, never dropped. */
export function breakerCauseLabel(cause: string | null | undefined): string | null {
  if (!cause) return null;
  return CAUSE_LABELS[cause] ?? cause.replace(/_/g, " ");
}

/** Plain-words gate that halted a patrol; null when the patrol was not halted. */
export function haltReasonLabel(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return HALT_REASON_LABELS[reason] ?? reason.replace(/_/g, " ");
}

/** True once the next half-open probe is due: its time has passed (or is unreadable). */
export function breakerProbeIsDue(nextProbeAt: string, now: number = Date.now()): boolean {
  const at = new Date(nextProbeAt).getTime();
  return !Number.isNaN(at) && at <= now;
}

export interface BreakerForecast {
  /** True only for a single cause, where "fix it or the next probe fails" is honest. */
  available: boolean;
  text: string;
}

/**
 * What resetting the breaker is likely to do. Withheld on mixed or unknown causes: a forecast
 * over unlike failures would be a guess presented as a finding.
 */
export function breakerResetForecast(
  cause: string | null | undefined,
  threshold: number,
): BreakerForecast {
  if (!cause || cause === "mixed") {
    return {
      available: false,
      text: "No forecast: the failures have different causes, so a reset's outcome can't be predicted.",
    };
  }
  const label = breakerCauseLabel(cause);
  if (cause === "execution_failure") {
    return {
      available: true,
      text: `All counted failures were ${label}. A reset re-admits dispatch; if the underlying fault persists the breaker reopens after ${threshold} more.`,
    };
  }
  return {
    available: true,
    text: `All counted failures were "${label}". Unless that is fixed first, a reset re-admits dispatch that will fail the same way and reopen the breaker.`,
  };
}
