/**
 * Read-only week/day time grid: column headers, all-day row and the scrollable
 * hour grid with a mono gutter. Selecting an entry opens its detail panel;
 * there is no create, drag or resize on the grid (operator view).
 */

import type { RefObject } from "react";
import { format, isToday } from "date-fns";

import type { UnifiedCalendarEntry } from "@/api/types.ts";
import { LinkedPeopleAvatars } from "@/components/calendar/LinkedPeopleAvatars";
import { Eyebrow } from "@/components/ui/Eyebrow";
import { Tip } from "@/components/ui/tip";
import {
  AVATAR_MIN_BLOCK_HEIGHT_PX,
  formatEventTime,
  sourceZoneTime,
  HOUR_HEIGHT_PX,
} from "@/lib/calendar-grid";
import {
  entryContinuation,
  entryDaySegments,
  packSegments,
  type PackedSegment,
} from "@/lib/calendar-span";
import { cn } from "@/lib/utils";
import { OverlayPill } from "@/pages/calendar/atoms";
import { ContinuationMark } from "@/pages/calendar/ContinuationMark";
import {
  isPausedEntry,
  type CalendarRange,
} from "@/pages/calendar/workspace-model";

/** Hour labels 0–23 for the y-axis. */
const HOURS = Array.from({ length: 24 }, (_, i) => i);

/** A slot held privately for someone who asked for the owner's time (bu-5ii4gj.8). */
export interface TimeGridHold {
  key: string;
  /** "Held for Priya 1/3". */
  label: string;
  start_at: string;
  end_at: string;
}

/** Minutes from the day's midnight, in `tz`, when the hold starts on `key`; else `null`. */
function holdSpan(hold: TimeGridHold, key: string, tz: string): [number, number] | null {
  if (formatEventTime(hold.start_at, tz, "yyyy-MM-dd") !== key) return null;
  const start =
    Number(formatEventTime(hold.start_at, tz, "H")) * 60 +
    Number(formatEventTime(hold.start_at, tz, "m"));
  const length = Math.round(
    (new Date(hold.end_at).getTime() - new Date(hold.start_at).getTime()) / 60_000,
  );
  return [start, Math.min(start + Math.max(length, 15), 24 * 60)];
}

interface TimeGridProps {
  holds?: TimeGridHold[];
  range: CalendarRange;
  weekDays: Date[];
  entriesByDay: Map<string, UnifiedCalendarEntry[]>;
  overlaysEnabled: boolean;
  overlaysByDayMap: Map<string, UnifiedCalendarEntry[]>;
  overlapEntryIds: Set<string>;
  defaultTimezone: string;
  timeGridRef: RefObject<HTMLDivElement>;
  onOpenDetail: (entry: UnifiedCalendarEntry) => void;
}

const dayKey = (day: Date) => format(day, "yyyy-MM-dd");

/** The timed events of one day as packed, day-clipped segments. */
function timedSegmentsFor(
  entries: UnifiedCalendarEntry[],
  key: string,
  tz: string,
): PackedSegment<UnifiedCalendarEntry>[] {
  const slices = entries
    .filter((e) => !e.all_day)
    .flatMap((e) =>
      // Clip to the one day drawn: an unwindowed span is capped from its start and would
      // drop a long event from a day far past it.
      entryDaySegments(e, tz, { startKey: key, endKey: key }),
    );
  return packSegments(slices);
}

