/**
 * SettingsConsolePage — /settings  [bu-ju4kh §7.2]
 *
 * The Settings Console root. Aggregates sub-page summaries in a panel grid
 * and surfaces an AttentionStrip for items requiring human review.
 *
 * Layout:
 *   - Page heading (h1: "Settings")
 *   - AttentionStrip — attention items from GET /api/settings/console
 *   - Header KPI strip — 4 counts: active butlers, spend MTD, open approvals,
 *     models verified / total
 *   - Panel grid — one panel per sub-route; each fetches its own summary
 *     endpoint in parallel (a slow panel MUST NOT block the others)
 *
 * Design language: Dispatch. No card chrome, no word-badges — state is a
 * {dot, numeral, colour} only when state demands. Display weight 500 (never
 * 700). Numerals are tabular. Mirrors the SettingsModelsPage treatment and
 * the shared atoms in components/ui/atoms.tsx.
 *
 * Design refs: §7.2, settings-redesign.jsx :: SettingsConsole
 * CSS: .attention-row[data-tone="red"|"amber"] from frontend/src/index.css
 *
 * bu-ju4kh — Phase 5: /settings Console
 */

import { useMemo, useState } from "react";
import { useNavigate } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "@/api/client";
import type { ApprovalMetricsResponse } from "@/api/types";
import { Skeleton } from "@/components/ui/skeleton";
import { SourceDegradedNote } from "@/components/ui/query-boundary";
import { Eyebrow } from "@/components/ui/Eyebrow";
import { InlineActionLink } from "@/components/ui/inline-action-link";
import { cn } from "@/lib/utils";
import { Time } from "@/components/ui/time";
import { POLL_BUS_RECONCILE_MS } from "@/lib/poll-policy";
import {
  useSettingsConsoleLive,
  type AttentionItem,
  type ConsoleData,
  type HeaderCounts,
} from "@/hooks/use-settings-console-live";
import {
  isCompleteApprovalMetricsResponse,
  pendingApprovalMetricSourcesDegraded,
} from "@/hooks/use-approvals";
import {
  useRegisterCommands,
  type PaletteCommand,
} from "@/lib/command-registry";
import { useLocationRetention } from "@/hooks/use-location-retention";
import { usePublicMcpSummary } from "@/hooks/use-public-mcp-controls";
import { listCustodyHolds } from "@/api/custody.ts";

// Minimal types for per-panel summaries (pulled from their own endpoints)

interface SpendSummary {
  // Sourced from GET /api/spend/forecast, priced from public.token_usage_ledger
  // via the shared price_mtd_from_ledger helper (bu-7o89u.1/.2) -- the same
  // figure the spawn-deny gate enforces, not a rolling-30d fan-out mislabeled
  // "MTD".
  mtd_usd: number;
  // True when the ledger/ceiling query failed or no DB pool was wired --
  // mtd_usd is then a fabricated 0, never a genuine "$0 this month" reading.
  ceiling_source_error?: boolean;
}

interface ModelStats {
  total: number;
  ok: number;
  errors: number;
}

interface ApprovalMetricsSummary {
  pending: number;
  pendingActionsSourcesDegraded: string[];
}

// ---------------------------------------------------------------------------
// API helpers — each panel fetches independently
// ---------------------------------------------------------------------------

function fetchConsole(): Promise<{ data: ConsoleData }> {
  return apiFetch<{ data: ConsoleData }>("/settings/console");
}

function fetchSpendSummary(): Promise<{ data: SpendSummary }> {
  // GET /api/spend/forecast, not GET /spend?period=30d: the forecast endpoint
  // prices mtd_usd from the ledger (bu-7o89u.1) so this panel's "MTD" label
  // matches the number the spawn-deny gate enforces, instead of a rolling-30d
  // fan-out mislabeled as MTD (bu-7o89u.2).
  return apiFetch<{ data: SpendSummary }>("/spend/forecast");
}

function fetchModelStats(): Promise<ModelStats> {
  return apiFetch<{
    data: Array<{ last_verified_ok: boolean | null; enabled: boolean }>;
  }>("/settings/models").then((res) => {
    const enabled = res.data.filter((m) => m.enabled);
    const ok = enabled.filter((m) => m.last_verified_ok === true).length;
    const errors = enabled.filter((m) => m.last_verified_ok === false).length;
    return { total: enabled.length, ok, errors };
  });
}

