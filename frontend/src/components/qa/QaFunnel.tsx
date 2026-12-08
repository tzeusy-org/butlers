import { Link } from "react-router";

import type { QaFunnelStats, QaHandoffFunnel, QaPublicationStatus } from "@/api/types";
import { cn } from "@/lib/utils";

export interface QaFunnelProps {
  funnel: QaFunnelStats | null | undefined;
  handoffFunnel?: QaHandoffFunnel | null;
  publication?: QaPublicationStatus | null;
  lastPrOpenedAt?: string | null;
  lastPrMergedAt?: string | null;
  lastPrMergedNumber?: number | null;
  since?: "24h" | "7d" | "30d" | "all";
  activeState?: string;
  unavailable?: boolean;
  className?: string;
}

interface FunnelStage {
  id: string;
  label: string;
  value: string;
  sub: string;
  href?: string;
  muted?: boolean;
  active?: boolean;
}

const MS_PER_DAY = 86_400_000;

function formatRelativeDays(iso: string): string | null {
  const ms = Date.parse(iso);
  if (Number.isNaN(ms)) return null;
  const days = Math.max(0, Math.floor((Date.now() - ms) / MS_PER_DAY));
  if (days === 0) return "today";
  if (days === 1) return "1 day ago";
  return `${days} days ago`;
}

function formatLastFixHeadline(
  lastPrMergedAt: string | null | undefined,
  lastPrMergedNumber: number | null | undefined,
  lastPrOpenedAt: string | null | undefined,
  unavailable: boolean,
): string {
  if (unavailable) return "summary unavailable";
  if (!lastPrMergedAt) {
    const openedRel = lastPrOpenedAt ? formatRelativeDays(lastPrOpenedAt) : null;
    return openedRel
      ? `last fix landed: never · last PR opened ${openedRel}`
      : "last fix landed: never";
  }
  const mergedRel = formatRelativeDays(lastPrMergedAt);
  if (!mergedRel) return "last fix landed: never";
  const prSuffix = lastPrMergedNumber != null ? ` (#${lastPrMergedNumber})` : "";
  return `last fix landed ${mergedRel}${prSuffix}`;
}

function stageHref(
  since: "24h" | "7d" | "30d" | "all",
  state?: string,
): string {
  const params = new URLSearchParams();
  if (since !== "7d") params.set("since", since);
  if (state) params.set("state", state);
  const qs = params.toString();
  return qs ? `/qa?${qs}` : "/qa";
}

