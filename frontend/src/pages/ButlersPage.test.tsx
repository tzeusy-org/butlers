/**
 * ButlersPage — unit tests for the status-board rewrite (bu-hb7dh.8)
 *
 * All data sources are mocked via useButlerStatusBoard. The hook returns rows
 * and aggregates; tests drive both to verify the full rendered surface:
 *
 *   - Header pill (healthy/total reflects aggregates)
 *   - Grid render (cells rendered for each fixture row, linked to detail pages)
 *   - Footer aggregates
 *   - Empty state ("No butlers found")
 *   - Stale-fetch banner (error + cached rows)
 *   - Loading skeleton (aria-label="Loading")
 *   - Quarantine restore chip (restore button rendered for quarantined/stale rows)
 *   - Partial-data tolerance (rows render even when some sources fail)
 *   - No inline-style violations on the page-level container
 */

import { describe, expect, it, vi, beforeEach } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";

import ButlersPage from "@/pages/ButlersPage";
import type { StatusBoardRow, StatusBoardAggregates } from "@/hooks/use-butler-status-board";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------

vi.mock("@/hooks/use-butler-status-board", () => ({
  useButlerStatusBoard: vi.fn(),
}));

vi.mock("@/hooks/use-general", () => ({
  useSetEligibility: vi.fn(),
}));

vi.mock("@/hooks/use-plugins", () => ({
  usePlugins: vi.fn(),
}));

import { useButlerStatusBoard } from "@/hooks/use-butler-status-board";
import { useSetEligibility } from "@/hooks/use-general";
import { usePlugins } from "@/hooks/use-plugins";

// ---------------------------------------------------------------------------
// Fixture helpers
// ---------------------------------------------------------------------------

const NO_OP_REFETCH = vi.fn().mockResolvedValue(undefined);

function makeAggregates(overrides: Partial<StatusBoardAggregates> = {}): StatusBoardAggregates {
  return {
    total: 0,
    butlerCount: 0,
    stafferCount: 0,
    active: 0,
    offline: 0,
    quarantined: 0,
    overdue: 0,
    unknown: 0,
    totalSessions24h: 0,
    totalSpendToday: 0,
    avgLoadPct: null,
    isLoading: false,
    isError: false,
    error: null,
    refetch: NO_OP_REFETCH,
    heartbeatSourceError: false,
    registrySourceError: false,
    eligibilityUnavailable: 0,
    hasPerEntryErrors: false,
    costSourceError: false,
    sessionsSourceError: false,
    sourcesPartiallyDegraded: false,
    ...overrides,
  };
}

function makeRow(overrides: Partial<StatusBoardRow> = {}): StatusBoardRow {
  return {
    name: "general",
    type: "butler",
    description: null,
    status: "ok",
    activity: "idle",
    cellTone: "neutral",
    eligibility: "active",
    quarantineReason: null,
    quarantinedAt: null,
    sessions24h: 0,
    costToday: 0,
    loadPct: null,
    activeSessionCount: 0,
    lastRunISO: null,
    lastHeartbeatISO: null,
    heartbeatAgeSeconds: null,
    hourlyStripe: Array(24).fill(0),
    hourlyTotal: 0,
    hourlyStripeLoading: false,
    hourlyStripeError: false,
    schemaUnreachable: false,
    heartbeatUnavailable: false,
    cadenceSeconds: null,
    cadenceLabel: null,
    silenceSeconds: null,
    cadenceStatus: "unknown",
    ...overrides,
  };
}

const NEEDS_YOU_ACTIVITIES = new Set(["offline", "quarantined", "overdue", "unknown"]);

function setHookState(rows: StatusBoardRow[], aggregates: StatusBoardAggregates) {
  const needsYou = rows.filter((r) => NEEDS_YOU_ACTIVITIES.has(r.activity));
  vi.mocked(useButlerStatusBoard).mockReturnValue({ rows, aggregates, needsYou });
}

const mockMutate = vi.fn();

function renderPage(): string {
  return renderToStaticMarkup(
    <MemoryRouter>
      <ButlersPage />
    </MemoryRouter>,
  );
}

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