function fetchApprovalMetrics(): Promise<ApprovalMetricsSummary> {
  return apiFetch<ApprovalMetricsResponse>("/approvals/metrics").then((response) => {
    if (!isCompleteApprovalMetricsResponse(response)) {
      throw new Error("Approval metrics response is incomplete");
    }

    return {
      pending: response.data.total_pending,
      pendingActionsSourcesDegraded: pendingApprovalMetricSourcesDegraded(response),
    };
  });
}

// ---------------------------------------------------------------------------
// AttentionStrip
//
// Not shared with components/ingestion/connectors/AttentionStrip.tsx
// (bu-q5mb1): that one renders a horizontal wrapping strip of links derived
// client-side from raw ConnectorSummary[], with no truncation or expand
// state. This one renders a vertical bordered list of pre-computed,
// bus-live AttentionItem rows with server-side capping and an
// expand/collapse control. The data shapes and layouts don't overlap enough
// to share render logic, so they're kept as two deliberately separate
// components rather than one parameterized primitive.
// ---------------------------------------------------------------------------

function AttentionStrip({
  items,
  allItems,
  truncatedCount,
  onNavigate,
}: {
  items: AttentionItem[];
  allItems: AttentionItem[];
  truncatedCount: number;
  onNavigate: (route: string) => void;
}) {
  const [isExpanded, setIsExpanded] = useState(false);
  const visibleItems = isExpanded ? allItems : items;

  if (allItems.length === 0) {
    return (
      <p className="font-serif italic text-muted-foreground text-sm">
        Everything is in hand.
      </p>
    );
  }

  return (
    <div
      id="settings-console-attention-items"
      className="flex flex-col gap-0 overflow-hidden border border-border"
    >
      {visibleItems.map((item) => (
        <div
          key={item.id}
          className="attention-row flex items-center justify-between gap-4 px-4 py-3"
          data-tone={item.tone}
          role="alert"
          aria-label={item.text}
        >
          <div className="flex items-center gap-3 min-w-0">
            <span
              className={cn(
                "shrink-0 h-2 w-2 rounded-full",
                item.tone === "red" ? "bg-[var(--red)]" : "bg-[var(--amber)]",
              )}
              aria-hidden
            />
            <p className="text-sm truncate">{item.text}</p>
          </div>
          <InlineActionLink
            onClick={() => onNavigate(item.action_route)}
            className="shrink-0"
            aria-label={`Go to ${item.action_route}`}
          >
            Review →
          </InlineActionLink>
        </div>
      ))}
      {truncatedCount > 0 && (
        <div className="px-4 py-2 font-mono text-[11px] text-muted-foreground border-t border-border flex items-center justify-between">
          <span>
            {isExpanded
              ? `${truncatedCount} item${truncatedCount !== 1 ? "s" : ""} revealed.`
              : `${truncatedCount} more item${truncatedCount !== 1 ? "s" : ""} not shown.`}
          </span>
          <InlineActionLink
            aria-controls="settings-console-attention-items"
            aria-expanded={isExpanded}
            onClick={() => setIsExpanded((expanded) => !expanded)}
            className="text-[11px]"
          >
            {isExpanded
              ? `Show ${truncatedCount} fewer →`
              : `...${truncatedCount} more →`}
          </InlineActionLink>
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Clock — mono HH:MM 24h, tabular nums, updates every minute
// ---------------------------------------------------------------------------

function ConsoleClock() {
  return (
    <Time
      value={new Date()}
      mode="clock-24h-mono"
      showTitle={false}
      className="text-sm text-muted-foreground"
    />
  );
}

// ---------------------------------------------------------------------------
// KPI strip — hairline-divided, no card chrome. Mega numerals are weight 500,
// tabular. State colour appears only when state demands (open approvals > 0).
// ---------------------------------------------------------------------------

function KpiCell({
  label,
  value,
  tone = "fg",
  loading,
}: {
  label: string;
  value: React.ReactNode;
  tone?: "fg" | "red";
  loading?: boolean;
}) {
  return (
    <div className="flex flex-col gap-1.5 px-4 py-3 border-r border-b border-border/60 last:border-r-0 sm:[&:nth-child(2)]:border-r-0 lg:[&:nth-child(2)]:border-r lg:[&:nth-child(4)]:border-r-0">
      <Eyebrow as="p">{label}</Eyebrow>
      {loading ? (
        <Skeleton className="h-8 w-16" />
      ) : (
        <span
          className={cn(
            "text-[28px] font-medium tracking-tight tabular-nums leading-none",
            tone === "red" ? "text-[var(--red-text)]" : "text-foreground",
          )}
        >
          {value}
        </span>
      )}
    </div>
  );
}

function KpiStrip({
  counts,
  loading,
}: {
  counts: HeaderCounts | undefined;
  loading: boolean;
}) {
  const openApprovals = counts?.open_approvals;
  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 border-t border-l border-border/60">
      <KpiCell
        label="Active Butlers"
        value={counts?.active_butlers ?? "—"}
        loading={loading}
      />
      <KpiCell
        label="Spend MTD"
        value={
          counts?.spend_mtd_usd != null
            ? `$${counts.spend_mtd_usd.toFixed(2)}`
            : "—"
        }
        loading={loading}
      />
      <KpiCell
        label="Open Approvals"
        value={openApprovals ?? "—"}
        tone={openApprovals != null && openApprovals > 0 ? "red" : "fg"}
        loading={loading}
      />
      <KpiCell
        label="Models OK"
        value={
          counts?.models_verified != null && counts?.models_total != null
            ? `${counts.models_verified}/${counts.models_total}`
            : "—"
        }
        loading={loading}
      />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Individual console panels — hairline cells, no card chrome
// ---------------------------------------------------------------------------

function PanelShell({
  title,
  description,
  href,
  children,
  onNavigate,
}: {
  title: string;
  description: string;
  href: string;
  children: React.ReactNode;
  onNavigate: (route: string) => void;
}) {
  return (
    <div
      className="group flex flex-col gap-3 border-r border-b border-border/60 px-4 py-4 cursor-pointer transition-colors hover:bg-muted/30"
      onClick={() => onNavigate(href)}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") onNavigate(href);
      }}
      aria-label={`Go to ${title}`}
    >
      <div className="flex flex-col gap-1">
        <div className="flex items-baseline justify-between gap-2">
          <span className="text-base font-medium tracking-tight">{title}</span>
          <span
            className="font-mono text-xs text-muted-foreground opacity-0 group-hover:opacity-100 transition-opacity"
            aria-hidden
          >
            →
          </span>
        </div>
        <p className="text-xs text-muted-foreground leading-relaxed">
          {description}
        </p>
      </div>
      {children}
    </div>
  );
}

// Models panel — independent fetch
function ModelsPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["console-panel-models"],
    queryFn: fetchModelStats,
    retry: 1,
  });

  return (
    <PanelShell
      title="Models"
      description="Catalog health and verification status."
      href="/settings/models"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : (
        <div className="flex items-baseline gap-2">
          <span className="text-[22px] font-medium tabular-nums leading-none">
            {data?.ok ?? 0}
          </span>
          <span className="text-xs text-muted-foreground">
            verified / {data?.total ?? 0} enabled
          </span>
          {(data?.errors ?? 0) > 0 && (
            <span className="ml-auto inline-flex items-center gap-1.5 font-mono text-xs tabular-nums text-[var(--red-text)]">
              <span
                className="h-1.5 w-1.5 rounded-full bg-[var(--red)]"
                aria-hidden
              />
              {data!.errors} error{data!.errors !== 1 ? "s" : ""}
            </span>
          )}
        </div>
      )}
    </PanelShell>
  );
}

