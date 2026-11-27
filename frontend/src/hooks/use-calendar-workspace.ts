/**
 * TanStack Query hooks for calendar workspace APIs.
 */

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useEffect } from "react";

import { msUntilVerdictBoundary } from "@/lib/day-verdict-boundary";
import { useBusAwarePollInterval } from "@/hooks/use-bus-aware-poll-interval";

import {
  acceptCalendarProposal,
  dismissCalendarProposal,
  getCalendarDayBriefing,
  getCalendarDaySheet,
  getCalendarDayVerdict,
  getCalendarMeetingPrep,
  getCalendarWorkspace,
  getCalendarWorkspaceAudit,
  getCalendarChanges,
  getCalendarWorkspaceConflicts,
  getCalendarInvitations,
  getCalendarWorkspaceEntry,
  getCalendarWorkspaceMeta,
  mutateCalendarWorkspaceButlerEvent,
  mutateCalendarWorkspaceUserEvent,
  parseCalendarQuickAdd,
  resolveCalendarConflict,
  previewCalendarWorkspaceButlerEvent,
  searchCalendarWorkspace,
  syncCalendarWorkspace,
} from "@/api/index.ts";
import type {
  ApiResponse,
  CalendarAuditParams,
  ConflictScanParams,
  CalendarInvitationsParams,
  CalendarProposalAcceptRequest,
  CalendarWorkspaceButlerEventPreviewRequest,
  CalendarWorkspaceButlerMutationRequest,
  CalendarWorkspaceParams,
  CalendarSuppressedGroup,
  CalendarWorkspaceReadResponse,
  CalendarWorkspaceSearchParams,
  CalendarWorkspaceSyncRequest,
  CalendarWorkspaceUserMutationRequest,
  QuickAddParseRequest,
} from "@/api/types.ts";
import { ApiError } from "@/api/client.ts";
import {
  rollbackLists,
  snapshotAndUpdateQueries,
  useOptimisticMutation,
} from "@/hooks/use-optimistic-mutation";

export {
  useCalendarAccounts,
  useSetCalendarSourceRole,
  useSetPrimaryCalendar,
  useToggleCalendarSource,
} from "@/hooks/use-calendar-sources";

interface CalendarWorkspaceQueryOptions {
  refetchInterval?: number | false;
  enabled?: boolean;
}

/** Per-page size when walking the keyset cursor; bounded by the API (<=1000). */
const WORKSPACE_PAGE_SIZE = 500;
/** Safety cap on cursor follows so a runaway window can't loop forever. */
const WORKSPACE_MAX_PAGES = 20;

/**
 * Fetch the full workspace window by following the keyset `next_cursor` until
 * `has_more` is false, concatenating entries. The calendar grid renders a
 * bounded time window, so this keeps the view complete while consuming the
 * server's cursor-paginated contract.
 */
async function fetchAllWorkspacePages(
  params: CalendarWorkspaceParams,
): Promise<ApiResponse<CalendarWorkspaceReadResponse>> {
  const entries: CalendarWorkspaceReadResponse["entries"] = [];
  const groups = new Map<string, CalendarSuppressedGroup>();
  let cursor: string | undefined = params.cursor;
  let last: ApiResponse<CalendarWorkspaceReadResponse> | null = null;

  for (let page = 0; page < WORKSPACE_MAX_PAGES; page += 1) {
    const resp = await getCalendarWorkspace({
      ...params,
      limit: params.limit ?? WORKSPACE_PAGE_SIZE,
      cursor,
    });
    last = resp;
    entries.push(...resp.data.entries);
    for (const group of resp.data.suppressed_groups ?? []) {
      const key = `${group.day}\u0000${group.title}`;
      const seen = groups.get(key);
      groups.set(
        key,
        seen
          ? { ...seen, count: seen.count + group.count, entries: [...seen.entries, ...group.entries] }
          : group,
      );
    }
    if (!resp.data.has_more || !resp.data.next_cursor) break;
    cursor = resp.data.next_cursor;
  }

  // When the page cap ends the walk with rows still behind it, `has_more` stays true so the
  // page can say the window is truncated instead of presenting it as complete.
  const base = last as ApiResponse<CalendarWorkspaceReadResponse>;
  return {
    ...base,
    data: {
      ...base.data,
      entries,
      suppressed_groups: [...groups.values()],
    },
  };
}

