// ---------------------------------------------------------------------------
// SpendPage — /spend  [bu-86c4c.11, JARVIS audit move 8]
//
// The single nav-visible Spend surface. Merges what used to be two
// disconnected pages with different vocabularies and zero cross-links:
//   - /costs           ("Costs & Usage" — legacy Card idiom, orphaned from
//                        both sidebar and command palette)
//   - /settings/spend  ("Spend" — Dispatch language, MTD/forecast/ceiling/
//                        routing rules, live per-call WS stream)
// Both routes now redirect here (see router-config.tsx).
//
// Answers three questions in order, Dispatch language throughout (no card
// chrome, hairline borders, state color only when state demands):
//   1. Am I on budget?  — posture strip: MTD vs ceiling meter, projected
//      EOM, live today-burn from the spend WS stream (ported from
//      /settings/spend's KpiStrip/ForecastChart/CeilingEdit, unchanged).
//   2. What changed?    — a ranked "movers" strip (butler spend deltas vs
//      the prior window of equal length) and an HONEST per-butler-per-day
//      stacked chart. Honest because GET /api/spend/daily now preserves
//      real per-butler identity per day (bu-86c4c.11 backend fix — see
//      spend.py:get_daily_costs) instead of the period-aggregate smear
//      CostStripeChart used to fabricate (bu-86c4c.1 truth amnesty).
//   3. Why?              — on-page evidence layer: Top Sessions and
//      by-schedule projected-monthly costs, every butler row and session
//      drilling through to /butlers/:name?tab=spend or /sessions/:id.
//
// Controls (ceiling, routing rules) stay on the same surface as the signals
// they govern — noticing a spike and capping the schedule that caused it is
// one continuous motion.
//
// The evidence layer (Top Sessions + by-schedule projected costs) is scoped
// to the same TimeWindowPicker window as the daily chart above it (bu-oaiiw
// backend support: GET /api/spend/top-sessions and GET /api/spend/by-schedule
// now accept from/to, mirroring /api/spend/daily).
// ---------------------------------------------------------------------------

import { useState, useMemo, useRef, useCallback, useEffect } from "react";
import { Link, useSearchParams } from "react-router";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { differenceInCalendarDays, isValid, parseISO, subDays } from "date-fns";

import { Page } from "@/components/ui/page";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { SpendUnavailableFootnote } from "@/components/spend/SpendUnavailableFootnote";
import { SourceDegradedNote } from "@/components/ui/query-boundary";
import { Skeleton } from "@/components/ui/skeleton";
import { Eyebrow } from "@/components/ui/Eyebrow";
import { toast } from "sonner";
import { apiFetch } from "@/api/client";
import {
  useSpendTicker,
  type LiveUnpricedSpendEvent,
} from "@/hooks/use-spend-ticker";
import {
  FLEET_HALT_DISPATCH_ATTEMPTS_QUERY_KEY,
  FLEET_HALT_QUERY_KEY,
  useFleetHaltStatus,
} from "@/hooks/use-fleet-halt";
import { useModelCatalog } from "@/hooks/use-model-catalog";
import { useBusAwarePollInterval } from "@/hooks/use-bus-aware-poll-interval";
import {
  formatCostDate,
  SPEND_UTC_DATE_KEY_TIMEZONE,
  utcDateWindow,
  useSpendSummary,
  useDailySpend,
  useTopSessions,
  useCostsBySchedule,
} from "@/hooks/use-spend";
import {
  isPollingDisabled,
  useTimeWindow,
  OWNER_TZ_DEFAULT,
} from "@/hooks/use-time-window";
import { TimeWindowPicker } from "@/components/workspace/TimeWindowPicker";
import { CostStripeChart } from "@/components/costs/CostStripeChart";
import { SpendVerdictOpener } from "@/components/costs/SpendVerdictOpener";
import { formatCostUsd } from "@/lib/format-cost";
import { cn } from "@/lib/utils";
import { Time } from "@/components/ui/time";
import { PurposeLaneBadge } from "@/components/sessions/PurposeLaneBadge";
import { announce } from "@/lib/shell-announcer";
import { usePageSubject } from "@/lib/page-context.tsx";
import {
  useRegisterCommands,
  type PaletteCommand,
} from "@/lib/command-registry";
import { computeMovers, type Mover } from "@/lib/spend-movers";
import {
  fetchSpendForecast,
  type ForecastData,
  type ForecastDay,
} from "@/lib/spend-forecast";
import type {
  ComplexityTier,
  SpendDivergence,
  UnpricedModelUsage,
} from "@/api/types";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------
// ForecastData/ForecastDay live in lib/spend-forecast.ts so SpendVerdictOpener
// can share the same shape without a page-to-component import cycle.

export interface SpendRule {
  id: string;
  position: number;
  condition: Record<string, unknown>;
  action: Record<string, unknown>;
  saved_7d: number | null;
  created_at: string;
  updated_at: string;
}

function hasExplicitSpendRange(searchParams: URLSearchParams): boolean {
  const from = searchParams.get("from");
  const to = searchParams.get("to");
  if (!from || !to) return false;

  const parsedFrom = parseISO(from);
  const parsedTo = parseISO(to);
  return isValid(parsedFrom) && isValid(parsedTo) && parsedFrom <= parsedTo;
}

/**
 * Spend's implicit range is keyed by the ledger's UTC calendar, whereas the
 * shared time-window hook intentionally retains browser-local serialization
 * for explicit operator ranges. These adapters bridge only that transition:
 * the picker parses a typed UTC key into a UTC instant, then the shared hook
 * receives browser-local midnight for the same key so it writes the intended
 * explicit URL parameters without shifting the untouched edge.
 */
function parseSpendUtcDateKey(dateKey: string): Date {
  return parseISO(`${dateKey}T00:00:00.000Z`);
}

function toExplicitSpendRangeDate(date: Date): Date {
  return parseISO(formatCostDate(date, SPEND_UTC_DATE_KEY_TIMEZONE));
}

export interface BreakdownData {
  by: string;
  breakdown: Record<string, number>;
  // Set only on the "purpose" dimension (bu-og0j2): true when the ledger-backed
  // query failed or the dashboard DB pool is unavailable -- there is no per-butler
  // MCP fallback for this dimension, so an empty breakdown must never be read as
  // "genuinely no purpose-tagged spend this month" (see SourceDegradedNote below).
  source_error?: boolean;
  // Set on the butler/model/feature dimensions (bu-jad4j.3): butlers whose cost
  // source failed and were dropped from the per-butler fan-out. When non-empty the
  // breakdown undercounts, so an empty result must not read as a genuine "$0 month"
  // and a populated result must footnote the missing butlers.
  unavailable_butlers?: string[];
  /** Executed models excluded from the priced subtotal because no price exists. */
  unpriced_models?: UnpricedModelUsage[];
  /** Declared marginal-cost class for model rows, including subscription zeroes. */
  billing_classes?: Record<string, "metered" | "subscription" | "local">;
  divergences?: SpendDivergence[];
  divergence_source_error?: boolean;
  historical_attribution_note?: string | null;
}

// ---------------------------------------------------------------------------
// API helpers
// ---------------------------------------------------------------------------

function fetchBreakdown(
  by: "butler" | "model" | "feature" | "purpose",
): Promise<{ data: BreakdownData }> {
  return apiFetch<{ data: BreakdownData }>(`/spend/breakdown?by=${by}`);
}

function fetchRules(): Promise<{ data: SpendRule[] }> {
  return apiFetch<{ data: SpendRule[] }>("/spend/rules");
}

function updateCeiling(monthly_usd: number): Promise<unknown> {
  return apiFetch("/spend/ceiling", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ monthly_usd }),
  });
}

function deleteRule(id: string): Promise<void> {
  return apiFetch<void>(`/spend/rules/${id}`, { method: "DELETE" });
}