// Spend panel — independent fetch
function SpendPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["console-panel-spend"],
    queryFn: fetchSpendSummary,
    retry: 1,
  });

  return (
    <PanelShell
      title="Spend"
      description="Monthly cost tracking and forecast."
      href="/spend"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : data?.data.ceiling_source_error ? (
        // Ledger/gate source degraded (bu-7o89u.1): mtd_usd is a fabricated
        // 0, not a genuine "$0 this month" reading -- never render it.
        // Stop propagation so the Retry button doesn't bubble into
        // PanelShell's onClick and navigate to /spend instead of retrying.
        // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-static-element-interactions -- not itself interactive; onClick only swallows bubbling so clicking Retry doesn't trigger the ancestor PanelShell's click-to-navigate.
        <div onClick={(e) => e.stopPropagation()}>
          <SourceDegradedNote
            label="Spend MTD"
            detail="ledger unavailable"
            onRetry={() => {
              void refetch();
            }}
          />
        </div>
      ) : (
        <div className="flex items-baseline gap-2">
          <span className="text-[22px] font-medium tabular-nums leading-none">
            ${(data?.data.mtd_usd ?? 0).toFixed(2)}
          </span>
          <span className="text-xs text-muted-foreground">MTD</span>
        </div>
      )}
    </PanelShell>
  );
}

