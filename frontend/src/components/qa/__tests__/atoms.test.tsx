// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  QaActiveBreakdown,
  QaActiveDismissal,
  QaCaseSummary,
  QaKpiBlock,
} from "@/api/types";
import { CaseDossierHeader, CaseList, QaFunnel, QaKpiStrip, StateTrack } from "@/components/qa";

const qaHookMocks = vi.hoisted(() => ({
  removeDismissalMutate: vi.fn(),
  dismissIssueMutate: vi.fn(),
}));

vi.mock("@/hooks/use-qa", () => ({
  useRemoveDismissal: () => ({
    mutate: qaHookMocks.removeDismissalMutate,
    isPending: false,
  }),
  useDismissQaIssue: () => ({
    mutate: qaHookMocks.dismissIssueMutate,
    isPending: false,
  }),
}));

afterEach(() => {
  cleanup();
});

const kpisWithNullMttr: QaKpiBlock = {
  prs_landed_24h: 3,
  mttr_24h_seconds: null,
  self_resolved_7d_pct: 71,
  active_cases_now: 5,
  failed_24h: 0,
  prs_landed_prior_24h: 0,
  mttr_prior_24h_seconds: null,
  self_resolved_prior_7d_pct: null,
  failed_prior_24h: 0,
};

const kpisWithDeltas: QaKpiBlock = {
  prs_landed_24h: 5,
  mttr_24h_seconds: 720,
  self_resolved_7d_pct: 80,
  active_cases_now: 2,
  failed_24h: 1,
  prs_landed_prior_24h: 3,
  mttr_prior_24h_seconds: 840,
  self_resolved_prior_7d_pct: 76,
  failed_prior_24h: 2,
};

const activeBreakdown: QaActiveBreakdown = {
  awaiting_ci: 2,
  escalated_open_cases: 1,
};

const activeDismissal: QaActiveDismissal = {
  fingerprint: "f".repeat(64),
  expires_at: "2026-05-15T10:30:00Z",
  reason: null,
};

const cases: QaCaseSummary[] = [
  {
    id: "case-1",
    short_id: "#401",
    sev: "high",
    butler: "qa",
    headline: "Runtime args dropped before adapter launch",
    detected: "2026-05-14T09:12:00Z",
    age_seconds: 5400,
    state: "pr",
    pr_state: "open",
    pr_url: "https://github.com/Tzeusy/butlers/pull/1",
    healing_session_id: "11111111-2222-3333-4444-555555555555",
    session_ids: [
      "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "99999999-8888-7777-6666-555555555555",
    ],
  },
  {
    id: "case-2",
    short_id: "#202",
    sev: "medium",
    butler: "health",
    headline: "Measurement sync stalled",
    detected: "2026-05-14T10:00:00Z",
    age_seconds: 120,
    state: "diagnose",
    pr_state: null,
    pr_url: null,
    healing_session_id: null,
    session_ids: [],
  },
];

