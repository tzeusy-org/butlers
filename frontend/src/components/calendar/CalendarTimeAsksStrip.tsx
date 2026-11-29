/**
 * "Asked for your time" strip (bu-5ii4gj.8 S1, REQ-calendar-time-asks-011).
 *
 * Each open ask shows who asked, how many of the three slots are held, when the holds lapse and the
 * exact reply to paste. The composer previews three spread slots for one person and, on "Hold and
 * copy", places the private holds and copies the server-rendered text; nothing is sent from here.
 * A failed read says "Asks unavailable", never "nothing waiting". Prop-driven for tests.
 */

import { useId, useState } from "react";

import {
  TimeAskError,
  type TimeAskItem,
  type TimeAskOpenInput,
  type TimeAskPage,
  type TimeAskResult,
  type TimeAskSlot,
} from "@/api/time-asks.ts";
import { ContactPeoplePicker, type SelectedPerson } from "@/components/calendar/ContactPeoplePicker";
import { formatEventTime } from "@/lib/calendar-grid.ts";
import { countdown } from "@/lib/time-ask-countdown.ts";

const DURATIONS = [15, 20, 30, 45, 60, 90, 120];

const REASON_WORDS: Record<string, string> = {
  no_contact: "You asked not to contact this person.",
  deceased: "This person is marked as deceased.",
  unresolved_counterparty: "Who is this? They are not a known person yet.",
  open_cap: "Too many asks are open. Withdraw one first.",
  hold_cap: "Too many slots are held. Withdraw an ask first.",
  bad_window: "Pick a window of at most 30 days.",
  in_progress: "Another offer for this ask is running. Try again in a moment.",
  counterparty_changed: "This ask is for someone else. Start a new one.",
  no_slots: "No free time to hold in that window.",
  version_conflict: "This ask changed. Refresh and try again.",
  not_a_draft: "This ask is already offered.",
};

function slotLabel(slot: TimeAskSlot, tz: string): string {
  return formatEventTime(slot.start_at, tz, "EEE d MMM, HH:mm");
}

export interface CalendarTimeAsksStripProps {
  page: TimeAskPage | undefined;
  isLoading: boolean;
  isError: boolean;
  timezone: string;
  composerOpen: boolean;
  onComposerOpenChange: (open: boolean) => void;
  onPreview: (input: TimeAskOpenInput) => Promise<TimeAskResult>;
  onOffer: (args: { askId: string; digest: string; version: number }) => Promise<TimeAskResult>;
  onWithdraw: (args: { askId: string; version: number }) => Promise<TimeAskResult>;
  /** Injected for tests; defaults to the browser clipboard. */
  copyText?: (text: string) => Promise<void>;
  now?: number;
}

export function CalendarTimeAsksStrip({
  page,
  isLoading,
  isError,
  timezone,
  composerOpen,
  onComposerOpenChange,
  onPreview,
  onOffer,
  onWithdraw,
  copyText = async (text) => navigator.clipboard.writeText(text),
  now = Date.now(),
}: CalendarTimeAsksStripProps) {
  const headingId = useId();
  const unavailable = isError || (page !== undefined && !page.available);
  const items = page?.items ?? [];
  if (!composerOpen && !isLoading && !unavailable && items.length === 0) return null;

  return (
    <section
      data-testid="time-asks-strip"
      aria-labelledby={headingId}
      className="mb-3 flex flex-col gap-2 border-b border-[var(--border)] pb-3"
    >
      <div className="flex items-center justify-between gap-3">
        <h2
          id={headingId}
          className="font-mono text-[11px] uppercase tracking-[0.14em] text-[var(--mfg)]"
        >
          Asked for your time
        </h2>
        <button
          type="button"
          data-testid="time-asks-compose"
          aria-keyshortcuts="o"
          onClick={() => onComposerOpenChange(!composerOpen)}
          className="rounded-[3px] border border-[var(--border)] px-2 py-1 font-mono text-[11px] text-fg hover:bg-foreground/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
        >
          {composerOpen ? "Close" : "Offer times"}
        </button>
      </div>

      {isLoading ? (
        <p className="font-mono text-[11px] text-[var(--dim)]">Reading asks…</p>
      ) : unavailable ? (
        <p role="status" data-testid="time-asks-unavailable" className="text-sm text-fg">
          Asks unavailable
        </p>
      ) : (
        <ul className="flex flex-col gap-2">
          {items.map((item) => (
            <AskRow
              key={item.id}
              item={item}
              timezone={timezone}
              now={now}
              onWithdraw={onWithdraw}
              copyText={copyText}
            />
          ))}
        </ul>
      )}

      {composerOpen ? (
        <Composer
          timezone={timezone}
          onPreview={onPreview}
          onOffer={onOffer}
          copyText={copyText}
          onDone={() => onComposerOpenChange(false)}
        />
      ) : null}
    </section>
  );
}

