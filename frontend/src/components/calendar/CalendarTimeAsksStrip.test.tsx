// @vitest-environment jsdom
/**
 * CalendarTimeAsksStrip: RTL tests (bu-5ii4gj.8 S1, REQ-calendar-time-asks-011).
 *
 * A failed read says "Asks unavailable", never an empty strip; the composer previews three slots,
 * places the holds and copies the server-rendered text; a changed calendar shows the new times and
 * holds nothing; a half-placed offer offers a retry; a typed refusal is worded, not swallowed.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { TimeAskError } from "@/api/time-asks.ts";
import type { TimeAskItem, TimeAskPage, TimeAskResult } from "@/api/time-asks.ts";
import { countdown } from "@/lib/time-ask-countdown.ts";

import { CalendarTimeAsksStrip } from "./CalendarTimeAsksStrip.tsx";

vi.mock("@/components/calendar/ContactPeoplePicker", () => ({
  ContactPeoplePicker: ({ onChange }: { onChange: (p: unknown[]) => void }) => (
    <button
      type="button"
      onClick={() => onChange([{ entity_id: "e-priya", canonical_name: "Priya Example" }])}
    >
      Pick Priya
    </button>
  ),
}));

afterEach(cleanup);

const NOW = Date.parse("2026-12-08T10:00:00Z");

function slot(day: number, no: number | null = null, hold: string | null = "placed") {
  const start = `2026-12-${String(day).padStart(2, "0")}T14:30:00Z`;
  const end = `2026-12-${String(day).padStart(2, "0")}T15:00:00Z`;
  return { slot_no: no, start_at: start, end_at: end, timezone: "UTC", hold_state: hold };
}

function ask(overrides: Partial<TimeAskItem> = {}): TimeAskItem {
  return {
    id: "ask-1",
    state: "offered",
    counterparty_name: "Priya Example",
    duration_minutes: 30,
    mode: "unspecified",
    window_start: "2026-12-08T00:00:00Z",
    window_end: "2026-12-15T00:00:00Z",
    offer_revision: 1,
    version: 3,
    hold_expires_at: "2026-12-10T13:00:00Z",
    held: 3,
    slots: [slot(9, 1), slot(11, 2), slot(14, 3)],
    copy_text: "Hi Priya, I could do 30 minutes on Wed 9 Dec.",
    ...overrides,
  };
}

function page(items: TimeAskItem[], available = true): TimeAskPage {
  return { items, next_cursor: null, limit: 25, available };
}

const PREVIEW: TimeAskResult = {
  available: true,
  ask_id: "ask-2",
  state: "draft",
  version: 1,
  slot_set_digest: "d".repeat(64),
  hold_expires_at: null,
  slots: [slot(9, null, null), slot(11, null, null), slot(14, null, null)],
  copy_text: "Hi Priya, I could do 30 minutes on Wed 9 Dec, Fri 11 Dec or Mon 14 Dec.",
  reason: null,
  released: null,
  pending: null,
};

function renderStrip(props: Partial<React.ComponentProps<typeof CalendarTimeAsksStrip>> = {}) {
  const handlers = {
    onPreview: vi.fn().mockResolvedValue(PREVIEW),
    onOffer: vi.fn().mockResolvedValue({ ...PREVIEW, state: "offered", version: 2 }),
    onWithdraw: vi.fn().mockResolvedValue(PREVIEW),
    copyText: vi.fn().mockResolvedValue(undefined),
  };
  render(
    <CalendarTimeAsksStrip
      page={page([])}
      isLoading={false}
      isError={false}
      timezone="UTC"
      composerOpen={true}
      onComposerOpenChange={() => {}}
      now={NOW}
      {...handlers}
      {...props}
    />,
  );
  return handlers;
}

async function findTimes() {
  fireEvent.click(screen.getByText("Pick Priya"));
  fireEvent.click(screen.getByTestId("time-ask-preview"));
  await screen.findByTestId("time-ask-slots");
}

describe("CalendarTimeAsksStrip", () => {
  it("says Asks unavailable when the ledger could not be read, never nothing waiting", () => {
    renderStrip({ page: page([], false), composerOpen: false });
    expect(screen.getByTestId("time-asks-unavailable").textContent).toBe("Asks unavailable");
    cleanup();
    renderStrip({ page: undefined, isError: true, composerOpen: false });
    expect(screen.getByTestId("time-asks-unavailable")).toBeTruthy();
  });

  it("renders nothing when the read is clean and no one is waiting", () => {
    renderStrip({ composerOpen: false });
    expect(screen.queryByTestId("time-asks-strip")).toBeNull();
  });

  it("lists each open ask with its held count and the countdown to expiry", () => {
    renderStrip({
      composerOpen: false,
      page: page([
        ask(),
        ask({ id: "ask-9", counterparty_name: "Sam Example", held: 2, slots: [slot(9, 1), slot(11, 2)] }),
      ]),
    });
    const rows = screen.getAllByTestId("time-ask");
    expect(within(rows[0]).getByTestId("time-ask-held").textContent).toBe("3/3 held");
    expect(within(rows[1]).getByTestId("time-ask-held").textContent).toBe("2/2 held");
    expect(rows[0].textContent).toContain("expires in 2d 3h");
  });

  it("withdraws the ask at the version it was shown", () => {
    const { onWithdraw } = renderStrip({ composerOpen: false, page: page([ask()]) });
    fireEvent.click(screen.getByText("Withdraw"));
    expect(onWithdraw).toHaveBeenCalledWith({ askId: "ask-1", version: 3 });
  });

  it("previews three slots, holds them and copies the server's text", async () => {
    const { onOffer, copyText } = renderStrip();
    await findTimes();
    expect(screen.getByTestId("time-ask-slots").querySelectorAll("li")).toHaveLength(3);
    expect(screen.getByTestId("time-ask-copy").textContent).toBe(PREVIEW.copy_text);

    fireEvent.click(screen.getByTestId("time-ask-hold"));

    await waitFor(() => expect(copyText).not.toHaveBeenCalledTimes(0));
    expect(onOffer).toHaveBeenCalledWith({ askId: "ask-2", digest: "d".repeat(64), version: 1 });
    expect(copyText).toHaveBeenCalledWith(PREVIEW.copy_text);
    expect(await screen.findByText(/Held and copied/)).toBeTruthy();
  });

  it("shows the new times and holds nothing when the calendar changed", async () => {
    const stale = new TimeAskError(409, "stale", [slot(10, null, null)], "e".repeat(64), 2);
    const { copyText } = renderStrip({ onOffer: vi.fn().mockRejectedValue(stale) });
    await findTimes();

    fireEvent.click(screen.getByTestId("time-ask-hold"));

    expect(await screen.findByText(/Your calendar changed/)).toBeTruthy();
    expect(screen.getByTestId("time-ask-slots").querySelectorAll("li")).toHaveLength(1);
    expect(copyText).not.toHaveBeenCalled();
  });

  it("offers a retry when some holds could not be placed", async () => {
    const half = { ...PREVIEW, state: "draft", reason: "hold_failed", version: 2 };
    const { copyText } = renderStrip({ onOffer: vi.fn().mockResolvedValue(half) });
    await findTimes();

    fireEvent.click(screen.getByTestId("time-ask-hold"));

    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByTestId("time-ask-hold").textContent).toBe("Retry holds");
    expect(copyText).not.toHaveBeenCalled();
  });

  it("words a typed refusal instead of swallowing it", async () => {
    renderStrip({ onPreview: vi.fn().mockRejectedValue(new TimeAskError(422, "no_contact")) });
    fireEvent.click(screen.getByText("Pick Priya"));
    fireEvent.click(screen.getByTestId("time-ask-preview"));
    expect((await screen.findByRole("alert")).textContent).toContain("not to contact");
  });

  it("says so when the calendar cannot be read or has no free time", async () => {
    renderStrip({ onPreview: vi.fn().mockResolvedValue({ ...PREVIEW, available: false, slots: [] }) });
    fireEvent.click(screen.getByText("Pick Priya"));
    fireEvent.click(screen.getByTestId("time-ask-preview"));
    expect(await screen.findByText(/Can't read your calendar/)).toBeTruthy();
  });
});

describe("countdown", () => {
  it("reads days, hours, minutes and a lapse", () => {
    expect(countdown("2026-12-10T13:00:00Z", NOW)).toBe("2d 3h");
    expect(countdown("2026-12-08T15:10:00Z", NOW)).toBe("5h 10m");
    expect(countdown("2026-12-08T10:20:00Z", NOW)).toBe("20m");
    expect(countdown("2026-12-08T10:00:30Z", NOW)).toBe("under a minute");
    expect(countdown("2026-12-08T09:00:00Z", NOW)).toBe("lapsing");
  });
});