beforeEach(() => {
  vi.mocked(usePlugins).mockReturnValue({
    data: { data: [] },
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof usePlugins>);
  vi.mocked(useSetEligibility).mockReturnValue({
    mutate: mockMutate,
    mutateAsync: vi.fn(),
    isPending: false,
    isSuccess: false,
    isError: false,
    isIdle: true,
    error: null,
    data: undefined,
    reset: vi.fn(),
    context: undefined,
    failureCount: 0,
    failureReason: null,
    status: "idle",
    submittedAt: 0,
    variables: undefined,
  } as unknown as ReturnType<typeof useSetEligibility>);

  // Default: empty board, not loading, not error
  setHookState([], makeAggregates());
});

// ---------------------------------------------------------------------------
// Loading state
// ---------------------------------------------------------------------------

describe("ButlersPage — loading", () => {
  it("renders the Page primitive loading skeleton (aria-label=Loading)", () => {
    setHookState([], makeAggregates({ isLoading: true }));
    const html = renderPage();
    expect(html).toContain('aria-label="Loading"');
  });
});

// ---------------------------------------------------------------------------
// Error state (full-page — no cached rows)
// ---------------------------------------------------------------------------

describe("ButlersPage — full-page error", () => {
  it("renders error region when no cached rows exist", () => {
    setHookState([], makeAggregates({ isError: true, error: new Error("network offline") }));
    const html = renderPage();
    expect(html).toContain("Something went wrong");
    expect(html).toContain("network offline");
    expect(html).toContain("Retry");
    expect(html).not.toContain("The staff, at a glance");
    expect(html).not.toContain("Sessions");
  });
});

// ---------------------------------------------------------------------------
// Empty state
// ---------------------------------------------------------------------------

describe("ButlersPage — empty state", () => {
  it("renders empty message when rows are empty and not loading/error", () => {
    setHookState([], makeAggregates({ total: 0 }));
    const html = renderPage();
    expect(html).toContain("No butlers found");
    expect(html).toContain("Check daemon status");
  });
});

// ---------------------------------------------------------------------------
// Stale-fetch banner
// ---------------------------------------------------------------------------

describe("ButlersPage — stale-fetch banner", () => {
  it("shows stale banner and cached rows when refetch fails with prior data", () => {
    // The hook sets isError only when there is NO cached data. When rows survive
    // from cache, the hook leaves isError=false but populates error. The banner
    // must key off `error != null && hasRows` — this test mirrors that contract.
    const rows = [makeRow({ name: "general" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1, isError: false, error: new Error("timed out") }));
    const html = renderPage();
    expect(html).toContain("Showing last known butler status");
    expect(html).toContain("timed out");
    expect(html).toContain("general");
    expect(html).toContain("The staff, at a glance");
    expect(html).toContain("Sessions");
  });

  it("does not show stale banner when no error", () => {
    const rows = [makeRow({ name: "general" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).not.toContain("Showing last known butler status");
  });
});

// ---------------------------------------------------------------------------
// Grid render
// ---------------------------------------------------------------------------

describe("ButlersPage — grid render", () => {
  it("renders a cell per row with name and detail-page link", () => {
    // StatusBoardCell always nests the activity-stripe door (bu-27dxl.8.3),
    // so the root tile renders as div[role=link] rather than a real <a> — the
    // destination route is exercised imperatively (see StatusBoardCell's own
    // unit tests); here we assert the cell is wired to the right butler via
    // its data-butler-name identity attribute.
    const rows = [
      makeRow({ name: "health" }),
      makeRow({ name: "finance", type: "butler" }),
    ];
    setHookState(rows, makeAggregates({ total: 2, butlerCount: 2 }));
    const html = renderPage();
    expect(html).toContain("health");
    expect(html).toContain("finance");
    expect(html).toContain('data-butler-name="health"');
    expect(html).toContain('data-butler-name="finance"');
  });

  it("renders all 12 canonical butlers", () => {
    const names = [
      "chronicler", "education", "finance", "general", "health",
      "home", "lifestyle", "messenger", "qa", "relationship", "switchboard", "travel",
    ];
    const rows = names.map((name) => makeRow({ name }));
    setHookState(rows, makeAggregates({ total: 12, butlerCount: 12 }));
    const html = renderPage();
    for (const name of names) {
      expect(html).toContain(name);
      expect(html).toContain(`data-butler-name="${name}"`);
    }
  });

  it("renders an unfamiliar butler name without errors", () => {
    const rows = [makeRow({ name: "future-butler" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).toContain("future-butler");
    expect(html).toContain('data-butler-name="future-butler"');
  });

  it("renders description when present", () => {
    const rows = [makeRow({ name: "health", description: "Tracks your wellness goals" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).toContain("Tracks your wellness goals");
  });

  it("suppresses description when absent", () => {
    const rows = [makeRow({ name: "health", description: null })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).not.toContain("Tracks your wellness goals");
  });

  it("does not duplicate the visible butler name with a native glyph title per cell", () => {
    const rows = [makeRow({ name: "health" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).toContain("health");
    expect(html).toContain('aria-label="health"');
    expect(html).not.toContain('title="health"');
  });

  it("renders sessions24h KPI value", () => {
    const rows = [makeRow({ name: "health", sessions24h: 7 })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    expect(html).toContain("7");
    expect(html).toContain("SESS 24H");
  });
});

// ---------------------------------------------------------------------------
// Header pill (healthy / total reflects aggregates)
// ---------------------------------------------------------------------------

describe("ButlersPage — BoardHeader healthy/total pill", () => {
  it("excludes overdue and canonical unknown rows from the healthy total", () => {
    // healthy = total - offline - quarantined - overdue - unknown
    // 4 total, 1 overdue, 1 unknown → 2 healthy
    const rows = [
      makeRow({ name: "a" }),
      makeRow({ name: "b" }),
      makeRow({ name: "c", activity: "overdue", cellTone: "amber" }),
      makeRow({ name: "d", activity: "unknown", cellTone: "neutral" }),
    ];
    setHookState(
      rows,
      makeAggregates({ total: 4, butlerCount: 4, overdue: 1, unknown: 1 }),
    );
    const html = renderPage();
    // BoardHeader renders "healthy/total reporting"
    expect(html).toContain("2/4 reporting");
  });
});

// ---------------------------------------------------------------------------
// Footer aggregates
// ---------------------------------------------------------------------------

describe("ButlersPage — BoardFooter aggregates", () => {
  it("renders footer with correct sessions and spend values", () => {
    const rows = [
      makeRow({ name: "a", sessions24h: 10, costToday: 1.5 }),
      makeRow({ name: "b", sessions24h: 5, costToday: 0.25 }),
    ];
    setHookState(
      rows,
      makeAggregates({ total: 2, butlerCount: 2, totalSessions24h: 15, totalSpendToday: 1.75 }),
    );
    const html = renderPage();
    // BoardFooter renders "Sessions·24h" label and total sessions
    expect(html).toContain("Sessions");
    expect(html).toContain("15");
    // BoardFooter renders spend formatted to 2dp
    expect(html).toContain("$1.75");
  });
});

// ---------------------------------------------------------------------------
// Quarantine click-to-restore
// ---------------------------------------------------------------------------

describe("ButlersPage — quarantine restore", () => {
  it("renders a restore chip for quarantined rows", () => {
    const rows = [makeRow({ name: "quarant", activity: "quarantined", eligibility: "quarantined", cellTone: "red" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1, quarantined: 1 }));
    const html = renderPage();
    // StatusBoardCell renders the activity chip as a <button> when restorable
    expect(html).toContain("QUARANTINED");
    // The restore button uses a <button> element (not just a <span>)
    expect(html).toMatch(/<button[^>]*>QUARANTINED<\/button>/);
  });

  it("renders stale rows without an operator restore action", () => {
    const rows = [makeRow({ name: "stale-butler", activity: "idle", eligibility: "stale" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();
    // Stale health observations clear through the receiver, not policy writes.
    expect(html).toMatch(/<span[^>]*>STALE<\/span>/);
    expect(html).not.toMatch(/<button[^>]*>STALE<\/button>/);
  });
});

// ---------------------------------------------------------------------------
// Partial-data tolerance
// ---------------------------------------------------------------------------

describe("ButlersPage — partial-data tolerance", () => {
  it("renders rows even when cost and load data fall back to defaults", () => {
    const rows = [
      makeRow({ name: "alpha", costToday: 0, loadPct: null, lastRunISO: null }),
      makeRow({ name: "beta", costToday: 0, loadPct: null, lastRunISO: null }),
    ];
    setHookState(rows, makeAggregates({ total: 2, butlerCount: 2 }));
    const html = renderPage();
    expect(html).toContain("alpha");
    expect(html).toContain("beta");
    // Null load renders as placeholder dash
    expect(html).toContain("—");
  });
});

// ---------------------------------------------------------------------------
// No inline-style on the page-level container
// ---------------------------------------------------------------------------

describe("ButlersPage — no inline style on page container", () => {
  it("does not emit a style attribute on the status-board grid container", () => {
    const rows = [makeRow({ name: "health" })];
    setHookState(rows, makeAggregates({ total: 1, butlerCount: 1 }));
    const html = renderPage();

    // The grid wrapper rendered by ButlersPage must not have a style attribute.
    // Match the grid container's opening tag (aria-label="Butler status board").
    const gridTagMatch = html.match(/<div[^>]*aria-label="Butler status board"[^>]*>/);
    expect(gridTagMatch).not.toBeNull();
    expect(gridTagMatch?.[0]).not.toContain("style=");
  });
});

// ---------------------------------------------------------------------------
// Needs-you triage strip (bu-86c4c.17)
// ---------------------------------------------------------------------------

describe("ButlersPage — needs-you strip", () => {
  it("collapses to a single calm line when the fleet is fully healthy", () => {
    const rows = [makeRow({ name: "a", activity: "idle" }), makeRow({ name: "b", activity: "running" })];
    setHookState(rows, makeAggregates({ total: 2, butlerCount: 2 }));
    const html = renderPage();
    expect(html).toContain("All 2 butlers healthy");
  });

  it("lists offline/quarantined/overdue rows with root-evidence reasons", () => {
    const rows = [
      makeRow({ name: "down-butler", activity: "offline", cellTone: "red", status: "down" }),
      makeRow({
        name: "banned-butler",
        activity: "quarantined",
        eligibility: "quarantined",
        cellTone: "red",
        quarantineReason: "3 consecutive heartbeat misses",
      }),
      makeRow({
        name: "late-butler",
        activity: "overdue",
        cellTone: "amber",
        cadenceLabel: "daily",
        silenceSeconds: 5 * 86400,
      }),
      makeRow({ name: "healthy-butler", activity: "idle" }),
    ];
    setHookState(rows, makeAggregates({ total: 4, butlerCount: 4, offline: 1, quarantined: 1, overdue: 1 }));
    const html = renderPage();

    expect(html).toContain("3 things need you");
    expect(html).toContain("down-butler");
    expect(html).toContain("banned-butler");
    expect(html).toContain("3 consecutive heartbeat misses");
    expect(html).toContain("late-butler");
    expect(html).toContain("silent 5d, expected daily");
    expect(html).not.toContain("All 4 butlers healthy");
  });

  it("does not render the strip when the board is empty", () => {
    setHookState([], makeAggregates({ total: 0 }));
    const html = renderPage();
    expect(html).not.toContain("All 0 butlers healthy");
    expect(html).not.toContain("things need you");
  });

  it("surfaces a butler with unknown liveness rather than a falsely confident all-clear (bu-qvnce.1)", () => {
    const rows = [
      makeRow({ name: "healthy-butler", activity: "idle" }),
      makeRow({ name: "unreachable-butler", activity: "unknown", cellTone: "neutral" }),
    ];
    setHookState(rows, makeAggregates({ total: 2, butlerCount: 2 }));
    const html = renderPage();

    expect(html).toContain("1 thing needs you");
    expect(html).toContain("unreachable-butler");
    expect(html).toContain("liveness unknown, heartbeat unavailable");
    expect(html).not.toContain("All 2 butlers healthy");
  });

  it("renders the Domain plugins hairline grid when plugins are loaded in-process", () => {
    setHookState([makeRow({ name: "jarvis", activity: "idle" })], makeAggregates({ total: 1, butlerCount: 1, active: 1 }));
    vi.mocked(usePlugins).mockReturnValue({
      data: {
        data: [
          {
            name: "finance",
            display_name: "Finance",
            description: "Transactions, bills, subscriptions, and budgets.",
            schema_name: "finance",
            enabled: true,
            modules: ["finance"],
            schedule_count: 3,
            has_api_router: true,
            has_migrations: true,
            skills: ["bill-reminder"],
            keywords: ["bill"],
          },
          {
            name: "health",
            display_name: "Health",
            description: "Measurements, medications, and meals.",
            schema_name: "health",
            enabled: false,
            modules: ["health"],
            schedule_count: 1,
            has_api_router: true,
            has_migrations: true,
            skills: [],
            keywords: ["health"],
          },
        ],
      },
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof usePlugins>);

    const html = renderPage();
    expect(html).toContain("domain-plugins-section");
    expect(html).toContain("1 of 2 loaded in-process");
    expect(html).toContain("domain-plugin-cell-finance");
    expect(html).toContain("3 schedules");
    expect(html).toContain("1 skill");
    expect(html).toContain("domain-plugin-cell-health");
  });
});