/** Fetch normalized calendar workspace entries for the requested view/time range. */
export function useCalendarWorkspace(
  params: CalendarWorkspaceParams,
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-workspace", params],
    queryFn: () => fetchAllWorkspacePages(params),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    // Never-blank floor (bu-nhcp5): the query key includes the visible
    // start/end window, so stepping week-to-week/day-to-day is a brand-new
    // cache entry. Keep the outgoing window's entries on screen while the
    // new window loads — the page dims them via FetchingDim instead of
    // swapping the grid for "Drawing the calendar…" on every navigation.
    placeholderData: (previousData) => previousData,
  });
}

/**
 * Fetch the read-only cross-domain overlay layer (`view=overlays`) for a time
 * window. Overlays are precomputed domain-context contributions (finance bills,
 * travel legs, relationship dates, health appointments) projected onto calendar
 * days — an additive layer toggled on top of the primary user/butler view, not
 * a primary view mode. The read is fail-open server-side: a missing cached view
 * yields `entries: []` with `has_domain_context: false`, never an error.
 */
export function useCalendarOverlays(
  params: { start: string; end: string; timezone?: string },
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-overlays", params],
    queryFn: () =>
      getCalendarWorkspace({
        view: "overlays",
        start: params.start,
        end: params.end,
        timezone: params.timezone,
    }),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}

/**
 * Fetch the structured "tomorrow at a glance" day-briefing card for a target
 * date. Reads the precomputed overlay view grouped by butler/kind — NO per-open
 * LLM call. Fail-open server-side: a missing cached view yields an honest
 * empty-state (`has_domain_context: false`), never an error.
 */
export function useCalendarDayBriefing(
  params: { date: string; timezone?: string; butlers?: string[] },
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-day-briefing", params],
    queryFn: () =>
      getCalendarDayBriefing({
        date: params.date,
        timezone: params.timezone,
        butlers: params.butlers,
    }),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}

/**
 * Fetch the owner's day sheet (today by default): the deterministic projection also used for the
 * nightly Telegram message. An error or `unreadable` state is surfaced, never shown as a clear day.
 */
export function useDaySheet(
  params: { date?: string; timezone?: string } = {},
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-day-sheet", params],
    queryFn: () => getCalendarDaySheet(params),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}

/**
 * Fetch the day verdict for the opener. Read-only, no model: `available: false` and an error are
 * both surfaced as unknown, never as a clear day.
 */
export function useDayVerdict(
  params: { date?: string; timezone?: string } = {},
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ["calendar-day-verdict", params],
    queryFn: () => getCalendarDayVerdict(params),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
  // The read can be minutes old at a boundary (a meeting ends, 18:00 flips the day), so re-read
  // exactly then instead of waiting for the next poll.
  const verdict = query.data?.data;
  useEffect(() => {
    if (!verdict) return;
    const timer = setTimeout(
      () => void queryClient.invalidateQueries({ queryKey: ["calendar-day-verdict"] }),
      msUntilVerdictBoundary(verdict, new Date()),
    );
    return () => clearTimeout(timer);
  }, [verdict, query.dataUpdatedAt, queryClient]);
  return query;
}

/**
 * Fetch the meeting-prep rail context for a selected calendar event. Reads the
 * precomputed prep view (attendees + relationship notes + last-met + per-attendee
 * message context) — NO per-open LLM call. Fail-open server-side: an event with
 * no prep contribution yields the honest empty-state (`has_prep_context: false`),
 * never an error. The query is disabled until an `eventId` is provided so the
 * rail only fetches once an event is selected.
 */
export function useCalendarMeetingPrep(
  eventId: string | null | undefined,
  options?: CalendarWorkspaceQueryOptions,
) {
  return useQuery({
    queryKey: ["calendar-meeting-prep", eventId],
    queryFn: () => getCalendarMeetingPrep(eventId as string),
    enabled: (options?.enabled ?? true) && !!eventId,
    refetchInterval: options?.refetchInterval ?? false,
    placeholderData: (previousData) => previousData,
  });
}