function reorderRule(id: string, position: number): Promise<unknown> {
  return apiFetch(`/spend/rules/${id}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ position }),
  });
}

// Create a routing rule. The shape mirrors the dispatch-time evaluator in
// src/butlers/core/model_routing.py:apply_spend_routing_rules and the enforced
// pydantic schema in butlers.api.routers.spend (SpendRuleCondition / SpendRuleAction,
// extra keys rejected with 422). Condition keys are `butler`, `complexity` (alias
// `tier`), and/or `trigger` (the dispatch trigger_source), ANDed together; an empty
// condition is a catch-all. Action effects: `model` (a priced model_id the matched
// dispatch routes TO) and/or `max_cost_per_call` (a hard per-call USD cap the spawner
// enforces). At least one effect is required. Omitting `position` appends to the end.
function createRule(body: {
  condition: Record<string, unknown>;
  action: Record<string, unknown>;
  /** Omitted by the create form (append). Set only by the delete Undo, which
   *  must land the rule back at the exact position it was removed from -- the
   *  backend shifts `position >= p` down by one, exactly inverting the
   *  compaction DELETE performed (bu-6jv4m.2). */
  position?: number;
}): Promise<{ data: SpendRule }> {
  return apiFetch<{ data: SpendRule }>("/spend/rules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// Canonical complexity tiers (model_routing.Complexity), highest → lowest.
const COMPLEXITY_TIERS: ComplexityTier[] = [
  "reasoning",
  "workhorse",
  "cheap",
  "specialty",
  "local",
  "legacy",
];

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------

function fmtUsdPrecise(n: number): string {
  return `$${n.toFixed(4)}`;
}

/**
 * Projected monthly runs. Kept to one decimal because the number is a cadence,
 * not a count: a weekly schedule fires ~4.3 times an average month, and
 * rounding that to "4" would quietly restate a forecast as an integer fact.
 * Whole-number cadences (daily-of-month, yearly) still read cleanly.
 */
function fmtProjectedRuns(n: number): string {
  return n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(1);
}

function unpricedCallCount(
  models: readonly UnpricedModelUsage[] | undefined,
): number {
  return (models ?? []).reduce((total, model) => total + model.calls, 0);
}

function unpricedModelNames(
  models: readonly UnpricedModelUsage[] | undefined,
): string {
  return (models ?? []).map((model) => model.model).join(", ");
}

function mergeUnpricedModels(
  ledgerModels: readonly UnpricedModelUsage[] | undefined,
  liveEvents: readonly LiveUnpricedSpendEvent[],
): UnpricedModelUsage[] {
  const merged = new Map<string, UnpricedModelUsage>();
  const addUsage = (usage: UnpricedModelUsage) => {
    const previous = merged.get(usage.model);
    merged.set(usage.model, {
      model: usage.model,
      calls: (previous?.calls ?? 0) + usage.calls,
      input_tokens: (previous?.input_tokens ?? 0) + usage.input_tokens,
      output_tokens: (previous?.output_tokens ?? 0) + usage.output_tokens,
      cached_input_tokens:
        (previous?.cached_input_tokens ?? 0) + usage.cached_input_tokens,
      cache_creation_tokens:
        (previous?.cache_creation_tokens ?? 0) + usage.cache_creation_tokens,
    });
  };

  for (const usage of ledgerModels ?? []) addUsage(usage);
  for (const event of liveEvents) addUsage({ ...event, calls: 1 });
  return [...merged.values()];
}

// ---------------------------------------------------------------------------
// Posture — KPI Strip. Hairline-divided, no card chrome. Mega numerals are
// weight 500, tabular. State colour appears only when state demands
// (over-ceiling).
// ---------------------------------------------------------------------------

interface KpiCellProps {
  label: string;
  value: string;
  sub?: string;
  tone?: "fg" | "red";
  testId?: string;
}

function KpiCell({ label, value, sub, tone = "fg", testId }: KpiCellProps) {
  return (
    <div
      className="flex flex-col gap-1.5 px-4 py-3 border-r border-b border-border/60 last:border-r-0 sm:[&:nth-child(2)]:border-r-0 lg:[&:nth-child(2)]:border-r lg:[&:nth-child(4)]:border-r-0"
      data-testid={testId}
    >
      <Eyebrow>{label}</Eyebrow>
      <span
        className={cn(
          "text-[28px] font-medium tracking-tight tabular-nums leading-none",
          tone === "red" ? "text-[var(--red-text)]" : "text-foreground",
        )}
      >
        {value}
      </span>
      {sub && (
        <span className="font-mono text-xs tabular-nums text-muted-foreground leading-tight">
          {sub}
        </span>
      )}
    </div>
  );
}

function KpiStrip({ forecast }: { forecast: ForecastData }) {
  const daysRemaining = forecast.days_in_month - forecast.days_elapsed;
  const unpricedCalls = unpricedCallCount(forecast.unpriced_models);
  const unmeasurableAttempts = forecast.unmeasurable_attempts ?? 0;
  const blindModels = forecast.ceiling_blind_to_unpriced_models ?? 0;
  const pct =
    forecast.ceiling_usd != null && forecast.ceiling_usd > 0
      ? Math.min(
          100,
          Math.round((forecast.mtd_usd / forecast.ceiling_usd) * 100),
        )
      : null;
  const overCeiling =
    forecast.ceiling_usd != null &&
    forecast.projected_eom_usd > forecast.ceiling_usd;

  return (
    <div
      className="grid grid-cols-2 lg:grid-cols-4 border-t border-l border-border/60"
      data-testid="kpi-strip"
    >
      <KpiCell
        testId="kpi-mtd"
        label="MTD Spend"
        value={formatCostUsd(forecast.mtd_usd)}
        sub={[
          `${forecast.days_elapsed} day${forecast.days_elapsed === 1 ? "" : "s"} elapsed`,
          unmeasurableAttempts > 0
            ? `${unmeasurableAttempts.toLocaleString()} attempts unpriced`
            : null,
          unpricedCalls > 0
            ? `excludes ${unpricedCalls.toLocaleString()} unpriced calls`
            : null,
        ]
          .filter(Boolean)
          .join(" · ")}
      />
      <KpiCell
        testId="kpi-projected-eom"
        label="Projected EOM"
        value={formatCostUsd(forecast.projected_eom_usd)}
        tone={overCeiling ? "red" : "fg"}
        sub={`${daysRemaining} day${daysRemaining === 1 ? "" : "s"} remaining`}
      />
      <KpiCell
        testId="kpi-ceiling"
        label="Monthly Ceiling"
        value={
          forecast.ceiling_usd != null
            ? formatCostUsd(forecast.ceiling_usd)
            : "—"
        }
        sub={
          blindModels > 0
            ? `blind to ${blindModels} unpriced model${blindModels === 1 ? "" : "s"}`
            : pct != null
              ? `${pct}% used`
              : undefined
        }
      />
      <KpiCell
        testId="kpi-days-in-month"
        label="Days in Month"
        value={String(forecast.days_in_month)}
        sub={`${forecast.days_elapsed} elapsed / ${daysRemaining} left`}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Posture — hand-rolled SVG forecast chart [§5.5 — no chart library].
//
// Solid polyline = MTD actuals (projected=false)
// Dashed polyline = projected from today to EOM (projected=true)
// Hairline horizontal line = monthly ceiling
// ---------------------------------------------------------------------------

const CHART_W = 800;
const CHART_H = 200;
const CHART_PAD = { top: 16, right: 24, bottom: 32, left: 56 };

/**
 * Daily-spend poll fallback used by this page (bu-ep4ks.15). Explicitly
 * overrides useDailySpend's own bus-aware default -- "daily-costs" IS
 * bus-covered (spendPatch, event-cache-registry.ts), so this fixed 60s only
 * governs the gap between bus events, not staleness beyond that. Preserved
 * as-is (pre-existing behavior); not reclassified onto useBusAwarePollInterval
 * here, which would be a cadence behavior change outside this coverage pass.
 */
const SPEND_DAILY_POLL_OVERRIDE_MS = 60_000;

interface ForecastChartProps {
  days: ForecastDay[];
  ceiling_usd: number | null;
}

function ForecastChart({ days, ceiling_usd }: ForecastChartProps) {
  if (days.length === 0) return null;

  const innerW = CHART_W - CHART_PAD.left - CHART_PAD.right;
  const innerH = CHART_H - CHART_PAD.top - CHART_PAD.bottom;

  const maxCost = Math.max(
    ...days.map((d) => d.cost_usd),
    ceiling_usd ?? 0,
    0.001,
  );
  const scaleX = (i: number) =>
    CHART_PAD.left + (i / (days.length - 1 || 1)) * innerW;
  const scaleY = (v: number) => CHART_PAD.top + innerH - (v / maxCost) * innerH;

  // Split into actual vs projected segments
  const actualDays = days.filter((d) => !d.projected);
  const projectedDays = days.filter((d) => d.projected);

  // Find index of first projected day to connect line segments
  const firstProjIdx = days.findIndex((d) => d.projected);

  function toPoints(subset: ForecastDay[], offset = 0) {
    return subset
      .map(
        (d, i) =>
          `${scaleX(i + offset).toFixed(1)},${scaleY(d.cost_usd).toFixed(1)}`,
      )
      .join(" ");
  }

  // Y-axis ticks
  const tickCount = 4;
  const yTicks = Array.from(
    { length: tickCount + 1 },
    (_, i) => (maxCost * i) / tickCount,
  );

  // X-axis labels: first day of month + today + last day
  const xLabels: Array<{ i: number; label: string }> = [];
  if (days.length > 0) xLabels.push({ i: 0, label: days[0].date.slice(8) });
  if (firstProjIdx > 0) xLabels.push({ i: firstProjIdx - 1, label: "today" });
  if (days.length > 1)
    xLabels.push({
      i: days.length - 1,
      label: days[days.length - 1].date.slice(8),
    });

  return (
    <svg
      viewBox={`0 0 ${CHART_W} ${CHART_H}`}
      width="100%"
      style={{ maxHeight: CHART_H }}
      aria-label="Spend forecast chart"
    >
      {/* Y-axis gridlines + labels */}
      {yTicks.map((v, i) => {
        const y = scaleY(v);
        return (
          <g key={i}>
            <line
              x1={CHART_PAD.left}
              y1={y}
              x2={CHART_W - CHART_PAD.right}
              y2={y}
              stroke="currentColor"
              strokeOpacity={0.08}
              strokeWidth={1}
            />
            <text
              x={CHART_PAD.left - 6}
              y={y}
              textAnchor="end"
              dominantBaseline="middle"
              fontSize={10}
              fill="currentColor"
              fillOpacity={0.5}
            >
              {formatCostUsd(v)}
            </text>
          </g>
        );
      })}

      {/* Monthly ceiling hairline */}
      {ceiling_usd != null && ceiling_usd > 0 && (
        <line
          x1={CHART_PAD.left}
          y1={scaleY(ceiling_usd)}
          x2={CHART_W - CHART_PAD.right}
          y2={scaleY(ceiling_usd)}
          stroke="var(--red)"
          strokeOpacity={0.6}
          strokeWidth={1}
          strokeDasharray="4 2"
        />
      )}

      {/* Actual spend — solid line */}
      {actualDays.length > 1 && (
        <polyline
          points={toPoints(actualDays, 0)}
          fill="none"
          stroke="var(--primary)"
          strokeWidth={2}
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      )}

      {/* Projected spend — dashed line, connected from last actual */}
      {projectedDays.length > 0 && firstProjIdx >= 0 && (
        <polyline
          points={
            actualDays.length > 0
              ? `${scaleX(firstProjIdx - 1).toFixed(1)},${scaleY(actualDays[actualDays.length - 1].cost_usd).toFixed(1)} ` +
                toPoints(projectedDays, firstProjIdx)
              : toPoints(projectedDays, firstProjIdx)
          }
          fill="none"
          stroke="var(--primary)"
          strokeOpacity={0.5}
          strokeWidth={2}
          strokeDasharray="6 4"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      )}

      {/* X-axis labels */}
      {xLabels.map(({ i, label }) => (
        <text
          key={label}
          x={scaleX(i)}
          y={CHART_H - 6}
          textAnchor="middle"
          fontSize={10}
          fill="currentColor"
          fillOpacity={0.5}
        >
          {label}
        </text>
      ))}
    </svg>
  );
}

// ---------------------------------------------------------------------------
// Posture — ceiling edit (inline)
// ---------------------------------------------------------------------------

function CeilingEdit({
  currentCeiling,
  currentMtdUsd,
}: {
  currentCeiling: number | null;
  /** Null means the ledger-backed MTD source is unavailable; zero is a real value. */
  currentMtdUsd: number | null;
}) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(String(currentCeiling ?? ""));
  const editButtonRef = useRef<HTMLButtonElement | null>(null);
  const restoreFocusOnExitRef = useRef(false);
  const [pendingConfirmation, setPendingConfirmation] = useState<{
    ceiling: number;
    mtd: number;
  } | null>(null);

  const mutation = useMutation({
    mutationFn: (usd: number) => updateCeiling(usd),
    onSuccess: (_data, usd) => {
      queryClient.invalidateQueries({ queryKey: ["spend-forecast"] });
      queryClient.invalidateQueries({
        queryKey: FLEET_HALT_DISPATCH_ATTEMPTS_QUERY_KEY,
      });
      queryClient.invalidateQueries({ queryKey: FLEET_HALT_QUERY_KEY });
      setValue(String(usd));
      setPendingConfirmation(null);
      restoreFocusOnExitRef.current = true;
      setEditing(false);
      toast.success("Monthly ceiling updated");
    },
    onError: () => toast.error("Failed to update ceiling"),
  });

  const cancelEditing = () => {
    if (mutation.isPending) return;
    setValue(String(currentCeiling ?? ""));
    setPendingConfirmation(null);
    restoreFocusOnExitRef.current = true;
    setEditing(false);
  };

  useEffect(() => {
    if (editing || !restoreFocusOnExitRef.current) return;
    restoreFocusOnExitRef.current = false;
    editButtonRef.current?.focus();
  }, [editing]);

  const restoreEditButtonFocus = (event: Event) => {
    event.preventDefault();
    const editButton = editButtonRef.current;
    if (!editButton || !document.contains(editButton)) return;
    editButton.focus();
  };

  const save = () => {
    if (mutation.isPending) return;
    const parsed = parseFloat(value);
    if (Number.isNaN(parsed) || parsed <= 0) {
      toast.error("Enter a positive amount");
      return;
    }
    if (currentMtdUsd == null) {
      toast.error(
        "Monthly spend is unavailable; try again when the forecast recovers",
      );
      return;
    }
    if (parsed <= currentMtdUsd) {
      setPendingConfirmation({ ceiling: parsed, mtd: currentMtdUsd });
      return;
    }
    mutation.mutate(parsed);
  };

  if (!editing) {
    return (
      <Button
        ref={editButtonRef}
        variant="outline"
        size="sm"
        className="text-xs h-7"
        onClick={() => {
          setValue(String(currentCeiling ?? ""));
          setEditing(true);
        }}
      >
        {currentCeiling != null
          ? `Edit ceiling (${formatCostUsd(currentCeiling)})`
          : "Set ceiling"}
      </Button>
    );
  }

  return (
    <div className="flex items-center gap-2">
      <span className="text-xs text-muted-foreground">$</span>
      <input
        type="number"
        className="w-24 text-xs border rounded px-2 py-1 bg-background tabular-nums"
        value={value}
        min="0.01"
        step="0.01"
        aria-label="Monthly ceiling (USD)"
        onChange={(e) => setValue(e.target.value)}
        onFocus={(event) => event.currentTarget.select()}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            save();
          } else if (event.key === "Escape") {
            event.preventDefault();
            cancelEditing();
          }
        }}
        autoFocus
      />
      <Button
        size="sm"
        className="text-xs h-7"
        disabled={mutation.isPending || currentMtdUsd == null}
        onClick={save}
      >
        Save
      </Button>
      <Button
        variant="ghost"
        size="sm"
        className="text-xs h-7"
        disabled={mutation.isPending}
        onClick={cancelEditing}
      >
        Cancel
      </Button>
      {pendingConfirmation && (
        <ConfirmDialog
          open
          onOpenChange={(open) => {
            if (!open && !mutation.isPending) cancelEditing();
          }}
          title="Set a ceiling at or below current spend?"
          description={`This is at/below month-to-date spend of ${formatCostUsd(pendingConfirmation.mtd)} and will immediately deny every butler dispatch fleet-wide.`}
          confirmLabel="Set ceiling"
          pendingLabel="Saving…"
          cancelLabel="Keep current ceiling"
          variant="destructive"
          pending={mutation.isPending}
          onConfirm={() => {
            // The forecast may degrade while the confirmation is open. Never
            // let a stale dialog bypass the unavailable-MTD save guard.
            if (currentMtdUsd == null) {
              toast.error(
                "Monthly spend is unavailable; try again when the forecast recovers",
              );
              return;
            }
            mutation.mutate(pendingConfirmation.ceiling);
          }}
          onCloseAutoFocus={restoreEditButtonFocus}
          testId="spend-ceiling-confirm-dialog"
        />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// What changed — Movers strip: ranked butler spend deltas vs the prior
// window of equal length. computeMovers/Mover now live in lib/spend-movers.ts
// so the SpendVerdictOpener page opener (bu-qvnce.9) shares the exact same
// honest-delta logic instead of duplicating it.
// ---------------------------------------------------------------------------

function MoverChip({ mover }: { mover: Mover }) {
  const up = mover.delta > 0;
  return (
    <Link
      to={`/butlers/${mover.name}?tab=spend`}
      className="flex items-center gap-2 border border-border/60 px-3 py-2 hover:bg-muted/40"
      data-testid="mover-chip"
    >
      <span
        className={cn(
          "shrink-0 h-2 w-2 rounded-full",
          up ? "bg-[var(--red)]" : "bg-[var(--green)]",
        )}
        aria-hidden
      />
      <span className="flex flex-col gap-0.5">
        <span className="font-mono text-xs">{mover.name}</span>
        <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
          {up ? "+" : "−"}
          {formatCostUsd(Math.abs(mover.delta))}
          {mover.prior === 0
            ? " · new"
            : mover.current === 0
              ? " · stopped"
              : ""}
        </span>
      </span>
    </Link>
  );
}

function MoversStrip({
  current,
  prior,
  windowDays,
  isLoading,
  isError,
  unavailableButlers,
  unpricedModels,
}: {
  current: Record<string, number>;
  prior: Record<string, number>;
  windowDays: number;
  isLoading: boolean;
  isError: boolean;
  unavailableButlers: ReadonlySet<string>;
  unpricedModels: readonly UnpricedModelUsage[];
}) {
  const coverageIncomplete = unpricedModels.length > 0;
  const unpricedNames = Array.from(
    new Set(unpricedModels.map(({ model }) => model)),
  ).sort();
  const movers = useMemo(
    () =>
      coverageIncomplete
        ? []
        : computeMovers(current, prior, unavailableButlers),
    [coverageIncomplete, current, prior, unavailableButlers],
  );

  return (
    <section className="border border-border" data-testid="movers-strip">
      <div className="flex flex-col gap-1 px-4 py-3 border-b border-border">
        <Eyebrow>Movers</Eyebrow>
        <p className="text-xs text-muted-foreground">
          Ranked butler spend deltas vs the prior {windowDays}-day window.
        </p>
      </div>
      <div className="p-4 flex flex-col gap-3">
        {isLoading ? (
          <div className="flex gap-2">
            {[1, 2, 3].map((i) => (
              <Skeleton key={i} className="h-12 w-32" />
            ))}
          </div>
        ) : isError ? (
          <SourceDegradedNote
            label="Movers"
            detail="spend comparison unavailable"
          />
        ) : coverageIncomplete ? (
          <SourceDegradedNote
            label="Movers"
            detail={`spend comparison incomplete: ${unpricedNames.length} unpriced model${unpricedNames.length === 1 ? "" : "s"} (${unpricedNames.join(", ")})`}
          />
        ) : movers.length === 0 ? (
          <p className="font-serif italic text-muted-foreground text-sm">
            No spend change vs the prior window.
          </p>
        ) : (
          <div className="flex flex-wrap gap-2">
            {movers.map((m) => (
              <MoverChip key={m.name} mover={m} />
            ))}
          </div>
        )}
        {!isLoading &&
          !isError &&
          !coverageIncomplete &&
          unavailableButlers.size > 0 && (
            <SourceDegradedNote
              label="Movers"
              detail={`excluded from comparison, cost source unavailable: ${Array.from(unavailableButlers).join(", ")}`}
            />
          )}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// What changed — breakdown bars (CSS only, no chart lib)
// ---------------------------------------------------------------------------

interface BreakdownBarProps {
  label: string;
  value: number | null;
  maxValue: number;
  href?: string;
  billingClass?: "metered" | "subscription" | "local";
}

function BreakdownBar({
  label,
  value,
  maxValue,
  href,
  billingClass,
}: BreakdownBarProps) {
  const isUnpriced = value === null;
  const pct = !isUnpriced && maxValue > 0 ? (value / maxValue) * 100 : 0;
  const labelEl = href ? (
    <Link
      to={href}
      className="w-40 truncate text-muted-foreground font-mono text-xs hover:underline"
    >
      {label}
    </Link>
  ) : (
    <span className="w-40 truncate text-muted-foreground font-mono text-xs">
      {label}
    </span>
  );
  return (
    <div className="flex items-center gap-3 text-sm">
      {labelEl}
      <div className="flex-1 h-2 rounded-full bg-muted overflow-hidden">
        <div
          className="h-full bg-primary rounded-full"
          style={{ width: `${pct.toFixed(1)}%` }}
        />
      </div>
      <span className="w-36 text-right tabular-nums text-xs">
        {isUnpriced ? (
          <span aria-label="unpriced">{"—"}/unpriced</span>
        ) : (
          fmtUsdPrecise(value)
        )}
        {billingClass === "subscription" && " · subscription"}
        {billingClass === "local" && " · local"}
      </span>
    </div>
  );
}

type BreakdownBy = "butler" | "model" | "feature" | "purpose";

function BreakdownSection() {
  const [by, setBy] = useState<BreakdownBy>("butler");
  // Live path: spendPatch invalidates ["spend-breakdown"] on every spend
  // call event (bu-01r64.4, see event-cache-registry.ts) -- previously a
  // bespoke, throttled useEffect in the page's root component did this by
  // hand. The poll below is now a bus-aware reconciliation sweep, not the
  // primary update path.
  const refetchInterval = useBusAwarePollInterval();
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["spend-breakdown", by],
    queryFn: () => fetchBreakdown(by),
    refetchInterval,
  });

  const entries = useMemo(() => {
    const breakdown = data?.data?.breakdown ?? {};
    const priced = Object.entries(breakdown).map(([label, value]) => ({
      label,
      value,
    }));
    const unpriced =
      by === "model"
        ? (data?.data?.unpriced_models ?? [])
            .filter((model) => !(model.model in breakdown))
            .map((model) => ({ label: model.model, value: null }))
        : [];
    return [...priced.sort((a, b) => b.value - a.value), ...unpriced];
  }, [by, data]);
  const maxValue = Math.max(0, ...entries.map((entry) => entry.value ?? 0));
  const sourceError = data?.data?.source_error === true;
  const divergenceCount = data?.data?.divergences?.length ?? 0;
  // butler/model/feature dimensions name any butler dropped from the fan-out in
  // `unavailable_butlers` (purpose uses `source_error` above instead). When
  // non-empty the breakdown undercounts, so an empty result is an outage — not a
  // genuine "$0 month" — and a populated one must footnote the missing butlers
  // (bu-jad4j.3).
  const unavailableButlers =
    by === "purpose" ? [] : (data?.data?.unavailable_butlers ?? []);

  return (
    <section className="border border-border">
      <div className="flex items-center justify-between gap-2 px-4 py-3 border-b border-border">
        <Eyebrow>Spend Breakdown · 30d</Eyebrow>
        <div className="flex gap-1">
          {(["butler", "model", "feature", "purpose"] as BreakdownBy[]).map(
            (dim) => (
              <Button
                key={dim}
                variant={by === dim ? "default" : "ghost"}
                size="sm"
                className="h-6 px-2 font-mono text-[10px] uppercase tracking-widest"
                onClick={() => setBy(dim)}
              >
                {dim}
              </Button>
            ),
          )}
        </div>
      </div>
      <div className="p-4">
        {isLoading ? (
          <div className="space-y-2">
            {[1, 2, 3].map((i) => (
              <Skeleton key={i} className="h-4 w-full" />
            ))}
          </div>
        ) : isError && entries.length === 0 ? (
          // A failed breakdown query must not fall through to "No spend has
          // been recorded yet." — an outage would read as a genuine $0 month
          // (bu-mkd5r, three-way state contract). Only when nothing is cached:
          // a background-refetch error keeps the last-good breakdown visible.
          <SourceDegradedNote
            label="Spend breakdown"
            detail="unavailable"
            onRetry={() => void refetch()}
          />
        ) : sourceError ? (
          <SourceDegradedNote
            label={by === "purpose" ? "Purpose breakdown" : "Spend breakdown"}
            detail="ledger source unavailable"
          />
        ) : entries.length === 0 && unavailableButlers.length > 0 ? (
          // Empty because butlers dropped out of the fan-out, not a genuine $0
          // month — name them rather than the calm "nothing recorded" line
          // (bu-jad4j.3).
          <SpendUnavailableFootnote
            label="Spend breakdown"
            butlers={unavailableButlers}
            variant="empty"
            testId="breakdown-unavailable"
          />
        ) : entries.length === 0 ? (
          <p className="font-serif italic text-muted-foreground text-sm">
            No spend has been recorded yet.
          </p>
        ) : (
          <div className="space-y-2">
            {entries.map(({ label, value }) => (
              <BreakdownBar
                key={label}
                label={label}
                value={value}
                maxValue={maxValue}
                href={
                  by === "butler" ? `/butlers/${label}?tab=spend` : undefined
                }
                billingClass={data?.data?.billing_classes?.[label]}
              />
            ))}
            {(data?.data?.unpriced_models?.length ?? 0) > 0 && (
              <SourceDegradedNote
                label="Spend breakdown"
                detail={`excludes ${unpricedCallCount(data?.data?.unpriced_models).toLocaleString()} unpriced calls (${unpricedModelNames(data?.data?.unpriced_models)})`}
                testId="breakdown-unpriced"
              />
            )}
            {divergenceCount > 0 && (
              <SourceDegradedNote
                label="Spend breakdown"
                detail={`ledger/session token drift in ${divergenceCount} day-butler bucket${divergenceCount === 1 ? "" : "s"}`}
                testId="breakdown-divergence"
              />
            )}
            {data?.data?.divergence_source_error && (
              <SourceDegradedNote
                label="Spend breakdown"
                detail="session-to-ledger comparison unavailable"
                testId="breakdown-divergence-source-error"
              />
            )}
            {data?.data?.historical_attribution_note && (
              <SourceDegradedNote
                label="Historical attribution"
                detail={data.data.historical_attribution_note}
                testId="breakdown-historical-attribution"
              />
            )}
            {unavailableButlers.length > 0 && (
              // Populated but partial: some butlers are absent from the bars.
              <SpendUnavailableFootnote
                label="Spend breakdown"
                butlers={unavailableButlers}
                variant="partial"
                testId="breakdown-unavailable"
              />
            )}
          </div>
        )}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// Why — evidence layer: Top Sessions + by-schedule projected costs, both
// scoped to the same [from, to] window as the daily chart's TimeWindowPicker
// (bu-oaiiw).
// ---------------------------------------------------------------------------

function TopSessionsSection({
  from,
  to,
  dateKeyTimezone,
}: {
  from: Date;
  to: Date;
  dateKeyTimezone?: string;
}) {
  const { data, isLoading, isError } = useTopSessions(
    10,
    from,
    to,
    dateKeyTimezone,
  );
  const sessions = data?.data ?? [];
  // Butlers dropped from the top-sessions fan-out (meta.unavailable_butlers).
  // When non-empty the ranking omits their sessions, so an empty table is an
  // outage — not "genuinely no expensive sessions" — and a populated one must
  // footnote the missing butlers (bu-jad4j.3).
  const unavailableButlers = data?.meta?.unavailable_butlers ?? [];

  return (
    <section
      className="border border-border"
      data-testid="top-sessions-section"
    >
      <div className="flex flex-col gap-1 px-4 py-3 border-b border-border">
        <Eyebrow>Most Expensive Sessions</Eyebrow>
        <p className="text-xs text-muted-foreground">
          Top sessions by cost, {formatCostDate(from, dateKeyTimezone)} –{" "}
          {formatCostDate(to, dateKeyTimezone)}. Click through to session
          detail.
        </p>
      </div>
      <div className="p-4">
        {isLoading ? (
          <div className="space-y-2">
            {[1, 2, 3].map((i) => (
              <Skeleton key={i} className="h-6 w-full" />
            ))}
          </div>
        ) : isError && !data ? (
          <p className="text-sm text-muted-foreground">
            Failed to load top sessions.
          </p>
        ) : (
          <>
            {/* A background refetch failing must not clobber good cached rows
                with an error line -- keep showing the last-loaded data and
                flag it as stale instead (bu-ep4ks.5). */}
            {isError && (
              <SourceDegradedNote
                className="mb-3"
                label="Top sessions"
                detail="showing last loaded data; refresh failed"
                testId="top-sessions-stale"
              />
            )}
            {sessions.length === 0 && unavailableButlers.length > 0 ? (
              // Empty because butlers dropped out of the fan-out, not a genuine
              // absence of expensive sessions — name them (bu-jad4j.3).
              <SpendUnavailableFootnote
                label="Top sessions"
                butlers={unavailableButlers}
                variant="empty"
                testId="top-sessions-unavailable"
              />
            ) : sessions.length === 0 ? (
              <p className="font-serif italic text-muted-foreground text-sm">
                No session data available.
              </p>
            ) : (
              <div className="flex flex-col gap-3">
                <Table>
                  <TableHeader>
                    <TableRow className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Butler
                      </TableHead>
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Model
                      </TableHead>
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Purpose
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Tokens
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Cost
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        When
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {sessions.map((s) => (
                      <TableRow
                        key={s.session_id}
                        className="border-border/60 hover:bg-muted/30"
                      >
                        <TableCell className="py-2 px-2">
                          <Link
                            to={`/butlers/${s.butler}?tab=spend`}
                            className="hover:underline"
                          >
                            {s.butler}
                          </Link>
                        </TableCell>
                        <TableCell className="py-2 px-2 text-muted-foreground text-xs">
                          {s.model}
                        </TableCell>
                        <TableCell className="py-2 px-2">
                          <PurposeLaneBadge lane={s.purpose_lane} />
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right tabular-nums text-xs">
                          {s.input_tokens.toLocaleString()} /{" "}
                          {s.output_tokens.toLocaleString()}
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right tabular-nums font-medium">
                          {formatCostUsd(s.cost_usd)}
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right text-xs text-muted-foreground">
                          <Link
                            to={`/sessions/${s.session_id}`}
                            className="hover:underline"
                          >
                            <Time
                              value={s.started_at}
                              mode="absolute"
                              precision="minute"
                              compact
                            />
                          </Link>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {unavailableButlers.length > 0 && (
                  // Populated but partial: some butlers' sessions are absent from
                  // the ranking.
                  <SpendUnavailableFootnote
                    label="Top sessions"
                    butlers={unavailableButlers}
                    variant="partial"
                    testId="top-sessions-unavailable"
                  />
                )}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function ByScheduleSection({
  from,
  to,
  dateKeyTimezone,
}: {
  from: Date;
  to: Date;
  dateKeyTimezone?: string;
}) {
  const { data, isLoading, isError } = useCostsBySchedule(
    from,
    to,
    dateKeyTimezone,
  );
  const schedules = data?.data ?? [];
  // Butlers dropped from the by-schedule fan-out (meta.unavailable_butlers).
  // When non-empty the ranking omits their schedules, so an empty table is an
  // outage — not "genuinely no scheduled-task cost data" — and a populated one
  // must footnote the missing butlers (bu-h3ej9).
  const unavailableButlers = data?.meta?.unavailable_butlers ?? [];
  // The basis is a constant of the estimator, not a property of any one
  // schedule, so the API states it once on the envelope and so does the table.
  const forecastBasis = data?.meta?.forecast_basis ?? "";

  return (
    <section className="border border-border" data-testid="by-schedule-section">
      <div className="flex flex-col gap-1 px-4 py-3 border-b border-border">
        <Eyebrow>By Schedule</Eyebrow>
        <p className="text-xs text-muted-foreground">
          What each cron job actually cost between{" "}
          {formatCostDate(from, dateKeyTimezone)} and{" "}
          {formatCostDate(to, dateKeyTimezone)}, and what its cadence projects
          for a month.
        </p>
      </div>
      <div className="p-4">
        {isLoading ? (
          <div className="space-y-2">
            {[1, 2].map((i) => (
              <Skeleton key={i} className="h-6 w-full" />
            ))}
          </div>
        ) : isError && !data ? (
          <p className="text-sm text-muted-foreground">
            Failed to load schedule costs.
          </p>
        ) : (
          <>
            {/* A background refetch failing must not clobber good cached rows
                with an error line -- keep showing the last-loaded data and
                flag it as stale instead (bu-ep4ks.5). */}
            {isError && (
              <SourceDegradedNote
                className="mb-3"
                label="Schedule costs"
                detail="showing last loaded data; refresh failed"
                testId="by-schedule-stale"
              />
            )}
            {schedules.length === 0 && unavailableButlers.length > 0 ? (
              // Empty because butlers dropped out of the fan-out, not a genuine
              // absence of scheduled-task cost data — name them (bu-h3ej9).
              <SpendUnavailableFootnote
                label="Schedule costs"
                butlers={unavailableButlers}
                variant="empty"
                testId="by-schedule-unavailable"
              />
            ) : schedules.length === 0 ? (
              <p className="font-serif italic text-muted-foreground text-sm">
                No scheduled-task cost data available.
              </p>
            ) : (
              <div className="flex flex-col gap-3">
                <Table>
                  <TableHeader>
                    {/* Two column groups, visibly separated: what was measured
                        over the selected range, and what the cron cadence
                        forecasts. Collapsing them into one undifferentiated row
                        is how a projection gets read as history (bu-6jv4m.2). */}
                    <TableRow className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
                      <TableHead
                        className="py-1.5 px-2 font-normal"
                        colSpan={3}
                      />
                      <TableHead
                        className="text-right py-1.5 px-2 font-normal"
                        colSpan={3}
                        data-testid="by-schedule-measured-group"
                      >
                        Measured · selected range
                      </TableHead>
                      <TableHead
                        className="text-right py-1.5 px-2 font-normal border-l border-border/60"
                        colSpan={2}
                        data-testid="by-schedule-forecast-group"
                      >
                        Forecast · per month
                      </TableHead>
                    </TableRow>
                    <TableRow className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Schedule
                      </TableHead>
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Butler
                      </TableHead>
                      <TableHead className="text-left py-2 px-2 font-normal">
                        Cron
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Runs
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Cost
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Avg/run
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal border-l border-border/60">
                        Runs
                      </TableHead>
                      <TableHead className="text-right py-2 px-2 font-normal">
                        Cost
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {schedules.map((s) => (
                      <TableRow
                        key={`${s.butler}-${s.schedule_name}`}
                        className={`border-border/60 hover:bg-muted/30${s.retired ? " opacity-60" : ""}`}
                      >
                        <TableCell className="py-2 px-2 font-mono text-xs">
                          {s.schedule_name}
                          {/* A retired schedule keeps its measured history but
                              can never recur -- named so it never reads as a
                              live future cost (bu-2jtfw.4). */}
                          {s.retired && (
                            <span
                              className="ml-1.5 font-serif italic text-[10px] text-muted-foreground"
                              data-testid={`schedule-retired-${s.butler}-${s.schedule_name}`}
                            >
                              retired
                            </span>
                          )}
                        </TableCell>
                        <TableCell className="py-2 px-2">
                          <Link
                            to={`/butlers/${s.butler}?tab=spend`}
                            className="hover:underline"
                          >
                            {s.butler}
                          </Link>
                        </TableCell>
                        <TableCell className="py-2 px-2 text-muted-foreground text-xs">
                          {s.cron}
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right tabular-nums text-xs">
                          {s.total_runs}
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right tabular-nums text-xs">
                          {formatCostUsd(s.total_cost_usd)}
                        </TableCell>
                        <TableCell className="py-2 px-2 text-right tabular-nums text-xs">
                          {formatCostUsd(s.avg_cost_per_run)}
                        </TableCell>
                        {/* An unprojectable cadence renders an em dash, never
                            "$0.00" -- "we cannot forecast this" and "this is
                            free" are different claims (bu-6jv4m.2). */}
                        <TableCell
                          className="py-2 px-2 text-right tabular-nums text-xs border-l border-border/60"
                          data-testid={`schedule-projected-runs-${s.butler}-${s.schedule_name}`}
                        >
                          {s.projected_monthly_runs > 0
                            ? fmtProjectedRuns(s.projected_monthly_runs)
                            : "—"}
                        </TableCell>
                        <TableCell
                          className="py-2 px-2 text-right tabular-nums font-medium"
                          data-testid={`schedule-projected-cost-${s.butler}-${s.schedule_name}`}
                        >
                          {s.projected_monthly_runs > 0 && s.projected_monthly_usd != null
                            ? formatCostUsd(s.projected_monthly_usd)
                            : "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                {/* The forecast basis, stated by the API rather than assumed
                    here -- the defect this replaced was an unstated x30
                    (bu-6jv4m.2). */}
                {forecastBasis && (
                  <p
                    className="font-serif italic text-[11px] leading-relaxed text-muted-foreground"
                    data-testid="by-schedule-forecast-basis"
                  >
                    {forecastBasis}
                  </p>
                )}
                {unavailableButlers.length > 0 && (
                  // Populated but partial: some butlers' schedules are absent from
                  // the ranking (bu-h3ej9).
                  <SpendUnavailableFootnote
                    label="Schedule costs"
                    butlers={unavailableButlers}
                    variant="partial"
                    testId="by-schedule-unavailable"
                  />
                )}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// Controls — routing rules table (drag-to-reorder)
// ---------------------------------------------------------------------------

// Render a condition/action JSONB object as labelled chips instead of raw JSON, so
// the table reflects the same structured vocabulary the editor produces.
function fmtConstraintValue(value: unknown): string {
  if (Array.isArray(value)) return value.map((v) => String(v)).join(" | ");
  return String(value);
}

function conditionChips(
  condition: Record<string, unknown>,
): { label: string; value: string }[] {
  const order = ["butler", "complexity", "tier", "trigger", "purpose"];
  const keys = Object.keys(condition).sort(
    (a, b) => order.indexOf(a) - order.indexOf(b) || a.localeCompare(b),
  );
  return keys.map((k) => ({
    label: k,
    value: fmtConstraintValue(condition[k]),
  }));
}

function actionChips(
  action: Record<string, unknown>,
): { label: string; value: string }[] {
  const chips: { label: string; value: string }[] = [];
  if (action.model != null)
    chips.push({ label: "model", value: String(action.model) });
  if (action.max_cost_per_call != null)
    chips.push({ label: "cap", value: `$${Number(action.max_cost_per_call)}` });
  // Surface any unrecognized keys verbatim so nothing is silently hidden.
  for (const [k, v] of Object.entries(action)) {
    if (k === "model" || k === "max_cost_per_call") continue;
    chips.push({ label: k, value: fmtConstraintValue(v) });
  }
  return chips;
}

function RuleChips({
  entries,
  emptyLabel,
}: {
  entries: { label: string; value: string }[];
  emptyLabel: string;
}) {
  if (entries.length === 0) {
    return (
      <span className="text-xs italic text-muted-foreground">{emptyLabel}</span>
    );
  }
  return (
    <div className="flex flex-wrap gap-1">
      {entries.map((e) => (
        <span
          key={e.label}
          className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 text-xs"
        >
          <span className="font-mono text-[10px] uppercase tracking-[0.1em] text-muted-foreground">
            {e.label}
          </span>
          <span className="font-mono">{e.value}</span>
        </span>
      ))}
    </div>
  );
}

interface RulesTableProps {
  rules: SpendRule[];
  /** Called only after the owner confirms, with the whole rule -- the caller
   *  needs its condition/action/position to offer an exact-order Undo. Must
   *  settle: the dialog closes when it resolves and stays open when it
   *  rejects, so a failed delete can be retried or backed out of. */
  onDelete: (rule: SpendRule) => Promise<unknown>;
  /** True while the confirmed delete is in flight. */
  isDeleting?: boolean;
  onReorder: (id: string, newPosition: number) => void;
  /** True while a reorder mutation is in flight -- arrow-key moves are
   *  suspended so a fast double-press can't race the server's response with
   *  a stale `rule.position` (bu-mmdef, keyboard chassis remainder). */
  isReordering?: boolean;
}

// Keyboard reorder (bu-mmdef, keyboard chassis remainder -- SpendPage's
// routing-rules table was drag-only, cut from #3586's scope for its distinct
// interaction model). Standard grab/move/drop pattern: focus a row, Space or
// Enter grabs it, Up/Down arrows move it one position at a time (each move is
// a real `onReorder` call -- the same mutation the drag handler already
// drives, so there is no separate optimistic-vs-server state to keep in
// sync), Space or Enter drops it in place, Escape cancels and restores the
// row to the position it was grabbed from. Every state change is announced
// through the shell's shared sr-only live region (`announce`, bu-qvnce.10 --
// same mechanism NewEventsPill and EntityDetailPage's merge banner already
// use) since this row-level state change has no other accessible signal.
function RulesTable({
  rules,
  onDelete,
  isDeleting = false,
  onReorder,
  isReordering = false,
}: RulesTableProps) {
  const dragIdRef = useRef<string | null>(null);
  const [grabbedId, setGrabbedId] = useState<string | null>(null);
  const grabOriginRef = useRef<number | null>(null);
  const movedDuringGrabRef = useRef<boolean>(false);

  // Deletion is gated behind a confirm that shows the owner exactly what the
  // rule matches, what it does, where it sits in the first-match order, and
  // which rule inherits its traffic (bu-6jv4m.2). Remove used to fire the
  // mutation on the click itself.
  const [pendingDelete, setPendingDelete] = useState<SpendRule | null>(null);
  const deleteTriggerRef = useRef<HTMLButtonElement | null>(null);
  // Activating confirm is synchronous, but `isDeleting` cannot become true
  // until React re-renders -- so three activations in one tick would all see a
  // still-enabled button and fire three DELETEs. The ref closes that window
  // within the tick; `isDeleting` handles the visible pending state.
  const deleteInFlightRef = useRef(false);

  function requestDelete(rule: SpendRule, trigger: HTMLButtonElement) {
    deleteTriggerRef.current = trigger;
    deleteInFlightRef.current = false;
    setPendingDelete(rule);
  }

  function closeDeleteDialog(open: boolean) {
    // Escape and outside-dismiss route through here too; a delete already on
    // the wire must not be abandoned mid-flight with the dialog gone.
    if (open || deleteInFlightRef.current) return;
    setPendingDelete(null);
  }

  async function confirmDelete(rule: SpendRule) {
    if (deleteInFlightRef.current) return;
    deleteInFlightRef.current = true;
    try {
      await onDelete(rule);
      setPendingDelete(null);
    } catch {
      // The section toasts the failure. Keep the dialog open: nothing was
      // destroyed, and the owner can retry or back out from here.
    } finally {
      deleteInFlightRef.current = false;
    }
  }

  function restoreTriggerFocus(event: Event) {
    const trigger = deleteTriggerRef.current;
    deleteTriggerRef.current = null;
    // Radix returns focus to whatever was focused when the dialog opened, which
    // is <body> when the owner opened it with a pointer click, and the Remove
    // button no longer exists at all after a successful delete. Put focus back
    // on the trigger when it survived; otherwise leave Radix's default alone.
    if (!trigger || !document.contains(trigger)) return;
    event.preventDefault();
    trigger.focus();
  }

  function handleDragStart(e: React.DragEvent, id: string) {
    dragIdRef.current = id;
    e.dataTransfer.effectAllowed = "move";
  }

  function handleDrop(e: React.DragEvent, targetPosition: number) {
    e.preventDefault();
    if (dragIdRef.current === null) return;
    const dragRule = rules.find((r) => r.id === dragIdRef.current);
    if (!dragRule || dragRule.position === targetPosition) return;
    onReorder(dragIdRef.current, targetPosition);
    dragIdRef.current = null;
  }

  function handleDragOver(e: React.DragEvent) {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
  }

  function handleRowKeyDown(e: React.KeyboardEvent, rule: SpendRule) {
    const isGrabbed = grabbedId === rule.id;

    if (!isGrabbed) {
      if (e.key !== " " && e.key !== "Enter") return;
      e.preventDefault();
      // Implicit drop of previously grabbed row before grabbing this one
      // (bu-mmdef keyboard reorder): if another row is grabbed, treat grabbing
      // this row as an implicit drop of the previous one. Follow ARIA pattern:
      // finish (or cancel) current reorder before starting a new one.
      if (grabbedId !== null) {
        const prevGrabbedRule = rules.find((r) => r.id === grabbedId);
        if (prevGrabbedRule) {
          announce(
            `Dropped rule at position ${prevGrabbedRule.position} of ${rules.length}.`,
          );
        }
      }
      setGrabbedId(rule.id);
      grabOriginRef.current = rule.position;
      movedDuringGrabRef.current = false;
      announce(
        `Grabbed rule at position ${rule.position} of ${rules.length}. Use arrow keys to move, space or enter to drop, escape to cancel.`,
      );
      return;
    }

    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault();
      if (isReordering) return;
      const target =
        e.key === "ArrowUp" ? rule.position - 1 : rule.position + 1;
      if (target < 1 || target > rules.length) return;
      movedDuringGrabRef.current = true;
      onReorder(rule.id, target);
      announce(`Moved rule to position ${target} of ${rules.length}.`);
      return;
    }

    if (e.key === " " || e.key === "Enter") {
      e.preventDefault();
      setGrabbedId(null);
      grabOriginRef.current = null;
      movedDuringGrabRef.current = false;
      announce(`Dropped rule at position ${rule.position} of ${rules.length}.`);
      return;
    }

    if (e.key === "Escape") {
      e.preventDefault();
      const origin = grabOriginRef.current;
      const moved = movedDuringGrabRef.current;
      setGrabbedId(null);
      grabOriginRef.current = null;
      movedDuringGrabRef.current = false;
      // Restore if we moved during grab, regardless of current rule.position.
      // If a reorder mutation is in flight when Escape fires, rule.position is
      // still at the grab origin (stale), so we can't rely on it. Instead,
      // check the `moved` flag set when arrow keys fired (bu-mmdef: Escape-
      // cancel race -- server move is in flight, position is stale).
      if (origin != null && moved) {
        onReorder(rule.id, origin);
        announce(
          `Cancelled. Restored rule to position ${origin} of ${rules.length}.`,
        );
      } else {
        announce("Cancelled reordering.");
      }
    }
  }

  if (rules.length === 0) {
    return (
      <p className="font-serif italic text-muted-foreground text-sm py-4 text-center">
        No routing rules are configured; rules evaluate top-to-bottom and the
        first match wins.
      </p>
    );
  }

  return (
    <div>
      <Table>
        <TableHeader>
          <TableRow className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
            <TableHead className="text-left py-2 px-2 w-8 font-normal">
              Pos
            </TableHead>
            <TableHead className="text-left py-2 px-2 font-normal">
              Condition
            </TableHead>
            <TableHead className="text-left py-2 px-2 font-normal">
              Action
            </TableHead>
            <TableHead className="text-right py-2 px-2 font-normal">
              Saved 7d
            </TableHead>
            <TableHead className="text-right py-2 px-2 w-16 font-normal" />
          </TableRow>
        </TableHeader>
        <TableBody>
          {rules.map((rule) => {
            const isGrabbed = grabbedId === rule.id;
            return (
              <TableRow
                key={rule.id}
                draggable
                tabIndex={0}
                onDragStart={(e) => handleDragStart(e, rule.id)}
                onDrop={(e) => handleDrop(e, rule.position)}
                onDragOver={handleDragOver}
                onKeyDown={(e) => handleRowKeyDown(e, rule)}
                data-testid={`spend-rule-row-${rule.id}`}
                data-rule-id={rule.id}
                data-grabbed={isGrabbed ? "true" : undefined}
                aria-label={`Routing rule at position ${rule.position} of ${rules.length}${isGrabbed ? ", grabbed. Use arrow keys to move, space or enter to drop, escape to cancel" : ". Press space or enter to reorder with the keyboard"}`}
                className={cn(
                  "border-border/60 hover:bg-muted/30 cursor-grab active:cursor-grabbing",
                  "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-focus",
                  isGrabbed &&
                    "bg-muted/50 outline outline-2 outline-offset-[-2px] outline-fg",
                )}
              >
                <TableCell className="py-2 px-2 text-muted-foreground tabular-nums">
                  <span data-testid={`spend-rule-position-${rule.id}`}>
                    {rule.position}
                  </span>
                  {isGrabbed && (
                    <span className="ml-1.5 font-sans normal-case text-[10px] text-foreground">
                      grabbed
                    </span>
                  )}
                </TableCell>
                <TableCell className="py-2 px-2">
                  <RuleChips
                    entries={conditionChips(rule.condition)}
                    emptyLabel="any dispatch"
                  />
                </TableCell>
                <TableCell className="py-2 px-2">
                  <RuleChips
                    entries={actionChips(rule.action)}
                    emptyLabel="—"
                  />
                </TableCell>
                <TableCell className="py-2 px-2 text-right tabular-nums text-xs">
                  {rule.saved_7d != null ? fmtUsdPrecise(rule.saved_7d) : "—"}
                </TableCell>
                <TableCell className="py-2 px-2 text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-6 px-2 text-xs text-destructive hover:text-destructive"
                    data-testid={`spend-rule-remove-${rule.id}`}
                    aria-label={`Remove routing rule at position ${rule.position} of ${rules.length}`}
                    onClick={(event) =>
                      requestDelete(rule, event.currentTarget)
                    }
                  >
                    Remove
                  </Button>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {pendingDelete && (
        <ConfirmDialog
          open
          onOpenChange={closeDeleteDialog}
          title={`Remove the routing rule at position ${pendingDelete.position}?`}
          description={deleteConsequence(pendingDelete, rules)}
          confirmLabel="Remove rule"
          pendingLabel="Removing…"
          cancelLabel="Keep rule"
          variant="destructive"
          pending={isDeleting}
          onConfirm={() => void confirmDelete(pendingDelete)}
          onCloseAutoFocus={restoreTriggerFocus}
          testId="spend-rule-delete-dialog"
        >
          {/* The exact rule, in the same chip vocabulary as the table row --
              a confirm that only says "are you sure?" does not let the owner
              check they are removing the rule they meant to. */}
          <dl className="grid grid-cols-[auto_1fr] items-start gap-x-3 gap-y-2 border border-border p-3 text-xs">
            <dt className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
              Position
            </dt>
            <dd className="tabular-nums">
              position {pendingDelete.position} of {rules.length}
            </dd>
            <dt className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
              Matches
            </dt>
            <dd>
              <RuleChips
                entries={conditionChips(pendingDelete.condition)}
                emptyLabel="any dispatch"
              />
            </dd>
            <dt className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
              Does
            </dt>
            <dd>
              <RuleChips
                entries={actionChips(pendingDelete.action)}
                emptyLabel="—"
              />
            </dd>
          </dl>
        </ConfirmDialog>
      )}
    </div>
  );
}

/**
 * What removing this rule does to first-match evaluation. Rules are evaluated
 * top-to-bottom and the first match wins, so removing one silently re-points
 * every dispatch it used to catch -- either at the next rule down, or, if it was
 * last, at default routing. The owner sees that sentence before confirming
 * (bu-6jv4m.2).
 */
function deleteConsequence(rule: SpendRule, rules: SpendRule[]): string {
  const successor = rules
    .filter((r) => r.position > rule.position)
    .sort((a, b) => a.position - b.position)[0];
  const lead =
    "Rules are evaluated top-to-bottom and the first match wins, so dispatches this rule " +
    "catches today will instead ";
  if (!successor) {
    return `${lead}fall through to default model routing. Every rule below it moves up one position.`;
  }
  const chips = conditionChips(successor.condition);
  const summary =
    chips.length === 0
      ? "any dispatch"
      : chips.map((c) => `${c.label}=${c.value}`).join(", ");
  return `${lead}be tested against the rule now at position ${successor.position} (${summary}). Every rule below it moves up one position.`;
}

/**
 * One-line preimage of a rule, in the same vocabulary the table and the confirm
 * dialog use. Shown when a restore FAILS: the rule is already gone from the
 * server at that point, so the only thing standing between the owner and a
 * permanently lost rule is a message they can re-create it from (bu-6jv4m.2).
 */
function describeRule(rule: SpendRule): string {
  const join = (entries: { label: string; value: string }[], empty: string) =>
    entries.length === 0
      ? empty
      : entries.map((e) => `${e.label}=${e.value}`).join(", ");
  return `matches ${join(conditionChips(rule.condition), "any dispatch")}; does ${join(
    actionChips(rule.action),
    "nothing",
  )}`;
}

// One mutation scope for every write that renumbers routing-rule positions --
// reorder, delete, and the delete's Undo restore. TanStack Query runs same-scope
// mutations one at a time in call order (MutationCache#canRun / #runNext), so a
// restore is never dispatched while a reorder it would have to be consistent
// with is still in flight (bu-mmdef established the scope; bu-6jv4m.2 brought
// delete and restore into it).
const RULE_ORDER_MUTATION_SCOPE = "spend-rule-order";

// Common dispatch trigger sources operators may want to gate on. These mirror the
// trigger_source values passed at the spawner call site (src/butlers/core/spawner.py
// and its callers). Free-form values are not offered — the evaluator fails closed on
// trigger sources it cannot match, and these cover the meaningful dispatch classes.
const TRIGGER_SOURCES: string[] = [
  "route",
  "tick",
  "classification",
  "schedule",
  "retry",
  "extraction",
  "external",
];

// Purpose is an alias dimension for the same dispatch trigger_source (bu-og0j2 /
// bu-qvnce.12) -- see model_routing._rule_condition_matches. Offers the same
// vocabulary plus "discretion", the one purpose value stamped by a path
// (connectors.discretion_dispatcher) that has no equivalent trigger_source.
const PURPOSE_VALUES: string[] = [...TRIGGER_SOURCES, "discretion"];

interface CreateRuleFormProps {
  onCancel: () => void;
  onCreated: () => void;
}

function CreateRuleForm({ onCancel, onCreated }: CreateRuleFormProps) {
  const queryClient = useQueryClient();
  const { data: catalogData } = useModelCatalog();

  const [butler, setButler] = useState("");
  const [complexity, setComplexity] = useState<"" | ComplexityTier>("");
  const [trigger, setTrigger] = useState("");
  const [purpose, setPurpose] = useState("");
  const [model, setModel] = useState("");
  const [maxCostPerCall, setMaxCostPerCall] = useState("");

  const createMutation = useMutation({
    mutationFn: createRule,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["spend-rules"] });
      toast.success("Rule created");
      onCreated();
    },
    onError: () => toast.error("Failed to create rule"),
  });

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    const targetModel = model.trim();
    const capRaw = maxCostPerCall.trim();

    // Build the action from the supplied effects; at least one is required.
    const action: Record<string, unknown> = {};
    if (targetModel) action.model = targetModel;
    if (capRaw) {
      const cap = Number(capRaw);
      if (!Number.isFinite(cap) || cap <= 0) {
        toast.error("Per-call cap must be a positive number");
        return;
      }
      action.max_cost_per_call = cap;
    }
    if (Object.keys(action).length === 0) {
      toast.error(
        "Set at least one effect: route-to model and/or per-call cap",
      );
      return;
    }

    // Build the condition with only the constraints the user supplied; all keys
    // are optional and ANDed by the evaluator. An empty object is a catch-all.
    const condition: Record<string, unknown> = {};
    if (butler.trim()) condition.butler = butler.trim();
    if (complexity) condition.complexity = complexity;
    if (trigger) condition.trigger = trigger;
    if (purpose) condition.purpose = purpose;
    createMutation.mutate({ condition, action });
  }

  // Distinct, sorted target model_ids from the catalog (dedup across tiers).
  const modelIds = useMemo(() => {
    const models = catalogData?.data ?? [];
    return Array.from(new Set(models.map((m) => m.model_id))).sort();
  }, [catalogData]);

  const conditionSummary =
    butler.trim() || complexity || trigger || purpose
      ? [
          butler.trim() ? `butler = ${butler.trim()}` : null,
          complexity ? `complexity = ${complexity}` : null,
          trigger ? `trigger = ${trigger}` : null,
          purpose ? `purpose = ${purpose}` : null,
        ]
          .filter(Boolean)
          .join(" and ")
      : "any dispatch (catch-all)";

  const effectSummary = [
    model.trim() ? `route to ${model.trim()}` : null,
    maxCostPerCall.trim() ? `cap each call at $${maxCostPerCall.trim()}` : null,
  ]
    .filter(Boolean)
    .join(" and ");

  const triggerPurposeHint = trigger
    ? "Trigger selected. Clear it to choose Purpose; both target the same dispatch source."
    : purpose
      ? "Purpose selected. Clear it to choose Trigger; both target the same dispatch source."
      : "Choose either Trigger or Purpose; both target the same dispatch source.";

  return (
    <form
      onSubmit={handleSubmit}
      data-testid="create-rule-form"
      className="mb-4 flex flex-col gap-3 border border-border/60 p-3"
    >
      <Eyebrow>Condition (all optional, ANDed)</Eyebrow>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <label className="flex flex-col gap-1">
          <Eyebrow>Butler</Eyebrow>
          <input
            type="text"
            aria-label="Butler condition"
            placeholder="any butler"
            className="text-xs border rounded px-2 py-1 bg-background"
            value={butler}
            onChange={(e) => setButler(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          <Eyebrow>Complexity</Eyebrow>
          <select
            aria-label="Complexity condition"
            className="text-xs border rounded px-2 py-1 bg-background"
            value={complexity}
            onChange={(e) =>
              setComplexity(e.target.value as "" | ComplexityTier)
            }
          >
            <option value="">any tier</option>
            {COMPLEXITY_TIERS.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <Eyebrow>Trigger</Eyebrow>
          <select
            aria-label="Trigger condition"
            aria-describedby="trigger-purpose-alias-hint"
            className="text-xs border rounded px-2 py-1 bg-background disabled:cursor-not-allowed disabled:opacity-50"
            disabled={Boolean(purpose)}
            value={trigger}
            onChange={(e) => setTrigger(e.target.value)}
          >
            <option value="">any trigger</option>
            {TRIGGER_SOURCES.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <Eyebrow>Purpose</Eyebrow>
          <select
            aria-label="Purpose condition"
            aria-describedby="trigger-purpose-alias-hint"
            className="text-xs border rounded px-2 py-1 bg-background disabled:cursor-not-allowed disabled:opacity-50"
            disabled={Boolean(trigger)}
            value={purpose}
            onChange={(e) => setPurpose(e.target.value)}
          >
            <option value="">any purpose</option>
            {PURPOSE_VALUES.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
        </label>
      </div>
      <p
        id="trigger-purpose-alias-hint"
        data-testid="trigger-purpose-alias-hint"
        role="status"
        aria-live="polite"
        aria-atomic="true"
        className="text-xs text-muted-foreground"
      >
        {triggerPurposeHint}
      </p>
      <Eyebrow>Action (set at least one effect)</Eyebrow>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label className="flex flex-col gap-1">
          <Eyebrow>Route to model</Eyebrow>
          <select
            aria-label="Target model"
            className="text-xs border rounded px-2 py-1 bg-background"
            value={model}
            onChange={(e) => setModel(e.target.value)}
          >
            <option value="">no re-route</option>
            {modelIds.map((id) => (
              <option key={id} value={id}>
                {id}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <Eyebrow>Max cost per call (USD)</Eyebrow>
          <input
            type="number"
            min="0"
            step="0.01"
            inputMode="decimal"
            aria-label="Max cost per call"
            placeholder="no cap"
            className="text-xs border rounded px-2 py-1 bg-background"
            value={maxCostPerCall}
            onChange={(e) => setMaxCostPerCall(e.target.value)}
          />
        </label>
      </div>
      <p className="text-xs text-muted-foreground">
        Matches dispatches where{" "}
        <span className="font-mono">{conditionSummary}</span> and{" "}
        <span className="font-mono">{effectSummary || "…"}</span>.
      </p>
      <div className="flex items-center gap-2">
        <Button
          type="submit"
          size="sm"
          className="text-xs h-7"
          disabled={createMutation.isPending}
        >
          Create rule
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="text-xs h-7"
          onClick={onCancel}
        >
          Cancel
        </Button>
      </div>
    </form>
  );
}

function SpendRulesSection() {
  const queryClient = useQueryClient();
  const [creating, setCreating] = useState(false);
  const [searchParams] = useSearchParams();
  // Live path: spendPatch invalidates ["spend-rules"] on every spend call
  // event (bu-01r64.4) -- a reconciliation nudge alongside the direct
  // mutation invalidations below (create/delete/reorder), not their
  // replacement. The poll is a bus-aware reconciliation sweep.
  const refetchInterval = useBusAwarePollInterval();
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["spend-rules"],
    queryFn: fetchRules,
    refetchInterval,
  });

  // The rule most recently deleted from this section, kept so the owner can put
  // it back (bu-6jv4m.2). Cleared once restored, so the affordance cannot fire
  // twice, and never set when the delete failed -- offering Undo for something
  // that was not destroyed is a lie.
  const [restorable, setRestorable] = useState<SpendRule | null>(null);
  // Set to the rule itself when a restore fails. The rule is gone from the
  // server by then, so the banner has to keep the whole definition on screen in
  // a form the owner can select and copy: a failure they cannot rebuild the
  // rule from has destroyed it and told no one. Visible is not enough --
  // recoverable is the bar.
  const [restoreError, setRestoreError] = useState<SpendRule | null>(null);

  const deleteMutation = useMutation({
    // Delete, restore and reorder all renumber positions, so they share the
    // reorder mutation scope below: TanStack serializes same-scope mutations in
    // call order, and a restore that overtook an in-flight reorder would compute
    // its position from ordering the server has already moved past.
    scope: { id: RULE_ORDER_MUTATION_SCOPE },
    mutationFn: (rule: SpendRule) => deleteRule(rule.id),
    onSuccess: (_data, rule) => {
      queryClient.invalidateQueries({ queryKey: ["spend-rules"] });
      setRestorable(rule);
      setRestoreError(null);
      toast.success(`Rule removed from position ${rule.position}`);
    },
    onError: () => toast.error("Failed to delete rule"),
  });

  const restoreMutation = useMutation({
    scope: { id: RULE_ORDER_MUTATION_SCOPE },
    mutationFn: (rule: SpendRule) =>
      createRule({
        position: rule.position,
        condition: rule.condition,
        action: rule.action,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["spend-rules"] });
      setRestorable(null);
      setRestoreError(null);
      // Deliberately does not claim the first-match order was put back: the
      // rule is re-inserted at the position it was removed from, which is only
      // where it used to sit if nothing else moved in the meantime.
      toast.success("Rule restored");
    },
    onError: (_error, rule) => {
      // Keep `restorable` set so Undo can be retried, and surface the rule
      // itself -- a bare "failed" would leave the owner with a deleted rule and
      // no record of what it was.
      setRestoreError(rule);
      toast.error("Failed to restore rule; its full definition is shown above");
    },
  });

  const reorderMutation = useMutation({
    mutationFn: ({ id, position }: { id: string; position: number }) =>
      reorderRule(id, position),
    // Mutation scope (bu-mmdef: concurrent-restore-vs-move-race) -- Escape's
    // compensating restore (RulesTable's movedDuringGrabRef path) fires a
    // second reorderMutation.mutate() while an arrow-move mutation may still
    // be in flight, and it intentionally bypasses the isReordering gate that
    // blocks a second *arrow* move. Without a scope, that second PUT would be
    // an unserialized concurrent request racing the first one to the server,
    // so a slow/reordered response could leave the server at the moved
    // position after the UI has already announced "Cancelled. Restored."
    // TanStack Query mutation scopes serialize same-scope mutations in
    // call order: a mutation only runs once no other pending mutation shares
    // its scope.id (MutationCache#canRun), and settling one resumes the next
    // paused one in the order it was added (MutationCache#runNext). Because
    // every reorder on this table -- arrow move or Escape restore -- shares
    // one scope, the restore's actual PUT is never even dispatched until the
    // move it's compensating for has settled, so it is always the
    // last-applied write. List-scoped (one id for the whole table) is
    // sufficient: reorders only ever need to serialize against each other on
    // this same list, not per-row.
    scope: { id: RULE_ORDER_MUTATION_SCOPE },
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["spend-rules"] }),
    onError: () => toast.error("Failed to reorder rule"),
  });

  const rules = data?.data ?? [];

  // Deep-link-and-highlight (bu-lygbct): an audit-log row referencing a spend
  // rule by id (target scheme "rule:<id>") links here as a ?rule= query
  // param carrying that same id. Once the rule list has loaded, scroll to
  // and flash the matching row via its
  // already-rendered `data-rule-id` anchor -- resolved entirely from data
  // this section already fetches, no new backend endpoint needed. Mirrors
  // CalendarWorkspacePage's jump-to-flash and chat's scrollToMessageAnchor.
  // Attribute-value match (not a CSS.escape'd selector, mirroring
  // NotificationsPage's identical focus-sync effect) -- a rule id is an
  // opaque server-issued string, not something safe to interpolate into a
  // selector.
  const requestedRuleId = searchParams.get("rule");
  useEffect(() => {
    if (!requestedRuleId || isLoading) return;
    let el: HTMLElement | null = null;
    for (const node of document.querySelectorAll<HTMLElement>("[data-rule-id]")) {
      if (node.getAttribute("data-rule-id") === requestedRuleId) {
        el = node;
        break;
      }
    }
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("spend-rule-highlight");
    const timer = window.setTimeout(() => {
      el.classList.remove("spend-rule-highlight");
    }, 2200);
    return () => {
      window.clearTimeout(timer);
      el.classList.remove("spend-rule-highlight");
    };
    // `data` (not the derived `rules`) -- `data?.data ?? []` builds a new
    // array literal on every render, which would re-run this effect
    // spuriously; `data` itself is only a new reference when the query
    // actually refetches.
  }, [requestedRuleId, isLoading, data]);

  // Palette verb (bu-t64p2 -- reachability sweep, bu-qvnce.11 slice 5). Reuses
  // this section's own existing "+ Add rule" affordance.
  const spendRuleCommands = useMemo<PaletteCommand[]>(() => {
    if (creating) return [];
    return [
      {
        id: "spend-add-rule",
        label: "Add spend rule",
        keywords: ["new", "rule", "routing"],
        perform: () => setCreating(true),
      },
    ];
  }, [creating]);
  useRegisterCommands(spendRuleCommands);

  return (
    <section className="border border-border">
      <div className="flex items-center justify-between gap-4 px-4 py-3 border-b border-border">
        <div className="flex flex-col gap-1">
          <Eyebrow>Routing Rules</Eyebrow>
          <p className="text-xs text-muted-foreground">
            Evaluated top-to-bottom; first match wins. Drag rows to reorder, or
            focus a row and press Space to grab it.
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-3">
          <span className="font-mono text-[10px] uppercase tracking-[0.14em] tabular-nums text-muted-foreground">
            {rules.length} {rules.length === 1 ? "rule" : "rules"}
          </span>
          {!creating && (
            <Button
              variant="outline"
              size="sm"
              className="text-xs h-7"
              data-testid="add-rule-button"
              onClick={() => setCreating(true)}
            >
              + Add rule
            </Button>
          )}
        </div>
      </div>
      <div className="p-4">
        {creating && (
          <CreateRuleForm
            onCancel={() => setCreating(false)}
            onCreated={() => setCreating(false)}
          />
        )}
        {restorable && (
          // Persistent rather than a toast action: restoring a first-match rule
          // to the right position is the difference between an undo and a
          // second, quieter mistake, so the affordance does not expire on a
          // timer (bu-6jv4m.2).
          <div
            className="mb-3 flex flex-wrap items-center justify-between gap-3 border border-border bg-muted/30 px-3 py-2"
            role="status"
            data-testid="spend-rule-undo"
          >
            <div className="min-w-0 space-y-1">
              <p className="text-xs text-muted-foreground">
                Removed the rule that was at position {restorable.position}.
                Undo re-creates it at position {restorable.position} of the
                current order; if the order has changed since, that is not
                necessarily where it sat.
              </p>
              {restoreError && (
                // The wrapper already carries role="status"; a nested alert
                // would double-announce.
                <>
                  <p
                    className="text-xs text-destructive"
                    data-testid="spend-rule-undo-error"
                  >
                    Restore failed. The removed rule{" "}
                    {describeRule(restoreError)}. Retry Undo, or re-create it by
                    hand from the definition below.
                  </p>
                  {/* Selectable, copyable, and complete: the exact request body
                      that would re-create the rule. A description the owner can
                      read but not act on is not a recovery path. */}
                  <pre
                    className="max-h-40 overflow-auto whitespace-pre-wrap break-all border border-border bg-background px-2 py-1 text-[11px] font-mono text-foreground"
                    data-testid="spend-rule-undo-preimage"
                  >
                    {JSON.stringify(
                      {
                        position: restoreError.position,
                        condition: restoreError.condition,
                        action: restoreError.action,
                      },
                      null,
                      2,
                    )}
                  </pre>
                </>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                className="text-xs h-7"
                data-testid="spend-rule-undo-button"
                disabled={restoreMutation.isPending}
                onClick={() => restoreMutation.mutate(restorable)}
              >
                {restoreMutation.isPending ? "Restoring…" : "Undo"}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className="text-xs h-7"
                data-testid="spend-rule-undo-dismiss"
                disabled={restoreMutation.isPending}
                onClick={() => {
                  setRestorable(null);
                  setRestoreError(null);
                }}
              >
                Dismiss
              </Button>
            </div>
          </div>
        )}
        {isLoading ? (
          <div className="space-y-2">
            {[1, 2].map((i) => (
              <Skeleton key={i} className="h-8 w-full" />
            ))}
          </div>
        ) : isError && rules.length === 0 ? (
          // A failed rules fetch must not render RulesTable's empty "No routing
          // rules are configured" line — that would read as a deliberately
          // empty ruleset when the endpoint is actually down (bu-mkd5r). Only
          // when nothing is cached: a background-refetch error keeps the
          // last-good ruleset visible.
          <SourceDegradedNote
            label="Routing rules"
            detail="unavailable"
            onRetry={() => void refetch()}
          />
        ) : (
          <RulesTable
            rules={rules}
            onDelete={(rule) => deleteMutation.mutateAsync(rule)}
            isDeleting={deleteMutation.isPending}
            onReorder={(id, position) =>
              reorderMutation.mutate({ id, position })
            }
            isReordering={reorderMutation.isPending}
          />
        )}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// Fleet-halt banner + attempts drawer (bu-7o89u.3)
//
// The most consequential thing the spend system can do is halt the fleet: the
// monthly ceiling denies EVERY dispatch, fleet-wide, once MTD reaches it
// (spawner.py:1179-1202). That already happens silently -- quota_skip rows
// land in public.model_dispatch_attempts and are already served by GET
// /api/dispatch/attempts, but zero frontend surfaces read them. This section
// makes an active halt loud (red, above the projected-overage row, which is
// merely a forecast) and gives an evidence drawer with session doors into
// each denied attempt.
// ---------------------------------------------------------------------------

function FleetHaltAttentionEvidence({
  halt,
}: {
  halt: ReturnType<typeof useFleetHaltStatus>;
}) {
  if (halt.isAttentionLoading) {
    return (
      <p className="font-mono text-[10px] text-muted-foreground" role="status">
        Loading durable alert evidence…
      </p>
    );
  }
  if (!halt.attentionAvailable) {
    return (
      <SourceDegradedNote
        label="Fleet-halt alert delivery"
        detail="durable attention source unavailable -- alert delivery state is unknown"
        testId="fleet-halt-attention-error"
      />
    );
  }
  if (!halt.attention) {
    if (!halt.active) return null;
    return (
      <p className="font-mono text-[10px] text-muted-foreground" data-testid="fleet-halt-attention">
        Durable alert episode: none observed for this breach window.
      </p>
    );
  }
  return (
    <p
      className="font-mono text-[10px] text-muted-foreground"
      data-testid="fleet-halt-attention"
      role="status"
    >
      Alert delivery: {halt.attention.lifecycle_state}
      {halt.attention.safe_reason ? ` · ${halt.attention.safe_reason}` : ""}
      {" · updated "}
      <Time value={halt.attention.updated_at} mode="absolute" precision="minute" compact />
    </p>
  );
}

function FleetHaltBanner() {
  // Door target for the attention-ledger owner push (bu-7o89u.4): a
  // ?openDrawer=fleet-halt link lands here with the attempts drawer already
  // expanded, instead of just landing on the page and requiring another
  // click to find the evidence the push is about.
  const [searchParams] = useSearchParams();
  const [drawerOpen, setDrawerOpen] = useState(
    () => searchParams.get("openDrawer") === "fleet-halt",
  );
  const halt = useFleetHaltStatus();

  // A failed dispatch-attempts fetch must never render as "the fleet is not
  // halted" -- that would be a fabricated all-clear on the single most
  // consequential spend signal (fleet degraded-source convention).
  if (halt.isError) {
    return (
      <div className="space-y-2">
        <SourceDegradedNote
          label="Fleet-halt status"
          detail="dispatch denial feed unavailable -- cannot confirm whether the monthly ceiling is halting dispatches"
          testId="fleet-halt-source-error"
        />
        <FleetHaltAttentionEvidence halt={halt} />
      </div>
    );
  }

  if (halt.isLoading) return null;
  if (!halt.active) return <FleetHaltAttentionEvidence halt={halt} />;

  return (
    <div
      className="border border-[var(--red)]/40"
      data-testid="fleet-halt-banner"
    >
      <div
        className="attention-row flex items-center gap-3 px-4 py-3"
        data-tone="red"
        role="alert"
      >
        <span
          className="shrink-0 h-2 w-2 rounded-full bg-[var(--red)]"
          aria-hidden
        />
        <p className="text-sm flex-1">
          <span className="font-medium">Monthly ceiling reached</span> —{" "}
          <span className="tabular-nums font-medium">{halt.deniedTotal}</span>{" "}
          {halt.deniedTotal === 1 ? "dispatch" : "dispatches"} denied since{" "}
          <span className="tabular-nums font-medium">
            {halt.since ? (
              <Time
                value={halt.since}
                mode="absolute"
                precision="minute"
                compact
              />
            ) : (
              "unknown"
            )}
          </span>
          {" · "}
          <span className="tabular-nums font-medium">
            {halt.deniedToday}
          </span>{" "}
          denied today.
        </p>
        <Button
          variant="outline"
          size="sm"
          className="shrink-0 text-xs h-7"
          data-testid="fleet-halt-drawer-toggle"
          onClick={() => setDrawerOpen((open) => !open)}
        >
          {drawerOpen ? "Hide" : "View"} denied attempts
        </Button>
      </div>
      {drawerOpen && (
        <div
          className="p-4 border-t border-[var(--red)]/40"
          data-testid="fleet-halt-drawer"
        >
          {halt.recentAttempts.length === 0 ? (
            <p className="font-serif italic text-muted-foreground text-sm">
              No recent denied attempts loaded.
            </p>
          ) : (
            <div>
              <Table>
                <TableHeader>
                  <TableRow className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
                    <TableHead className="text-left py-2 px-2 font-normal">
                      Butler
                    </TableHead>
                    <TableHead className="text-left py-2 px-2 font-normal">
                      When
                    </TableHead>
                    <TableHead className="text-left py-2 px-2 font-normal">
                      Reason
                    </TableHead>
                    <TableHead className="text-right py-2 px-2 font-normal">
                      Session
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {halt.recentAttempts.map((a, i) => (
                    <TableRow
                      key={`${a.session_id ?? a.logical_session_id ?? "none"}-${a.ts}-${i}`}
                      className="border-border/60"
                      data-testid="fleet-halt-attempt-row"
                    >
                      <TableCell className="py-2 px-2">{a.butler}</TableCell>
                      <TableCell className="py-2 px-2 text-xs text-muted-foreground">
                        <Time
                          value={a.ts}
                          mode="absolute"
                          precision="minute"
                          compact
                        />
                      </TableCell>
                      <TableCell className="py-2 px-2 text-xs text-muted-foreground">
                        {a.failure_reason ?? "—"}
                      </TableCell>
                      <TableCell className="py-2 px-2 text-right text-xs">
                        {/* Session door (bu-7o89u.3): pre-session ceiling denials
                            have no session_id yet -- render a plain dash instead
                            of a dead link (mirrors TopSessionsSection's pattern). */}
                        {a.session_id ? (
                          <Link
                            to={`/sessions/${a.session_id}`}
                            className="hover:underline"
                          >
                            View session
                          </Link>
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </div>
      )}
      <div className="px-4 py-2 border-t border-[var(--red)]/20">
        <FleetHaltAttentionEvidence halt={halt} />
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main page
// ---------------------------------------------------------------------------

export default function SpendPage() {
  // Posture — always the current month, independent of the explore-section
  // time window below (matches the original /settings/spend behavior).
  // Live path: spendPatch invalidates ["spend-forecast"] on every spend call
  // event (bu-01r64.4) -- the poll below is a bus-aware reconciliation
  // sweep, not the primary update path.
  const forecastRefetchInterval = useBusAwarePollInterval();
  const {
    data: forecastData,
    isLoading: forecastLoading,
    isError: forecastError,
    refetch: refetchForecast,
  } = useQuery({
    queryKey: ["spend-forecast"],
    queryFn: fetchSpendForecast,
    refetchInterval: forecastRefetchInterval,
  });
  const forecast = forecastData?.data;

  // §5.3 — Subscribe to the shared fleet event bus's "spend" events (bu-qvnce.14
  // slice 2; formerly its own /api/spend/stream socket) and update KPIs
  // incrementally. streamedCostUsd is a monotonic cumulative counter of live
  // "call" events received since mount — it never resets on its own.
  const { streamedCostUsd, streamedUnpricedEvents = [] } = useSpendTicker();

  // Each polled forecast (every 120s) is a fresh MTD baseline that already
  // reflects any spend that streamed in before that poll landed. Pin the
  // streamedCostUsd value AS OF the most recent baseline so only spend that
  // streamed in AFTER it gets added on top — otherwise the same live events
  // get counted once by the stream and again by the next poll, compounding
  // every refresh (bu-qvnce.2). Adjusted during render (React's sanctioned
  // "derive state from a prop/query change" pattern) rather than a ref,
  // since refs cannot be read or written during render (react-hooks/refs).
  const [baselineForecast, setBaselineForecast] = useState(forecast);
  const [baselineStreamedCostUsd, setBaselineStreamedCostUsd] =
    useState(streamedCostUsd);
  const [
    baselineStreamedUnpricedEventCount,
    setBaselineStreamedUnpricedEventCount,
  ] = useState(streamedUnpricedEvents.length);
  if (forecast !== baselineForecast) {
    setBaselineForecast(forecast);
    setBaselineStreamedCostUsd(streamedCostUsd);
    setBaselineStreamedUnpricedEventCount(streamedUnpricedEvents.length);
  }

  const liveForecast = useMemo(() => {
    if (!forecast) return forecast;
    const sinceBaseline =
      forecast === baselineForecast
        ? streamedCostUsd - baselineStreamedCostUsd
        : 0;
    const liveUnpricedEvents =
      forecast === baselineForecast
        ? streamedUnpricedEvents.slice(baselineStreamedUnpricedEventCount)
        : [];
    if (sinceBaseline <= 0 && liveUnpricedEvents.length === 0) return forecast;
    const liveUnpricedModels = mergeUnpricedModels(
      forecast.unpriced_models,
      liveUnpricedEvents,
    );
    const hasPricedLiveSpend = sinceBaseline > 0;
    const liveMtd = forecast.mtd_usd + Math.max(sinceBaseline, 0);
    const liveProjected = hasPricedLiveSpend
      ? (liveMtd / Math.max(forecast.days_elapsed, 1)) * forecast.days_in_month
      : forecast.projected_eom_usd;
    return {
      ...forecast,
      ...(hasPricedLiveSpend
        ? { mtd_usd: liveMtd, projected_eom_usd: liveProjected }
        : {}),
      unpriced_models: liveUnpricedModels,
      ceiling_blind_to_unpriced_models: Math.max(
        forecast.ceiling_blind_to_unpriced_models ?? 0,
        liveUnpricedModels.length,
      ),
    };
  }, [
    forecast,
    streamedCostUsd,
    streamedUnpricedEvents,
    baselineForecast,
    baselineStreamedCostUsd,
    baselineStreamedUnpricedEventCount,
  ]);

  // NOTE: spend-breakdown invalidation on live spend events used to be a
  // bespoke, throttled useEffect here. bu-01r64.4 moved that coverage into
  // spendPatch (event-cache-registry.ts), which now invalidates
  // ["spend-breakdown"] globally on every "spend" bus event alongside
  // cost-summary/daily-costs/top-sessions/costs-by-schedule -- see
  // BreakdownSection's useBusAwarePollInterval-driven poll above for the
  // reconciliation-sweep safety net.

  // Over-ceiling attention condition — the only state-color-on-background use.
  // Never fires from a degraded ledger source (bu-7o89u.1): ceiling_source_error
  // means projected_eom_usd/ceiling_usd are fabricated zeros/null, not a real
  // reading -- an "over ceiling" banner built from those would be a false alarm.
  const overCeiling =
    !liveForecast?.ceiling_source_error &&
    liveForecast?.ceiling_usd != null &&
    liveForecast.projected_eom_usd > liveForecast.ceiling_usd;

  // What changed — explore window (daily stacked chart + movers). The shared
  // picker retains owner-timezone semantics after an operator supplies a
  // range. Its implicit fallback instead follows the Spend ledger's trailing
  // seven UTC days.
  const timeWindow = useTimeWindow(OWNER_TZ_DEFAULT);
  const { setCustomRange } = timeWindow;
  const [spendSearchParams] = useSearchParams();
  const usesImplicitUtcWindow = !hasExplicitSpendRange(spendSearchParams);
  const implicitUtcWindow = useMemo(() => utcDateWindow(7), []);
  const setImplicitSpendRange = useCallback(
    (from: Date, to: Date) => {
      setCustomRange(
        toExplicitSpendRangeDate(from),
        toExplicitSpendRangeDate(to),
      );
    },
    [setCustomRange],
  );
  const spendWindow = usesImplicitUtcWindow
    ? {
        ...timeWindow,
        ...implicitUtcWindow,
        preset: "week" as const,
        pollingDisabled: isPollingDisabled(implicitUtcWindow.to),
        setCustomRange: setImplicitSpendRange,
      }
    : timeWindow;
  const spendDateKeyTimezone = usesImplicitUtcWindow
    ? SPEND_UTC_DATE_KEY_TIMEZONE
    : undefined;

  // Page-context enrichment (bu-0ynlk.4): the active window is already
  // auto-captured via query_params for an explicit range, but a typed
  // visible_resource lets a routed butler ground a correction ("that total
  // looks wrong") on the exact [from, to] window shown, including the
  // implicit default.
  const setPageSubject = usePageSubject().set;
  useEffect(() => {
    const windowLabel = `${spendWindow.from.toISOString().slice(0, 10)}..${spendWindow.to
      .toISOString()
      .slice(0, 10)}`;
    setPageSubject({
      visible_resource: { kind: "spend_window", window: windowLabel },
      visible_summary: `Spend: ${windowLabel}`,
    });
  }, [spendWindow.from, spendWindow.to, setPageSubject]);

  // Palette verbs (bu-t64p2 -- reachability sweep, bu-qvnce.11 slice 5).
  // Reuses TimeWindowPicker's own preset setters -- "change window" from the
  // dispatch context.
  const spendWindowCommands = useMemo<PaletteCommand[]>(() => {
    const commands: PaletteCommand[] = [];
    if (spendWindow.preset !== "today") {
      commands.push({
        id: "spend-window-today",
        label: "Change window: today",
        keywords: ["window", "range", "today"],
        perform: () => timeWindow.setPreset("today"),
      });
    }
    if (spendWindow.preset !== "week") {
      commands.push({
        id: "spend-window-week",
        label: "Change window: this week",
        keywords: ["window", "range", "week"],
        perform: () => timeWindow.setPreset("week"),
      });
    }
    return commands;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- timeWindow.setPreset is stable (useCallback); spendWindow.preset is what actually varies the resulting command set.
  }, [spendWindow.preset]);
  useRegisterCommands(spendWindowCommands);

  const {
    data: dailyResponse,
    isLoading: dailyLoading,
    isError: dailyError,
  } = useDailySpend(spendWindow.from, spendWindow.to, {
    refetchInterval: spendWindow.pollingDisabled
      ? false
      : SPEND_DAILY_POLL_OVERRIDE_MS,
    ...(spendDateKeyTimezone ? { dateKeyTimezone: spendDateKeyTimezone } : {}),
  });
  const dailySourceError = dailyResponse?.meta?.source_error === true;
  const dailyData = useMemo(() => dailyResponse?.data ?? [], [dailyResponse]);
  // Butlers dropped from GET /api/spend/daily's fan-out — passed to the stacked
  // chart so vanished butlers are footnoted, not silently absent (bu-jad4j.3).
  const dailyUnavailableButlers =
    dailyResponse?.meta?.unavailable_butlers ?? [];
  const dailyUnpricedModels = dailyResponse?.meta?.unpriced_models ?? [];
  const dailyDivergences = dailyResponse?.meta?.divergences ?? [];

  // Movers — current window vs the immediately preceding window of equal
  // length (e.g. "last 7 days" vs "the 7 days before that").
  // utcDateWindow(7) is inclusive by date key; browser-local calendar math
  // would count the UTC end instant on an eighth local date outside UTC.
  const windowDays = usesImplicitUtcWindow
    ? 7
    : differenceInCalendarDays(spendWindow.to, spendWindow.from) + 1;
  const previousSpendWindow = useMemo(() => {
    if (usesImplicitUtcWindow) {
      return utcDateWindow(
        windowDays,
        new Date(implicitUtcWindow.from.getTime() - 1),
      );
    }
    const to = subDays(spendWindow.from, 1);
    return { from: subDays(to, windowDays - 1), to };
  }, [
    implicitUtcWindow.from,
    spendWindow.from,
    usesImplicitUtcWindow,
    windowDays,
  ]);

  const {
    data: currentSummary,
    isLoading: currentSummaryLoading,
    isError: currentSummaryError,
  } = useSpendSummary(
    undefined,
    spendWindow.from,
    spendWindow.to,
    undefined,
    spendDateKeyTimezone,
  );
  const {
    data: priorSummary,
    isLoading: priorSummaryLoading,
    isError: priorSummaryError,
  } = useSpendSummary(
    undefined,
    previousSpendWindow.from,
    previousSpendWindow.to,
    undefined,
    spendDateKeyTimezone,
  );
  const currentSummarySourceError = currentSummary?.data?.source_error === true;
  const priorSummarySourceError = priorSummary?.data?.source_error === true;
  const moversSourceError =
    currentSummarySourceError || priorSummarySourceError;
  const comparisonUnpricedModels = useMemo(
    () => [
      ...(currentSummary?.data?.unpriced_models ?? []),
      ...(priorSummary?.data?.unpriced_models ?? []),
    ],
    [currentSummary, priorSummary],
  );
  const comparisonCoverageIncomplete = comparisonUnpricedModels.length > 0;
  const currentByButler =
    currentSummarySourceError || comparisonCoverageIncomplete
      ? {}
      : (currentSummary?.data?.by_butler ?? {});
  const priorByButler =
    priorSummarySourceError || comparisonCoverageIncomplete
      ? {}
      : (priorSummary?.data?.by_butler ?? {});

  return (
    <Page archetype="overview" title="Spend">
      <div className="space-y-6">
        {/* Verdict opener — pace, projection confidence (previously fetched
            but discarded, see ForecastData.projection_confidence), and the
            top mover, composed from data already fetched below (JARVIS
            pursuit move 9). */}
        <SpendVerdictOpener
          forecast={liveForecast}
          forecastLoading={forecastLoading}
          forecastError={forecastError}
          currentByButler={currentByButler}
          priorByButler={priorByButler}
          unavailableButlers={
            new Set([
              ...(currentSummary?.data?.unavailable_butlers ?? []),
              ...(priorSummary?.data?.unavailable_butlers ?? []),
            ])
          }
          comparisonUnpricedModels={comparisonUnpricedModels}
          moversLoading={currentSummaryLoading || priorSummaryLoading}
          moversError={
            currentSummaryError || priorSummaryError || moversSourceError
          }
        />

        {/* Fleet-halt banner (bu-7o89u.3) — the ceiling IS denying dispatches
            right now, above the merely-projected over-ceiling row below. */}
        <FleetHaltBanner />

        {/* Over-ceiling attention row — projected EOM exceeds the ceiling */}
        {overCeiling && liveForecast && (
          <div
            className="attention-row flex items-center gap-3 px-4 py-3"
            data-tone="red"
            role="alert"
            aria-label="Projected spend exceeds the monthly ceiling"
          >
            <span
              className="shrink-0 h-2 w-2 rounded-full bg-[var(--red)]"
              aria-hidden
            />
            <p className="text-sm">
              Projected end-of-month spend{" "}
              <span className="tabular-nums font-medium">
                {formatCostUsd(liveForecast.projected_eom_usd)}
              </span>{" "}
              exceeds the monthly ceiling of{" "}
              <span className="tabular-nums font-medium">
                {formatCostUsd(liveForecast.ceiling_usd!)}
              </span>
              .
            </p>
          </div>
        )}

        {/* Posture: KPI strip */}
        {forecastLoading && !liveForecast ? (
          <div className="grid grid-cols-2 lg:grid-cols-4 border-t border-l border-border/60">
            {[1, 2, 3, 4].map((i) => (
              <div
                key={i}
                className="flex flex-col gap-1.5 px-4 py-3 border-r border-b border-border/60"
              >
                <Skeleton className="h-3 w-20" />
                <Skeleton className="h-8 w-16" />
              </div>
            ))}
          </div>
        ) : liveForecast && liveForecast.ceiling_source_error ? (
          // Ledger/gate source degraded (bu-7o89u.1): mtd_usd/projected_eom_usd
          // /ceiling_usd are fabricated zeros/null, not a real "$0 MTD" reading.
          // Never render KpiStrip from them -- that would be the exact truth-
          // amnesty bug this bead exists to close.
          <SourceDegradedNote
            label="Spend forecast"
            detail="ceiling source unavailable"
            onRetry={() => void refetchForecast()}
          />
        ) : liveForecast ? (
          <KpiStrip forecast={liveForecast} />
        ) : forecastError ? (
          // Forecast down with nothing cached: surface it here (the posture
          // slot) rather than rendering a blank strip that reads as "$0 so far
          // this month" (bu-mkd5r, three-way state contract).
          <SourceDegradedNote
            label="Spend forecast"
            detail="unavailable"
            onRetry={() => void refetchForecast()}
          />
        ) : null}

        {/* Posture: forecast chart */}
        <section className="border border-border">
          <div className="flex items-start justify-between gap-4 px-4 py-3 border-b border-border">
            <div className="flex flex-col gap-1">
              <Eyebrow>Forecast</Eyebrow>
              <p className="text-xs text-muted-foreground">
                Solid = estimated MTD spend from public API token rate cards
                (flat-rate CLI plans may differ from actual invoices).
                Dashed = linear projection to end of month.
                {liveForecast?.ceiling_usd != null
                  ? " Red hairline = monthly ceiling."
                  : ""}
              </p>
            </div>
            {liveForecast && (
              <CeilingEdit
                currentCeiling={liveForecast.ceiling_usd}
                currentMtdUsd={
                  liveForecast.ceiling_source_error
                    ? null
                    : liveForecast.mtd_usd
                }
              />
            )}
          </div>
          <div className="p-4">
            {forecastLoading && !liveForecast ? (
              <Skeleton className="h-48 w-full" />
            ) : liveForecast && liveForecast.ceiling_source_error ? (
              // The dashed projection is derived from the degraded ledger MTD
              // (would render as a flat $0 line) -- show only the real solid
              // actuals and drop the ceiling hairline (ceiling_usd is null here
              // anyway). KpiStrip's SourceDegradedNote above already names the
              // outage; don't repeat it inline over the chart.
              <ForecastChart
                days={liveForecast.days.filter((d) => !d.projected)}
                ceiling_usd={null}
              />
            ) : liveForecast ? (
              <ForecastChart
                days={liveForecast.days}
                ceiling_usd={liveForecast.ceiling_usd}
              />
            ) : forecastError ? // Outage already announced in the posture slot above; render
            // nothing here rather than "No forecast data is available yet.",
            // which would contradict it by reading as a genuine empty
            // (bu-mkd5r, three-way state contract).
            null : (
              <p className="font-serif italic text-muted-foreground text-sm">
                No forecast data is available yet.
              </p>
            )}
            {liveForecast &&
              (liveForecast.unavailable_butlers?.length ?? 0) > 0 && (
                // Butlers dropped from the per-day fan-out powering the solid
                // actuals above (independent of ceiling_source_error) -- the
                // chart's actuals undercount, so name the gap (bu-jad4j.3 style).
                <SourceDegradedNote
                  className="mt-3"
                  label="Forecast actuals"
                  detail={`excluded, cost source unavailable: ${liveForecast.unavailable_butlers!.join(", ")}`}
                  testId="forecast-unavailable-butlers"
                />
              )}
            {liveForecast &&
              (liveForecast.ceiling_blind_to_unpriced_models ?? 0) > 0 && (
                <SourceDegradedNote
                  className="mt-3"
                  label="Monthly ceiling"
                  detail={`blind to ${liveForecast.ceiling_blind_to_unpriced_models} unpriced model${liveForecast.ceiling_blind_to_unpriced_models === 1 ? "" : "s"}: ${unpricedModelNames(liveForecast.unpriced_models)}`}
                  testId="forecast-unpriced"
                />
              )}
            {liveForecast &&
              liveForecast.divergences &&
              liveForecast.divergences.length > 0 && (
                <SourceDegradedNote
                  className="mt-3"
                  label="Forecast attribution"
                  detail={`ledger/session token drift in ${liveForecast.divergences.length} day-butler bucket${liveForecast.divergences.length === 1 ? "" : "s"}`}
                  testId="forecast-divergence"
                />
              )}
            {liveForecast?.divergence_source_error && (
              <SourceDegradedNote
                className="mt-3"
                label="Forecast attribution"
                detail="session-to-ledger comparison unavailable"
                testId="forecast-divergence-source-error"
              />
            )}
            {liveForecast?.historical_attribution_note && (
              <SourceDegradedNote
                className="mt-3"
                label="Historical attribution"
                detail={liveForecast.historical_attribution_note}
                testId="forecast-historical-attribution"
              />
            )}
          </div>
        </section>

        {/* What changed: movers strip */}
        <MoversStrip
          current={currentByButler}
          prior={priorByButler}
          windowDays={windowDays}
          isLoading={currentSummaryLoading || priorSummaryLoading}
          isError={
            currentSummaryError || priorSummaryError || moversSourceError
          }
          unavailableButlers={
            new Set([
              ...(currentSummary?.data?.unavailable_butlers ?? []),
              ...(priorSummary?.data?.unavailable_butlers ?? []),
            ])
          }
          unpricedModels={comparisonUnpricedModels}
        />

        {/* What changed: time window + honest per-butler-per-day stacked chart */}
        <section className="border border-border">
          <div className="flex flex-col gap-3 px-4 py-3 border-b border-border">
            <Eyebrow>Daily Spend</Eyebrow>
            <TimeWindowPicker
              window={spendWindow}
              formatDate={(date) => formatCostDate(date, spendDateKeyTimezone)}
              parseDate={
                usesImplicitUtcWindow ? parseSpendUtcDateKey : undefined
              }
            />
          </div>
          <div className="p-4">
            <CostStripeChart
              data={dailyData}
              isLoading={dailyLoading}
              isError={dailyError}
              sourceError={dailySourceError}
              unavailableButlers={dailyUnavailableButlers}
            />
            <section aria-label="Reported runtime cost" className="mt-3 text-xs space-y-2">
              <p>Operational totals are computed requested-route estimates. CLI estimates are separate comparison evidence.</p>
              {(currentSummaryError || currentSummary?.data?.served_source_error) && <p role="status">Served cost evidence unavailable.</p>}
              {!currentSummaryError && currentSummary?.data?.reported_cost_comparisons?.map((row) => (
                <p key={`${row.model_id}:${row.identity_authority}:${row.provenance}`}>
                  {row.model_id}: CLI estimate {row.reported_cost_usd == null ? "unknown" : `$${row.reported_cost_usd.toFixed(6)}`}; computed model estimate {row.computed_served_cost_usd == null ? "unknown" : `$${row.computed_served_cost_usd.toFixed(6)}`}; {row.comparison_state === "comparable" ? `difference $${row.difference_usd?.toFixed(6)}` : row.comparison_state} ({row.compared_execution_count} of {row.execution_count} executions compared).
                </p>
              ))}
              {!currentSummaryError && currentSummary?.data?.served_evidence_truncated && (
                <p role="status">Showing the most-used served models only; more exist in this window.</p>
              )}
            </section>
            {dailyUnpricedModels.length > 0 && (
              <SourceDegradedNote
                className="mt-3"
                label="Daily Spend"
                detail={`excludes ${unpricedCallCount(dailyUnpricedModels).toLocaleString()} unpriced calls (${unpricedModelNames(dailyUnpricedModels)})`}
                testId="daily-spend-unpriced"
              />
            )}
            {dailyDivergences.length > 0 && (
              <SourceDegradedNote
                className="mt-3"
                label="Daily Spend"
                detail={`ledger/session token drift in ${dailyDivergences.length} day-butler bucket${dailyDivergences.length === 1 ? "" : "s"}`}
                testId="daily-spend-divergence"
              />
            )}
            {dailyResponse?.meta?.divergence_source_error && (
              <SourceDegradedNote
                className="mt-3"
                label="Daily Spend"
                detail="session-to-ledger comparison unavailable"
                testId="daily-spend-divergence-source-error"
              />
            )}
            {dailyResponse?.meta?.historical_attribution_note && (
              <SourceDegradedNote
                className="mt-3"
                label="Historical attribution"
                detail={dailyResponse.meta.historical_attribution_note}
                testId="daily-spend-historical-attribution"
              />
            )}
          </div>
        </section>

        {/* Why: evidence layer, scoped to the same window as the daily chart */}
        <TopSessionsSection
          from={spendWindow.from}
          to={spendWindow.to}
          dateKeyTimezone={spendDateKeyTimezone}
        />
        <ByScheduleSection
          from={spendWindow.from}
          to={spendWindow.to}
          dateKeyTimezone={spendDateKeyTimezone}
        />

        {/* Why: period breakdown */}
        <BreakdownSection />

        {/* Controls: routing rules, in context with the signals they govern */}
        <SpendRulesSection />
      </div>
    </Page>
  );
}