// Approvals panel — independent fetch
function ApprovalsPanel({
  onNavigate,
}: {
  onNavigate: (route: string) => void;
}) {
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["console-panel-approvals"],
    queryFn: fetchApprovalMetrics,
    retry: 1,
  });

  const pending = data?.pending ?? 0;
  const pendingActionsSourcesDegraded =
    data?.pendingActionsSourcesDegraded ?? [];

  return (
    <PanelShell
      title="Approvals"
      description="Pending actions awaiting your decision."
      href="/approvals"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : pendingActionsSourcesDegraded.length > 0 ? (
        // Stop propagation so Retry does not trigger PanelShell navigation.
        // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-static-element-interactions -- not itself interactive; onClick only swallows bubbling from the nested native Retry button.
        <div onClick={(event) => event.stopPropagation()}>
          <SourceDegradedNote
            label="Pending approvals"
            detail={`${pendingActionsSourcesDegraded.join(", ")} unavailable. Count may be incomplete.`}
            onRetry={() => void refetch()}
            testId="settings-console-approvals-degraded"
          />
        </div>
      ) : (
        <div className="flex items-baseline gap-2">
          <span
            className={cn(
              "text-[22px] font-medium tabular-nums leading-none",
              pending > 0 ? "text-[var(--red-text)]" : "text-foreground",
            )}
          >
            {pending}
          </span>
          <span className="text-xs text-muted-foreground">
            {pending === 1 ? "approval" : "approvals"} pending
          </span>
        </div>
      )}
    </PanelShell>
  );
}

// Permissions panel — static summary, no sub-fetch needed
function PermissionsPanel({
  onNavigate,
}: {
  onNavigate: (route: string) => void;
}) {
  return (
    <PanelShell
      title="Permissions"
      description="Butler × permission matrix, webhooks, and data ops."
      href="/settings/permissions"
      onNavigate={onNavigate}
    >
      <p className="text-xs text-muted-foreground leading-relaxed">
        Manage access policies, webhook integrations, and export or wipe
        controls.
      </p>
    </PanelShell>
  );
}

// Projections panel — static summary
function ProjectionsPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  return (
    <PanelShell
      title="Projections"
      description="Glance surfaces, their last fetch, rotate and revoke."
      href="/settings/projections"
      onNavigate={onNavigate}
    >
      <p className="text-xs text-muted-foreground leading-relaxed">
        See which wall displays, e-ink panels, and sensors read a glance, and cut one off.
      </p>
    </PanelShell>
  );
}

// Secrets panel — static summary
function SecretsPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  return (
    <PanelShell
      title="Secrets"
      description="Credential inventory, probes, and audit history."
      href="/secrets"
      onNavigate={onNavigate}
    >
      <p className="text-xs text-muted-foreground leading-relaxed">
        Inspect API keys, CLI tokens, user credentials, and the Google OAuth app
        configuration, plus what each credential feeds.
      </p>
    </PanelShell>
  );
}