/** Full-text search calendar events; disabled until the query is non-blank. */
export function useCalendarWorkspaceSearch(
  params: CalendarWorkspaceSearchParams,
  options?: { enabled?: boolean },
) {
  const busAwareInterval = useBusAwarePollInterval();
  const trimmed = params.q.trim();
  return useQuery({
    queryKey: ["calendar-workspace-search", { ...params, q: trimmed }],
    queryFn: () => searchCalendarWorkspace({ ...params, q: trimmed }),
    enabled: (options?.enabled ?? true) && trimmed.length > 0,
    refetchInterval: busAwareInterval,
    staleTime: 10_000,
    placeholderData: (previousData) => previousData,
  });
}

/** Fetch calendar workspace metadata (sources, lanes, writable calendars). */
export function useCalendarWorkspaceMeta(options?: CalendarWorkspaceQueryOptions) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-workspace-meta"],
    queryFn: () => getCalendarWorkspaceMeta(),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
  });
}

/** Trigger projection/provider sync for all sources or a selected source. */
export function useSyncCalendarWorkspace() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: CalendarWorkspaceSyncRequest) => syncCalendarWorkspace(body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace-meta"] });
    },
  });
}

/** Create a user-view provider event (quick-add confirm) and refresh workspace data. */
export function useMutateCalendarWorkspaceUserEvent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: CalendarWorkspaceUserMutationRequest) =>
      mutateCalendarWorkspaceUserEvent(body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace-meta"] });
    },
  });
}

/**
 * Parse a natural-language quick-add phrase into a draft event (no write).
 *
 * Parse-only: this never mutates server state, so no query caches are
 * invalidated. The returned draft is confirmed through the normal create
 * mutation ({@link useMutateCalendarWorkspaceUserEvent}) with a fresh
 * ``request_id``.
 */
export function useParseCalendarQuickAdd() {
  return useMutation({
    mutationFn: (body: QuickAddParseRequest) => parseCalendarQuickAdd(body),
  });
}

/** Execute butler-lane workspace mutations and refresh query caches. */
export function useMutateCalendarWorkspaceButlerEvent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: CalendarWorkspaceButlerMutationRequest) =>
      mutateCalendarWorkspaceButlerEvent(body),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] });
      queryClient.invalidateQueries({ queryKey: ["calendar-workspace-meta"] });
    },
  });
}

/**
 * Dry-run a draft butler event's recurrence expansion. Read-only preview — no
 * cache invalidation, since nothing is persisted.
 */
export function usePreviewCalendarWorkspaceButlerEvent() {
  return useMutation({
    mutationFn: (body: CalendarWorkspaceButlerEventPreviewRequest) =>
      previewCalendarWorkspaceButlerEvent(body),
  });
}

/**
 * Fetch pending calendar proposals (`view=proposals`) for a time window.
 *
 * Proposals are butler-extracted candidate events awaiting the user's
 * accept/dismiss decision. The read fails open server-side (a missing proposals
 * table yields `entries: []`, never an error). Bounded set — a single page is
 * fetched, not the keyset walk used for the main grid.
 */
export function useCalendarProposals(
  params: { start: string; end: string; timezone?: string },
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-proposals", params],
    queryFn: () =>
      getCalendarWorkspace({
        view: "proposals",
        start: params.start,
        end: params.end,
        timezone: params.timezone,
      }),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
  });
}

/** Invalidate every workspace-derived cache after a proposal mutation. */
function invalidateWorkspaceAndProposals(queryClient: ReturnType<typeof useQueryClient>) {
  queryClient.invalidateQueries({ queryKey: ["calendar-proposals"] });
  queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
  queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] });
  queryClient.invalidateQueries({ queryKey: ["calendar-workspace-meta"] });
}

/**
 * Accept a calendar proposal (optionally with inline overrides). On success the
 * proposal becomes a butler event on the Butlers subcalendar; caches that could
 * reflect the new event and the now-resolved proposal are invalidated.
 */
export function useAcceptCalendarProposal() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (vars: { proposalId: string; overrides?: CalendarProposalAcceptRequest }) =>
      acceptCalendarProposal(vars.proposalId, vars.overrides),
    onSettled: () => invalidateWorkspaceAndProposals(queryClient),
  });
}

