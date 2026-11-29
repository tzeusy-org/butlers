/**
 * "Asked for your time" (bu-5ii4gj.8 S1, REQ-calendar-time-asks-005).
 *
 * The server previews three spread slots, places private holds on the Butlers calendar and renders
 * the reply text; the page only shows them and posts the digest and version it was shown. Types live
 * here, not in types.ts, for the same reason as rsvp-docket.ts. Nothing here sends a message.
 */

import { ApiError, apiFetch } from "@/api/client.ts";

export interface TimeAskSlot {
  slot_no?: number | null;
  start_at: string;
  end_at: string;
  timezone: string;
  hold_state?: string | null;
  lost_reason?: string | null;
}

export interface TimeAskItem {
  id: string;
  state: string;
  counterparty_name: string;
  duration_minutes: number;
  mode: string;
  window_start: string;
  window_end: string;
  offer_revision: number;
  version: number;
  hold_expires_at: string | null;
  /** How many of the (up to three) slots are held right now. */
  held: number;
  slots: TimeAskSlot[];
  /** The exact reply to copy; present once the ask is offered. */
  copy_text: string | null;
}

export interface TimeAskPage {
  items: TimeAskItem[];
  next_cursor: string | null;
  limit: number;
  sources_degraded?: string[] | null;
  /** `false` when the ledger could not be read: say "Asks unavailable", never "nothing waiting". */
  available: boolean;
}

export interface TimeAskResult {
  available: boolean;
  ask_id: string | null;
  state: string | null;
  version: number | null;
  slot_set_digest: string | null;
  hold_expires_at: string | null;
  slots: TimeAskSlot[];
  copy_text: string | null;
  /** `hold_failed`: some hold could not be placed, nothing is offered, retry places the rest. */
  reason: string | null;
  released: number | null;
  pending: number | null;
}

export interface TimeAskOpenInput {
  counterparty_entity_id: string;
  duration_minutes: number;
  window_start: string;
  window_end: string;
  mode?: "call" | "in_person" | "unspecified";
  ask_id?: string | null;
}

/** A refusal or conflict the server answered with a typed reason (and, if stale, the new slots). */
export class TimeAskError extends Error {
  readonly status: number;
  readonly reason: string;
  readonly slots: TimeAskSlot[];
  readonly slotSetDigest: string | null;
  readonly version: number | null;

  constructor(
    status: number,
    reason: string,
    slots: TimeAskSlot[] = [],
    slotSetDigest: string | null = null,
    version: number | null = null,
  ) {
    super(reason);
    this.status = status;
    this.reason = reason;
    this.slots = slots;
    this.slotSetDigest = slotSetDigest;
    this.version = version;
  }
}

interface Envelope<T> {
  data: T;
}

const BASE = "/calendar/workspace/time-asks";

async function send<T>(path: string, body: unknown): Promise<T> {
  try {
    const response = await apiFetch<Envelope<T>>(`${BASE}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return response.data;
  } catch (error) {
    throw asTimeAskError(error);
  }
}

/** Read the typed reason out of a FastAPI `{detail: {reason, slots?}}` answer when there is one. */
function asTimeAskError(error: unknown): unknown {
  if (!(error instanceof ApiError)) return error;
  const detail = error.detail as
    | { reason?: string; slots?: TimeAskSlot[]; slot_set_digest?: string; version?: number }
    | undefined;
  if (!detail || typeof detail.reason !== "string") return error;
  return new TimeAskError(
    error.status,
    detail.reason,
    detail.slots ?? [],
    detail.slot_set_digest ?? null,
    detail.version ?? null,
  );
}

export async function getTimeAsks(): Promise<TimeAskPage> {
  const response = await apiFetch<Envelope<TimeAskPage>>(BASE);
  return response.data;
}

export const openTimeAsk = (input: TimeAskOpenInput) => send<TimeAskResult>("", input);

export const offerTimeAsk = (askId: string, slotSetDigest: string, version: number) =>
  send<TimeAskResult>(`/${askId}/offer`, {
    slot_set_digest: slotSetDigest,
    version,
    delivery: "copy",
  });

export const withdrawTimeAsk = (askId: string, version: number) =>
  send<TimeAskResult>(`/${askId}/withdraw`, { version });