export function QaFunnel({
  funnel,
  handoffFunnel,
  publication,
  lastPrOpenedAt,
  lastPrMergedAt,
  lastPrMergedNumber,
  since = "7d",
  activeState = "all",
  unavailable = false,
  className,
}: QaFunnelProps) {
  const isUnavailable = unavailable || funnel == null;
  const windowLabel = funnel?.window ?? since;
  const pubOff = publication?.enabled === false || publication?.state === "paused";

  const stages: FunnelStage[] = isUnavailable
    ? [
        { id: "findings", label: "findings", value: "—", sub: "summary unavailable", muted: true },
        { id: "novel", label: "novel", value: "—", sub: "summary unavailable", muted: true },
        { id: "dispatched", label: "dispatched", value: "—", sub: "summary unavailable", muted: true },
        { id: "fix-committed", label: "fix committed", value: "—", sub: "summary unavailable", muted: true },
        { id: "published", label: "published", value: "—", sub: "summary unavailable", muted: true },
        { id: "merged", label: "merged", value: "—", sub: "summary unavailable", muted: true },
        { id: "recovered", label: "recovered", value: "—", sub: "summary unavailable", muted: true },
      ]
    : [
        {
          id: "findings",
          label: "findings",
          value: String(funnel.findings),
          sub: windowLabel === "all" ? "all time" : `${windowLabel} window`,
        },
        {
          id: "novel",
          label: "novel",
          value: String(funnel.novel),
          sub: "deduped",
        },
        {
          id: "dispatched",
          label: "dispatched",
          value: String(funnel.dispatched),
          sub: "investigated",
          href: stageHref(windowLabel),
          active: activeState === "all",
        },
        {
          id: "fix-committed",
          label: "fix committed",
          value: String(funnel.fix_committed),
          sub: pubOff && funnel.fix_committed > 0 ? "held locally" : "diff retained",
          href: stageHref(windowLabel, "committed"),
          active: activeState === "committed",
        },
        pubOff && funnel.published === 0
          ? {
              id: "published",
              label: "published",
              value: "n/a",
              sub: "publication off",
              muted: true,
            }
          : {
              id: "published",
              label: "published",
              value: String(funnel.published),
              sub: "PR opened",
              href: stageHref(windowLabel, "published"),
              active: activeState === "published",
            },
        pubOff && funnel.merged === 0
          ? {
              id: "merged",
              label: "merged",
              value: "n/a",
              sub: "publication off",
              muted: true,
            }
          : {
              id: "merged",
              label: "merged",
              value: String(funnel.merged),
              sub: "PR landed",
              href: stageHref(windowLabel, "landed"),
              active: activeState === "landed",
            },
        {
          id: "recovered",
          label: "recovered",
          value: funnel.recovered == null ? "n/a" : String(funnel.recovered),
          sub: funnel.recovered == null ? "not yet wired" : "verified",
          muted: funnel.recovered == null,
        },
      ];

  const recencyHeadline = formatLastFixHeadline(
    lastPrMergedAt,
    lastPrMergedNumber,
    lastPrOpenedAt,
    isUnavailable,
  );

  return (
    <section
      aria-label="QA remediation funnel"
      data-testid="qa-funnel"
      className={cn("space-y-2", className)}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
          Remediation funnel · {windowLabel === "all" ? "all time" : `last ${windowLabel}`}
        </p>
        <p
          data-testid="qa-funnel-last-fix"
          className="font-mono text-[11px] text-muted-foreground tnum"
        >
          {recencyHeadline}
        </p>
      </div>

      <ol className="grid grid-cols-2 gap-y-2 divide-border/60 sm:grid-cols-7 sm:divide-x">
        {stages.map((stage) => {
          const inner = (
            <>
              <span className="block font-mono text-[10px] uppercase tracking-[0.12em] text-muted-foreground">
                {stage.label}
              </span>
              <span
                data-testid={`qa-funnel-${stage.id}-value`}
                className={cn(
                  "mt-0.5 block font-sans text-xl font-medium leading-tight tracking-[-0.02em] tnum",
                  stage.muted ? "text-muted-foreground" : "text-foreground",
                )}
              >
                {stage.value}
              </span>
              <span className="mt-0.5 block font-mono text-[10px] leading-none text-muted-foreground">
                {stage.sub}
              </span>
            </>
          );

          return (
            <li
              key={stage.id}
              className="px-0 sm:px-3 sm:first:pl-0 sm:last:pr-0"
            >
              {stage.href ? (
                <Link
                  to={stage.href}
                  data-testid={`qa-funnel-${stage.id}-link`}
                  aria-current={stage.active ? "page" : undefined}
                  className={cn(
                    "block rounded px-1.5 py-1 transition-colors duration-fast hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-focus",
                    stage.active && "bg-accent/40",
                  )}
                >
                  {inner}
                </Link>
              ) : (
                <div className="px-1.5 py-1">{inner}</div>
              )}
            </li>
          );
        })}
      </ol>

      {handoffFunnel ? (
        <div
          data-testid="qa-handoff-funnel"
          className="border-t border-border/50 pt-2 space-y-1.5"
        >
          <p className="font-mono text-[10px] uppercase tracking-[0.14em] text-muted-foreground">
            Fleet handoff funnel · tracker state: {handoffFunnel.tracker_state} to runtime
          </p>
          <ol className="grid grid-cols-2 gap-y-2 divide-border/60 sm:grid-cols-7 sm:divide-x">
            {[
              {
                id: "admitted",
                label: "admitted",
                value: String(handoffFunnel.admitted),
                sub: handoffFunnel.pending > 0 ? `${handoffFunnel.pending} pending` : "outbox total",
                muted: false,
              },
              {
                id: "offered",
                label: "offered",
                value: String(handoffFunnel.offered),
                sub: "ready for fleet",
                muted: false,
              },
              {
                id: "tracker",
                label: "tracker",
                value: handoffFunnel.tracker_state,
                sub: "unknown to runtime",
                muted: true,
              },
              {
                id: "merged-seen",
                label: "merged seen",
                value: String(handoffFunnel.merged_seen),
                sub: "git trailer",
                muted: false,
              },
              {
                id: "deployed",
                label: "deployed",
                value: String(handoffFunnel.deployed),
                sub: "ancestry match",
                muted: false,
              },
              {
                id: "verified",
                label: "verified",
                value: String(handoffFunnel.verified),
                sub: "recovered",
                muted: false,
              },
              {
                id: "regressed",
                label: "regressed",
                value: String(handoffFunnel.regressed),
                sub: "reopened gen",
                muted: handoffFunnel.regressed === 0,
              },
            ].map((stage) => (
              <li
                key={stage.id}
                className="px-0 sm:px-3 sm:first:pl-0 sm:last:pr-0"
              >
                <div className="px-1.5 py-0.5">
                  <span className="block font-mono text-[10px] uppercase tracking-[0.12em] text-muted-foreground">
                    {stage.label}
                  </span>
                  <span
                    data-testid={`qa-handoff-funnel-${stage.id}-value`}
                    className={cn(
                      "mt-0.5 block font-sans text-base font-medium leading-tight tracking-[-0.02em] tnum",
                      stage.muted ? "text-muted-foreground" : "text-foreground",
                    )}
                  >
                    {stage.value}
                  </span>
                  <span className="mt-0.5 block font-mono text-[10px] leading-none text-muted-foreground">
                    {stage.sub}
                  </span>
                </div>
              </li>
            ))}
          </ol>
        </div>
      ) : null}
    </section>
  );
}