// Public MCP panel — independent summary fetch (REQ-dashboard-settings-console-002)
function PublicMcpPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  const { data, isLoading, isError, refetch } = usePublicMcpSummary();
  const summary = data?.data;

  return (
    <PanelShell
      title="Public MCP"
      description="Kill switches for the internet-facing read surface."
      href="/settings/public-mcp"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError || typeof summary?.disabled_domains !== "number" ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : (
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span
            className={cn(
              "text-[22px] font-medium tabular-nums leading-none",
              summary.disabled_domains > 0 || summary.all_disabled
                ? "text-[var(--amber-text)]"
                : "text-foreground",
            )}
          >
            {summary.disabled_domains}
          </span>
          <span className="text-xs text-muted-foreground">
            of {summary.total_domains} domains disabled
          </span>
          <span
            className={cn(
              "ml-auto text-xs",
              summary.all_disabled || summary.missing_rows > 0
                ? "text-[var(--amber-text)]"
                : "text-muted-foreground",
            )}
          >
            {summary.missing_rows > 0
              ? `${summary.missing_rows} switch rows missing`
              : summary.all_disabled
                ? "All switch: disabled"
                : "All switch: enabled"}
          </span>
        </div>
      )}
    </PanelShell>
  );
}

// Endpoint holds panel: surfaces active channel holds inside Settings Console
// (moved out of the primary navigation rail while preserving /custody deep links).
function EndpointHoldsPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  const { data: holds, isLoading, isError, refetch } = useQuery({
    queryKey: ["custody-holds"],
    queryFn: listCustodyHolds,
    staleTime: 60_000,
  });

  return (
    <PanelShell
      title="Endpoint holds"
      description="Held channels and device recovery cases."
      href="/custody"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError || !Array.isArray(holds) ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              void refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : (
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span
            className={cn(
              "text-[22px] font-medium tabular-nums leading-none",
              holds.length > 0 ? "text-[var(--amber-text)]" : "text-foreground",
            )}
          >
            {holds.length}
          </span>
          <span className="text-xs text-muted-foreground">
            active hold{holds.length === 1 ? "" : "s"}
          </span>
          <span className="ml-auto text-xs text-muted-foreground">
            {holds.length === 0 ? "All channels clear" : "Review & release"}
          </span>
        </div>
      )}
    </PanelShell>
  );
}

// Location retention panel: the raw OwnTracks expiry switch at a glance (bu-s11n0s.75)
function LocationRetentionPanel({ onNavigate }: { onNavigate: (route: string) => void }) {
  const { data: policy, isLoading, isError, refetch } = useLocationRetention();

  return (
    <PanelShell
      title="Location retention"
      description="Raw OwnTracks fixes: horizon and expiry switch."
      href="/settings/location-retention"
      onNavigate={onNavigate}
    >
      {isLoading ? (
        <Skeleton className="h-8 w-full" />
      ) : isError || typeof policy?.enforced !== "boolean" ? (
        <p className="text-sm text-muted-foreground">
          Failed to load.{" "}
          <InlineActionLink
            onClick={(e) => {
              e.stopPropagation();
              refetch();
            }}
          >
            Retry →
          </InlineActionLink>
        </p>
      ) : (
        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span
            className={cn(
              "text-sm font-medium",
              policy.enforced ? "text-foreground" : "text-[var(--amber-text)]",
            )}
          >
            {policy.enforced ? "Expiry on" : "Expiry off"}
          </span>
          <span className="text-xs text-muted-foreground">
            {policy.enforced
              ? `raw fixes deleted after ${policy.days} days`
              : `${policy.days}-day horizon; raw fixes kept`}
          </span>
        </div>
      )}
    </PanelShell>
  );
}

// ---------------------------------------------------------------------------
// Main page
// ---------------------------------------------------------------------------