/** Dismiss a calendar proposal (no provider write) and refresh proposal caches. */
export function useDismissCalendarProposal() {
  return useOptimisticMutation({
    mutationFn: (vars: { proposalId: string }) => dismissCalendarProposal(vars.proposalId),
    cancelQueryKeys: [["calendar-proposals"], ["calendar-workspace"], ["calendar-workspace-meta"]],
    applyOptimisticUpdate: ({ proposalId }, queryClient) =>
      snapshotAndUpdateQueries<ApiResponse<CalendarWorkspaceReadResponse>>(
        queryClient,
        ["calendar-proposals"],
        (current) =>
          current
            ? {
                ...current,
                data: {
                  ...current.data,
                  entries: current.data.entries.filter((entry) => entry.entry_id !== proposalId),
                },
              }
            : current,
      ),
    rollback: (snapshot, queryClient) => rollbackLists(queryClient, snapshot),
    // The endpoint is idempotent in the user-visible sense: a 404/409 means
    // another request already resolved the proposal, so do not resurrect it.
    shouldRollback: (error) => !(error instanceof ApiError && (error.status === 404 || error.status === 409)),
    invalidateQueryKeys: [
      ["calendar-proposals"],
      ["calendar-workspace"],
      ["calendar-workspace-meta"],
    ],
  });
}

interface CalendarAuditQueryOptions {
  refetchInterval?: number | false;
  enabled?: boolean;
}

/** Fetch a single calendar workspace entry by instance ID. */
export function useCalendarWorkspaceEntry(
  entryId: string | null,
  options?: { enabled?: boolean; timezone?: string },
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-workspace-entry", entryId],
    queryFn: () => getCalendarWorkspaceEntry(entryId!, options?.timezone),
    enabled: options?.enabled ?? !!entryId,
    refetchInterval: busAwareInterval,
  });
}

/**
 * Scan the visible window for conflicts / overcommitment (the radar banner).
 *
 * Read-only and fail-open server-side (`issues_available: false` on failure),
 * never an error. Intended to be enabled only on the week/day views.
 */
export function useCalendarConflicts(
  params: ConflictScanParams,
  options?: CalendarWorkspaceQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-conflicts", params],
    queryFn: () => getCalendarWorkspaceConflicts(params),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}

/** Resolve an overlap by one of its offered options, then re-read the scan and the grid. */
export function useResolveCalendarConflict() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: resolveCalendarConflict,
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["calendar-conflicts"] });
      void queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
    },
  });
}

/** Organizer-made changes since `since`; the window is the caller's seen cursor. */
export function useCalendarChanges(since: string, options?: CalendarWorkspaceQueryOptions) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-changes", since],
    queryFn: () => getCalendarChanges(since),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
  });
}

/** Resolve an overlap by one of its offered options, then re-read the scan and the grid. */
export function useResolveCalendarConflict() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: resolveCalendarConflict,
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["calendar-conflicts"] });
      void queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
    },
  });
}

/** Keep successful invitation pages on refresh/error; every page retains availability. */
export function useCalendarInvitations(params: Omit<CalendarInvitationsParams, "cursor">) {
  const busAwareInterval = useBusAwarePollInterval();
  return useInfiniteQuery({
    queryKey: ["calendar-invitations", params],
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => getCalendarInvitations({ ...params, cursor: pageParam }),
    getNextPageParam: (page) => page.data.has_more ? page.data.next_cursor ?? undefined : undefined,
    refetchInterval: busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}

/** Fetch paginated calendar mutation audit log entries. */
export function useCalendarWorkspaceAudit(
  params?: CalendarAuditParams,
  options?: CalendarAuditQueryOptions,
) {
  const busAwareInterval = useBusAwarePollInterval();
  return useQuery({
    queryKey: ["calendar-workspace-audit", params],
    queryFn: () => getCalendarWorkspaceAudit(params),
    enabled: options?.enabled ?? true,
    refetchInterval: options?.refetchInterval ?? busAwareInterval,
    placeholderData: (previousData) => previousData,
  });
}