function AskRow({
  item,
  timezone,
  now,
  onWithdraw,
  copyText,
}: {
  item: TimeAskItem;
  timezone: string;
  now: number;
  onWithdraw: CalendarTimeAsksStripProps["onWithdraw"];
  copyText: (text: string) => Promise<void>;
}) {
  const [error, setError] = useState<string | null>(null);
  return (
    <li data-testid="time-ask" className="flex flex-col gap-1 text-sm text-fg">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-medium">{item.counterparty_name}</span>
        <span data-testid="time-ask-held" className="font-mono text-[11px] text-[var(--mfg)]">
          {item.held}/{item.slots.length} held
        </span>
        {item.hold_expires_at ? (
          <span className="font-mono text-[11px] text-[var(--mfg)]">
            expires in {countdown(item.hold_expires_at, now)}
          </span>
        ) : null}
        <span className="font-mono text-[11px] text-[var(--mfg)]">{item.state}</span>
      </div>
      {item.slots.length > 0 ? (
        <p className="font-mono text-[11px] text-[var(--mfg)]">
          {item.slots.map((s) => slotLabel(s, timezone)).join(" · ")}
        </p>
      ) : null}
      <div className="flex gap-2">
        {item.copy_text ? (
          <button
            type="button"
            onClick={() => void copyText(item.copy_text ?? "")}
            className="rounded-[3px] border border-[var(--border)] px-2 py-0.5 font-mono text-[11px] hover:bg-foreground/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
          >
            Copy reply
          </button>
        ) : null}
        <button
          type="button"
          onClick={() => {
            setError(null);
            onWithdraw({ askId: item.id, version: item.version }).catch(() =>
              setError("Couldn't withdraw. Try again."),
            );
          }}
          className="rounded-[3px] border border-[var(--border)] px-2 py-0.5 font-mono text-[11px] hover:bg-foreground/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
        >
          Withdraw
        </button>
      </div>
      {error ? (
        <p role="alert" className="text-sm text-[var(--red-text)]">
          {error}
        </p>
      ) : null}
    </li>
  );
}