export default function SettingsConsolePage() {
  const navigate = useNavigate();

  const {
    data: consoleResp,
    isLoading: consoleLoading,
    isError: consoleError,
    refetch: consoleRefetch,
  } = useQuery({
    queryKey: ["settings-console"],
    queryFn: fetchConsole,
    staleTime: 10_000,
    // Bus-covered (bu-3quv8): header_delta / attention_add / attention_remove
    // events on the shared fleet event bus drive live updates (see
    // useSettingsConsoleLive below); this poll is the reconciliation sweep,
    // not the primary update path.
    refetchInterval: POLL_BUS_RECONCILE_MS,
  });

  // Live console state: layers header_delta / attention_add / attention_remove
  // bus events on top of the REST snapshot above (see use-settings-console-live.ts).
  // Returns undefined until the first GET response lands, same as before this port.
  const consoleData = useSettingsConsoleLive(consoleResp?.data);

  function handleNavigate(route: string) {
    navigate(route);
  }

  // Palette verb (bu-t64p2 -- reachability sweep, bu-qvnce.11 slice 5). The
  // per-panel "handleNavigate" tiles just jump to other settings routes
  // already reachable via the Pages group, so they're not duplicated here --
  // this is the one non-navigation action on this page, surfaced
  // unconditionally rather than only from the error-state "Retry" link.
  const settingsConsoleCommands = useMemo<PaletteCommand[]>(
    () => [
      {
        id: "settings-console-reload",
        label: "Reload settings console",
        keywords: ["refresh", "reload"],
        perform: () => void consoleRefetch(),
      },
    ],
    [consoleRefetch],
  );
  useRegisterCommands(settingsConsoleCommands);

  return (
    <div className="space-y-6">
      {/* ------------------------------------------------------------------ */}
      {/* Page heading                                                         */}
      {/* ------------------------------------------------------------------ */}
      <div className="flex items-start justify-between gap-4">
        <div>
          <Eyebrow as="p" className="mb-2">
            system · console
          </Eyebrow>
          <h1 className="text-3xl font-medium tracking-tight leading-tight">
            Settings
          </h1>
          <p className="text-muted-foreground mt-1 text-sm">
            System configuration, model catalog, spend controls, and access
            management.
          </p>
        </div>
        <ConsoleClock />
      </div>

      {/* ------------------------------------------------------------------ */}
      {/* AttentionStrip                                                        */}
      {/* ------------------------------------------------------------------ */}
      {consoleLoading ? (
        <div className="space-y-1">
          <Skeleton className="h-12 w-full" />
          <Skeleton className="h-12 w-full" />
        </div>
      ) : consoleError ? (
        <div
          className="attention-row px-4 py-3 flex items-center justify-between"
          data-tone="amber"
          role="alert"
        >
          <p className="text-sm">Could not load console status.</p>
          <InlineActionLink
            onClick={() => consoleRefetch()}
          >
            Retry →
          </InlineActionLink>
        </div>
      ) : consoleData ? (
        <AttentionStrip
          items={consoleData.attention}
          allItems={consoleData.attention_all}
          truncatedCount={consoleData.attention_truncated_count}
          onNavigate={handleNavigate}
        />
      ) : null}

      {/* ------------------------------------------------------------------ */}
      {/* Header KPI strip                                                     */}
      {/* ------------------------------------------------------------------ */}
      <KpiStrip counts={consoleData?.header_counts} loading={consoleLoading} />

      {/* ------------------------------------------------------------------ */}
      {/* Panel grid — each panel fetches its own data independently          */}
      {/* Hairline frame: outer border-t/border-l, cells border-r/border-b.   */}
      {/* ------------------------------------------------------------------ */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 border-t border-l border-border/60">
        {/* Models — independent fetch, failures do not block other panels */}
        <ModelsPanel onNavigate={handleNavigate} />

        {/* Spend — independent fetch */}
        <SpendPanel onNavigate={handleNavigate} />

        {/* Approvals — independent fetch */}
        <ApprovalsPanel onNavigate={handleNavigate} />

        {/* Permissions — static panel (navigates to sub-route) */}
        <PermissionsPanel onNavigate={handleNavigate} />

        {/* Secrets — static panel (Google OAuth app credentials now live here) */}
        <SecretsPanel onNavigate={handleNavigate} />

        {/* Public MCP — independent summary fetch, after Secrets */}
        <PublicMcpPanel onNavigate={handleNavigate} />

        {/* Projections — static panel (navigates to sub-route) */}
        <ProjectionsPanel onNavigate={handleNavigate} />

        {/* Endpoint holds — moved from left drawer into Settings Console */}
        <EndpointHoldsPanel onNavigate={handleNavigate} />

        {/* Location retention — independent fetch of the expiry switch */}
        <LocationRetentionPanel onNavigate={handleNavigate} />
      </div>
    </div>
  );
}