describe("QA dossier atoms", () => {
  beforeEach(() => {
    qaHookMocks.removeDismissalMutate.mockReset();
    qaHookMocks.dismissIssueMutate.mockReset();
  });

  it("renders null MTTR as an em dash with the terminal-case sublabel", () => {
    render(<QaKpiStrip kpis={kpisWithNullMttr} active={activeBreakdown} />);

    expect(screen.getByText("mttr · 24h")).toBeTruthy();
    expect(screen.getByTestId("qa-kpi-mttr-value").textContent).toBe("—");
    expect(screen.getByText("no repairs merged in 24h")).toBeTruthy();
  });

  it("does not present a missing summary as no repairs", () => {
    render(<QaKpiStrip kpis={undefined} active={undefined} />);

    expect(screen.getByTestId("qa-kpi-mttr-value").textContent).toBe("—");
    expect(screen.getByTestId("qa-kpi-self-resolved-value").textContent).toBe("—");
    expect(screen.queryByText("no repairs merged in 24h")).toBeNull();
    expect(screen.getAllByText("summary unavailable")).toHaveLength(5);
    expect(screen.queryByText("0 awaiting CI · 0 escalated")).toBeNull();
  });

  it("renders null self-resolved as an em dash with 'no decided attempts', never 0%", () => {
    render(
      <QaKpiStrip
        kpis={{
          ...kpisWithNullMttr,
          self_resolved_7d_pct: null,
          failed_24h: 4,
          failed_gated_24h: 3,
          failed_crashed_24h: 1,
        }}
        active={activeBreakdown}
      />,
    );

    expect(screen.getByTestId("qa-kpi-self-resolved-value").textContent).toBe("—");
    expect(screen.getByText("no decided attempts")).toBeTruthy();
    expect(screen.queryByText("0%")).toBeNull();
    expect(screen.getByText("3 gated · 1 crashed")).toBeTruthy();
  });

  it("renders QaFunnel with recency headline, unreachable publication-off stages, and filtered links", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-21T12:00:00Z"));
    try {
      render(
        <MemoryRouter>
          <QaFunnel
            funnel={{
              window: "7d",
              findings: 24,
              novel: 12,
              dispatched: 8,
              fix_committed: 6,
              published: 0,
              merged: 0,
              recovered: null,
            }}
            publication={{
              enabled: false,
              state: "paused",
              held_proposals: 6,
              blocker: "bu-mc01y5.7",
              reason: "Publication paused pending isolation (bu-mc01y5.7)",
              since: null,
            }}
            lastPrMergedAt="2026-09-01T12:00:00Z"
            lastPrMergedNumber={3957}
            since="7d"
          />
        </MemoryRouter>,
      );

      expect(screen.getByTestId("qa-funnel-last-fix").textContent).toBe(
        "last fix landed 81 days ago (#3957)",
      );
      expect(screen.queryByTestId("qa-funnel-findings-link")).toBeNull();
      expect(screen.queryByTestId("qa-funnel-novel-link")).toBeNull();
      const dispatchedLink = screen.getByTestId("qa-funnel-dispatched-link");
      expect(dispatchedLink.getAttribute("href")).toBe("/qa");
      expect(dispatchedLink.getAttribute("aria-current")).toBe("page");
      expect(screen.getByTestId("qa-funnel-fix-committed-value").textContent).toBe("6");
      expect(
        screen.getByTestId("qa-funnel-fix-committed-link").getAttribute("href"),
      ).toBe("/qa?state=committed");
      expect(screen.getByTestId("qa-funnel-published-value").textContent).toBe("n/a");
      expect(screen.getByTestId("qa-funnel-merged-value").textContent).toBe("n/a");
      expect(screen.getAllByText("publication off")).toHaveLength(2);
      expect(screen.getByTestId("qa-funnel-recovered-value").textContent).toBe("n/a");
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders fleet handoff funnel counts and explicit 'unknown' tracker stage when provided", () => {
    render(
      <MemoryRouter>
        <QaFunnel
          funnel={{
            window: "7d",
            findings: 10,
            novel: 5,
            dispatched: 4,
            fix_committed: 2,
            published: 1,
            merged: 1,
            recovered: null,
          }}
          handoffFunnel={{
            admitted: 9,
            pending: 1,
            offered: 2,
            tracker_state: "unknown",
            in_progress: "unknown",
            pr_open: "unknown",
            merged_seen: 1,
            deployed: 2,
            verified: 2,
            regressed: 1,
            dismissed: 0,
            expired: 0,
          }}
          since="7d"
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("qa-handoff-funnel")).toBeTruthy();
    expect(screen.getByTestId("qa-handoff-funnel-admitted-value").textContent).toBe("9");
    expect(screen.getByTestId("qa-handoff-funnel-offered-value").textContent).toBe("2");
    expect(screen.getByTestId("qa-handoff-funnel-tracker-value").textContent).toBe("unknown");
    expect(screen.getByTestId("qa-handoff-funnel-merged-seen-value").textContent).toBe("1");
    expect(screen.getByTestId("qa-handoff-funnel-deployed-value").textContent).toBe("2");
    expect(screen.getByTestId("qa-handoff-funnel-verified-value").textContent).toBe("2");
    expect(screen.getByTestId("qa-handoff-funnel-regressed-value").textContent).toBe("1");
  });

  it("renders 'last fix landed: never' when no PR has ever merged, and '—' when summary is unavailable", () => {
    const { rerender } = render(
      <MemoryRouter>
        <QaFunnel
          funnel={{
            window: "30d",
            findings: 5,
            novel: 3,
            dispatched: 2,
            fix_committed: 1,
            published: 1,
            merged: 0,
            recovered: null,
          }}
          publication={{
            enabled: true,
            state: "active",
            held_proposals: 0,
            blocker: null,
            reason: null,
            since: null,
          }}
          lastPrMergedAt={null}
          since="30d"
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("qa-funnel-last-fix").textContent).toBe("last fix landed: never");
    expect(screen.getByTestId("qa-funnel-published-link").getAttribute("href")).toBe(
      "/qa?since=30d&state=published",
    );
    expect(screen.getByTestId("qa-funnel-merged-link").getAttribute("href")).toBe(
      "/qa?since=30d&state=landed",
    );

    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-21T12:00:00Z"));
    try {
      rerender(
        <MemoryRouter>
          <QaFunnel
            funnel={{
              window: "30d",
              findings: 5,
              novel: 3,
              dispatched: 2,
              fix_committed: 1,
              published: 1,
              merged: 0,
              recovered: null,
            }}
            lastPrOpenedAt="2026-11-18T12:00:00Z"
            lastPrMergedAt={null}
            since="30d"
          />
        </MemoryRouter>,
      );
      expect(screen.getByTestId("qa-funnel-last-fix").textContent).toBe(
        "last fix landed: never · last PR opened 3 days ago",
      );
    } finally {
      vi.useRealTimers();
    }

    rerender(
      <MemoryRouter>
        <QaFunnel funnel={null} unavailable />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("qa-funnel-findings-value").textContent).toBe("—");
    expect(screen.getAllByText("summary unavailable").length).toBeGreaterThanOrEqual(7);
  });

  it("renders active breakdown with awaiting CI and escalated open cases", () => {
    render(<QaKpiStrip kpis={kpisWithNullMttr} active={activeBreakdown} />);

    const activeValue = screen.getByTestId("qa-kpi-active-cases-value");
    expect(activeValue.nextElementSibling?.textContent).toBe("2 awaiting CI · 1 escalated");
  });

  it("marks the active CaseList row and still emits onSelect for row clicks", () => {
    const onSelect = vi.fn();
    render(
      <MemoryRouter>
        <CaseList cases={cases} selectedId="case-1" onSelect={onSelect} />
      </MemoryRouter>,
    );

    const activeRow = screen.getByTestId("qa-case-row-case-1");
    expect(activeRow.className).toContain("border-l-2");
    expect(activeRow.className).toContain("border-foreground");
    expect(activeRow.className).toContain("bg-white/[0.04]");
    expect(activeRow.className).toContain("focus-visible:outline");
    expect(activeRow.className).toContain("focus-visible:outline-2");
    expect(activeRow.className).toContain("focus-visible:outline-offset-2");
    expect(activeRow.className).toContain("focus-visible:outline-focus");
    expect(screen.getByLabelText("PR open")).toBeTruthy();
    expect(screen.getByLabelText("No PR")).toBeTruthy();

    fireEvent.click(screen.getByTestId("qa-case-row-case-2"));
    expect(onSelect).toHaveBeenCalledWith("case-2");
  });

  it("distinguishes a known adopted PR with unknown lifecycle from no PR", () => {
    render(
      <MemoryRouter>
        <CaseList
          cases={[{ ...cases[0], state: "failed", pr_state: null }, cases[1]]}
          selectedId="case-1"
          onSelect={vi.fn()}
        />
      </MemoryRouter>,
    );
    const unknown = screen.getByLabelText("PR state unknown");
    expect(unknown.className).not.toContain("var(--green)");
    expect(screen.getByLabelText("No PR")).toBeTruthy();
    expect(screen.queryByLabelText(/PR closed|PR merged/)).toBeNull();
    expect(screen.getByTestId("qa-case-row-failed-badge-case-1")).toBeTruthy();
    expect(screen.getByTestId("qa-case-session-door-case-1")).toBeTruthy();
  });

  it("renders an accessible session-trace door in the rail when sessions are linked", () => {
    render(
      <MemoryRouter>
        <CaseList cases={[cases[0]]} selectedId="case-1" onSelect={vi.fn()} />
      </MemoryRouter>,
    );

    const door = screen.getByRole("link", {
      name: "Open 3 linked session traces for QA case #401",
    });
    expect(door.getAttribute("href")).toBe("/sessions/11111111-2222-3333-4444-555555555555");
    expect(door.textContent).toContain("3 traces");
    expect(door.closest("button")).toBeNull();
    expect(screen.getByTestId("qa-case-row-case-1").contains(door)).toBe(false);
    expect(door.className).toContain("min-h-6");
    expect(door.className).toContain("items-center");
    expect(door.className).toContain("focus-visible:outline");
    expect(door.className).toContain("focus-visible:outline-2");
    expect(door.className).toContain("focus-visible:outline-offset-2");
    expect(door.className).toContain("focus-visible:outline-focus");
  });

  it("renders no rail session-trace door when a case has no linked sessions", () => {
    render(
      <MemoryRouter>
        <CaseList cases={[cases[1]]} selectedId="case-2" onSelect={vi.fn()} />
      </MemoryRouter>,
    );

    expect(screen.queryByRole("link", { name: /linked session trace/i })).toBeNull();
  });

  it("falls back to the first distinct failing session when no investigation exists", () => {
    const failingSessionId = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
    render(
      <MemoryRouter>
        <CaseList
          cases={[
            {
              ...cases[0],
              healing_session_id: null,
              session_ids: [failingSessionId, failingSessionId],
            },
          ]}
          selectedId="case-1"
          onSelect={vi.fn()}
        />
      </MemoryRouter>,
    );

    const door = screen.getByRole("link", {
      name: "Open 1 linked session trace for QA case #401",
    });
    expect(door.getAttribute("href")).toBe(`/sessions/${failingSessionId}`);
    expect(door.textContent).toContain("1 trace");
  });

  it("renders the escalated StateTrack variant with amber pr and landed stages", () => {
    render(<StateTrack stage="escalated" />);

    expect(screen.getByTestId("qa-state-track-escalated-label").textContent).toBe("· escalated");
    expect(screen.getByTestId("qa-state-track-pr").className).toContain("text-[var(--amber-text)]");
    expect(screen.getByTestId("qa-state-track-landed").className).toContain("text-[var(--amber-text)]");
  });

  it("renders the active dismissal caption when present", () => {
    render(
      <CaseDossierHeader
        case={cases[0]}
        stage="pr"
        fingerprint={activeDismissal.fingerprint}
        dismissal={activeDismissal}
      />,
    );

    expect(screen.getByText(/dismissed until/i)).toBeTruthy();
    expect(screen.getByLabelText("Remove dismissal")).toBeTruthy();
  });

  it("invokes the remove dismissal mutation from the header pill", () => {
    render(
      <CaseDossierHeader
        case={cases[0]}
        stage="pr"
        fingerprint={activeDismissal.fingerprint}
        dismissal={activeDismissal}
      />,
    );

    fireEvent.click(screen.getByLabelText("Remove dismissal"));

    expect(qaHookMocks.removeDismissalMutate).toHaveBeenCalledWith(activeDismissal.fingerprint);
  });

  it("renders delta sub-labels when prior-period values are available", () => {
    render(<QaKpiStrip kpis={kpisWithDeltas} active={activeBreakdown} />);

    // prs landed: +2 vs prior 24h (5 - 3 = +2)
    expect(screen.getByText("+2 vs prior 24h")).toBeTruthy();
    // mttr: 720s = 12m, 840s = 14m, delta = -120s = -2m → "−2m vs prior 24h"
    expect(screen.getByText("−2m vs prior 24h")).toBeTruthy();
    // self-resolved: 80 - 76 = +4pp vs prior week
    expect(screen.getByText("+4pp vs prior week")).toBeTruthy();
  });

  it("renders negative count delta with minus sign", () => {
    const kpisNegativeDelta: QaKpiBlock = {
      ...kpisWithDeltas,
      prs_landed_24h: 1,
      prs_landed_prior_24h: 4,
    };
    render(<QaKpiStrip kpis={kpisNegativeDelta} active={activeBreakdown} />);

    expect(screen.getByText("−3 vs prior 24h")).toBeTruthy();
  });

  it("renders zero count delta as +0", () => {
    const kpisZeroDelta: QaKpiBlock = {
      ...kpisWithDeltas,
      prs_landed_24h: 3,
      prs_landed_prior_24h: 3,
    };
    render(<QaKpiStrip kpis={kpisZeroDelta} active={activeBreakdown} />);

    expect(screen.getByText("+0 vs prior 24h")).toBeTruthy();
  });

  it("falls back to static sub-labels when prior-period values are null", () => {
    // When prior-period MTTR and self-resolved are null (no prior sample), static fallbacks are used.
    // prs_landed_prior_24h is 0, which is a real value, so "+0 vs prior 24h" is shown.
    render(<QaKpiStrip kpis={kpisWithNullMttr} active={activeBreakdown} />);

    // prs_landed_24h=3, prs_landed_prior_24h=0 → delta shown ("+3 vs prior 24h"), not fallback
    expect(screen.getByText("+3 vs prior 24h")).toBeTruthy();

    // MTTR is null → "no terminal cases in 24h" sub-label (not a delta)
    expect(screen.getByText("no repairs merged in 24h")).toBeTruthy();
    // self_resolved_prior_7d_pct is null → fallback to "7d window"
    expect(screen.getByText("7d window")).toBeTruthy();
  });

  it("shows no MTTR delta when current MTTR is null even with prior", () => {
    const kpisNullCurrentMttr: QaKpiBlock = {
      ...kpisWithDeltas,
      mttr_24h_seconds: null,
      mttr_prior_24h_seconds: 600,
    };
    render(<QaKpiStrip kpis={kpisNullCurrentMttr} active={activeBreakdown} />);

    // Current MTTR null → cannot show delta; shows null-mttr sub-label
    expect(screen.getByText("no repairs merged in 24h")).toBeTruthy();
  });

  it("renders Dismiss pill when fingerprint present and no active dismissal in non-terminal state", () => {
    render(
      <CaseDossierHeader
        case={cases[1]}
        stage="diagnose"
        fingerprint="abc123fingerprint"
        dismissal={null}
      />,
    );

    expect(screen.getByLabelText("Dismiss case")).toBeTruthy();
    expect(screen.queryByLabelText("Retry investigation")).toBeNull();
  });

  it("invokes the dismiss mutation with fingerprint when Dismiss pill is clicked", () => {
    const fp = "abc123fingerprint";
    render(
      <CaseDossierHeader
        case={cases[1]}
        stage="diagnose"
        fingerprint={fp}
        dismissal={null}
      />,
    );

    fireEvent.click(screen.getByLabelText("Dismiss case"));

    expect(qaHookMocks.dismissIssueMutate).toHaveBeenCalledWith(
      { fingerprint: fp },
      expect.objectContaining({ onSuccess: expect.any(Function) }),
    );
  });

  it("terminal landed history has neither Retry nor Dismiss", () => {
    render(
      <CaseDossierHeader
        case={{ ...cases[0], state: "landed" }}
        stage="landed"
        fingerprint="fp-landed"
        dismissal={null}
      />,
    );

    expect(screen.queryByLabelText("Retry investigation")).toBeNull();
    expect(screen.queryByLabelText("Dismiss case")).toBeNull();
  });

  it("terminal escalated history has no Retry control", () => {
    render(
      <CaseDossierHeader
        case={{ ...cases[0], state: "escalated" }}
        stage="escalated"
        fingerprint={null}
        dismissal={null}
      />,
    );
    expect(screen.queryByLabelText("Retry investigation")).toBeNull();
    expect(screen.queryByLabelText("Dismiss case")).toBeNull();
  });
});