function Composer({
  timezone,
  onPreview,
  onOffer,
  copyText,
  onDone,
}: {
  timezone: string;
  onPreview: CalendarTimeAsksStripProps["onPreview"];
  onOffer: CalendarTimeAsksStripProps["onOffer"];
  copyText: (text: string) => Promise<void>;
  onDone: () => void;
}) {
  const [people, setPeople] = useState<SelectedPerson[]>([]);
  const [duration, setDuration] = useState(30);
  const [days, setDays] = useState(7);
  const [preview, setPreview] = useState<TimeAskResult | null>(null);
  const [stale, setStale] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (caught) {
      if (caught instanceof TimeAskError) {
        setError(REASON_WORDS[caught.reason] ?? "That didn't work. Try again.");
      } else {
        setError("That didn't work. Try again.");
      }
    } finally {
      setBusy(false);
    }
  }

  const person = people[0];

  function showPreview() {
    if (!person) return;
    void run(async () => {
      const start = new Date();
      const end = new Date(start.getTime() + days * 86_400_000);
      setStale(false);
      setCopied(false);
      setPreview(
        await onPreview({
          counterparty_entity_id: person.entity_id,
          duration_minutes: duration,
          window_start: start.toISOString(),
          window_end: end.toISOString(),
          ask_id: preview?.ask_id ?? null,
        }),
      );
    });
  }

  function holdAndCopy() {
    if (!preview?.ask_id || !preview.slot_set_digest || preview.version === null) return;
    const { ask_id: askId, slot_set_digest: digest, version } = preview;
    void run(async () => {
      try {
        const done = await onOffer({ askId, digest, version });
        if (done.reason === "hold_failed") {
          setPreview(done);
          setError("Some holds could not be placed, so nothing is offered. Retry to place the rest.");
          return;
        }
        if (done.copy_text) {
          await copyText(done.copy_text);
          setCopied(true);
        }
        setPreview(done);
      } catch (caught) {
        if (caught instanceof TimeAskError && caught.reason === "stale") {
          // The calendar moved: show the new times; nothing was held.
          setPreview({
            ...preview,
            slots: caught.slots,
            slot_set_digest: caught.slotSetDigest,
            version: caught.version ?? version,
            copy_text: null,
          });
          setStale(true);
          return;
        }
        throw caught;
      }
    });
  }

  return (
    <div data-testid="time-ask-composer" className="flex flex-col gap-2 border-t border-[var(--border)] pt-2">
      <ContactPeoplePicker
        value={people}
        onChange={(next) => {
          setPeople(next.slice(-1));
          setPreview(null);
        }}
      />
      <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-[var(--mfg)]">
        <label className="flex items-center gap-1">
          Length
          <select
            value={duration}
            onChange={(e) => setDuration(Number(e.target.value))}
            className="rounded-[3px] border border-[var(--border)] bg-bg px-1 py-0.5 text-fg"
          >
            {DURATIONS.map((d) => (
              <option key={d} value={d}>
                {d} min
              </option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-1">
          Window
          <select
            value={days}
            onChange={(e) => setDays(Number(e.target.value))}
            className="rounded-[3px] border border-[var(--border)] bg-bg px-1 py-0.5 text-fg"
          >
            <option value={7}>next 7 days</option>
            <option value={14}>next 14 days</option>
          </select>
        </label>
        <button
          type="button"
          data-testid="time-ask-preview"
          disabled={!person || busy}
          onClick={showPreview}
          className="rounded-[3px] border border-[var(--border)] px-2 py-1 text-fg hover:bg-foreground/[0.06] disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
        >
          Find times
        </button>
      </div>

      {preview && !preview.available ? (
        <p role="status" className="text-sm text-fg">
          Can't read your calendar right now.
        </p>
      ) : null}
      {preview?.available && preview.slots.length === 0 ? (
        <p role="status" className="text-sm text-fg">
          No free time in that window.
        </p>
      ) : null}
      {preview?.available && preview.slots.length > 0 ? (
        <div className="flex flex-col gap-1">
          {stale ? (
            <p role="status" className="text-sm text-fg">
              Your calendar changed. These are the new times; nothing is held yet.
            </p>
          ) : null}
          <ol data-testid="time-ask-slots" className="font-mono text-[11px] text-fg">
            {preview.slots.map((slot, index) => (
              <li key={slot.start_at}>
                {index + 1}. {slotLabel(slot, timezone)}
              </li>
            ))}
          </ol>
          {preview.copy_text ? (
            <p data-testid="time-ask-copy" className="text-sm text-fg">
              {preview.copy_text}
            </p>
          ) : null}
          {preview.state === "offered" ? (
            <p role="status" className="text-sm text-fg">
              {copied ? "Held and copied. Paste it into the thread." : "Held."}{" "}
              <button type="button" onClick={onDone} className="underline">
                Done
              </button>
            </p>
          ) : (
            <button
              type="button"
              data-testid="time-ask-hold"
              disabled={busy}
              onClick={holdAndCopy}
              className="self-start rounded-[3px] border border-[var(--border)] px-2 py-1 font-mono text-[11px] text-fg hover:bg-foreground/[0.06] disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
            >
              {preview.reason === "hold_failed" ? "Retry holds" : "Hold and copy"}
            </button>
          )}
        </div>
      ) : null}
      {error ? (
        <p role="alert" className="text-sm text-[var(--red-text)]">
          {error}
        </p>
      ) : null}
    </div>
  );
}