export function TimeGrid({
  holds = [],
  range,
  weekDays,
  entriesByDay,
  overlaysEnabled,
  overlaysByDayMap,
  overlapEntryIds,
  defaultTimezone,
  timeGridRef,
  onOpenDetail,
}: TimeGridProps) {
  const gridTemplateColumns =
    range === "week"
      ? "3.25rem repeat(7, minmax(0, 1fr))"
      : "3.25rem minmax(0, 1fr)";
  const overlaysOn = (day: Date) =>
    overlaysEnabled ? (overlaysByDayMap.get(dayKey(day)) ?? []) : [];
  const hasAllDay = weekDays.some((day) =>
    (entriesByDay.get(dayKey(day)) ?? []).some((e) => e.all_day),
  );
  const hasOverlays = weekDays.some((day) => overlaysOn(day).length > 0);

  return (
    <>
      <div className="mb-2 grid" style={{ gridTemplateColumns }}>
        <div />
        {weekDays.map((day) => (
          <div key={dayKey(day)} className="px-2 text-center">
            <Eyebrow className={cn(isToday(day) && "text-fg")}>
              {format(day, "EEE")}
            </Eyebrow>{" "}
            <span
              className={cn(
                "font-mono text-[12px] tabular-nums",
                isToday(day) ? "text-fg" : "text-[var(--mfg)]",
              )}
            >
              {format(day, "d")}
            </span>
          </div>
        ))}
      </div>

      {hasAllDay || hasOverlays ? (
        <div
          className="mb-2 grid border-b border-[var(--border)] pb-2"
          style={{ gridTemplateColumns }}
        >
          <div className="pr-2 pt-0.5 text-right">
            <Eyebrow>All day</Eyebrow>
          </div>
          {weekDays.map((day) => (
            <div key={dayKey(day)} className="space-y-1 px-1">
              {(entriesByDay.get(dayKey(day)) ?? [])
                .filter((e) => e.all_day)
                .map((entry) => {
                  const { fromPrev, toNext } = entryContinuation(
                    entry,
                    dayKey(day),
                    defaultTimezone,
                  );
                  return (
                    <Tip key={entry.entry_id} content={entry.title}>
                      <button
                        type="button"
                        data-calendar-entry-id={entry.entry_id}
                        onClick={() => onOpenDetail(entry)}
                        className="block w-full truncate rounded-[3px] border border-[var(--border)] px-1.5 py-0.5 text-left text-[11px] text-fg transition-colors hover:bg-foreground/[0.06]"
                      >
                        {fromPrev ? (
                          <ContinuationMark direction="from" />
                        ) : null}
                        {entry.title}
                        {toNext ? <ContinuationMark direction="to" /> : null}
                      </button>
                    </Tip>
                  );
                })}
              {overlaysOn(day).map((overlay) => (
                <OverlayPill key={overlay.entry_id} entry={overlay} />
              ))}
            </div>
          ))}
        </div>
      ) : null}

      <div ref={timeGridRef} className="min-h-0 flex-1 overflow-y-auto">
        <div
          className="grid h-[var(--calendar-grid-height)]"
          style={{ gridTemplateColumns }}
        >
          <div className="relative">
            {HOURS.map((h) => (
              <div
                key={h}
                className="absolute right-2 -translate-y-1/2 font-mono text-[10px] leading-none tabular-nums text-[var(--mfg)]"
                style={{ top: h * HOUR_HEIGHT_PX }}
              >
                {h === 0 ? "" : format(new Date(2000, 0, 1, h), "HH:mm")}
              </div>
            ))}
          </div>

          {weekDays.map((day) => (
            <div
              key={dayKey(day)}
              className="relative border-l border-[var(--border)]"
            >
              {timedSegmentsFor(
                entriesByDay.get(dayKey(day)) ?? [],
                dayKey(day),
                defaultTimezone,
              ).map((seg) => {
                const { entry } = seg;
                const s = new Date(entry.start_at);
                const e = new Date(entry.end_at);
                const durationMin = Math.max(seg.endMin - seg.startMin, 15);
                const topPx = (seg.startMin / 60) * HOUR_HEIGHT_PX;
                const heightPx = (durationMin / 60) * HOUR_HEIGHT_PX;
                const overlaps = overlapEntryIds.has(entry.entry_id);
                const zoneTime = sourceZoneTime(entry, defaultTimezone);
                return (
                  <button
                    key={entry.entry_id}
                    type="button"
                    data-calendar-entry-id={entry.entry_id}
                    data-conflict-overlap={overlaps ? "true" : undefined}
                    data-continues-from-prev={
                      seg.continuesFromPrev ? "true" : undefined
                    }
                    data-continues-to-next={
                      seg.continuesToNext ? "true" : undefined
                    }
                    className={cn(
                      "absolute z-10 overflow-hidden rounded-[3px] border border-[var(--border)] bg-bg px-1.5 py-0.5 text-left transition-colors hover:bg-foreground/[0.06] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus",
                      // Amber left edge marks an event caught in an overlap.
                      overlaps && "border-l-2 border-l-amber-500",
                      // A continuation squares the edge that runs into the neighbouring day.
                      seg.continuesFromPrev && "rounded-t-none border-t-0",
                      seg.continuesToNext && "rounded-b-none border-b-0",
                      isPausedEntry(entry) && "opacity-50",
                    )}
                    style={{
                      top: topPx,
                      height: heightPx,
                      minHeight: 16,
                      left: `calc(${(seg.column / seg.columns) * 100}% + 2px)`,
                      width: `calc(${100 / seg.columns}% - 4px)`,
                    }}
                    title={`${formatEventTime(s, defaultTimezone, "HH:mm")}–${formatEventTime(e, defaultTimezone, "HH:mm")}${zoneTime ? ` (${zoneTime.time} ${zoneTime.place} time)` : ""} · ${entry.title}`}
                    onClick={() => onOpenDetail(entry)}
                  >
                    <span className="block truncate text-[11px] font-medium leading-tight text-fg">
                      {seg.continuesFromPrev ? (
                        <ContinuationMark direction="from" />
                      ) : null}
                      {entry.title}
                      {seg.continuesToNext ? (
                        <ContinuationMark direction="to" />
                      ) : null}
                    </span>
                    {heightPx >= 32 ? (
                      <span className="mt-0.5 block truncate font-mono text-[10px] tabular-nums text-[var(--mfg)]">
                        {formatEventTime(s, defaultTimezone, "HH:mm")}–
                        {formatEventTime(e, defaultTimezone, "HH:mm")}
                        {zoneTime ? (
                          <span data-testid="source-zone-time" className="ml-1">
                            <span aria-hidden="true">
                              ({zoneTime.time} {zoneTime.place})
                            </span>
                            <span className="sr-only">
                              {zoneTime.time} {zoneTime.place} time, the event's own zone
                            </span>
                          </span>
                        ) : null}
                      </span>
                    ) : null}
                    {/* Linked-people avatars (bu-01qmd), gated by block height
                          so short blocks don't overflow. */}
                    {heightPx >= AVATAR_MIN_BLOCK_HEIGHT_PX &&
                    entry.linked_people &&
                    entry.linked_people.length > 0 ? (
                      <LinkedPeopleAvatars
                        people={entry.linked_people}
                        className="pointer-events-none mt-0.5"
                      />
                    ) : null}
                  </button>
                );
              })}
              {holds.map((hold) => {
                const span = holdSpan(hold, dayKey(day), defaultTimezone);
                if (!span) return null;
                return (
                  <div
                    key={hold.key}
                    data-testid="time-ask-hold-block"
                    title={hold.label}
                    className="pointer-events-none absolute left-0.5 right-0.5 z-[5] overflow-hidden rounded-[3px] border border-dashed border-[var(--border)] px-1.5 py-0.5"
                    style={{
                      top: (span[0] / 60) * HOUR_HEIGHT_PX,
                      height: ((span[1] - span[0]) / 60) * HOUR_HEIGHT_PX,
                      minHeight: 16,
                      backgroundImage:
                        "repeating-linear-gradient(135deg, transparent 0 4px, var(--border) 4px 5px)",
                    }}
                  >
                    <span className="block truncate text-[11px] leading-tight text-[var(--mfg)]">
                      {hold.label}
                    </span>
                  </div>
                );
              })}
            </div>
          ))}
        </div>
      </div>
    </>
  );
}
