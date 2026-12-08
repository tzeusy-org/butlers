import { ownerFetch } from "./owner-session";
import { standingRuleHeaders } from "./approval-step-up";
/**
 * Typed fetch wrapper for the Butlers dashboard API.
 *
 * Uses native `fetch` — no external HTTP libraries required.
 */

import type {
  BackgroundJobFacts,
  CandidateIdentityFact,
  ApprovalAction,
  ApprovalActionsResponse,
  ApprovalActionParams,
  ApprovalApproveRequest,
  OwnerDeliveryActionRequest,
  ApprovalDeferRequest,
  ApprovalDenyRequest,
  ApprovalDetail,
  ApprovalAbandonRequest,
  ApprovalGatedTool,
  ApprovalMetricsResponse,
  ApprovalRule,
  ApprovalRuleCreateRequest,
  ApprovalRuleFromActionRequest,
  ApprovalRuleParams,
  ApprovalsFlatListResponse,
  ApprovalsListResponse,
  ApprovalsPolicy,
  StandingReplyTemplateDraft,
  StandingReplyTemplateDraftCreateRequest,
  StandingReplyTemplateDraftEditRequest,
  StandingReplyTemplatePreview,
  StandingReplyTemplatePreviewRequest,
  UnroutableAttentionItem,
  UnroutableRetryResult,
  AutonomySuggestion,
  AutonomySuggestionDismissRequest,
  AutonomySuggestionParams,
  RuleConstraintSuggestion,
  ApiResponse,
  AuditIssueGroupRef,
  AuditLogEntry,
  AuditLogParams,
  BoardResponse,
  ButlerConfigResponse,
  ButlerDetail,
  ButlerSkill,
  ButlerSummary,
  CalendarAccountsResponse,
  CalendarAuditParams,
  CalendarAuditResponse,
  CalendarDayBriefingResponse,
  DaySheetResponse,
  DayVerdictResponse,
  NowCard,
  ConflictScanParams,
  ConflictResolveRequest,
  ConflictResolveResponse,
  CalendarChangesResponse,
  ConflictScanResponse,
  CalendarInvitationsParams,
  CalendarOrganizerDecisionRequest,
  CalendarOrganizerDecisionResponse,
  CalendarInvitationsResponse,
  CalendarResponseRequest,
  CalendarResponseReceipt,
  CalendarPrepResponse,
  CalendarSourceRoleRequest,
  CalendarSourceRoleResponse,
  CalendarSourceToggleRequest,
  CalendarProposalAcceptRequest,
  CalendarProposalActionResponse,
  CalendarSourceToggleResponse,
  CalendarWorkspaceMetaResponse,
  CalendarWorkspaceMutationResponse,
  CalendarWorkspaceParams,
  CalendarWorkspaceReadResponse,
  CalendarWorkspaceSearchParams,
  CalendarWorkspaceSearchResponse,
  UnifiedCalendarEntry,
  CalendarWorkspaceButlerMutationRequest,
  CalendarWorkspaceButlerEventPreviewRequest,
  CalendarWorkspaceButlerEventPreviewResponse,
  CalendarWorkspaceSyncRequest,
  CalendarWorkspaceSyncResponse,
  CalendarWorkspaceUserMutationRequest,
  QuickAddParseRequest,
  QuickAddParseResponse,
  SetPrimaryCalendarRequest,
  SetPrimaryCalendarResponse,
  SpendSummary,
  DailySpendResponse,
  TopSessionsResponse,
  DispatchAttemptEntry,
  DispatchAttemptsParams,
  ErrorResponse,
  Group,
  GroupListResponse,
  GroupParams,
  HealthResponse,
  IssuesListResponse,
  DismissIssueResult,
  UndismissIssueResult,
  Label,
  CursorPage,
  AckFailedResult,
  NotificationActionResult,
  NotificationListResponse,
  NotificationParams,
  NotificationStats,
  NotificationStatsParams,
  NotificationSummary,
  MemoryPaginatedResponse,
  PaginatedResponse,
  Schedule,
  ScheduleCreate,
  ScheduleToggleRequest,
  ScheduleToggleResult,
  ScheduleUpdate,
  SearchResults,
  SessionAggregate,
  SessionDetail,
  SessionPromptReceipt,
  SessionParams,
  SessionSummary,
  KeysetResponse,
  StateEntry,
  StateSetRequest,
  TimelineParams,
  TimelineResponse,
  TimelineHistogramParams,
  TimelineHistogramResponse,
  TimelineAttentionParams,
  TimelineAttentionResponse,
  ScheduleCostsResponse,
  TriggerResponse,
  TickResponse,
  ButlerMcpTool,
  ButlerMcpToolCallRequest,
  ButlerMcpToolCallResponse,
  ConditionCreateRequest,
  ConditionUpdateRequest,
  Dose,
  DoseLogRequest,
  MedicationAdherence,
  HealthCondition,
  HealthResearch,
  Meal,
  MealParams,
  MealCreateRequest,
  MealUpdateRequest,
  Measurement,
  MeasurementParams,
  MeasurementTypesResponse,
  MeasurementCreateRequest,
  MeasurementUpdateRequest,
  Medication,
  MedicationParams,
  MedicationCreateRequest,
  MedicationUpdateRequest,
  ResearchCreateRequest,
  ResearchParams,
  ResearchUpdateRequest,
  Symptom,
  SymptomParams,
  SymptomCreateRequest,
  SymptomUpdateRequest,
  RegistryEntry,
  RoutingEntry,
  SetEligibilityResponse,
  RoutingLogParams,
  UpcomingDate,
  Episode,
  CreateEntityInfoRequest,
  CreateEntityInfoResponse,
  EntityDetail,
  EntityDetailParams,
  EntityInfoEntry,
  EntityParams,
  EntitySummary,
  ExpectedSignalsResponse,
  HealthBaselinesResponse,
  UpdateEntityRequest,
  EpisodeParams,
  Fact,
  FactParams,
  FactVouch,
  MemoryActivity,
  MemoryInspectParams,
  MemoryInspectResult,
  MemoryRetentionPolicy,
  LegacyRuleEndorsementPreview,
  MemoryRule,
  RuleEndorsement,
  MemoryStatsResponse,
  CompactionLogEntry,
  ReembedPendingCounts,
  ReembedRunRequest,
  ReembedRunResult,
  UpdateRetentionPoliciesRequest,
  RuleParams,
  OwnerSetupStatus,
  IngestionEventSummary,
  IngestionEventSession,
  IngestionEventReplayResponse,
  IngestionEventReplayHistoryEntry,
  BulkRetryEventsResponse,
  IngestionEventSenderContact,
  IngestionEventDetail,
  IngestionEventPayload,
  IngestionEventsParams,
  IngestionHistogramParams,
  IngestionHistogramResponse,
  IngestionDroppedKnownSummary,
  IngestionWindowRollup,
  IngestionWindowRollupParams,
  IngestionRule,
  RulePromotionSurfaceResponse,
  RulePromotionStatsResponse,
  RulePromotionDismissRequest,
  IngestionRuleCreate,
  IngestionRuleUpdate,
  IngestionRuleListParams,
  IngestionRuleTestRequest,
  IngestionRuleTestResponse,
  ChannelDefaultEntry,
  ChannelDefaultUpdate,
  PriorityContactEntry,
  PriorityContactAddRequest,
  PriorityContactAddResponse,
  PriorityContactListParams,
  ContactSearchResponse,
  ModelCatalogEntry,
  ModelDeleteImpact,
  AllowanceObservation,
  ModelAttentionObservation,
  ModelAttentionReissueResult,
  FleetHaltAttentionObservation,
  PricingMap,
  ModelCatalogCreate,
  ModelCatalogUpdate,
  ModelPriorityDelta,
  VerifyAllResult,
  ModelTestResult,
  ButlerModelOverride,
  ButlerModelOverridesWrite,
  ButlerModelOverrideReason,
  ResolveModelResponse,
  TokenLimitsRequest,
  TokenLimitsResponse,
  ResetUsageRequest,
  TokenUsageDetail,
  WhatsAppDisconnectResponse,
  WhatsAppPairPollResponse,
  WhatsAppPairStartResponse,
  WhatsAppStatusResponse,
  SpotifyConfigRequest,
  SpotifyConfigResponse,
  SpotifyDisconnectResponse,
  SpotifyOAuthStartResponse,
  SpotifyStatusResponse,
  OwnTracksConfigResponse,
  OwnTracksStatusResponse,
  OwnTracksTokenResponse,
  HomeAssistantConfigRequest,
  HomeAssistantConfigResponse,
  HomeAssistantDeleteResponse,
  HomeAssistantStatusResponse,
  HomePersonMappingInput,
  HomePersonMappingReceipt,
  DunbarRankingResponse,
  ConversationSummary,
  ConversationListParams,
  Message,
  CreateConversationRequest,
  ConversationUpdateRequest,
  SendMessageRequest,
  ConversationCancelResponse,
  MessageSearchResult,
  MessageSearchParams,
  TelegramSendCodeRequest,
  TelegramSendCodeResponse,
  TelegramVerifyCodeRequest,
  TelegramVerifyCodeResponse,
  TelegramSessionStatusResponse,
  GeneralSettings,
  SteamAccountListResponse,
  SteamConnectRequest,
  SteamConnectResponse,
  SteamDisconnectResponse,
  QaPatrolSummary,
  QaPatrolDetail,
  QaCaseDossier,
  QaCaseJournalParams,
  QaCasesParams,
  QaCaseSummary,
  QaJournalEvent,
  QaSummary,
  QaDismissal,
  QaDismissRequest,
  QaPatrolsParams,
  QaInvestigation,
  QaInvestigationsParams,
  ForcePatrolResponse,
  CircuitBreakerStatus,
  CircuitBreakerResetPayload,
  CircuitBreakerResetResponse,
  QaRepoConfig,
  QaRepoConfigUpdate,
  QaRepoSyncResponse,
  QaGitAuthorUpdate,
  QaGitAuthorStatus,
  QaAllowedRepo,
  QaAllowedRepoCreate,
  QaAllowedRepoPatch,
  RuntimeConfigResponse,
  RuntimeConfigPatch,
  RuntimeConfigPatchResponse,
  ChroniclerAggregateByCategoryParams,
  ChroniclerAggregateByDayParams,
  ChroniclerAggregateByDayRow,
  ChroniclerCategoryBuckets,
  ChroniclerCreateRoutineRequest,
  ChroniclerDayCloseParams,
  ChroniclerDayCloseRefreshRequest,
  ChroniclerDayCloseRefreshResult,
  ChroniclerDayCloseResponse,
  ChroniclerEpisode,
  ChroniclerEpisodeExplainResponse,
  ChroniclerEpisodesParams,
  ChroniclerEventsParams,
  ChroniclerOverride,
  ChroniclerPointEvent,
  ChroniclerRoutine,
  ChroniclerBalanceParams,
  ChroniclerBalanceResponse,
  ChroniclerTrendsParams,
  ChroniclerTrendsResponse,
  ChroniclerRollupsParams,
  ChroniclerRollupsResponse,
  ChroniclerWhoYouWereWithParams,
  ChroniclerWhoYouWereWithResponse,
  ChroniclerActivityEvidenceChain,
  ChroniclerCorrectionPromptsParams,
  ChroniclerCorrectionPrompts,
  ChroniclerSourceStateRow,
  ChroniclerUpdateRoutineRequest,
  SubmitCorrectionRequest,
  EntityGift,
  EntityLoan,
  EntityNote,
  EntityInteraction,
  CreateEntityNoteRequest,
  CreateEntityInteractionRequest,
  CreateEntityGiftRequest,
  EntityActivityResponse,
  EntityActivitySource,
  EntityCommitmentsResponse,
  ActivityBinsResponse,
  DeltaFactsResponse,
  ViewMarkResponse,
  CoreDatesResponse,
  EntityTimelineItem,
  EntityCadenceResponse,
  DunbarTierOverrideResponse,
  EntityFinderSearchResponse,
  NeighboursResponse,
  NeighboursParams,
  HaloResponse,
  ConcentrationResponse,
  LinkedContactSummary,
  MessageThreadSummary,
  RelationshipEntityDetail,
  RelationshipEntityListResponse,
  RelationshipEntityListParams,
  RelationshipQueueResponse,
  DismissRelationshipEntityQueueResponse,
  CompareEntitiesRequest,
  CompareEntitiesResponse,
  DismissEntityPairRequest,
  DismissEntityPairResponse,
  MergeRelationshipEntitiesRequest,
  MergeRelationshipEntitiesResponse,
  PromoteRelationshipEntityRequest,
  CreateRelationshipEntityRequest,
  InstanceFacts,
  DatabaseFacts,
  BackupFacts,
  EgressCatalog,
  HeartbeatFacts,
  InsightDeliveryState,
  DriftFacts,
  StoredFunctionFacts,
  ConditionsFacts,
  HealingDispatchEvent,
  DelegationLedgerEntry,
  SubscriptionEntry,
  DeliveryEntry,
  ReactionEntry,
  ContractEntry,
  DeploymentFacts,
  ModuleStatus,
  Briefing,
  ChroniclesBriefing,
  ChroniclesKpi,
  FinanceTransaction,
  FinanceSubscription,
  FinanceExpectedSignalsResponse,
  FinanceObligationsResponse,
  FinanceAccount,
  FinanceSpendingSummary,
  FinanceUpcomingBillsResponse,
  FinanceTransactionListParams,
  FinanceSubscriptionListParams,
  FinanceAccountListParams,
  FinanceSpendingSummaryParams,
  FinanceUpcomingBillsParams,
  FinanceBulkUpdateRequest,
  FinanceBulkUpdateResponse,
  TravelTripSummary,
  TravelTripsResponse,
  TravelUpcomingModel,
  TravelTripsParams,
  TravelExpiringDocumentsResponse,
  HomeSnapshotStatus,
  HomeAtmosphereCurrentResponse,
  HomeAtmosphereLocationUpdate,
  HomeDeviceInventoryResponse,
  HomeMaintenanceItem,
  HomeEnergyDataPoint,
  HomeTopConsumer,
  HomeCommandLogEntry,
  OverdueContactsResponse,
  PendingDebriefsResponse,
  ButlerLogsParams,
  ButlerLogsResponse,
  GeneralCollection,
  GeneralEntity,
  GeneralProjectCharterInput,
  GeneralProjectCreateRequest,
  GeneralProjectDetail,
  GeneralProjectLinkKind,
  GeneralDriveFile,
  DeadlineRecord,
  GeneralProjectSummary,
  GeneralStats,
  HourlyActivity,
  HourlyActivityParams,
  DailyActivity,
  DailyActivityParams,
  SessionKindBreakdown,
  SessionKindsParams,
  LatencyStats,
  LatencyStatsParams,
  FrictionSummary,
  FrictionSummaryParams,
  ActivityFeed,
  ActivityFeedParams,
  ButlerMemoryStats,
  ButlerEffectivePrompt,
  PromptVersion,
  PromptUpdateRequest,
  MemoryAccess,
  KillRequest,
  KillResponse,
  EntityFact,
  EntityFactsParams,
  AddEntityContactRequest,
  AddEntityContactResponse,
  DeleteEntityContactResponse,
  MarkEntityContactVerifiedResponse,
  UpdateEntityContactRequest,
  UpdateEntityContactResponse,
  SetPreferredChannelRequest,
  SetPreferredChannelResponse,
  ClearPreferredChannelResponse,
  TimelineSavedViewEntry,
  TimelineSavedViewCreateRequest,
  TimelineSavedViewUpdateRequest,
  CreateLabelResponse,
  AssignGroupLabelResponse,
  RemoveGroupLabelResponse,
  GroupMembersResponse,
} from "./types.ts";

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

const API_BASE_URL: string =
  import.meta.env.VITE_API_URL ?? "/api";

/**
 * Resolve an API-relative path (as carried in a backend `redirect_url`) into a
 * URL the browser can actually navigate to.
 *
 * The backend cannot know where its own API is mounted: the same app is served
 * at `/butlers` (API at `/butlers-api/api`) and `/butlers-dev` (API at
 * `/butlers-dev-api/api`) behind Tailscale path mounts, so a backend-built
 * `/api/...` path is a dead link on every deployment except a bare-root one.
 * Backend payloads therefore carry the path *below* the API root and the client
 * prepends `API_BASE_URL`. Absolute URLs pass through untouched.
 */
export function resolveApiHref(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  return `${API_BASE_URL}${path}`;
}

// ---------------------------------------------------------------------------
// Error class
// ---------------------------------------------------------------------------

/** Error thrown when an API request fails. */
export class ApiError extends Error {
  /** Machine-readable error code from the backend (or a fallback). */
  readonly code: string;
  /** HTTP status code of the response. */
  readonly status: number;
  /**
   * Structured error detail body, when the backend returned a JSON object
   * `detail` (e.g. the 409 bulk-retry `{error, unsafe_events}` rejection).
   * `undefined` when the backend returned a plain string/array detail.
   */
  readonly detail?: unknown;

  constructor(code: string, message: string, status: number, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.detail = detail;
  }
}

// ---------------------------------------------------------------------------
// Base fetch wrapper
// ---------------------------------------------------------------------------

/**
 * Every request gives up after this long rather than hanging indefinitely
 * (JARVIS audit move 10). A stuck backend should surface as a fast, honest
 * timeout error, not a spinner that never resolves.
 */
export const API_REQUEST_TIMEOUT_MS = 15_000;

/**
 * Map a failed response body onto ApiError fields -- the one mapping every
 * client call shares (bu-mia49k).
 *
 * - ErrorResponse envelope `{ error: { code, message, details } }`.
 * - FastAPI string detail `{ detail: "..." }`.
 * - Pydantic validation list `{ detail: [{ msg }, ...] }`.
 * - Structured dict detail `{ detail: { code?, message?, error?, ... } }`
 *   (e.g. 409 temporal_mutator_unsupported, contact_fact_changed, the
 *   unsafe-channel rejection): message is `detail.message`, else
 *   `detail.error`, else the JSON of the dict; code is `detail.code`. The
 *   raw dict stays on `detail` for callers that need structured fields
 *   (e.g. bulk-retry's `unsafe_events`).
 *
 * A non-JSON body keeps the status-derived defaults.
 */
async function parseErrorBody(
  response: Response,
  fallbackMessage: string,
): Promise<{ code: string; message: string; detail: unknown }> {
  let code = "UNKNOWN_ERROR";
  let message = response.statusText || fallbackMessage;
  let detail: unknown;

  try {
    const body = await response.json();
    if (body.error) {
      code = (body as ErrorResponse).error.code;
      message = (body as ErrorResponse).error.message;
      detail = (body as ErrorResponse).error.details ?? undefined;
    } else if (typeof body.detail === "string") {
      message = body.detail;
    } else if (Array.isArray(body.detail) && body.detail.length > 0) {
      message = body.detail
        .map((d: Record<string, unknown>) => String(d.msg ?? d.message ?? JSON.stringify(d)))
        .join("; ");
    } else if (body.detail !== null && typeof body.detail === "object") {
      const det = body.detail as Record<string, unknown>;
      message =
        typeof det.message === "string"
          ? det.message
          : typeof det.error === "string"
            ? det.error
            : JSON.stringify(det);
      if (typeof det.code === "string") code = det.code;
      detail = det;
    }
  } catch {
    // Response body is not valid JSON -- keep the status-derived defaults.
  }

  return { code, message, detail };
}

/**
 * Typed fetch wrapper that prepends `API_BASE_URL`, sets JSON headers,
 * aborts after {@link API_REQUEST_TIMEOUT_MS}, and throws {@link ApiError}
 * on non-ok responses (or on timeout).
 *
 * A caller-supplied `options.signal` (e.g. TanStack Query's queryFn signal,
 * which fires on unmount/refetch-superseded) is still honored: aborting it
 * aborts the underlying fetch immediately, same as before this wrapper
 * introduced its own internal timeout controller.
 */
export async function apiFetch<T>(
  path: string,
  options?: RequestInit & {
    /**
     * Per-call override of {@link API_REQUEST_TIMEOUT_MS} for endpoints whose
     * happy path is legitimately slow (e.g. the CLI credential test runs a
     * provider subprocess with a 30s backend budget). Not part of RequestInit
     * — stripped before the fetch call.
     */
    timeoutMs?: number;
  },
): Promise<T> {
  const url = `${API_BASE_URL}${path}`;
  const { timeoutMs = API_REQUEST_TIMEOUT_MS, ...fetchOptions } = options ?? {};

  const controller = new AbortController();
  let timedOut = false;
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  const callerSignal = fetchOptions.signal;
  const forwardAbort = () => controller.abort();
  if (callerSignal) {
    if (callerSignal.aborted) controller.abort();
    else callerSignal.addEventListener("abort", forwardAbort);
  }

  let response: Response;
  try {
    response = await ownerFetch(url, {
      ...fetchOptions,
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        ...fetchOptions.headers,
      },
    });
  } catch (err) {
    // Distinguish OUR timeout from a caller-initiated cancel (e.g. query
    // unmount) — the latter must keep surfacing as a plain AbortError so
    // TanStack Query's own cancellation handling still recognizes it.
    if (timedOut) {
      throw new ApiError(
        "TIMEOUT",
        `Request timed out after ${timeoutMs / 1000}s`,
        0,
      );
    }
    throw err;
  } finally {
    clearTimeout(timeoutId);
    if (callerSignal) callerSignal.removeEventListener("abort", forwardAbort);
  }

  if (!response.ok) {
    const { code, message, detail } = await parseErrorBody(response, "Request failed");
    throw new ApiError(code, message, response.status, detail);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return (await response.json()) as T;
}

// ---------------------------------------------------------------------------
// Endpoint functions
// ---------------------------------------------------------------------------

/** Fetch the health-check endpoint. */
export function getHealth(): Promise<HealthResponse> {
  return apiFetch<HealthResponse>("/health");
}

/** Fetch all butlers. */
export function getButlers(): Promise<ApiResponse<ButlerSummary[]>> {
  return apiFetch<ApiResponse<ButlerSummary[]>>("/butlers");
}

/**
 * Fetch the consolidated fleet status board in one round trip (bu-86c4c.17).
 *
 * Replaces the former per-butler runtime-config + hourly-activity fan-out:
 * this single endpoint returns rows (with the canonical liveness verdict and
 * cron-expectation join already computed server-side) plus fleet-wide
 * aggregates. See useButlerStatusBoard for the camelCase mapping consumed by
 * the /butlers status board.
 */
export function getButlersBoard(): Promise<ApiResponse<BoardResponse>> {
  return apiFetch<ApiResponse<BoardResponse>>("/butlers/board");
}

/** Fetch a single butler by name. */
export function getButler(name: string): Promise<ApiResponse<ButlerDetail>> {
  return apiFetch<ApiResponse<ButlerDetail>>(`/butlers/${encodeURIComponent(name)}`);
}

/** Fetch configuration files for a specific butler. */
export function getButlerConfig(name: string): Promise<ApiResponse<ButlerConfigResponse>> {
  return apiFetch<ApiResponse<ButlerConfigResponse>>(
    `/butlers/${encodeURIComponent(name)}/config`,
  );
}

/** Fetch per-module health status for a specific butler. */
export function getButlerModules(name: string): Promise<ApiResponse<ModuleStatus[]>> {
  return apiFetch<ApiResponse<ModuleStatus[]>>(`/butlers/${encodeURIComponent(name)}/modules`);
}

/**
 * Build the filter query params shared by every sessions route.
 *
 * Only the params EVERY session route declares live here; pagination and
 * route-specific params are added by each caller so no route is sent a param
 * its backend never declares (bu-4u5l6). The three routes have disjoint
 * pagination models — keyset `cursor` for `/sessions`, none for
 * `/sessions/aggregate`, offset for `/butlers/{name}/sessions` — so a single
 * shared builder could not honestly serve all three.
 */
function sessionCommonSearchParams(params?: SessionParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.trigger_source != null && params.trigger_source !== "")
    sp.set("trigger_source", params.trigger_source);
  if (params?.request_id != null && params.request_id !== "")
    sp.set("request_id", params.request_id);
  if (params?.status != null && params.status !== "all") sp.set("status", params.status);
  // Backend uses from_date/to_date; SessionParams uses since/until as field names.
  if (params?.since != null && params.since !== "") sp.set("from_date", params.since);
  if (params?.until != null && params.until !== "") sp.set("to_date", params.until);
  return sp;
}

/**
 * Fetch a keyset-paginated list of sessions across all butlers.
 *
 * Returns a {@link KeysetResponse}: `meta.next_cursor` is an opaque forward
 * cursor (pass it back as `params.cursor` for the next/older page) and
 * `meta.has_more` indicates whether more rows exist. There is no `total` —
 * the cross-butler list dropped the expensive count for keyset performance.
 */
export function getSessions(
  params?: SessionParams,
): Promise<KeysetResponse<SessionSummary>> {
  const sp = sessionCommonSearchParams(params);
  // /sessions: keyset (cursor) pagination, cross-butler (accepts a butler filter).
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.cursor != null && params.cursor !== "") sp.set("cursor", params.cursor);
  if (params?.butler != null && params.butler !== "") sp.set("butler", params.butler);
  const qs = sp.toString();
  const path = qs ? `/sessions?${qs}` : "/sessions";
  return apiFetch<KeysetResponse<SessionSummary>>(path);
}

/**
 * Fetch a window-scoped, filter-aware session aggregate across all butlers.
 *
 * Reuses the SAME filter mapping as {@link getSessions} (since→from_date,
 * until→to_date) but is NOT paginated — the counts are window-true, not
 * page-scoped. Callers should key any cache on the filter params only, never
 * the cursor, so the rollup recomputes on filter change but not on paging.
 */
export function getSessionAggregate(
  params?: SessionParams,
): Promise<ApiResponse<SessionAggregate>> {
  const sp = sessionCommonSearchParams(params);
  // /sessions/aggregate: NOT paginated (window-true counts). Accepts the
  // cross-butler filter and the trigger-breakdown toggle.
  if (params?.butler != null && params.butler !== "") sp.set("butler", params.butler);
  if (params?.include_trigger_breakdown) sp.set("include_trigger_breakdown", "true");
  const qs = sp.toString();
  const path = qs ? `/sessions/aggregate?${qs}` : "/sessions/aggregate";
  return apiFetch<ApiResponse<SessionAggregate>>(path);
}

/** Fetch a single session by ID (cross-butler). */
export function getSession(id: string): Promise<ApiResponse<SessionDetail>> {
  return apiFetch<ApiResponse<SessionDetail>>(`/sessions/${encodeURIComponent(id)}`);
}

/** Fetch the separately protected effective-system-prompt receipt on demand. */
export function getSessionPrompt(id: string): Promise<ApiResponse<SessionPromptReceipt>> {
  return apiFetch<ApiResponse<SessionPromptReceipt>>(
    `/sessions/${encodeURIComponent(id)}/prompt`,
  );
}

/** Fetch sessions for a specific butler. */
export function getButlerSessions(
  name: string,
  params?: SessionParams,
): Promise<PaginatedResponse<SessionSummary>> {
  const sp = sessionCommonSearchParams(params);
  // /butlers/{name}/sessions: offset pagination; the butler is the path param
  // (never a redundant `?butler=`), and there is no keyset `cursor`.
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  const base = `/butlers/${encodeURIComponent(name)}/sessions`;
  const path = qs ? `${base}?${qs}` : base;
  return apiFetch<PaginatedResponse<SessionSummary>>(path);
}

// ---------------------------------------------------------------------------
// Butler analytics (bu-iuol4.16)
// ---------------------------------------------------------------------------

/** GET /api/butlers/{name}/analytics/hourly-activity */
export function getButlerHourlyActivity(
  name: string,
  params?: HourlyActivityParams,
): Promise<ApiResponse<HourlyActivity>> {
  const qs = new URLSearchParams();
  if (params?.window_hours != null) qs.set("window_hours", String(params.window_hours));
  const base = `/butlers/${encodeURIComponent(name)}/analytics/hourly-activity`;
  return apiFetch<ApiResponse<HourlyActivity>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/analytics/daily-activity */
export function getButlerDailyActivity(
  name: string,
  params?: DailyActivityParams,
): Promise<ApiResponse<DailyActivity>> {
  const qs = new URLSearchParams();
  if (params?.window_days != null) qs.set("window_days", String(params.window_days));
  const base = `/butlers/${encodeURIComponent(name)}/analytics/daily-activity`;
  return apiFetch<ApiResponse<DailyActivity>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/analytics/session-kinds */
export function getButlerSessionKinds(
  name: string,
  params?: SessionKindsParams,
): Promise<ApiResponse<SessionKindBreakdown>> {
  const qs = new URLSearchParams();
  if (params?.window_days != null) qs.set("window_days", String(params.window_days));
  const base = `/butlers/${encodeURIComponent(name)}/analytics/session-kinds`;
  return apiFetch<ApiResponse<SessionKindBreakdown>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/analytics/latency-stats */
export function getButlerLatencyStats(
  name: string,
  params?: LatencyStatsParams,
): Promise<ApiResponse<LatencyStats>> {
  const qs = new URLSearchParams();
  if (params?.window_days != null) qs.set("window_days", String(params.window_days));
  const base = `/butlers/${encodeURIComponent(name)}/analytics/latency-stats`;
  return apiFetch<ApiResponse<LatencyStats>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/analytics/friction */
export function getButlerFrictionSummary(
  name: string,
  params?: FrictionSummaryParams,
): Promise<ApiResponse<FrictionSummary>> {
  const qs = new URLSearchParams();
  if (params?.period != null) qs.set("period", params.period);
  const base = `/butlers/${encodeURIComponent(name)}/analytics/friction`;
  return apiFetch<ApiResponse<FrictionSummary>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/activity-feed */
export function getButlerActivityFeed(
  name: string,
  params?: ActivityFeedParams,
): Promise<ApiResponse<ActivityFeed>> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  const base = `/butlers/${encodeURIComponent(name)}/activity-feed`;
  return apiFetch<ApiResponse<ActivityFeed>>(qs.toString() ? `${base}?${qs}` : base);
}

/** GET /api/butlers/{name}/memory/stats */
export function getButlerMemoryStats(
  name: string,
): Promise<ApiResponse<ButlerMemoryStats>> {
  return apiFetch<ApiResponse<ButlerMemoryStats>>(
    `/butlers/${encodeURIComponent(name)}/memory/stats`,
  );
}

// ---------------------------------------------------------------------------
// Notifications
// ---------------------------------------------------------------------------

/** Build a URLSearchParams from notification query parameters.
 *
 * Empty strings and the sentinel value "all" are treated as "no filter" and
 * are intentionally omitted from the query string so the backend does not
 * add spurious WHERE clauses that would return zero rows.
 */
function notificationCommonSearchParams(params?: NotificationParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.channel != null && params.channel !== "" && params.channel !== "all")
    sp.set("channel", params.channel);
  if (params?.status != null && params.status !== "" && params.status !== "all")
    sp.set("status", params.status);
  if (params?.since != null && params.since !== "") sp.set("since", params.since);
  if (params?.until != null && params.until !== "") sp.set("until", params.until);
  return sp;
}

/** Fetch a paginated list of notifications across all butlers. */
export function getNotifications(
  params?: NotificationParams,
): Promise<NotificationListResponse> {
  const sp = notificationCommonSearchParams(params);
  // Only the cross-butler /notifications route declares a `butler` filter.
  if (params?.butler != null && params.butler !== "") sp.set("butler", params.butler);
  const qs = sp.toString();
  const path = qs ? `/notifications?${qs}` : "/notifications";
  return apiFetch<NotificationListResponse>(path);
}

/**
 * Fetch aggregate notification statistics.
 *
 * `since`/`until` are optional window bounds (bu-y0v0c) -- omitted, this is
 * the all-time rollup; when set, every count is scoped to that `created_at`
 * window.
 */
export function getNotificationStats(
  params?: NotificationStatsParams,
): Promise<ApiResponse<NotificationStats>> {
  const sp = new URLSearchParams();
  if (params?.since != null && params.since !== "") sp.set("since", params.since);
  if (params?.until != null && params.until !== "") sp.set("until", params.until);
  const qs = sp.toString();
  const path = qs ? `/notifications/stats?${qs}` : "/notifications/stats";
  return apiFetch<ApiResponse<NotificationStats>>(path);
}

/** Fetch notifications for a specific butler. */
export function getButlerNotifications(
  name: string,
  params?: NotificationParams,
): Promise<NotificationListResponse> {
  // Butler-scoped route: the butler is the path param `{name}`, so no
  // redundant `?butler=` is sent (bu-4u5l6).
  const qs = notificationCommonSearchParams(params).toString();
  const base = `/butlers/${encodeURIComponent(name)}/notifications`;
  const path = qs ? `${base}?${qs}` : base;
  return apiFetch<NotificationListResponse>(path);
}

/** Mark a single notification as read (flips failed → read). */
export function markNotificationRead(
  notificationId: string,
): Promise<ApiResponse<NotificationSummary>> {
  return apiFetch<ApiResponse<NotificationSummary>>(
    `/notifications/${encodeURIComponent(notificationId)}/read`,
    { method: "PATCH" },
  );
}

/** Acknowledge all failed notifications in bulk (flips all failed → read). */
export function acknowledgeAllFailed(): Promise<ApiResponse<AckFailedResult>> {
  return apiFetch<ApiResponse<AckFailedResult>>("/notifications/ack-failed", {
    method: "POST",
  });
}

/**
 * Manually re-attempt delivery of a failed notification, right now, on the
 * same channel. Flips the original to `read` on the backend and returns the
 * new attempt's own outcome.
 */
export function retryNotification(
  notificationId: string,
): Promise<ApiResponse<NotificationActionResult>> {
  return apiFetch<ApiResponse<NotificationActionResult>>(
    `/notifications/${encodeURIComponent(notificationId)}/retry`,
    { method: "POST" },
  );
}

/**
 * Re-attempt a failed notification on the owner's alternate channel
 * (telegram<->email). Same forward-link/outcome contract as retryNotification.
 */
export function escalateNotification(
  notificationId: string,
): Promise<ApiResponse<NotificationActionResult>> {
  return apiFetch<ApiResponse<NotificationActionResult>>(
    `/notifications/${encodeURIComponent(notificationId)}/escalate`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Attention ledger (bu-tdd4k.4) -- the ledger's first reader
// ---------------------------------------------------------------------------

import type {
  AttentionLedgerSummaryParams,
  AttentionLedgerSummaryResponse,
  InsightEfficacyResponse,
} from "./types.ts";

/**
 * Fetch the per-source (per-`origin_butler`) delivery-vs-suppression summary
 * -- the Trust Console panel's data source. Defaults to the last 7 days
 * server-side when `since` is omitted.
 */
export function getAttentionLedgerSummary(
  params?: AttentionLedgerSummaryParams,
): Promise<AttentionLedgerSummaryResponse> {
  const sp = new URLSearchParams();
  if (params?.since != null && params.since !== "") sp.set("since", params.since);
  if (params?.until != null && params.until !== "") sp.set("until", params.until);
  if (params?.intent != null && params.intent !== "") sp.set("intent", params.intent);
  if (params?.source != null && params.source !== "") sp.set("source", params.source);
  if (params?.origin_butler != null && params.origin_butler !== "")
    sp.set("origin_butler", params.origin_butler);
  const qs = sp.toString();
  const path = qs ? `/attention/ledger/summary?${qs}` : "/attention/ledger/summary";
  return apiFetch<AttentionLedgerSummaryResponse>(path);
}

/**
 * Fetch the latest observational verdict per insight class and priority band
 * (bu-s11n0s.15 S2). Observe-only: nothing shapes delivery from it.
 */
export function getInsightEfficacy(): Promise<InsightEfficacyResponse> {
  return apiFetch<InsightEfficacyResponse>("/attention/efficacy");
}

// ---------------------------------------------------------------------------
// Issues
// ---------------------------------------------------------------------------

/** Fetch grouped issues across all butlers.
 *
 * When `includeDismissed` is true, the server returns *only* the issues that
 * have been dismissed (acked) — each flagged `dismissed: true` — so the UI can
 * offer a restore affordance instead of the active feed.
 *
 * `window` bounds the audit-derived (grouped) issues server-side (bu-qvnce.13,
 * capped CTE) — e.g. "24h" | "7d" | "30d" | "all". Omitted entirely when
 * absent so the backend's own default (7d) applies.
 */
export function getIssues(
  params: { includeDismissed?: boolean; window?: string } = {},
): Promise<IssuesListResponse> {
  const qs = new URLSearchParams();
  if (params.includeDismissed) qs.set("include_dismissed", "true");
  if (params.window) qs.set("window", params.window);
  const query = qs.toString();
  return apiFetch<IssuesListResponse>(`/issues${query ? `?${query}` : ""}`);
}

/**
 * Acknowledge an issue group server-side so it persists across browsers.
 *
 * Acknowledge-until-recurrence (JARVIS audit move 6, bu-86c4c.15): pass the
 * issue's current `last_seen_at` as `lastSeenAt` so the server can detect a
 * later recurrence and automatically un-ack the group — this is NOT
 * dismiss-forever. Omitting it falls back to dismiss-forever for that row.
 */
export function dismissIssue(
  issueKey: string,
  lastSeenAt?: string | null,
): Promise<ApiResponse<DismissIssueResult>> {
  return apiFetch<ApiResponse<DismissIssueResult>>("/issues/dismiss", {
    method: "POST",
    body: JSON.stringify({ issue_key: issueKey, last_seen_at: lastSeenAt ?? null }),
  });
}

/** Undismiss (restore) a previously-dismissed issue group server-side.
 *
 * Mirrors {@link dismissIssue}; removes the persisted ack so the issue can
 * reappear in the active feed.
 */
export function undismissIssue(
  issueKey: string,
): Promise<ApiResponse<UndismissIssueResult>> {
  return apiFetch<ApiResponse<UndismissIssueResult>>(
    `/issues/dismiss/${encodeURIComponent(issueKey)}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Costs
// ---------------------------------------------------------------------------

/** Fetch aggregate cost summary, optionally scoped to a time period or custom date range.
 *
 * When `from` and `to` are provided (YYYY-MM-DD strings) they take precedence
 * over `period` and the server computes the summary over [from, to] inclusive.
 * Callers are responsible for formatting dates in the intended timezone before
 * passing them here.
 *
 * When `butler` is provided, only that butler's data is included. Supported by
 * the backend since bu-iuol4.12.
 */
export function getCostSummary(
  period?: string,
  from?: string,
  to?: string,
  butler?: string,
): Promise<ApiResponse<SpendSummary>> {
  const sp = new URLSearchParams();
  if (from && to) {
    sp.set("from", from);
    sp.set("to", to);
  } else if (period) {
    sp.set("period", period);
  }
  if (butler) sp.set("butler", butler);
  const qs = sp.toString() ? `?${sp.toString()}` : "";
  return apiFetch<ApiResponse<SpendSummary>>(`/spend${qs}`);
}

/** Fetch daily spend breakdown, optionally scoped to a date range (YYYY-MM-DD) and/or a butler. */
export function getDailyCosts(
  from?: string,
  to?: string,
  butler?: string,
): Promise<DailySpendResponse> {
  const params = new URLSearchParams();
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  if (butler) params.set("butler", butler);
  const query = params.toString() ? `?${params.toString()}` : "";
  // DailySpendResponse types `meta.unavailable_butlers` so the stacked chart can
  // footnote butlers dropped from the fan-out instead of letting them silently
  // vanish (bu-jad4j.3).
  return apiFetch<DailySpendResponse>(`/spend/daily${query}`);
}

/** Fetch most expensive sessions, optionally scoped to a date range (YYYY-MM-DD). */
export function getTopSessions(
  limit?: number,
  from?: string,
  to?: string,
): Promise<TopSessionsResponse> {
  const params = new URLSearchParams();
  if (limit) params.set("limit", String(limit));
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  const qs = params.toString() ? `?${params.toString()}` : "";
  // TopSessionsResponse types `meta.unavailable_butlers` so the evidence table
  // can name butlers dropped from the fan-out rather than reading as complete
  // (bu-jad4j.3).
  return apiFetch<TopSessionsResponse>(`/spend/top-sessions${qs}`);
}

/** Fetch per-schedule cost analysis (projected monthly USD per cron job), optionally scoped to a date range (YYYY-MM-DD). */
export function getCostsBySchedule(from?: string, to?: string): Promise<ScheduleCostsResponse> {
  const params = new URLSearchParams();
  if (from) params.set("from", from);
  if (to) params.set("to", to);
  const qs = params.toString() ? `?${params.toString()}` : "";
  // ScheduleCostsResponse types `meta.unavailable_butlers` so the By Schedule
  // table can footnote butlers dropped from the fan-out instead of letting
  // their schedules silently vanish (bu-h3ej9).
  return apiFetch<ScheduleCostsResponse>(`/spend/by-schedule${qs}`);
}

/**
 * GET /api/dispatch/attempts — failover/quota-skip provenance rows
 *
 * `DispatchAttemptsParams` selects one query mode: session mode accepts
 * `session_id`, `logical_session_id`, or both and returns the matching
 * provenance sequence; fleet mode requires `outcome`, permits no session
 * selector, and powers the /spend fleet-halt state. Fleet filters
 * (`reason_prefix`, `since`, and `order`) are valid only with `outcome`.
 * The type prevents mode mixtures, and the backend repeats the validation for
 * untyped callers.
 */
export function getDispatchAttempts(
  params: DispatchAttemptsParams,
): Promise<PaginatedResponse<DispatchAttemptEntry>> {
  const query = new URLSearchParams();
  if (params.session_id) query.set("session_id", params.session_id);
  if (params.logical_session_id) query.set("logical_session_id", params.logical_session_id);
  if (params.outcome) query.set("outcome", params.outcome);
  if (params.reason_prefix) query.set("reason_prefix", params.reason_prefix);
  if (params.since) query.set("since", params.since);
  if (params.order) query.set("order", params.order);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<DispatchAttemptEntry>>(
    `/dispatch/attempts${qs ? `?${qs}` : ""}`,
  );
}

export function getFleetHaltAttention(): Promise<
  ApiResponse<FleetHaltAttentionObservation>
> {
  return apiFetch<ApiResponse<FleetHaltAttentionObservation>>(
    "/spend/runtime-attention",
  );
}

// ---------------------------------------------------------------------------
// Schedules
// ---------------------------------------------------------------------------

/** Fetch all schedules for a specific butler. */
export function getButlerSchedules(name: string): Promise<ApiResponse<Schedule[]>> {
  return apiFetch<ApiResponse<Schedule[]>>(
    `/butlers/${encodeURIComponent(name)}/schedules`,
  );
}

/** Create a new schedule for a specific butler. */
export function createButlerSchedule(
  name: string,
  body: ScheduleCreate,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/butlers/${encodeURIComponent(name)}/schedules`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/** Update an existing schedule for a specific butler. */
export function updateButlerSchedule(
  name: string,
  scheduleId: string,
  body: ScheduleUpdate,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/butlers/${encodeURIComponent(name)}/schedules/${encodeURIComponent(scheduleId)}`,
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** Delete a schedule for a specific butler. */
export function deleteButlerSchedule(
  name: string,
  scheduleId: string,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/butlers/${encodeURIComponent(name)}/schedules/${encodeURIComponent(scheduleId)}`,
    {
      method: "DELETE",
    },
  );
}

/** Trigger a schedule immediately (one-off dispatch). */
export function triggerButlerSchedule(
  name: string,
  scheduleId: string,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/butlers/${encodeURIComponent(name)}/schedules/${encodeURIComponent(scheduleId)}/trigger`,
    {
      method: "POST",
    },
  );
}

/** Toggle the enabled/disabled state of a schedule. */
export function toggleButlerSchedule(
  name: string,
  scheduleId: string,
  body: ScheduleToggleRequest,
): Promise<ApiResponse<ScheduleToggleResult>> {
  return apiFetch<ApiResponse<ScheduleToggleResult>>(
    `/butlers/${encodeURIComponent(name)}/schedules/${encodeURIComponent(scheduleId)}/toggle`,
    { method: "PATCH", body: JSON.stringify(body) },
  );
}

// ---------------------------------------------------------------------------
// Skills
// ---------------------------------------------------------------------------

/** Fetch skills available to a specific butler. */
export function getButlerSkills(name: string): Promise<ApiResponse<ButlerSkill[]>> {
  return apiFetch<ApiResponse<ButlerSkill[]>>(
    `/butlers/${encodeURIComponent(name)}/skills`,
  );
}

// ---------------------------------------------------------------------------
// Logs (bu-iuol4.17)
// ---------------------------------------------------------------------------

/** Fetch recent log lines for a specific butler.
 *
 * @param name   Butler name.
 * @param params Optional filter/limit params.
 *               - level: minimum severity filter (DEBUG < INFO < WARN < ERROR)
 *               - since: ISO 8601 start timestamp
 *               - limit: maximum number of lines (default 100)
 */
export function getButlerLogs(
  name: string,
  params?: ButlerLogsParams,
): Promise<ButlerLogsResponse> {
  const sp = new URLSearchParams();
  if (params?.level) sp.set("level", params.level);
  if (params?.since) sp.set("since", params.since);
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  const path = `/butlers/${encodeURIComponent(name)}/logs${qs ? `?${qs}` : ""}`;
  return apiFetch<ButlerLogsResponse>(path);
}

// ---------------------------------------------------------------------------
// State
// ---------------------------------------------------------------------------

/** Fetch all state entries for a butler. */
export function getButlerState(name: string): Promise<ApiResponse<StateEntry[]>> {
  return apiFetch<ApiResponse<StateEntry[]>>(
    `/butlers/${encodeURIComponent(name)}/state`,
  );
}

/** Set a state value for a butler (creates or updates). */
export function setButlerState(
  name: string,
  key: string,
  value: StateSetRequest["value"],
): Promise<ApiResponse<Record<string, string>>> {
  return apiFetch<ApiResponse<Record<string, string>>>(
    `/butlers/${encodeURIComponent(name)}/state/${encodeURIComponent(key)}`,
    {
      method: "PUT",
      body: JSON.stringify({ value }),
    },
  );
}

/** Delete a state entry for a butler. */
export function deleteButlerState(
  name: string,
  key: string,
): Promise<ApiResponse<Record<string, string>>> {
  return apiFetch<ApiResponse<Record<string, string>>>(
    `/butlers/${encodeURIComponent(name)}/state/${encodeURIComponent(key)}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Trigger
// ---------------------------------------------------------------------------

/**
 * Trigger a CC session for a specific butler. When `complexity` is omitted,
 * defaults to "workhorse" -- must be one of the backend's valid tiers
 * (reasoning/workhorse/cheap/specialty/local/legacy -- see
 * model_settings.py:_COMPLEXITY_TIERS), matching the backend TriggerRequest
 * default (bu-86c4c.18 / bu-jlhk5).
 */
export function triggerButler(
  name: string,
  prompt: string,
  complexity?: string,
): Promise<TriggerResponse> {
  return apiFetch<TriggerResponse>(
    `/butlers/${encodeURIComponent(name)}/trigger`,
    {
      method: "POST",
      body: JSON.stringify({ prompt, complexity: complexity ?? "workhorse" }),
    },
  );
}

/**
 * Force an immediate scheduler tick on a specific butler (real backend: calls
 * the butler's MCP `tick` tool, which runs any due schedules right now).
 * Backs the "run schedule now" / "trigger tick" operator verbs (JARVIS audit
 * move 6, bu-86c4c.15) on the Issues and /system surfaces.
 */
export function forceButlerTick(name: string): Promise<ApiResponse<TickResponse>> {
  return apiFetch<ApiResponse<TickResponse>>(
    `/butlers/${encodeURIComponent(name)}/tick`,
    { method: "POST" },
  );
}

/** Fetch MCP tools exposed by a specific butler. */
export function getButlerMcpTools(name: string): Promise<ApiResponse<ButlerMcpTool[]>> {
  return apiFetch<ApiResponse<ButlerMcpTool[]>>(
    `/butlers/${encodeURIComponent(name)}/mcp/tools`,
  );
}

/** Call an MCP tool on a specific butler with optional arguments. */
export function callButlerMcpTool(
  name: string,
  request: ButlerMcpToolCallRequest,
): Promise<ApiResponse<ButlerMcpToolCallResponse>> {
  return apiFetch<ApiResponse<ButlerMcpToolCallResponse>>(
    `/butlers/${encodeURIComponent(name)}/mcp/call`,
    {
      method: "POST",
      body: JSON.stringify({
        tool_name: request.tool_name,
        arguments: request.arguments ?? {},
      }),
    },
  );
}

// ---------------------------------------------------------------------------
// Audit Log
// ---------------------------------------------------------------------------

/** Fetch a paginated list of audit log entries from public.audit_log. */
export function getAuditLog(
  params?: AuditLogParams,
): Promise<PaginatedResponse<AuditLogEntry>> {
  const sp = new URLSearchParams();
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.actor) sp.set("actor", params.actor);
  if (params?.action) sp.set("action", params.action);
  if (params?.since) sp.set("since", params.since);
  if (params?.from_date) sp.set("from_date", params.from_date);
  if (params?.to_date) sp.set("to_date", params.to_date);
  if (params?.key) sp.set("key", params.key);
  if (params?.result) sp.set("result", params.result);
  if (params?.kind) sp.set("kind", params.kind);
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<AuditLogEntry>>(qs ? `/audit-log?${qs}` : "/audit-log");
}

/**
 * Fetch the raw audit_log rows behind one "Seen Nx" issue group (JARVIS audit
 * move 6). `issueKey` is the group's stable `Issue.issue_key`.
 *
 * `window` (bu-hmdqz.4) MUST match the window the feed was viewed under --
 * the endpoint re-derives the group with the same time bound and row cap as
 * `GET /api/issues`, so the reported total never disagrees with what the
 * feed showed.
 */
export function getIssueOccurrences(
  issueKey: string,
  params?: { window?: string; offset?: number; limit?: number },
): Promise<PaginatedResponse<AuditLogEntry>> {
  const sp = new URLSearchParams();
  if (params?.window) sp.set("window", params.window);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  const path = `/issues/${encodeURIComponent(issueKey)}/occurrences`;
  return apiFetch<PaginatedResponse<AuditLogEntry>>(qs ? `${path}?${qs}` : path);
}

/**
 * Resolve ONE audit_log failure row to the exact Issues group it belongs to
 * (bu-6jv4m.3).
 *
 * Replaces the old `/issues?q=<first line of the error>` guess. `window` is
 * optional: omitted, the server picks the narrowest window that actually
 * CONTAINS the row (so a historical failure widens to "all" instead of
 * resolving to a confident-looking nothing).
 *
 * A rejected promise means the lookup was unavailable and the caller must say
 * so; it must never be collapsed into "no group exists".
 */
export function getAuditIssueGroup(
  auditId: number,
  params?: { window?: string },
): Promise<ApiResponse<AuditIssueGroupRef>> {
  const sp = new URLSearchParams();
  if (params?.window) sp.set("window", params.window);
  const qs = sp.toString();
  const path = `/issues/group-for-audit/${encodeURIComponent(String(auditId))}`;
  return apiFetch<ApiResponse<AuditIssueGroupRef>>(qs ? `${path}?${qs}` : path);
}

// ---------------------------------------------------------------------------
// Search
// ---------------------------------------------------------------------------

/** Search across all butlers for sessions, state, and other entities. */
export function searchAll(query: string, limit?: number): Promise<ApiResponse<SearchResults>> {
  const sp = new URLSearchParams({ q: query });
  if (limit) sp.set("limit", String(limit));
  return apiFetch<ApiResponse<SearchResults>>(`/search?${sp.toString()}`);
}

// ---------------------------------------------------------------------------
// Timeline
// ---------------------------------------------------------------------------

/** Fetch the unified timeline with cursor-based pagination. */
export async function getTimeline(params?: TimelineParams): Promise<TimelineResponse> {
  const sp = new URLSearchParams();
  if (params?.limit) sp.set("limit", String(params.limit));
  if (params?.event) sp.set("event", params.event);
  if (params?.before) sp.set("before", params.before);
  if (params?.trace) sp.set("trace", params.trace);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  params?.butler?.forEach((b) => sp.append("butler", b));
  params?.event_type?.forEach((t) => sp.append("event_type", t));
  const qs = sp.toString();
  const response = await apiFetch<TimelineResponse>(qs ? `/timeline?${qs}` : "/timeline");
  // The backend field is additive. Normalize an older rolling-deploy response
  // so Timeline consumers can distinguish an intentionally empty name list
  // from an omitted field without weakening generic degraded_sources handling.
  return {
    ...response,
    meta: {
      ...response.meta,
      degraded_butlers: response.meta.degraded_butlers ?? [],
    },
  };
}

/** Fetch server-counted minute density for one bounded Timeline interval. */
export function getTimelineHistogram(
  params: TimelineHistogramParams,
): Promise<TimelineHistogramResponse> {
  const sp = new URLSearchParams({ since: params.since, until: params.until });
  if (params.trace) sp.set("trace", params.trace);
  params.butler?.forEach((butler) => sp.append("butler", butler));
  params.event_type?.forEach((type) => sp.append("event_type", type));
  return apiFetch<TimelineHistogramResponse>(`/timeline/histogram?${sp.toString()}`);
}

/** Fetch recent records created in the last 24 hours that are currently failed. */
export function getTimelineAttention(
  params?: TimelineAttentionParams,
): Promise<TimelineAttentionResponse> {
  const sp = new URLSearchParams();
  if (params?.trace) sp.set("trace", params.trace);
  params?.butler?.forEach((butler) => sp.append("butler", butler));
  const qs = sp.toString();
  return apiFetch<TimelineAttentionResponse>(qs ? `/timeline/attention?${qs}` : "/timeline/attention");
}

// ---------------------------------------------------------------------------
// Calendar workspace
// ---------------------------------------------------------------------------

/** Build URLSearchParams from calendar workspace read query parameters. */
function calendarWorkspaceSearchParams(params: CalendarWorkspaceParams): URLSearchParams {
  const sp = new URLSearchParams();
  sp.set("view", params.view);
  sp.set("start", params.start);
  sp.set("end", params.end);
  if (params.timezone != null && params.timezone !== "") sp.set("timezone", params.timezone);
  params.butlers?.forEach((butler) => {
    if (butler) sp.append("butlers", butler);
  });
  params.sources?.forEach((source) => {
    if (source) sp.append("sources", source);
  });
  if (params.status != null) sp.set("status", params.status);
  if (params.source_type != null) sp.set("source_type", params.source_type);
  if (params.editable != null) sp.set("editable", String(params.editable));
  if (params.limit != null) sp.set("limit", String(params.limit));
  if (params.cursor != null && params.cursor !== "") sp.set("cursor", params.cursor);
  return sp;
}

/** Fetch normalized calendar workspace entries for a given range and view. */
export function getCalendarWorkspace(
  params: CalendarWorkspaceParams,
): Promise<ApiResponse<CalendarWorkspaceReadResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceReadResponse>>(
    `/calendar/workspace?${calendarWorkspaceSearchParams(params).toString()}`,
  );
}

/** Fetch calendar workspace metadata: capabilities, sources, and lanes. */
export function getCalendarWorkspaceMeta(): Promise<ApiResponse<CalendarWorkspaceMetaResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceMetaResponse>>("/calendar/workspace/meta");
}

/**
 * Scan the visible window for conflicts / overcommitment (the radar).
 *
 * Read-only and fail-open: a degraded response carries `issues_available=false`
 * with an empty `issues` list, which the FE must render as "silent" (no banner).
 */
export function getCalendarWorkspaceConflicts(
  params: ConflictScanParams,
): Promise<ApiResponse<ConflictScanResponse>> {
  const sp = new URLSearchParams();
  sp.set("start", params.start);
  sp.set("end", params.end);
  if (params.timezone != null && params.timezone !== "") sp.set("timezone", params.timezone);
  if (params.butler_name != null && params.butler_name !== "")
    sp.set("butler_name", params.butler_name);
  if (params.back_to_back_gap_minutes != null)
    sp.set("back_to_back_gap_minutes", String(params.back_to_back_gap_minutes));
  if (params.overloaded_day_hours != null)
    sp.set("overloaded_day_hours", String(params.overloaded_day_hours));
  return apiFetch<ApiResponse<ConflictScanResponse>>(
    `/calendar/workspace/conflicts?${sp.toString()}`,
  );
}

/** Organizer-made changes since `since` (at most 14 days back). */
export function getCalendarChanges(since: string): Promise<ApiResponse<CalendarChangesResponse>> {
  return apiFetch<ApiResponse<CalendarChangesResponse>>(
    `/calendar/workspace/changes?${new URLSearchParams({ since }).toString()}`,
  );
}

/** Read-only projected invitations; no provider/RSVP action. */
export function getCalendarInvitations(
  params: CalendarInvitationsParams,
): Promise<ApiResponse<CalendarInvitationsResponse>> {
  const sp = new URLSearchParams({ start: params.start, end: params.end });
  if (params.timezone) sp.set("timezone", params.timezone);
  if (params.limit != null) sp.set("limit", String(params.limit));
  if (params.cursor) sp.set("cursor", params.cursor);
  return apiFetch<ApiResponse<CalendarInvitationsResponse>>(
    `/calendar/workspace/invitations?${sp.toString()}`,
  );
}

/** Authenticated owner response through canonical preparation and approval. */
export function getCalendarResponseReceipt(
  commandId: string, sourceButler: string, inverse = false,
): Promise<ApiResponse<CalendarResponseReceipt>> {
  const query = new URLSearchParams({ source_butler: sourceButler, inverse: String(inverse) });
  return apiFetch<ApiResponse<CalendarResponseReceipt>>(
    `/calendar/workspace/responses/${encodeURIComponent(commandId)}?${query}`,
  );
}

export function respondToCalendarInvitation(
  body: CalendarResponseRequest,
): Promise<ApiResponse<CalendarResponseReceipt>> {
  return apiFetch<ApiResponse<CalendarResponseReceipt>>("/calendar/workspace/respond", {
    method: "POST", body: JSON.stringify(body),
  });
}

/** Vouch for or Block the organizer of one stored invitation (owner-only). */
export function decideCalendarOrganizer(
  body: CalendarOrganizerDecisionRequest,
): Promise<ApiResponse<CalendarOrganizerDecisionResponse>> {
  return apiFetch<ApiResponse<CalendarOrganizerDecisionResponse>>(
    "/calendar/workspace/organizer-decision",
    { method: "POST", body: JSON.stringify(body) },
  );
}

/**
 * Fetch the structured "tomorrow at a glance" day-briefing card for a target
 * date. Reads the precomputed overlay view grouped by butler/kind — no per-open
 * LLM call. Fail-open server-side: a missing/unreadable view yields an honest
 * empty-state (`has_domain_context: false`), never an error.
 */
export function getCalendarDayBriefing(params: {
  date: string;
  timezone?: string;
  butlers?: string[];
}): Promise<ApiResponse<CalendarDayBriefingResponse>> {
  const sp = new URLSearchParams();
  sp.set("date", params.date);
  if (params.timezone != null && params.timezone !== "") sp.set("timezone", params.timezone);
  params.butlers?.forEach((butler) => {
    if (butler) sp.append("butlers", butler);
  });
  return apiFetch<ApiResponse<CalendarDayBriefingResponse>>(
    `/calendar/workspace/day-briefing?${sp.toString()}`,
  );
}

/**
 * Fetch the owner's day sheet. Read-only, no model: `freshness.state` says when the read could not
 * be trusted, so a failed or stale read is never rendered as a clear day.
 */
export function getCalendarDaySheet(
  params: { date?: string; timezone?: string } = {},
): Promise<ApiResponse<DaySheetResponse>> {
  const sp = new URLSearchParams();
  if (params.date) sp.set("date", params.date);
  if (params.timezone) sp.set("timezone", params.timezone);
  const query = sp.toString();
  return apiFetch<ApiResponse<DaySheetResponse>>(
    `/calendar/workspace/day-sheet${query ? `?${query}` : ""}`,
  );
}

/**
 * Fetch the owner's `/now` card. Answers 404 while the surface is off (the strip then renders
 * nothing) and 503 when the perception reader is unavailable.
 */
export function getNow(): Promise<ApiResponse<NowCard>> {
  return apiFetch<ApiResponse<NowCard>>("/now");
}

/**
 * Fetch the day verdict (next commitment, committed hours, longest free window). Without a date the
 * server picks today, or tomorrow from 18:00 owner-local. `available: false` is never a clear day.
 */
export function getCalendarDayVerdict(
  params: { date?: string; timezone?: string } = {},
): Promise<ApiResponse<DayVerdictResponse>> {
  const sp = new URLSearchParams();
  if (params.date) sp.set("date", params.date);
  if (params.timezone) sp.set("timezone", params.timezone);
  const query = sp.toString();
  return apiFetch<ApiResponse<DayVerdictResponse>>(
    `/calendar/workspace/day-verdict${query ? `?${query}` : ""}`,
  );
}

/**
 * Fetch the meeting-prep rail context for a selected calendar event. Reads the
 * precomputed `calendar.v_prep_contributions` view (attendees + relationship
 * notes + last-met + per-attendee message context, merged across contributing
 * butlers) — no per-open LLM call. Fail-open server-side: an event with no prep
 * contribution yields the honest empty-state (`has_prep_context: false`), never
 * an error.
 */
export function getCalendarMeetingPrep(
  eventId: string,
): Promise<ApiResponse<CalendarPrepResponse>> {
  return apiFetch<ApiResponse<CalendarPrepResponse>>(
    `/calendar/workspace/prep/${encodeURIComponent(eventId)}`,
  );
}

/** Full-text search calendar events by title/description/location, ranked by relevance. */
export function searchCalendarWorkspace(
  params: CalendarWorkspaceSearchParams,
): Promise<ApiResponse<CalendarWorkspaceSearchResponse>> {
  const sp = new URLSearchParams();
  sp.set("q", params.q);
  sp.set("view", params.view);
  if (params.timezone != null && params.timezone !== "") sp.set("timezone", params.timezone);
  if (params.limit != null) sp.set("limit", String(params.limit));
  params.butlers?.forEach((butler) => {
    if (butler) sp.append("butlers", butler);
  });
  params.sources?.forEach((source) => {
    if (source) sp.append("sources", source);
  });
  return apiFetch<ApiResponse<CalendarWorkspaceSearchResponse>>(
    `/calendar/workspace/search?${sp.toString()}`,
  );
}

/** Trigger calendar workspace sync globally or for a selected source. */
export function syncCalendarWorkspace(
  body: CalendarWorkspaceSyncRequest,
): Promise<ApiResponse<CalendarWorkspaceSyncResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceSyncResponse>>("/calendar/workspace/sync", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** List connected Google accounts joined with Google Calendar connector health. */
export function getCalendarAccounts(): Promise<ApiResponse<CalendarAccountsResponse>> {
  return apiFetch<ApiResponse<CalendarAccountsResponse>>("/calendar/accounts");
}

/** Enable or disable a single calendar as a sync source. */
export function toggleCalendarSource(
  body: CalendarSourceToggleRequest,
): Promise<ApiResponse<CalendarSourceToggleResponse>> {
  return apiFetch<ApiResponse<CalendarSourceToggleResponse>>("/calendar/sources", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Set (or clear) whose time a calendar source's events are. */
export function setCalendarSourceRole(
  body: CalendarSourceRoleRequest,
): Promise<ApiResponse<CalendarSourceRoleResponse>> {
  return apiFetch<ApiResponse<CalendarSourceRoleResponse>>("/calendar/sources/role", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Set the primary calendar for a butler. */
export function setPrimaryCalendar(
  body: SetPrimaryCalendarRequest,
): Promise<ApiResponse<SetPrimaryCalendarResponse>> {
  return apiFetch<ApiResponse<SetPrimaryCalendarResponse>>(
    "/calendar/workspace/primary",
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** Resolve one overlap by an option the scan offered, bound to the digest the owner saw. */
export function resolveCalendarConflict(
  body: ConflictResolveRequest,
): Promise<ApiResponse<ConflictResolveResponse>> {
  return apiFetch<ApiResponse<ConflictResolveResponse>>(
    "/calendar/workspace/conflicts/resolve",
    { method: "POST", body: JSON.stringify(body) },
  );
}

/** Create, update, or delete a user-view provider event through workspace APIs. */
export function mutateCalendarWorkspaceUserEvent(
  body: CalendarWorkspaceUserMutationRequest,
): Promise<ApiResponse<CalendarWorkspaceMutationResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceMutationResponse>>(
    "/calendar/workspace/user-events",
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * Parse a natural-language phrase into a draft event (parse-only, no write).
 *
 * Confirmation is NOT a new write path: the caller submits the (possibly
 * edited) draft to {@link mutateCalendarWorkspaceUserEvent} with
 * ``action="create"`` and a fresh ``request_id``.
 */
export function parseCalendarQuickAdd(
  body: QuickAddParseRequest,
): Promise<ApiResponse<QuickAddParseResponse>> {
  return apiFetch<ApiResponse<QuickAddParseResponse>>(
    "/calendar/workspace/parse-quick-add",
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/** Create/update/delete/toggle butler-lane schedule/reminder events. */
export function mutateCalendarWorkspaceButlerEvent(
  body: CalendarWorkspaceButlerMutationRequest,
): Promise<ApiResponse<CalendarWorkspaceMutationResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceMutationResponse>>(
    "/calendar/workspace/butler-events",
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * Dry-run a draft butler event's recurrence expansion. Returns projected
 * occurrence dates + a "+N more" sentinel + lossy-conversion notes. Persists
 * nothing.
 */
export function previewCalendarWorkspaceButlerEvent(
  body: CalendarWorkspaceButlerEventPreviewRequest,
): Promise<ApiResponse<CalendarWorkspaceButlerEventPreviewResponse>> {
  return apiFetch<ApiResponse<CalendarWorkspaceButlerEventPreviewResponse>>(
    "/calendar/workspace/butler-events/preview",
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * Accept a calendar proposal — POST /calendar/workspace/proposals/{id}/accept.
 *
 * Reads the stored proposal payload (with optional inline `overrides`), creates
 * the butler event on the Butlers subcalendar, and flips the proposal to
 * `accepted`. Idempotent server-side (re-accept returns the existing
 * `accepted_event_id`). Throws {@link ApiError} with status 404 (unknown id) or
 * 409 (proposal already dismissed).
 */
export function acceptCalendarProposal(
  proposalId: string,
  overrides?: CalendarProposalAcceptRequest,
): Promise<ApiResponse<CalendarProposalActionResponse>> {
  return apiFetch<ApiResponse<CalendarProposalActionResponse>>(
    `/calendar/workspace/proposals/${encodeURIComponent(proposalId)}/accept`,
    {
      method: "POST",
      body: JSON.stringify(overrides ?? {}),
    },
  );
}

/**
 * Dismiss a calendar proposal — POST /calendar/workspace/proposals/{id}/dismiss.
 *
 * Flips the proposal to `dismissed` with no provider write. Idempotent
 * server-side. Throws {@link ApiError} with status 404 (unknown id) or 409
 * (proposal already accepted).
 */
export function dismissCalendarProposal(
  proposalId: string,
): Promise<ApiResponse<CalendarProposalActionResponse>> {
  return apiFetch<ApiResponse<CalendarProposalActionResponse>>(
    `/calendar/workspace/proposals/${encodeURIComponent(proposalId)}/dismiss`,
    { method: "POST" },
  );
}

/** Fetch a single calendar workspace entry by instance ID. */
export function getCalendarWorkspaceEntry(
  entryId: string,
  timezone?: string,
): Promise<ApiResponse<UnifiedCalendarEntry>> {
  const sp = new URLSearchParams();
  if (timezone) sp.set("timezone", timezone);
  const qs = sp.toString();
  return apiFetch<ApiResponse<UnifiedCalendarEntry>>(
    `/calendar/workspace/entries/${encodeURIComponent(entryId)}${qs ? `?${qs}` : ""}`,
  );
}
/** Fetch paginated calendar mutation audit log entries. */
export function getCalendarWorkspaceAudit(
  params?: CalendarAuditParams,
): Promise<ApiResponse<CalendarAuditResponse>> {
  const sp = new URLSearchParams();
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.butler) sp.set("butler", params.butler);
  const qs = sp.toString();
  return apiFetch<ApiResponse<CalendarAuditResponse>>(
    `/calendar/workspace/audit${qs ? `?${qs}` : ""}`,
  );
}

// ---------------------------------------------------------------------------
// Relationship / CRM
// ---------------------------------------------------------------------------

/** Get owner identity setup status. */
export function getOwnerSetupStatus(): Promise<OwnerSetupStatus> {
  return apiFetch<OwnerSetupStatus>("/relationship/owner/setup-status");
}

/** Fetch contacts that are overdue on their Dunbar tier cadence (bu-iuol4.22). */
export function getOverdueContacts(days?: number): Promise<OverdueContactsResponse> {
  const sp = new URLSearchParams();
  if (days != null) sp.set("days", String(days));
  const qs = sp.toString();
  return apiFetch<OverdueContactsResponse>(
    `/relationship/contacts/overdue${qs ? `?${qs}` : ""}`,
  );
}

/** Fetch prompted, unanswered meeting debriefs (bu-q7vx1q.63). */
export function getPendingMeetingDebriefs(): Promise<PendingDebriefsResponse> {
  return apiFetch<PendingDebriefsResponse>("/relationship/meeting-debriefs/pending");
}

/** Build URLSearchParams from group query parameters. */
function groupSearchParams(params?: GroupParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/** Fetch a paginated list of groups. */
export function getGroups(params?: GroupParams): Promise<GroupListResponse> {
  const qs = groupSearchParams(params).toString();
  const path = qs ? `/relationship/groups?${qs}` : "/relationship/groups";
  return apiFetch<GroupListResponse>(path);
}

/** Fetch a single group by ID. */
export function getGroup(groupId: string): Promise<Group> {
  return apiFetch<Group>(
    `/relationship/groups/${encodeURIComponent(groupId)}`,
  );
}

/** Fetch a group's member roster (bu-5umz4 — Circles lens deep-links). */
export function getGroupMembers(groupId: string): Promise<GroupMembersResponse> {
  return apiFetch<GroupMembersResponse>(
    `/relationship/groups/${encodeURIComponent(groupId)}/members`,
  );
}

/** Fetch all labels. */
export function getLabels(): Promise<Label[]> {
  return apiFetch<Label[]>("/relationship/labels");
}

/** Create a new label. */
export function createLabel(body: { name: string; color?: string | null }): Promise<CreateLabelResponse> {
  return apiFetch<CreateLabelResponse>("/relationship/labels", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Assign a label to a group. */
export function assignGroupLabel(groupId: string, labelId: string): Promise<AssignGroupLabelResponse> {
  return apiFetch<AssignGroupLabelResponse>(
    `/relationship/groups/${encodeURIComponent(groupId)}/labels/${encodeURIComponent(labelId)}`,
    { method: "POST" },
  );
}

/** Remove a label from a group. */
export function removeGroupLabel(groupId: string, labelId: string): Promise<RemoveGroupLabelResponse> {
  return apiFetch<RemoveGroupLabelResponse>(
    `/relationship/groups/${encodeURIComponent(groupId)}/labels/${encodeURIComponent(labelId)}`,
    { method: "DELETE" },
  );
}

/** Fetch upcoming dates within a given number of days. */
export function getUpcomingDates(days?: number): Promise<UpcomingDate[]> {
  const params = days != null ? `?days=${days}` : "";
  return apiFetch<UpcomingDate[]>(`/relationship/upcoming-dates${params}`);
}

// ---------------------------------------------------------------------------
// Health
// ---------------------------------------------------------------------------

/** Fetch the observed active Health measurement vocabulary. */
export function getMeasurementTypes(): Promise<MeasurementTypesResponse> {
  return apiFetch<MeasurementTypesResponse>("/health/measurements/types");
}

/** Fetch a paginated list of health measurements. */
export function getMeasurements(params?: MeasurementParams): Promise<PaginatedResponse<Measurement>> {
  const sp = new URLSearchParams();
  if (params?.type) sp.set("type", params.type);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<Measurement>>(qs ? `/health/measurements?${qs}` : "/health/measurements");
}

/**
 * Log a measurement. Persists through the Health butler's own fact-store path
 * (POST /health/measurements -> measurement_log), so the new reading is read
 * back by getMeasurements immediately.
 */
export function createMeasurement(body: MeasurementCreateRequest): Promise<Measurement> {
  return apiFetch<Measurement>("/health/measurements", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a measurement. Only supplied fields are applied (PUT /health/measurements/{id}). */
export function updateMeasurement(
  measurementId: string,
  body: MeasurementUpdateRequest,
): Promise<Measurement> {
  return apiFetch<Measurement>(`/health/measurements/${encodeURIComponent(measurementId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a measurement (DELETE /health/measurements/{id}). Returns 204. */
export function deleteMeasurement(measurementId: string): Promise<void> {
  return apiFetch<void>(`/health/measurements/${encodeURIComponent(measurementId)}`, {
    method: "DELETE",
  });
}

/** Fetch a paginated list of medications. */
export function getMedications(params?: MedicationParams): Promise<PaginatedResponse<Medication>> {
  const sp = new URLSearchParams();
  if (params?.active != null) sp.set("active", String(params.active));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<Medication>>(qs ? `/health/medications?${qs}` : "/health/medications");
}

/** Fetch dose log entries for a specific medication. */
export function getMedicationDoses(medicationId: string, params?: { since?: string; until?: string }): Promise<Dose[]> {
  const sp = new URLSearchParams();
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  const qs = sp.toString();
  const base = `/health/medications/${encodeURIComponent(medicationId)}/doses`;
  return apiFetch<Dose[]>(qs ? `${base}?${qs}` : base);
}

/**
 * Fetch the server-computed adherence summary for a medication
 * (GET /health/medications/{id}/adherence). `adherence_rate` is the
 * frequency-expected percentage — the authoritative figure to render, never a
 * naive client-side taken/total ratio.
 */
export function getMedicationAdherence(
  medicationId: string,
  params?: { start?: string; end?: string },
): Promise<MedicationAdherence> {
  const sp = new URLSearchParams();
  if (params?.start) sp.set("start", params.start);
  if (params?.end) sp.set("end", params.end);
  const qs = sp.toString();
  const base = `/health/medications/${encodeURIComponent(medicationId)}/adherence`;
  return apiFetch<MedicationAdherence>(qs ? `${base}?${qs}` : base);
}

/**
 * Log (or skip) a dose for a medication. Persists through the Health butler's
 * own fact-store path (POST /health/medications/{id}/doses -> medication_log_dose,
 * a `took_dose` temporal fact), so the dose is read back by getMedicationDoses
 * and reflected in getMedicationAdherence immediately. Set `skipped` to record
 * a missed dose; `taken_at` defaults to now when omitted.
 */
export function logMedicationDose(
  medicationId: string,
  body: DoseLogRequest = {},
): Promise<Dose> {
  return apiFetch<Dose>(
    `/health/medications/${encodeURIComponent(medicationId)}/doses`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * Create a medication. Persists through the Health butler's own fact-store path
 * (POST /health/medications -> medication_add), so the new record is read back
 * by getMedications immediately.
 */
export function createMedication(body: MedicationCreateRequest): Promise<Medication> {
  return apiFetch<Medication>("/health/medications", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a medication. Only supplied fields are merged (PUT /health/medications/{id}). */
export function updateMedication(
  medicationId: string,
  body: MedicationUpdateRequest,
): Promise<Medication> {
  return apiFetch<Medication>(`/health/medications/${encodeURIComponent(medicationId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a medication (DELETE /health/medications/{id}). Returns 204. */
export function deleteMedication(medicationId: string): Promise<void> {
  return apiFetch<void>(`/health/medications/${encodeURIComponent(medicationId)}`, {
    method: "DELETE",
  });
}

/** Fetch a paginated list of health conditions. */
export function getConditions(params?: { offset?: number; limit?: number }): Promise<PaginatedResponse<HealthCondition>> {
  const sp = new URLSearchParams();
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<HealthCondition>>(qs ? `/health/conditions?${qs}` : "/health/conditions");
}

/**
 * Create a condition. Persists through the Health butler's own fact-store path
 * (POST /health/conditions -> condition_add), so the new record is read back by
 * getConditions immediately.
 */
export function createCondition(body: ConditionCreateRequest): Promise<HealthCondition> {
  return apiFetch<HealthCondition>("/health/conditions", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a condition. Only supplied fields are merged (PUT /health/conditions/{id}). */
export function updateCondition(
  conditionId: string,
  body: ConditionUpdateRequest,
): Promise<HealthCondition> {
  return apiFetch<HealthCondition>(`/health/conditions/${encodeURIComponent(conditionId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a condition (DELETE /health/conditions/{id}). Returns 204. */
export function deleteCondition(conditionId: string): Promise<void> {
  return apiFetch<void>(`/health/conditions/${encodeURIComponent(conditionId)}`, {
    method: "DELETE",
  });
}

/** Fetch a paginated list of symptoms. */
export function getSymptoms(params?: SymptomParams): Promise<PaginatedResponse<Symptom>> {
  const sp = new URLSearchParams();
  if (params?.name) sp.set("name", params.name);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<Symptom>>(qs ? `/health/symptoms?${qs}` : "/health/symptoms");
}

/**
 * Log a symptom. Persists through the Health butler's own fact-store path
 * (POST /health/symptoms -> symptom_log), so the new record is read back by
 * getSymptoms immediately.
 */
export function createSymptom(body: SymptomCreateRequest): Promise<Symptom> {
  return apiFetch<Symptom>("/health/symptoms", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a symptom. Only supplied fields are applied (PUT /health/symptoms/{id}). */
export function updateSymptom(
  symptomId: string,
  body: SymptomUpdateRequest,
): Promise<Symptom> {
  return apiFetch<Symptom>(`/health/symptoms/${encodeURIComponent(symptomId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a symptom (DELETE /health/symptoms/{id}). Returns 204. */
export function deleteSymptom(symptomId: string): Promise<void> {
  return apiFetch<void>(`/health/symptoms/${encodeURIComponent(symptomId)}`, {
    method: "DELETE",
  });
}

/** Fetch a paginated list of meals. */
export function getMeals(params?: MealParams): Promise<PaginatedResponse<Meal>> {
  const sp = new URLSearchParams();
  if (params?.type) sp.set("type", params.type);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<Meal>>(qs ? `/health/meals?${qs}` : "/health/meals");
}

/**
 * Log a meal. Persists through the Health butler's own fact-store path
 * (POST /health/meals -> meal_log), so the new record is read back by
 * getMeals immediately.
 */
export function createMeal(body: MealCreateRequest): Promise<Meal> {
  return apiFetch<Meal>("/health/meals", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a meal. Only supplied fields are applied (PUT /health/meals/{id}). */
export function updateMeal(mealId: string, body: MealUpdateRequest): Promise<Meal> {
  return apiFetch<Meal>(`/health/meals/${encodeURIComponent(mealId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a meal (DELETE /health/meals/{id}). Returns 204. */
export function deleteMeal(mealId: string): Promise<void> {
  return apiFetch<void>(`/health/meals/${encodeURIComponent(mealId)}`, {
    method: "DELETE",
  });
}

/**
 * Fetch aggregate nutrition totals over a date range.
 *
 * GET /api/health/nutrition/summary?start=&end=
 * Aggregates meal_* facts with nutrition metadata (the same surface the
 * meal_log MCP tool writes). Meals without nutrition data are excluded.
 * Both `start` and `end` are required ISO-8601 date or datetime strings.
 */
export function getNutritionSummary(
  params: import("./types").NutritionSummaryParams,
): Promise<import("./types").NutritionSummary> {
  const sp = new URLSearchParams();
  sp.set("start", params.start);
  sp.set("end", params.end);
  return apiFetch<import("./types").NutritionSummary>(`/health/nutrition/summary?${sp.toString()}`);
}

/** Fetch the latest measurement value for each requested type.
 *
 * GET /api/health/measurements/latest?types=glucose,hrv,steps
 * Returns { measurements: { "<type>": { measured_at, value, unit, metadata } | null } }
 */
export function getMeasurementsLatest(
  types: string[],
): Promise<import("./types").MeasurementsLatestResponse> {
  const sp = new URLSearchParams();
  if (types.length > 0) sp.set("types", types.join(","));
  const qs = sp.toString();
  return apiFetch<import("./types").MeasurementsLatestResponse>(
    qs ? `/health/measurements/latest?${qs}` : "/health/measurements/latest",
  );
}

/** Fetch bucketed mean/min/max trend aggregation for a single measurement type.
 *
 * GET /api/health/measurements/trend?type=weight&window_days=14&bucket=daily
 * Returns { type, window_days, bucket, buckets: [{ bucket_start, value_mean, ... }] }.
 */
export function getMeasurementsTrend(
  params: import("./types").MeasurementTrendParams,
): Promise<import("./types").MeasurementTrendResponse> {
  const sp = new URLSearchParams();
  sp.set("type", params.type);
  if (params.window_days != null) sp.set("window_days", String(params.window_days));
  if (params.bucket) sp.set("bucket", params.bucket);
  return apiFetch<import("./types").MeasurementTrendResponse>(
    `/health/measurements/trend?${sp.toString()}`,
  );
}

/** Fetch the latest sleep session with stage breakdown.
 *
 * GET /api/health/measurements/sleep/latest
 */
export function getSleepLatest(): Promise<import("./types").SleepLatestResponse> {
  return apiFetch<import("./types").SleepLatestResponse>("/health/measurements/sleep/latest");
}

/** Fetch all active measurement sources with their last-sample timestamps.
 *
 * GET /api/health/measurements/sources
 */
export async function getMeasurementSources(): Promise<
  import("./types").MeasurementSource[]
> {
  const res = await apiFetch<import("./types").MeasurementSourcesResponse>(
    "/health/measurements/sources",
  );
  return res.sources ?? [];
}

/** Read stored Health usual ranges; a failed read remains explicitly unavailable. */
export function getHealthBaselines(): Promise<HealthBaselinesResponse> {
  return apiFetch<HealthBaselinesResponse>("/health/baselines");
}

/** Fetch liveness-qualified Health measurement expectations. */
export function getExpectedSignals(): Promise<ExpectedSignalsResponse> {
  return apiFetch<ExpectedSignalsResponse>(
    "/health/measurements/expected-signals",
  );
}

/**
 * Fetch the health Voice briefing.
 *
 * GET /api/health/briefing — mirrors GET /api/dashboard/briefing but scoped to
 * the health butler. Source is exactly "llm" or "fallback". Owner-only (403).
 * Backed by a 5-minute per-owner TTL cache.
 *
 * The returned promise resolves to the unwrapped Briefing data.
 */
export function getHealthBriefing(): Promise<import("./types").Briefing> {
  return apiFetch<ApiResponse<import("./types").Briefing>>("/health/briefing").then(
    (r) => r.data,
  );
}

/**
 * Fetch proactive insight candidates from the Switchboard.
 *
 * GET /api/switchboard/insights — read-only reader for public.insight_candidates.
 * Hosted on the Switchboard role (the only butler role with SELECT on this table).
 * Defaults to status=pending; filter by butler to scope to a specific origin.
 */
export function getInsightCandidates(
  params?: import("./types").InsightCandidatesParams,
): Promise<import("./types").InsightCandidate[]> {
  const sp = new URLSearchParams();
  if (params?.butler) sp.set("butler", params.butler);
  if (params?.status) sp.set("status", params.status);
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<ApiResponse<import("./types").InsightCandidate[]>>(
    qs ? `/switchboard/insights?${qs}` : "/switchboard/insights",
  ).then((r) => r.data);
}

/** Record one of the broker's bounded, reversible owner-feedback verbs. */
type InsightFeedbackResult = {
  status: "recorded";
  verdict: import("./types").InsightFeedbackVerdict;
  insight_id: string;
  snooze_until: string | null;
};

export function submitInsightFeedback(
  insightId: string,
  verdict: import("./types").InsightFeedbackVerdict,
  snoozeUntil?: string,
): Promise<InsightFeedbackResult> {
  const action = verdict === "not_now" ? "snooze" : verdict === "never" ? "mute" : "useful";
  return apiFetch<ApiResponse<InsightFeedbackResult>>(
    `/switchboard/insights/${encodeURIComponent(insightId)}/${action}`,
    {
      method: "POST",
      ...(verdict === "not_now"
        ? { body: JSON.stringify({ snooze_until: snoozeUntil }) }
        : {}),
    },
  ).then((response) => response.data);
}

/** Fetch a paginated list of health research notes. */
export function getResearch(params?: ResearchParams): Promise<PaginatedResponse<HealthResearch>> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.tag) sp.set("tag", params.tag);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<HealthResearch>>(qs ? `/health/research?${qs}` : "/health/research");
}

/**
 * Create a research note. Persists through the Health butler's own fact-store
 * path (POST /health/research -> research_save), so the new note is read back by
 * getResearch immediately.
 */
export function createResearch(body: ResearchCreateRequest): Promise<HealthResearch> {
  return apiFetch<HealthResearch>("/health/research", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Update a research note. Only supplied fields are merged (PUT /health/research/{id}). */
export function updateResearch(
  researchId: string,
  body: ResearchUpdateRequest,
): Promise<HealthResearch> {
  return apiFetch<HealthResearch>(`/health/research/${encodeURIComponent(researchId)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** Soft-delete a research note (DELETE /health/research/{id}). Returns 204. */
export function deleteResearch(researchId: string): Promise<void> {
  return apiFetch<void>(`/health/research/${encodeURIComponent(researchId)}`, {
    method: "DELETE",
  });
}

// ---------------------------------------------------------------------------
// General / Switchboard
// ---------------------------------------------------------------------------

/** Fetch the switchboard routing log. */
export function getRoutingLog(
  params?: RoutingLogParams,
): Promise<PaginatedResponse<RoutingEntry>> {
  const sp = new URLSearchParams();
  if (params?.source_butler) sp.set("source_butler", params.source_butler);
  if (params?.target_butler) sp.set("target_butler", params.target_butler);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<RoutingEntry>>(
    qs ? `/switchboard/routing-log?${qs}` : "/switchboard/routing-log",
  );
}

/** Fetch the switchboard butler registry. */
export function getRegistry(): Promise<ApiResponse<RegistryEntry[]>> {
  return apiFetch<ApiResponse<RegistryEntry[]>>("/switchboard/registry");
}

/** Set a butler's eligibility state in the switchboard registry. */
export function setButlerEligibility(
  name: string,
  eligibilityState: string,
): Promise<ApiResponse<SetEligibilityResponse>> {
  return apiFetch<ApiResponse<SetEligibilityResponse>>(
    `/switchboard/registry/${encodeURIComponent(name)}/eligibility`,
    {
      method: "POST",
      body: JSON.stringify({ eligibility_state: eligibilityState }),
    },
  );
}


// ---------------------------------------------------------------------------
// General butler — collections API (bu-iuol4.30)
// ---------------------------------------------------------------------------

/** GET /api/general/stats — aggregated KPIs and collection size histogram. */
export function getGeneralStats(): Promise<GeneralStats> {
  return apiFetch<GeneralStats>("/general/stats");
}

export interface GeneralCollectionsParams {
  q?: string;
  offset?: number;
  limit?: number;
}

/** GET /api/general/collections — list collections with entity counts. */
export function getGeneralCollections(
  params?: GeneralCollectionsParams,
): Promise<PaginatedResponse<GeneralCollection>> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<GeneralCollection>>(
    qs ? `/general/collections?${qs}` : "/general/collections",
  );
}

export interface GeneralEntitiesParams {
  q?: string;
  collection?: string;
  tag?: string;
  offset?: number;
  limit?: number;
}

/** GET /api/general/entities — search or list all entities. */
export function getGeneralEntities(
  params?: GeneralEntitiesParams,
): Promise<PaginatedResponse<GeneralEntity>> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.collection) sp.set("collection", params.collection);
  if (params?.tag) sp.set("tag", params.tag);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<GeneralEntity>>(
    qs ? `/general/entities?${qs}` : "/general/entities",
  );
}

// ---------------------------------------------------------------------------
// General butler — owner projects (bu-jv1moa.12)
// ---------------------------------------------------------------------------

/** GET /api/general/projects — owner projects, drafts first. */
export function getGeneralProjects(): Promise<PaginatedResponse<GeneralProjectSummary>> {
  return apiFetch<PaginatedResponse<GeneralProjectSummary>>("/general/projects?limit=200");
}

/** GET /api/general/projects/{id} — current charter and typed links (unresolved). */
export function getGeneralProject(projectId: string): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>(
    `/general/projects/${encodeURIComponent(projectId)}`,
  );
}

/** POST /api/general/projects — create a draft (owner dashboard session only). */
export function createGeneralProject(
  body: GeneralProjectCreateRequest,
): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>("/general/projects", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** PUT /api/general/projects/{id}/charter — write the next charter version (CAS). */
export function editGeneralProjectCharter(
  projectId: string,
  body: GeneralProjectCharterInput & { expected_version: number },
): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>(
    `/general/projects/${encodeURIComponent(projectId)}/charter`,
    { method: "PUT", body: JSON.stringify(body) },
  );
}

/** POST /api/general/projects/{id}/close — close a draft at its current version. */
export function closeGeneralProject(
  projectId: string,
  expectedVersion: number,
): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>(
    `/general/projects/${encodeURIComponent(projectId)}/close`,
    { method: "POST", body: JSON.stringify({ expected_version: expectedVersion }) },
  );
}

/** POST /api/general/projects/{id}/links — link an existing record by kind and id. */
export function addGeneralProjectLink(
  projectId: string,
  link: { ref_kind: GeneralProjectLinkKind; ref_id: string },
): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>(
    `/general/projects/${encodeURIComponent(projectId)}/links`,
    { method: "POST", body: JSON.stringify(link) },
  );
}

/** DELETE /api/general/projects/{id}/links/{linkId} — unlink; the record is untouched. */
export function removeGeneralProjectLink(
  projectId: string,
  linkId: string,
): Promise<ApiResponse<GeneralProjectDetail>> {
  return apiFetch<ApiResponse<GeneralProjectDetail>>(
    `/general/projects/${encodeURIComponent(projectId)}/links/${encodeURIComponent(linkId)}`,
    { method: "DELETE" },
  );
}

/** GET /api/general/drive-files/{fileId} — one Drive file's name and type (owner only). */
export function getGeneralDriveFile(fileId: string): Promise<ApiResponse<GeneralDriveFile>> {
  return apiFetch<ApiResponse<GeneralDriveFile>>(
    `/general/drive-files/${encodeURIComponent(fileId)}`,
  );
}

/** GET /api/butlers/{butler}/deadlines/{deadlineId} — one deadline (owner only). */
export function getButlerDeadline(
  butler: string,
  deadlineId: string,
): Promise<ApiResponse<DeadlineRecord>> {
  return apiFetch<ApiResponse<DeadlineRecord>>(
    `/butlers/${encodeURIComponent(butler)}/deadlines/${encodeURIComponent(deadlineId)}`,
  );
}

// ---------------------------------------------------------------------------
// Memory
// ---------------------------------------------------------------------------

/** Build URLSearchParams from episode query parameters. */
function episodeSearchParams(params?: EpisodeParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.butler) sp.set("butler", params.butler);
  if (params?.consolidated != null) sp.set("consolidated", String(params.consolidated));
  if (params?.status) sp.set("status", params.status);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/** Build URLSearchParams from fact query parameters. */
function factSearchParams(params?: FactParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.scope) sp.set("scope", params.scope);
  if (params?.validity) sp.set("validity", params.validity);
  if (params?.permanence) sp.set("permanence", params.permanence);
  if (params?.subject) sp.set("subject", params.subject);
  if (params?.importance_min != null)
    sp.set("importance_min", String(params.importance_min));
  if (params?.source_episode_id)
    sp.set("source_episode_id", params.source_episode_id);
  if (params?.held != null) sp.set("held", String(params.held));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/** Build URLSearchParams from rule query parameters. */
function ruleSearchParams(params?: RuleParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.held != null) sp.set("held", String(params.held));
  if (params?.q) sp.set("q", params.q);
  if (params?.scope) sp.set("scope", params.scope);
  if (params?.maturity) sp.set("maturity", params.maturity);
  if (params?.forgotten != null) sp.set("forgotten", String(params.forgotten));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/**
 * Fetch aggregated memory statistics.
 *
 * Returns {@link MemoryStatsResponse} so `meta.pools_failed` — the backend's
 * degraded-envelope flag naming any memory pool dropped from the fan-out — is
 * typed and consumable (MemoryOverture gates its all-clear on it).
 */
export function getMemoryStats(): Promise<MemoryStatsResponse> {
  return apiFetch<MemoryStatsResponse>("/memory/stats");
}

/** Fetch a paginated list of episodes. */
export function getEpisodes(
  params?: EpisodeParams,
): Promise<MemoryPaginatedResponse<Episode>> {
  const qs = episodeSearchParams(params).toString();
  return apiFetch<MemoryPaginatedResponse<Episode>>(
    qs ? `/memory/episodes?${qs}` : "/memory/episodes",
  );
}

/** Fetch a single episode by ID. */
export function getEpisode(episodeId: string): Promise<ApiResponse<Episode>> {
  return apiFetch<ApiResponse<Episode>>(
    `/memory/episodes/${encodeURIComponent(episodeId)}`,
  );
}

/**
 * Requeue a dead-lettered episode: resets consolidation_status to 'pending'
 * (clearing attempts/lease/dead_letter_reason) so the next scheduled
 * consolidation sweep reconsolidates it. POST /api/memory/episodes/{id}/requeue
 * (bu-kqnum.14.3). Nothing is run by the request. Returns the refreshed
 * episode. 409 if the episode is not dead_letter.
 */
export function retryEpisodeConsolidation(
  episodeId: string,
): Promise<ApiResponse<Episode>> {
  return apiFetch<ApiResponse<Episode>>(
    `/memory/episodes/${encodeURIComponent(episodeId)}/requeue`,
    { method: "POST" },
  );
}

/** Fetch a paginated list of facts. */
export function getFacts(
  params?: FactParams,
): Promise<MemoryPaginatedResponse<Fact>> {
  const qs = factSearchParams(params).toString();
  return apiFetch<MemoryPaginatedResponse<Fact>>(
    qs ? `/memory/facts?${qs}` : "/memory/facts",
  );
}

/** Fetch a single fact by ID. */
export function getFact(factId: string): Promise<ApiResponse<Fact>> {
  return apiFetch<ApiResponse<Fact>>(
    `/memory/facts/${encodeURIComponent(factId)}`,
  );
}

/**
 * Re-ink a fact: reset its confidence-decay timer (last_confirmed_at = now).
 * POST /api/memory/facts/{id}/confirm (bu-awo8k.3). Returns the refreshed fact.
 */
export function confirmFact(factId: string): Promise<ApiResponse<Fact>> {
  return apiFetch<ApiResponse<Fact>>(
    `/memory/facts/${encodeURIComponent(factId)}/confirm`,
    { method: "POST" },
  );
}

/**
 * Vouch for a held fact: the owner stands behind a claim a non-owner made.
 * POST /api/memory/facts/{id}/vouch (bu-jv1moa.14). Owner only; additive, so the
 * fact keeps its original authority. Idempotent.
 */
export function vouchFact(factId: string): Promise<ApiResponse<FactVouch>> {
  return apiFetch<ApiResponse<FactVouch>>(
    `/memory/facts/${encodeURIComponent(factId)}/vouch`,
    { method: "POST" },
  );
}

/**
 * Retract a fact: mark it invalid (validity = 'retracted'). The inverse of
 * confirm. POST /api/memory/facts/{id}/retract (bu-awo8k.4). Returns the
 * refreshed fact.
 */
export function retractFact(factId: string): Promise<ApiResponse<Fact>> {
  return apiFetch<ApiResponse<Fact>>(
    `/memory/facts/${encodeURIComponent(factId)}/retract`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Lifestyle taste ledger (bu-2jtfw.10)
// ---------------------------------------------------------------------------

import type {
  TasteSummary,
  TasteVerdict,
  TasteVerdictsParams,
  TasteWork,
  TasteWorksParams,
} from "./types.ts";

function tasteWorksSearchParams(params?: TasteWorksParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.kind) sp.set("kind", params.kind);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/** Fetch ledger-wide taste counts. GET /api/lifestyle/taste/summary. */
export function getLifestyleTasteSummary(): Promise<ApiResponse<TasteSummary>> {
  return apiFetch<ApiResponse<TasteSummary>>("/lifestyle/taste/summary");
}

/** Fetch a paginated list of taste-ledger works. */
export function getLifestyleTasteWorks(
  params?: TasteWorksParams,
): Promise<PaginatedResponse<TasteWork>> {
  const qs = tasteWorksSearchParams(params).toString();
  return apiFetch<PaginatedResponse<TasteWork>>(
    qs ? `/lifestyle/taste/works?${qs}` : "/lifestyle/taste/works",
  );
}

/** Fetch a paginated list of owner-asserted taste verdicts. */
export function getLifestyleTasteVerdicts(
  params?: TasteVerdictsParams,
): Promise<PaginatedResponse<TasteVerdict>> {
  const sp = new URLSearchParams();
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<TasteVerdict>>(
    qs ? `/lifestyle/taste/verdicts?${qs}` : "/lifestyle/taste/verdicts",
  );
}

/** Fetch a paginated list of rules. */
export function getRules(
  params?: RuleParams,
): Promise<MemoryPaginatedResponse<MemoryRule>> {
  const qs = ruleSearchParams(params).toString();
  return apiFetch<MemoryPaginatedResponse<MemoryRule>>(
    qs ? `/memory/rules?${qs}` : "/memory/rules",
  );
}

/** Fetch a single rule by ID. */
export function getRule(ruleId: string): Promise<ApiResponse<MemoryRule>> {
  return apiFetch<ApiResponse<MemoryRule>>(
    `/memory/rules/${encodeURIComponent(ruleId)}`,
  );
}

/**
 * Retire a rule: it stops firing but stays on the books (retired_at set).
 * PATCH /api/memory/rules/{id}/retire (bu-6t8ix.3). Returns the refreshed rule.
 */
export function retireRule(ruleId: string): Promise<ApiResponse<MemoryRule>> {
  return apiFetch<ApiResponse<MemoryRule>>(
    `/memory/rules/${encodeURIComponent(ruleId)}/retire`,
    { method: "PATCH" },
  );
}

export function endorseRule(ruleId: string): Promise<ApiResponse<RuleEndorsement>> {
  return apiFetch<ApiResponse<RuleEndorsement>>(
    `/memory/rules/${encodeURIComponent(ruleId)}/endorse`,
    { method: "POST" },
  );
}

export function previewLegacyRuleEndorsement(
  ruleIds: string[],
): Promise<ApiResponse<LegacyRuleEndorsementPreview>> {
  return apiFetch<ApiResponse<LegacyRuleEndorsementPreview>>(
    "/memory/rules/endorse-legacy/preview",
    { method: "POST", body: JSON.stringify({ rule_ids: ruleIds }) },
  );
}

export function confirmLegacyRuleEndorsement(
  preview: LegacyRuleEndorsementPreview,
): Promise<ApiResponse<RuleEndorsement[]>> {
  return apiFetch<ApiResponse<RuleEndorsement[]>>("/memory/rules/endorse-legacy", {
    method: "POST",
    body: JSON.stringify({
      rule_ids: preview.rules.map((rule) => rule.rule_id),
      confirmation_digest: preview.confirmation_digest,
    }),
  });
}

/** Fetch recent memory activity. */
export function getMemoryActivity(
  limit?: number,
): Promise<ApiResponse<MemoryActivity[]>> {
  const params = limit != null ? `?limit=${limit}` : "";
  return apiFetch<ApiResponse<MemoryActivity[]>>(`/memory/activity${params}`);
}

// ---------------------------------------------------------------------------
// Memory retention policies
// ---------------------------------------------------------------------------

/** Fetch all retention policies. */
export function getMemoryRetentionPolicies(): Promise<ApiResponse<MemoryRetentionPolicy[]>> {
  return apiFetch<ApiResponse<MemoryRetentionPolicy[]>>("/memory/retention-policies");
}

/** Bulk-update retention policies. */
export function updateMemoryRetentionPolicies(
  body: UpdateRetentionPoliciesRequest,
): Promise<ApiResponse<MemoryRetentionPolicy[]>> {
  return apiFetch<ApiResponse<MemoryRetentionPolicy[]>>("/memory/retention-policies", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Fetch recent compaction log entries. */
export function getMemoryCompactionLog(
  limit?: number,
): Promise<ApiResponse<CompactionLogEntry[]>> {
  const params = limit != null ? `?limit=${limit}` : "";
  return apiFetch<ApiResponse<CompactionLogEntry[]>>(`/memory/compaction-log${params}`);
}

/** Count stale embeddings per tier — GET /api/memory/reembed/pending. */
export function getReembedPending(
  butler?: string,
  currentModel?: string,
): Promise<ApiResponse<ReembedPendingCounts>> {
  const sp = new URLSearchParams();
  if (butler) sp.set("butler", butler);
  if (currentModel) sp.set("current_model", currentModel);
  const qs = sp.toString();
  return apiFetch<ApiResponse<ReembedPendingCounts>>(
    qs ? `/memory/reembed/pending?${qs}` : "/memory/reembed/pending",
  );
}

/** Trigger a synchronous re-embedding run — POST /api/memory/reembed. */
export function runReembed(
  body: ReembedRunRequest,
): Promise<ApiResponse<ReembedRunResult>> {
  return apiFetch<ApiResponse<ReembedRunResult>>("/memory/reembed", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Search memory (inspect). */
export function inspectMemory(
  params?: MemoryInspectParams,
): Promise<MemoryPaginatedResponse<MemoryInspectResult>> {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.kind) sp.set("kind", params.kind);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<MemoryPaginatedResponse<MemoryInspectResult>>(
    qs ? `/memory/inspect?${qs}` : "/memory/inspect",
  );
}

// ---------------------------------------------------------------------------
// Entities (Knowledge Graph)
// ---------------------------------------------------------------------------

function entitySearchParams(params?: EntityParams): URLSearchParams {
  const sp = new URLSearchParams();
  if (params?.q) sp.set("q", params.q);
  if (params?.entity_type) sp.set("entity_type", params.entity_type);
  if (params?.unidentified != null) sp.set("unidentified", String(params.unidentified));
  if (params?.archived != null) sp.set("archived", String(params.archived));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  return sp;
}

/** Fetch a paginated list of entities. */
export function getEntities(
  params?: EntityParams,
): Promise<PaginatedResponse<EntitySummary>> {
  const qs = entitySearchParams(params).toString();
  return apiFetch<PaginatedResponse<EntitySummary>>(
    qs ? `/memory/entities?${qs}` : "/memory/entities",
  );
}

/** Fetch a single entity by ID. */
export function getEntity(
  entityId: string,
  params?: EntityDetailParams,
): Promise<ApiResponse<EntityDetail>> {
  const qs = new URLSearchParams();
  if (params?.facts_offset != null) qs.set("facts_offset", String(params.facts_offset));
  if (params?.facts_limit != null) qs.set("facts_limit", String(params.facts_limit));
  const path = qs.size
    ? `/memory/entities/${encodeURIComponent(entityId)}?${qs.toString()}`
    : `/memory/entities/${encodeURIComponent(entityId)}`;
  return apiFetch<ApiResponse<EntityDetail>>(
    path,
  );
}

/** Update entity core fields (name, aliases). */
export function updateEntity(
  entityId: string,
  request: UpdateEntityRequest,
): Promise<ApiResponse<EntitySummary>> {
  return apiFetch<ApiResponse<EntitySummary>>(
    `/memory/entities/${encodeURIComponent(entityId)}`,
    { method: "PATCH", body: JSON.stringify(request) },
  );
}

/** Promote a transitory (unidentified) entity by clearing the unidentified flag. */
export function promoteEntity(
  entityId: string,
): Promise<ApiResponse<EntitySummary>> {
  return apiFetch<ApiResponse<EntitySummary>>(
    `/memory/entities/${encodeURIComponent(entityId)}/promote`,
    { method: "POST" },
  );
}

/** Archive an entity (hide from default views, preserves all data). */
/** @public knip mis-traces this import (live consumer exists); remove tag when bu-9jvhm fixes the tracing gap. */
export function archiveEntity(entityId: string): Promise<void> {
  return apiFetch<void>(
    `/memory/entities/${encodeURIComponent(entityId)}/archive`,
    { method: "POST" },
  );
}

/** Create an entity_info entry for an entity. */
export function createEntityInfo(
  entityId: string,
  request: CreateEntityInfoRequest,
): Promise<CreateEntityInfoResponse> {
  return apiFetch<CreateEntityInfoResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/info`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/** Reveal the actual value of a secured entity_info entry. */
export function revealEntitySecret(
  entityId: string,
  infoId: string,
): Promise<EntityInfoEntry> {
  return apiFetch<EntityInfoEntry>(
    `/relationship/entities/${encodeURIComponent(entityId)}/secrets/${encodeURIComponent(infoId)}`,
  );
}

// ---------------------------------------------------------------------------
// Entity-contacts triple API (§9.4, bu-u1w78)
// Writes channel-fact triples in relationship.entity_facts (has-* predicates).
// Used by ContactChannelCard after the write-path cut-over (bu-k9ylx).
// ---------------------------------------------------------------------------

/**
 * Add (or upsert) a contact-fact triple for an entity.
 *
 * `predicate` must start with "has-" (e.g. "has-email", "has-phone",
 * "has-handle", "has-website"). Returns 201 on success, 202 when the
 * owner-entity carve-out parks the write as pending_approval.
 */
export function addEntityContact(
  entityId: string,
  request: AddEntityContactRequest,
): Promise<AddEntityContactResponse> {
  return apiFetch<AddEntityContactResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/contacts`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/**
 * Retract an active contact-fact triple.
 *
 * `predicate` must start with "has-". `valueHash` is SHA-256[:16] of the
 * object value (matches `ContactFact.value_hash`). Returns 200 on success,
 * 404 when no active fact matches (entity_id, predicate, value_hash).
 */
export function deleteEntityContact(
  entityId: string,
  predicate: string,
  valueHash: string,
): Promise<DeleteEntityContactResponse> {
  return apiFetch<DeleteEntityContactResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/contacts/${encodeURIComponent(predicate)}/${encodeURIComponent(valueHash)}`,
    { method: "DELETE" },
  );
}

/**
 * Mark an active contact-fact triple as owner-verified.
 *
 * `predicate` must start with "has-". `valueHash` is SHA-256[:16] of the
 * object value (matches `ContactInfoEntry.value_hash`). Returns 200 on
 * success, 403 when no owner entity is registered, 404 when no active fact
 * matches (entity_id, predicate, value_hash).
 */
export function markEntityContactVerified(
  entityId: string,
  predicate: string,
  valueHash: string,
): Promise<MarkEntityContactVerifiedResponse> {
  return apiFetch<MarkEntityContactVerifiedResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/contacts/${encodeURIComponent(predicate)}/${encodeURIComponent(valueHash)}/verify`,
    { method: "POST" },
  );
}

/**
 * Edit-in-place a contact-fact triple: retract old value, assert new value atomically.
 *
 * `predicate` must start with "has-". `valueHash` is SHA-256[:16] of the
 * current object value (matches `ContactFact.value_hash`). Returns 200 on
 * success, 202 on owner-entity pending_approval, 404 when no active fact
 * matches (entity_id, predicate, value_hash).
 */
export function updateEntityContact(
  entityId: string,
  predicate: string,
  valueHash: string,
  request: UpdateEntityContactRequest,
): Promise<UpdateEntityContactResponse> {
  return apiFetch<UpdateEntityContactResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/contacts/${encodeURIComponent(predicate)}/${encodeURIComponent(valueHash)}`,
    { method: "PUT", body: JSON.stringify(request) },
  );
}

/**
 * Set an entity's preferred outbound channel via the `prefers-channel` fact.
 *
 * Single-valued: supersedes any prior active preference. Returns 200 on
 * success; 400 when the entity has no contact fact for `channel` (reachability
 * validation), 403 when no owner entity is registered, 404 when the entity does
 * not exist.
 */
export function setEntityPreferredChannel(
  entityId: string,
  request: SetPreferredChannelRequest,
): Promise<SetPreferredChannelResponse> {
  return apiFetch<SetPreferredChannelResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/preferred-channel`,
    { method: "PUT", body: JSON.stringify(request) },
  );
}

/**
 * Clear an entity's preferred channel by retracting the active `prefers-channel`
 * fact. Idempotent (`cleared: 0` when no preference was set).
 */
export function clearEntityPreferredChannel(
  entityId: string,
): Promise<ClearPreferredChannelResponse> {
  return apiFetch<ClearPreferredChannelResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/preferred-channel`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Relationship butler: entity-level fetch and tab endpoints
// ---------------------------------------------------------------------------

/** Fetch all contacts linked to a relationship entity. */
export function getEntityLinkedContacts(entityId: string): Promise<LinkedContactSummary[]> {
  return apiFetch<LinkedContactSummary[]>(
    `/relationship/entities/${encodeURIComponent(entityId)}/linked-contacts`,
  );
}

/** Fetch gifts tab data for a relationship entity. */
export function getEntityGifts(
  entityId: string,
  params?: { limit?: number; offset?: number },
): Promise<EntityGift[]> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/gifts?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/gifts`;
  return apiFetch<EntityGift[]>(path);
}

/** Fetch interaction facts for a relationship entity, newest first. */
export function getEntityInteractions(
  entityId: string,
  params?: { limit?: number; offset?: number },
): Promise<EntityInteraction[]> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/interactions?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/interactions`;
  return apiFetch<EntityInteraction[]>(path);
}

// ---------------------------------------------------------------------------
// Relationship butler: entity-level tab writes — the log-interaction and
// gift-idea operator verbs (bu-6t8ix.4). A third verb, draft-reach-out
// (getEntityReachOutDrafts/createEntityReachOutDraft), shipped alongside
// these and was retired in bu-2jtfw.11, replaced by the prepared-action
// mechanism surfaced on the insight digest.
//
// Each POST persists through the relationship butler's own fact-store tool, so
// a dashboard-authored record is indistinguishable from a butler-authored one.
// Both are owner-gated (403 `owner_required`) and answer 409 with an
// `existing_id` rather than writing a duplicate.
// ---------------------------------------------------------------------------

/** Record a note for a relationship entity. */
export function createEntityNote(
  entityId: string,
  request: CreateEntityNoteRequest,
): Promise<EntityNote> {
  return apiFetch<EntityNote>(
    `/relationship/entities/${encodeURIComponent(entityId)}/notes`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/** Log an interaction with a relationship entity. */
export function createEntityInteraction(
  entityId: string,
  request: CreateEntityInteractionRequest,
): Promise<EntityInteraction> {
  return apiFetch<EntityInteraction>(
    `/relationship/entities/${encodeURIComponent(entityId)}/interactions`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/** Capture a gift idea for a relationship entity. */
export function createEntityGift(
  entityId: string,
  request: CreateEntityGiftRequest,
): Promise<EntityGift> {
  return apiFetch<EntityGift>(
    `/relationship/entities/${encodeURIComponent(entityId)}/gifts`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/** Fetch loans tab data for a relationship entity. */
export function getEntityLoans(
  entityId: string,
  params?: { limit?: number; offset?: number },
): Promise<EntityLoan[]> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/loans?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/loans`;
  return apiFetch<EntityLoan[]>(path);
}

/** Fetch unified timeline data for a relationship entity. */
export function getEntityTimeline(
  entityId: string,
  params?: { limit?: number; offset?: number },
): Promise<EntityTimelineItem[]> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/timeline?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/timeline`;
  return apiFetch<EntityTimelineItem[]>(path);
}

/** Fetch the canonical merged entity activity stream with cancellable pagination. */
export function getEntityActivity(
  entityId: string,
  params?: {
    limit?: number;
    offset?: number;
    source?: EntityActivitySource;
    signal?: AbortSignal;
  },
): Promise<EntityActivityResponse> {
  const qs = new URLSearchParams();
  if (params?.source != null) qs.set("source", params.source);
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/activity?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/activity`;
  return apiFetch<EntityActivityResponse>(path, { signal: params?.signal });
}

/** Fetch the owner's active commitments with one entity, in both directions. */
export function getEntityCommitments(
  entityId: string,
  params?: { limit?: number; offset?: number },
): Promise<EntityCommitmentsResponse> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.offset != null) qs.set("offset", String(params.offset));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/commitments?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/commitments`;
  return apiFetch<EntityCommitmentsResponse>(path);
}

/** Fetch completeness-tagged interaction evidence for a rolling window. */
export function getEntityCadence(
  entityId: string,
  windowDays: number,
): Promise<EntityCadenceResponse> {
  const qs = new URLSearchParams({ window_days: String(windowDays) });
  return apiFetch<EntityCadenceResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/cadence?${qs.toString()}`,
  );
}

/** Fetch message thread summaries for a relationship entity. */
export function getEntityMessageThreads(
  entityId: string,
  params?: { limit?: number },
): Promise<MessageThreadSummary[]> {
  const qs = new URLSearchParams();
  if (params?.limit != null) qs.set("limit", String(params.limit));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/message-threads?${qs}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/message-threads`;
  return apiFetch<MessageThreadSummary[]>(path);
}

/**
 * Fetch the 90-day daily activity-count series for an entity's sparkline (bu-xzh76).
 *
 * Hits GET /api/butlers/relationship/entities/{id}/activity?bins=daily — returns
 * a dense, ascending-by-date series (one entry per day including zero-count
 * days) over ``window`` (default 90d). ``bins_only=true`` is always sent so the
 * merged stream is omitted. ``degraded=true`` means the Chronicler contribution
 * was unavailable, so zero-count bins are not a complete inactivity claim.
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function getEntityActivityBins(
  entityId: string,
  params?: { window?: string },
): Promise<ActivityBinsResponse> {
  const qs = new URLSearchParams();
  qs.set("bins", "daily");
  qs.set("bins_only", "true");
  if (params?.window != null) qs.set("window", params.window);
  return apiFetch<ActivityBinsResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/activity?${qs.toString()}`,
  );
}

/**
 * Fetch facts changed since the entity's view mark — delta-since-last-visit (bu-xzh76).
 *
 * Hits GET /api/butlers/relationship/entities/{id}/delta-facts — read-only; it
 * never moves the mark. The caller reads this on load, renders the banner, then
 * posts the view mark via {@link markEntityView} (spec: the delta is read
 * before the mark moves). ``marked_at`` is null on a first visit (no banner).
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function getEntityDeltaFacts(entityId: string): Promise<DeltaFactsResponse> {
  return apiFetch<DeltaFactsResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/delta-facts`,
  );
}

/**
 * Upsert the owner's "last viewed" mark for an entity (bu-xzh76).
 *
 * Hits POST /api/butlers/relationship/entities/{id}/view-mark — persists
 * ``now()`` into ``relationship.entity_view_marks`` (one mark per entity). The
 * frontend posts this only *after* reading {@link getEntityDeltaFacts}, so the
 * next visit's delta is computed relative to this mark.
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function markEntityView(entityId: string): Promise<ViewMarkResponse> {
  return apiFetch<ViewMarkResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/view-mark`,
    { method: "POST" },
  );
}

/**
 * Fetch the entity's date-kind facts with their next occurrence — core dates (bu-xzh76).
 *
 * Hits GET /api/butlers/relationship/entities/{id}/core-dates — server-side
 * extraction of date-kind predicates (``has-birthday``, anniversaries) with the
 * next calendar occurrence, ``days_until``, and provenance per row. Replaces the
 * former client-side string-matching on the generic facts list. Items are
 * ordered by ``days_until`` ascending (soonest first).
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function getEntityCoreDates(entityId: string): Promise<CoreDatesResponse> {
  return apiFetch<CoreDatesResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/core-dates`,
  );
}

/** Forget (hard-delete with tombstone) a relationship entity.
 *
 * Maps to DELETE /api/butlers/relationship/entities/{entity_id}.
 * Retracts all active entity_facts and tombstones the entity row.
 * Irreversible. Owner-only (returns 403 if no owner entity).
 */
export function forgetRelationshipEntity(entityId: string): Promise<void> {
  return apiFetch<void>(
    `/relationship/entities/${encodeURIComponent(entityId)}`,
    { method: "DELETE" },
  );
}

/** Pin or clear an entity's Dunbar tier. tier=null clears the pin. */
export function updateEntityDunbarTier(
  entityId: string,
  tier: number | null,
): Promise<DunbarTierOverrideResponse> {
  return apiFetch<DunbarTierOverrideResponse>(
    `/relationship/entities/${encodeURIComponent(entityId)}/dunbar-tier`,
    { method: "PATCH", body: JSON.stringify({ tier }) },
  );
}

/** Search relationship entities using rule-based ranking (deterministic Finder, bu-xfjwk).
 *
 * Hits GET /api/butlers/relationship/entities/search — server scores results by
 * prefix > contact-fact > substring > predicate match. Results are already ordered
 * by score DESC. An empty or whitespace-only query returns an empty result set.
 */
export function searchRelationshipEntities(
  q: string,
  limit?: number,
): Promise<EntityFinderSearchResponse> {
  const sp = new URLSearchParams({ q });
  if (limit != null) sp.set("limit", String(limit));
  return apiFetch<EntityFinderSearchResponse>(
    `/relationship/entities/search?${sp.toString()}`,
  );
}

/**
 * List entities from the relationship butler with optional filter chips and pagination (§9.1).
 *
 * Hits GET /api/butlers/relationship/entities.  Distinct from the memory butler's
 * entity list — this surface joins relationship.entity_facts for tier, last_seen,
 * and contact_fact_count.
 */
export function listRelationshipEntities(
  params?: RelationshipEntityListParams,
): Promise<RelationshipEntityListResponse> {
  const sp = new URLSearchParams();
  if (params?.entity_type) {
    if (params.entity_type.length === 0) {
      sp.append("entity_type", "__none__");
    } else {
      params.entity_type.forEach((type) => sp.append("entity_type", type));
    }
  }
  if (params?.state) sp.set("state", params.state);
  if (params?.has) sp.set("has", params.has);
  if (params?.ids) {
    // Always emit the param when ids is provided — an empty array must reach the
    // backend as a present-but-empty filter (→ empty result set), not absence.
    if (params.ids.length === 0) {
      sp.append("ids", "");
    } else {
      params.ids.forEach((id) => sp.append("ids", id));
    }
  }
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  const qs = sp.toString();
  return apiFetch<RelationshipEntityListResponse>(
    `/relationship/entities${qs ? `?${qs}` : ""}`,
  );
}

/**
 * Fetch the entity curation queue from the relationship butler (§9.5).
 *
 * Hits GET /api/butlers/relationship/entities/queue.  Returns three buckets in order:
 * unidentified → duplicate-candidate → stale.
 */
export function getRelationshipEntityQueue(params?: {
  limit?: number;
  offset?: number;
}): Promise<RelationshipQueueResponse> {
  const sp = new URLSearchParams();
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  const qs = sp.toString();
  return apiFetch<RelationshipQueueResponse>(
    `/relationship/entities/queue${qs ? `?${qs}` : ""}`,
  );
}

/** Promote an existing unidentified relationship entity in-place. */
export function promoteRelationshipEntity(
  request: PromoteRelationshipEntityRequest,
): Promise<RelationshipEntityDetail> {
  return apiFetch<RelationshipEntityDetail>("/relationship/entities", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/** Create a brand-new canonical entity through the relationship API (create path — no entity_id). */
export function createRelationshipEntity(
  request: CreateRelationshipEntityRequest,
): Promise<RelationshipEntityDetail> {
  return apiFetch<RelationshipEntityDetail>("/relationship/entities", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/** Archive a relationship entity, hiding it from default entity views. */
export function archiveRelationshipEntity(entityId: string): Promise<void> {
  return apiFetch<void>(
    `/relationship/entities/${encodeURIComponent(entityId)}/archive`,
    { method: "POST" },
  );
}

/** Dismiss a relationship entity from the curation queue. */
export function dismissRelationshipEntityQueueItem(
  entityId: string,
): Promise<DismissRelationshipEntityQueueResponse> {
  return apiFetch<DismissRelationshipEntityQueueResponse>(
    "/relationship/entities/queue/dismiss",
    { method: "POST", body: JSON.stringify({ entity_id: entityId }) },
  );
}

/** Merge two relationship entities, keeping the requested survivor. */
export function mergeRelationshipEntities(
  request: MergeRelationshipEntitiesRequest,
): Promise<MergeRelationshipEntitiesResponse> {
  return apiFetch<MergeRelationshipEntitiesResponse>(
    `/relationship/entities/${encodeURIComponent(request.entityA)}/merge`,
    { method: "POST", body: JSON.stringify(request) },
  );
}

/**
 * Compute the structural diff of two entities — the merge-review compare view
 * (relationship-merge-review "Compare endpoint").
 *
 * Hits POST /api/relationship/entities/compare. Returns a server-computed,
 * deterministic diff: ``a`` / ``b`` per-entity blocks, ``shared`` (identical
 * identity-store rows = the duplicate evidence), and ``divergent`` (single-
 * cardinality predicate conflicts a merge must resolve). No scoring, ranking,
 * similarity score, or generated text.
 *
 * Returns owner-only gate 403 when no owner entity is registered; 404 when
 * either entity is unknown/tombstoned; 422 when ``entity_a == entity_b``.
 */
export function compareRelationshipEntities(
  request: CompareEntitiesRequest,
): Promise<CompareEntitiesResponse> {
  return apiFetch<CompareEntitiesResponse>("/relationship/entities/compare", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/**
 * Dismiss a compared duplicate-candidate pair — writes a ``merge_reviews`` row
 * with ``outcome = 'dismissed'`` (relationship-merge-review "Dismissal").
 *
 * Hits POST /api/relationship/entities/dismiss-pair. The dismissal suppresses
 * the pair from the duplicate-candidate queue bucket until new shared evidence
 * (a ``{predicate, shared_value}`` not in the snapshot) arises. The shared
 * snapshot is computed server-side at dismissal time.
 */
export function dismissRelationshipEntityPair(
  request: DismissEntityPairRequest,
): Promise<DismissEntityPairResponse> {
  return apiFetch<DismissEntityPairResponse>("/relationship/entities/dismiss-pair", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/** Fetch relational neighbours grouped by predicate for an entity (§9.2, bu-4wn79).
 *
 * Hits GET /api/butlers/relationship/entities/{id}/neighbours — returns only
 * kind='relational' predicates (excludes has-* contact predicates).
 *
 * Pass ``rank="weight"`` (and optional ``per_predicate``) to truncate each
 * predicate group to the top-N by weight; the per-predicate overflow count is
 * returned in the response ``remainders`` map (the "+N more" affordance).
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function getEntityNeighbours(
  entityId: string,
  params?: NeighboursParams,
): Promise<NeighboursResponse> {
  const qs = new URLSearchParams();
  if (params?.rank != null) qs.set("rank", params.rank);
  if (params?.per_predicate != null) qs.set("per_predicate", String(params.per_predicate));
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/neighbours?${qs.toString()}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/neighbours`;
  return apiFetch<NeighboursResponse>(path);
}

/**
 * Fetch the owner Plex's dimension halo: non-person entities grouped by type,
 * each type's top-N by last_seen, with person edges for the connection
 * spotlight.
 *
 * Hits GET /api/butlers/relationship/plex/halo. Owner-only gate 403 when no
 * owner entity is registered.
 */
export function getPlexHalo(perType?: number): Promise<HaloResponse> {
  const path =
    perType != null ? `/relationship/plex/halo?per_type=${perType}` : "/relationship/plex/halo";
  return apiFetch<HaloResponse>(path);
}

/**
 * Fetch per-fact provenance data for an entity from relationship.entity_facts (bu-mg4dk).
 *
 * Hits GET /api/butlers/relationship/entities/{id}/facts — keyset (cursor)
 * paginated, ordered ``created_at DESC, id DESC``. Each row carries provenance
 * fields (weight, last_observed_at, object_kind, src) plus a ``store`` label and
 * ``staleness_band``.
 *
 * Filters: ``predicate`` (single predicate), ``validity`` (``active`` default /
 * ``superseded`` history), ``store`` (``identity`` default / ``all`` to append
 * labeled narrative rows). Pagination: ``limit`` + ``cursor`` (pass the prior
 * response's ``next_cursor``).
 *
 * Used by the Workbench ProvenanceGrid (§6b Amendment 7).
 * Returns owner-only gate 403 when no owner entity is registered.
 */
export function getEntityFacts(
  entityId: string,
  params?: EntityFactsParams,
): Promise<CursorPage<EntityFact>> {
  const qs = new URLSearchParams();
  if (params?.predicate != null) qs.set("predicate", params.predicate);
  if (params?.validity != null) qs.set("validity", params.validity);
  if (params?.store != null) qs.set("store", params.store);
  if (params?.limit != null) qs.set("limit", String(params.limit));
  if (params?.cursor != null) qs.set("cursor", params.cursor);
  const path = qs.size
    ? `/relationship/entities/${encodeURIComponent(entityId)}/facts?${qs.toString()}`
    : `/relationship/entities/${encodeURIComponent(entityId)}/facts`;
  return apiFetch<CursorPage<EntityFact>>(path);
}

/**
 * Fetch concentration balance-sheet for a relational predicate (§9.3, bu-0vosj).
 *
 * Hits GET /api/relationship/entities/concentration?pred=<predicate>.
 * The response always includes ``predicate_tabs`` (full list of relational
 * predicates from the registry) so the frontend can render tabs without a
 * separate request.
 *
 * Returns owner-only gate 403 when no owner entity is registered.
 * Defaults to predicate ``'knows'`` when ``pred`` is omitted.
 */
export function getEntityConcentration(pred?: string): Promise<ConcentrationResponse> {
  const qs = pred ? `?pred=${encodeURIComponent(pred)}` : "";
  return apiFetch<ConcentrationResponse>(`/relationship/entities/concentration${qs}`);
}

// ---------------------------------------------------------------------------
// Approvals
// ---------------------------------------------------------------------------

function approvalActionSearchParams(params?: ApprovalActionParams): URLSearchParams {
  const qs = new URLSearchParams();
  if (params?.tool_name) qs.set("tool_name", params.tool_name);
  if (params?.status) qs.set("status", params.status);
  if (params?.butler) qs.set("butler", params.butler);
  if (params?.goal_id) qs.set("goal_id", params.goal_id);
  if (params?.offset != null) qs.set("offset", params.offset.toString());
  if (params?.limit != null) qs.set("limit", params.limit.toString());
  return qs;
}

function approvalRuleSearchParams(params?: ApprovalRuleParams): URLSearchParams {
  const qs = new URLSearchParams();
  if (params?.tool_name) qs.set("tool_name", params.tool_name);
  if (params?.active != null) qs.set("active", params.active.toString());
  if (params?.butler) qs.set("butler", params.butler);
  if (params?.offset != null) qs.set("offset", params.offset.toString());
  if (params?.limit != null) qs.set("limit", params.limit.toString());
  return qs;
}

export function getApprovalActions(
  params?: ApprovalActionParams,
): Promise<ApprovalActionsResponse> {
  const qs = approvalActionSearchParams(params).toString();
  return apiFetch<ApprovalActionsResponse>(
    qs ? `/approvals/actions?${qs}` : "/approvals/actions",
  );
}

export function getApprovalRules(
  params?: ApprovalRuleParams,
): Promise<PaginatedResponse<ApprovalRule>> {
  const qs = approvalRuleSearchParams(params).toString();
  return apiFetch<PaginatedResponse<ApprovalRule>>(
    qs ? `/approvals/rules?${qs}` : "/approvals/rules",
  );
}

export function getApprovalGatedTools(): Promise<ApiResponse<ApprovalGatedTool[]>> {
  return apiFetch<ApiResponse<ApprovalGatedTool[]>>("/approvals/gated-tools");
}

export async function createApprovalRule(
  request: ApprovalRuleCreateRequest,
): Promise<ApiResponse<ApprovalRule>> {
  const proof = await standingRuleHeaders("create", request);
  return apiFetch<ApiResponse<ApprovalRule>>("/approvals/rules", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...proof },
    body: JSON.stringify(request),
  });
}

export function getApprovalRuleSuggestions(
  actionId: string,
): Promise<ApiResponse<RuleConstraintSuggestion>> {
  return apiFetch<ApiResponse<RuleConstraintSuggestion>>(
    `/approvals/rules/suggestions/${encodeURIComponent(actionId)}`,
  );
}

export async function createApprovalRuleFromAction(
  request: ApprovalRuleFromActionRequest,
): Promise<ApiResponse<ApprovalRule>> {
  const proof = await standingRuleHeaders("from_action", request);
  return apiFetch<ApiResponse<ApprovalRule>>("/approvals/rules/from-action", {
    method: "POST",
    headers: { "Content-Type": "application/json", ...proof },
    body: JSON.stringify(request),
  });
}

export function revokeApprovalRule(ruleId: string): Promise<ApiResponse<ApprovalRule>> {
  return apiFetch<ApiResponse<ApprovalRule>>(
    `/approvals/rules/${encodeURIComponent(ruleId)}/revoke`,
    { method: "POST" },
  );
}

export function getApprovalMetrics(): Promise<ApprovalMetricsResponse> {
  return apiFetch<ApprovalMetricsResponse>("/approvals/metrics");
}

// ---------------------------------------------------------------------------
// New Dispatch-language approvals API (§8.3)
// ---------------------------------------------------------------------------

/**
 * Fetch the flat approvals queue.
 *
 * Returns {@link ApprovalsFlatListResponse} so the whole-population
 * `meta.stalled_count` and `meta.sources_degraded` fan-out health are typed
 * and consumable. A degraded source makes the aggregate partial, so the
 * verdict must not read it as an all-clear.
 */
export function getApprovalsFlat(
  state?: "waiting" | "decided" | "stalled" | "all",
  limit?: number,
): Promise<ApprovalsFlatListResponse> {
  const qs = new URLSearchParams();
  if (state) qs.set("state", state);
  if (limit != null) qs.set("limit", String(limit));
  const s = qs.toString();
  return apiFetch<ApprovalsFlatListResponse>(s ? `/approvals?${s}` : "/approvals");
}

export function getUnroutableAttention(): Promise<ApiResponse<UnroutableAttentionItem[]>> {
  return apiFetch<ApiResponse<UnroutableAttentionItem[]>>("/approvals/unroutable");
}

export function retryUnroutableAttention(
  deadLetterId: string,
): Promise<ApiResponse<UnroutableRetryResult>> {
  return apiFetch<ApiResponse<UnroutableRetryResult>>(
    `/approvals/unroutable/${encodeURIComponent(deadLetterId)}/retry`,
    { method: "POST" },
  );
}

/**
 * `statusOnly` sends `present=false`: the server then mints no owner-delivery card, so use it
 * only for a read that never renders the card.
 */
export function getApprovalDetail(
  actionId: string,
  reviewSource?: string,
  options: { statusOnly?: boolean } = {},
): Promise<ApiResponse<ApprovalDetail>> {
  const params = new URLSearchParams();
  if (reviewSource !== undefined) params.set("review_source", reviewSource);
  if (options.statusOnly) params.set("present", "false");
  const query = params.toString();
  return apiFetch<ApiResponse<ApprovalDetail>>(
    `/approvals/${encodeURIComponent(actionId)}${query ? `?${query}` : ""}`,
  );
}

export function approveApproval(
  actionId: string,
  request: ApprovalApproveRequest,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>(
    `/approvals/${encodeURIComponent(actionId)}/approve`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request ?? {}),
    },
  );
}

/** Decide one card through its single-use token; a refusal never falls back to another route. */
export function redeemOwnerDeliveryAction(
  request: OwnerDeliveryActionRequest,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>("/owner-delivery/actions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export function retryApproval(
  actionId: string,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>(
    `/approvals/${encodeURIComponent(actionId)}/retry`,
    { method: "POST" },
  );
}

export function abandonApproval(
  actionId: string,
  request: ApprovalAbandonRequest,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>(
    `/approvals/${encodeURIComponent(actionId)}/abandon`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
  );
}

export function denyApproval(
  actionId: string,
  request?: ApprovalDenyRequest,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>(
    `/approvals/${encodeURIComponent(actionId)}/deny`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request ?? {}),
    },
  );
}

export function deferApproval(
  actionId: string,
  request: ApprovalDeferRequest,
): Promise<ApiResponse<ApprovalAction>> {
  return apiFetch<ApiResponse<ApprovalAction>>(
    `/approvals/${encodeURIComponent(actionId)}/defer`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
  );
}

export function getApprovalsPolicy(): Promise<ApiResponse<ApprovalsPolicy>> {
  return apiFetch<ApiResponse<ApprovalsPolicy>>("/approvals/policy");
}

export function updateApprovalsPolicy(
  policy: ApprovalsPolicy,
): Promise<ApiResponse<ApprovalsPolicy>> {
  return apiFetch<ApiResponse<ApprovalsPolicy>>("/approvals/policy", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(policy),
  });
}

// ---------------------------------------------------------------------------
// Standing-reply template drafts (owner-only, inactive; bu-jv1moa.10/.42)
// ---------------------------------------------------------------------------

export function listReplyTemplateDrafts(
  cursor?: string | null,
): Promise<CursorPage<StandingReplyTemplateDraft>> {
  const qs = new URLSearchParams();
  if (cursor) qs.set("cursor", cursor);
  const query = qs.toString();
  return apiFetch<CursorPage<StandingReplyTemplateDraft>>(
    query ? `/approvals/reply-templates?${query}` : "/approvals/reply-templates",
  );
}

export function createReplyTemplateDraft(
  request: StandingReplyTemplateDraftCreateRequest,
): Promise<ApiResponse<StandingReplyTemplateDraft>> {
  return apiFetch<ApiResponse<StandingReplyTemplateDraft>>("/approvals/reply-templates", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(request),
  });
}

export function editReplyTemplateDraft(
  draftId: string,
  request: StandingReplyTemplateDraftEditRequest,
): Promise<ApiResponse<StandingReplyTemplateDraft>> {
  return apiFetch<ApiResponse<StandingReplyTemplateDraft>>(
    `/approvals/reply-templates/${encodeURIComponent(draftId)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
  );
}

export function revokeReplyTemplateDraft(
  draftId: string,
  expectedRevision: number,
): Promise<ApiResponse<StandingReplyTemplateDraft>> {
  return apiFetch<ApiResponse<StandingReplyTemplateDraft>>(
    `/approvals/reply-templates/${encodeURIComponent(draftId)}/revoke`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expected_revision: expectedRevision }),
    },
  );
}

export function previewReplyTemplateDraft(
  draftId: string,
  request: StandingReplyTemplatePreviewRequest,
): Promise<ApiResponse<StandingReplyTemplatePreview>> {
  return apiFetch<ApiResponse<StandingReplyTemplatePreview>>(
    `/approvals/reply-templates/${encodeURIComponent(draftId)}/preview`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(request),
    },
  );
}

/**
 * Fetch decided approvals history.
 *
 * Returns {@link ApprovalsListResponse} so `meta.sources_degraded` — the
 * backend's degraded-envelope flag naming any butler pool dropped from the
 * fan-out — is typed and feeds the verdict opener's all-clear qualifier
 * (bu-jad4j.4).
 */
export function getApprovalsHistory(
  since?: string,
  limit?: number,
): Promise<ApprovalsListResponse> {
  const qs = new URLSearchParams();
  if (since) qs.set("since", since);
  if (limit != null) qs.set("limit", String(limit));
  const s = qs.toString();
  return apiFetch<ApprovalsListResponse>(s ? `/approvals/history?${s}` : "/approvals/history");
}

function autonomySuggestionSearchParams(params?: AutonomySuggestionParams): URLSearchParams {
  const qs = new URLSearchParams();
  if (params?.status) qs.set("status", params.status);
  if (params?.suggestion_type) qs.set("suggestion_type", params.suggestion_type);
  if (params?.limit !== undefined) qs.set("limit", String(params.limit));
  if (params?.offset !== undefined) qs.set("offset", String(params.offset));
  return qs;
}

export function getAutonomySuggestions(
  params?: AutonomySuggestionParams,
): Promise<PaginatedResponse<AutonomySuggestion>> {
  const qs = autonomySuggestionSearchParams(params).toString();
  return apiFetch<PaginatedResponse<AutonomySuggestion>>(
    qs ? `/approvals/suggestions?${qs}` : "/approvals/suggestions",
  );
}

export async function confirmAutonomySuggestion(
  suggestionId: string,
): Promise<ApiResponse<AutonomySuggestion>> {
  const proof = await standingRuleHeaders("promotion", { suggestion_id: suggestionId });
  return apiFetch<ApiResponse<AutonomySuggestion>>(
    `/approvals/suggestions/${encodeURIComponent(suggestionId)}/confirm`,
    { method: "POST", headers: proof },
  );
}

export function dismissAutonomySuggestion(
  suggestionId: string,
  request?: AutonomySuggestionDismissRequest,
): Promise<ApiResponse<AutonomySuggestion>> {
  return apiFetch<ApiResponse<AutonomySuggestion>>(
    `/approvals/suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
    {
      method: "POST",
      body: JSON.stringify(request ?? {}),
    },
  );
}

// ---------------------------------------------------------------------------
// Rule-promotion approvals surface (bu-o62bc, bead 4)
// ---------------------------------------------------------------------------

export function getRulePromotionSuggestions(): Promise<RulePromotionSurfaceResponse> {
  return apiFetch<RulePromotionSurfaceResponse>("/switchboard/rule-promotion-suggestions");
}

/** Aggregate rule-promotion metrics for the approvals dashboard tile (bead 6). */
export function getRulePromotionStats(): Promise<RulePromotionStatsResponse> {
  return apiFetch<RulePromotionStatsResponse>("/switchboard/rule-promotion-stats");
}

export function confirmRulePromotionSuggestion(
  suggestionId: string,
): Promise<ApiResponse<IngestionRule>> {
  return apiFetch<ApiResponse<IngestionRule>>(
    `/switchboard/rule-promotion-suggestions/${encodeURIComponent(suggestionId)}/confirm`,
    { method: "POST" },
  );
}

export function dismissRulePromotionSuggestion(
  suggestionId: string,
  request?: RulePromotionDismissRequest,
): Promise<ApiResponse<{ id: string; status: string }>> {
  return apiFetch<ApiResponse<{ id: string; status: string }>>(
    `/switchboard/rule-promotion-suggestions/${encodeURIComponent(suggestionId)}/dismiss`,
    { method: "POST", body: JSON.stringify(request ?? {}) },
  );
}

export function setRulePromotionRuleEnabled(
  suggestionId: string,
  enabled: boolean,
): Promise<ApiResponse<{ rule_id: string; enabled: boolean }>> {
  return apiFetch<ApiResponse<{ rule_id: string; enabled: boolean }>>(
    `/switchboard/rule-promotion-suggestions/${encodeURIComponent(suggestionId)}/rule-enabled`,
    { method: "POST", body: JSON.stringify({ enabled }) },
  );
}

// ---------------------------------------------------------------------------
// OAuth / Secrets management API functions
// ---------------------------------------------------------------------------

import type {
  DisconnectAccountResponse,
  GoogleAccount,
  GoogleAccountStatus,
  GoogleCredentialStatusResponse,
  SetPrimaryAccountResponse,
  UpsertAppCredentialsRequest,
  UpsertAppCredentialsResponse,
} from "./types.ts";

/** Fetch the masked credential status (presence only, no secret values). */
export function getGoogleCredentialStatus(): Promise<GoogleCredentialStatusResponse> {
  return apiFetch<GoogleCredentialStatusResponse>("/oauth/google/credentials");
}

/** Store Google app credentials (client_id + client_secret). */
export function upsertGoogleCredentials(
  request: UpsertAppCredentialsRequest,
): Promise<UpsertAppCredentialsResponse> {
  return apiFetch<UpsertAppCredentialsResponse>("/oauth/google/credentials", {
    method: "PUT",
    body: JSON.stringify(request),
  });
}

/** Build the URL to start an OAuth flow for a new or existing Google account.
 *
 * ``scopeSet`` selects one or more named scope sets registered in
 * ``GOOGLE_SCOPE_SETS`` on the backend (e.g. ``"health"`` or
 * ``"calendar,drive"``). Omitting ``scopeSet`` reproduces the pre-existing
 * default scope composition — callers that only needed Calendar/Drive/
 * Gmail continue to work without modification.
 *
 * ``pageOfOrigin`` is threaded through the OAuth state token so the callback
 * can redirect back to the originating page. Supported values:
 *   - ``"secrets"``     → /secrets?focus=u:google&toast=connected
 *   - ``"ingestion"``   → /ingestion/connectors (handled by ingestion spec)
 *   - omitted / null    → defaults to /secrets (backend default)
 *
 * ``connectorDetailPath`` enables deep-link redirect back to a specific
 * connector after reauth. Format: ``"<connector_type>/<endpoint_identity>"``.
 * When set, the callback redirects to /ingestion/connectors/<path> instead of
 * the connectors roster. The backend validates the format and silently ignores
 * invalid values (safe fallback). Takes priority over ``pageOfOrigin``.
 *
 * ``selectAccount`` requests Google's account chooser. Use it for "connect
 * another account" flows where the active browser Google session may already
 * be authorized.
 */
export function getGoogleOAuthStartUrl(opts?: {
  accountHint?: string;
  forceConsent?: boolean;
  selectAccount?: boolean;
  scopeSet?: string;
  pageOfOrigin?: "secrets" | "ingestion";
  connectorDetailPath?: string;
}): string {
  const params = new URLSearchParams();
  if (opts?.accountHint) params.set("account_hint", opts.accountHint);
  if (opts?.forceConsent) params.set("force_consent", "true");
  if (opts?.selectAccount) params.set("select_account", "true");
  if (opts?.scopeSet) params.set("scope_set", opts.scopeSet);
  if (opts?.pageOfOrigin) params.set("page_of_origin", opts.pageOfOrigin);
  if (opts?.connectorDetailPath) params.set("connector_detail_path", opts.connectorDetailPath);
  const qs = params.toString();
  return `${API_BASE_URL}/oauth/google/start${qs ? `?${qs}` : ""}`;
}

/** Build the URL to start an OAuth flow for any registered provider.
 *
 * Uses the generalised ``/{provider}/start`` endpoint.  All options are
 * optional and forwarded as query parameters.
 *
 * ``connectorDetailPath`` enables deep-link redirect back to a specific
 * connector after reauth. Format: ``"<connector_type>/<endpoint_identity>"``.
 * When set, the callback redirects to /ingestion/connectors/<path>.
 * Takes priority over ``pageOfOrigin``.
 */
export function getProviderOAuthStartUrl(
  provider: string,
  opts?: {
    accountHint?: string;
    forceConsent?: boolean;
    scopeSet?: string;
    pageOfOrigin?: "secrets" | "ingestion";
    connectorDetailPath?: string;
  },
): string {
  const params = new URLSearchParams();
  if (opts?.accountHint) params.set("account_hint", opts.accountHint);
  if (opts?.forceConsent) params.set("force_consent", "true");
  if (opts?.scopeSet) params.set("scope_set", opts.scopeSet);
  if (opts?.pageOfOrigin) params.set("page_of_origin", opts.pageOfOrigin);
  if (opts?.connectorDetailPath) params.set("connector_detail_path", opts.connectorDetailPath);
  const qs = params.toString();
  return `${API_BASE_URL}/oauth/${encodeURIComponent(provider)}/start${qs ? `?${qs}` : ""}`;
}

/** Fetch all connected Google accounts. */
export function getGoogleAccounts(): Promise<GoogleAccount[]> {
  return apiFetch<GoogleAccount[]>("/oauth/google/accounts");
}

/** Set a Google account as the primary account. */
export function setPrimaryAccount(accountId: string): Promise<SetPrimaryAccountResponse> {
  return apiFetch<SetPrimaryAccountResponse>(`/oauth/google/accounts/${accountId}/primary`, {
    method: "PUT",
  });
}

/** Disconnect (or hard-delete) a Google account. */
export function disconnectAccount(
  accountId: string,
  hardDelete?: boolean,
): Promise<DisconnectAccountResponse> {
  const url = hardDelete
    ? `/oauth/google/accounts/${accountId}?hard_delete=true`
    : `/oauth/google/accounts/${accountId}`;
  return apiFetch<DisconnectAccountResponse>(url, { method: "DELETE" });
}

/** Fetch per-account credential status. */
export function getAccountStatus(accountId: string): Promise<GoogleAccountStatus> {
  return apiFetch<GoogleAccountStatus>(`/oauth/google/accounts/${accountId}/status`);
}

// ---------------------------------------------------------------------------
// Google Health connector API functions
// ---------------------------------------------------------------------------

import type {
  GoogleHealthDisconnectResponse,
  GoogleHealthStatusResponse,
} from "./types.ts";

/**
 * Google may report the broader non-`.readonly` variant of a googlehealth
 * scope when the account already holds it, so granted-scope checks must match
 * by FAMILY rather than exact URL (mirrors
 * `butlers.google_account_registry.google_health_scope_family`).
 */
const GOOGLE_HEALTH_SCOPE_PREFIX = "https://www.googleapis.com/auth/googlehealth.";

export const GOOGLE_HEALTH_SCOPE_FAMILIES = [
  "sleep",
  "activity_and_fitness",
  "health_metrics_and_measurements",
] as const;

/** Return the Google Health family for a `googlehealth.*` scope URL, else null. */
export function googleHealthScopeFamily(scope: string): string | null {
  if (!scope.startsWith(GOOGLE_HEALTH_SCOPE_PREFIX)) return null;
  const family = scope.slice(GOOGLE_HEALTH_SCOPE_PREFIX.length).replace(/\.readonly$/, "");
  return (GOOGLE_HEALTH_SCOPE_FAMILIES as readonly string[]).includes(family) ? family : null;
}

/** Distinct Google Health families covered by `scopes` (readonly or broader variant). */
export function grantedGoogleHealthFamilies(scopes: readonly string[]): Set<string> {
  const families = new Set<string>();
  for (const scope of scopes) {
    const family = googleHealthScopeFamily(scope);
    if (family !== null) families.add(family);
  }
  return families;
}

/** Fetch the Google Health connector status (state, scopes, counts, flags). */
export function getGoogleHealthStatus(): Promise<GoogleHealthStatusResponse> {
  return apiFetch<GoogleHealthStatusResponse>("/connectors/google-health/status");
}

/**
 * Scope-selectively disconnect Google Health — preserves Calendar/Drive.
 *
 * When ``accountEmail`` is provided the operation targets that specific account
 * (which may be non-primary).  When omitted the primary account is targeted.
 */
export function disconnectGoogleHealth(opts?: {
  accountEmail?: string;
}): Promise<GoogleHealthDisconnectResponse> {
  const params = new URLSearchParams();
  if (opts?.accountEmail != null) params.set("account_email", opts.accountEmail);
  const qs = params.toString();
  return apiFetch<GoogleHealthDisconnectResponse>(
    `/connectors/google-health/disconnect${qs ? `?${qs}` : ""}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// CLI auth (device-code flow) API functions
// ---------------------------------------------------------------------------

import type {
  CLIAuthApiKeyResponse,
  CLIAuthProvider,
  CLIAuthSessionResponse,
  CLIAuthStartResponse,
  CLIAuthTestResponse,
} from "./types.ts";

/** List available CLI auth providers and their current auth status. */
export function listCLIAuthProviders(): Promise<CLIAuthProvider[]> {
  return apiFetch<CLIAuthProvider[]>("/cli-auth/providers");
}

/** Start a device-code auth flow for a CLI provider. */
export function startCLIAuth(provider: string): Promise<CLIAuthStartResponse> {
  return apiFetch<CLIAuthStartResponse>(`/cli-auth/${provider}/start`, {
    method: "POST",
  });
}

/** Poll the status of an in-flight CLI auth session. */
export function getCLIAuthSession(sessionId: string): Promise<CLIAuthSessionResponse> {
  return apiFetch<CLIAuthSessionResponse>(`/cli-auth/sessions/${sessionId}`);
}

/** Cancel a running CLI auth session. */
export function cancelCLIAuthSession(sessionId: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(`/cli-auth/sessions/${sessionId}`, {
    method: "DELETE",
  });
}

/** Save an API key for an api_key-mode CLI auth provider. */
export function saveCLIAuthApiKey(
  provider: string,
  apiKey: string,
): Promise<CLIAuthApiKeyResponse> {
  return apiFetch<CLIAuthApiKeyResponse>(`/cli-auth/${provider}/api-key`, {
    method: "PUT",
    body: JSON.stringify({ api_key: apiKey }),
  });
}

/** Delete a stored API key for an api_key-mode CLI auth provider. */
export function deleteCLIAuthApiKey(provider: string): Promise<{ status: string }> {
  return apiFetch<{ status: string }>(`/cli-auth/${provider}/api-key`, {
    method: "DELETE",
  });
}

/** Test a stored API key by running the provider's test command.
 *
 * The backend runs the provider's real test subprocess (an LLM prompt for
 * api_key providers, a live auth probe for device_code providers) with a 30s
 * budget — the default 15s apiFetch timeout would abort legitimate runs.
 */
export function testCLIAuthApiKey(provider: string): Promise<CLIAuthTestResponse> {
  return apiFetch<CLIAuthTestResponse>(`/cli-auth/${provider}/test`, {
    method: "POST",
    timeoutMs: 45_000,
  });
}

// ---------------------------------------------------------------------------
// Generic secrets CRUD API functions
// ---------------------------------------------------------------------------


// ---------------------------------------------------------------------------
// Backfill job API
// ---------------------------------------------------------------------------

import type {
  ConnectorProfile,
} from "./types.ts";

/** Fetch available connector profiles (independent of connector_registry).
 *
 * Returns the catalog of connector types the framework can deploy.
 * Safe to cache for at least 60s (per spec §3.5).
 */
export function listAvailableConnectors(): Promise<{ data: ConnectorProfile[] }> {
  return apiFetch<{ data: ConnectorProfile[] }>("/ingestion/connectors/available");
}

// ---------------------------------------------------------------------------
// Education
// ---------------------------------------------------------------------------

import type {
  AnalyticsSnapshot,
  AnalyticsTrendResponse,
  CrossTopicAnalytics,
  CurriculumRequestBody,
  CurriculumRequestResponse,
  CurriculumRequestStatusResponse,
  EducationSourceMaterial,
  MasterySummary,
  MindMap,
  MindMapListParams,
  MindMapNode,
  PendingReviewNode,
  QuizResponse,
  QuizResponseParams,
} from "./types.ts";

/** List mind maps with optional status filter and pagination. */
export function getEducationMindMaps(
  params?: MindMapListParams,
): Promise<PaginatedResponse<MindMap>> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set("status", params.status);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<MindMap>>(
    qs ? `/education/mind-maps?${qs}` : "/education/mind-maps",
  );
}

/** Get a single mind map with full node and edge DAG. */
export function getEducationMindMap(mindMapId: string): Promise<MindMap> {
  return apiFetch<MindMap>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}`,
  );
}

/**
 * Resolve specific registered sources by ID.
 *
 * The node detail panel calls this with the `source_id`s named by one node's
 * `metadata.source_refs`, never the whole registry: a hit yields the source's
 * title, a miss means the source was removed and the reference must be shown
 * as unregistered rather than cited. An empty `sourceIds` array resolves to
 * `[]` without a request — there is nothing to look up.
 */
export function getEducationSources(
  sourceIds: string[],
): Promise<EducationSourceMaterial[]> {
  if (sourceIds.length === 0) return Promise.resolve([]);
  const sp = new URLSearchParams();
  sp.set("source_ids", sourceIds.join(","));
  return apiFetch<EducationSourceMaterial[]>(`/education/sources?${sp.toString()}`);
}

/** Get frontier nodes for a mind map. */
export function getEducationMindMapFrontier(
  mindMapId: string,
): Promise<MindMapNode[]> {
  return apiFetch<MindMapNode[]>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}/frontier`,
  );
}

/** Get analytics snapshot (with optional trend) for a mind map. */
export function getEducationMindMapAnalytics(
  mindMapId: string,
  trendDays?: number,
): Promise<AnalyticsSnapshot> {
  const sp = new URLSearchParams();
  if (trendDays != null) sp.set("trend_days", String(trendDays));
  const qs = sp.toString();
  return apiFetch<AnalyticsSnapshot>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}/analytics${qs ? `?${qs}` : ""}`,
  );
}

/** Get nodes pending (and optionally upcoming) spaced-repetition review.
 *
 * Pass horizonDays to include reviews due within that many days from now,
 * enabling the timeline grouping UI (Overdue / Today / This Week / Later).
 * Omit to receive only overdue nodes (next_review_at <= now).
 */
export function getEducationPendingReviews(
  mindMapId: string,
  horizonDays?: number,
): Promise<PendingReviewNode[]> {
  const url =
    horizonDays !== undefined
      ? `/education/mind-maps/${encodeURIComponent(mindMapId)}/pending-reviews?horizon_days=${horizonDays}`
      : `/education/mind-maps/${encodeURIComponent(mindMapId)}/pending-reviews`;
  return apiFetch<PendingReviewNode[]>(url);
}

/** Get aggregate mastery summary for a mind map. */
export function getEducationMasterySummary(
  mindMapId: string,
): Promise<MasterySummary> {
  return apiFetch<MasterySummary>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}/mastery-summary`,
  );
}

/** List quiz responses with optional filters. */
export function getEducationQuizResponses(
  params?: QuizResponseParams,
): Promise<PaginatedResponse<QuizResponse>> {
  const sp = new URLSearchParams();
  if (params?.mind_map_id) sp.set("mind_map_id", params.mind_map_id);
  if (params?.node_id) sp.set("node_id", params.node_id);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<QuizResponse>>(
    qs ? `/education/quiz-responses?${qs}` : "/education/quiz-responses",
  );
}

/** Get cross-topic comparative analytics. */
export function getEducationCrossTopicAnalytics(): Promise<CrossTopicAnalytics> {
  return apiFetch<CrossTopicAnalytics>("/education/analytics/cross-topic");
}

/** Update a mind map's status. */
export function updateEducationMindMapStatus(
  mindMapId: string,
  status: string,
): Promise<MindMap> {
  return apiFetch<MindMap>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}/status`,
    { method: "PUT", body: JSON.stringify({ status }) },
  );
}

/** Submit a curriculum request for the butler to process.
 *
 * Resolves on 202 with the request's durable receipt ID. Acceptance only — read
 * the receipt via `getEducationCurriculumRequest` for the outcome.
 */
export function requestEducationCurriculum(
  body: CurriculumRequestBody,
): Promise<CurriculumRequestResponse> {
  return apiFetch<CurriculumRequestResponse>("/education/curriculum-requests", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** Read one curriculum request receipt by its immutable request ID. */
export function getEducationCurriculumRequest(
  requestId: string,
): Promise<CurriculumRequestStatusResponse> {
  return apiFetch<CurriculumRequestStatusResponse>(
    `/education/curriculum-requests/${encodeURIComponent(requestId)}`,
  );
}

/** Read the most recent curriculum request receipt, if any. */
export function getEducationLatestCurriculumRequest(): Promise<CurriculumRequestStatusResponse> {
  return apiFetch<CurriculumRequestStatusResponse>(
    "/education/curriculum-requests/latest",
  );
}

/** Get analytics trend time-series for a mind map (dedicated /analytics/trend endpoint).
 *
 * Wraps GET /api/education/mind-maps/{id}/analytics/trend?days={days}.
 * Snapshots are ordered oldest-first within the requested day window.
 */
export function getEducationMindMapAnalyticsTrend(
  mindMapId: string,
  days: number = 7,
): Promise<AnalyticsTrendResponse> {
  return apiFetch<AnalyticsTrendResponse>(
    `/education/mind-maps/${encodeURIComponent(mindMapId)}/analytics/trend?days=${days}`,
  );
}

// ---------------------------------------------------------------------------
// Ingestion connectors API (docs/connectors/statistics.md §6)
// ---------------------------------------------------------------------------

import type {
  ConnectorArchiveResult,
  ConnectorAuthBlock,
  ConnectorCheckpoint,
  ConnectorCounters,
  ConnectorDaySummary,
  ConnectorDetail,
  ConnectorEventsResponse,
  ConnectorFanoutResponse,
  ConnectorFanoutRow,
  ConnectorIncidentsResponse,
  ConnectorRoutingRulesResponse,
  ConnectorScopeEntry,
  ConnectorStats,
  ConnectorStatsBucket,
  ConnectorStatsSummary,
  ConnectorSummariesResponse,
  ConnectorSummary,
  IngestionPeriod,
  ListeningState,
  PipelineStats,
} from "./types.ts";

// Re-export the types so they are accessible from this module too.
export type {
  ConnectorArchiveResult,
  ConnectorAuthBlock,
  ConnectorCheckpoint,
  ConnectorCounters,
  ConnectorDaySummary,
  ConnectorDetail,
  ConnectorScopeEntry,
  ConnectorEventsResponse,
  ConnectorFanoutResponse,
  ConnectorFanoutRow,
  ConnectorIncidentsResponse,
  ConnectorRoutingRulesResponse,
  ConnectorStats,
  ConnectorStatsBucket,
  ConnectorStatsSummary,
  ConnectorSummariesResponse,
  ConnectorSummary,
  IngestionPeriod,
  ListeningState,
  PipelineStats,
};

// ---------------------------------------------------------------------------
// Internal helpers — backend response shapes
// ---------------------------------------------------------------------------

/** Flat connector detail payload returned by the canonical detail routes. */
export interface _ConnectorDetailPayload {
  connector_type: string;
  endpoint_identity: string;
  instance_id: string | null;
  version: string | null;
  state: string;
  error_message: string | null;
  uptime_s: number | null;
  last_heartbeat_at: string | null;
  first_seen_at: string;
  registered_via: string;
  counter_messages_ingested: number;
  counter_messages_failed: number;
  counter_source_api_calls: number;
  counter_checkpoint_saves: number;
  counter_dedupe_accepted: number;
  today_messages_ingested: number;
  today_messages_failed: number;
  checkpoint_cursor: string | null;
  checkpoint_updated_at: string | null;
  settings: Record<string, unknown> | null;
  /** OAuth scope surface — connector-oauth-scope-surface capability. */
  auth?: ConnectorAuthBlock | null;
  /** OAuth scopes — connector-oauth-scope-surface capability. */
  scopes?: ConnectorScopeEntry[] | null;
  /** Present only on endpoints that compute hourly timeseries (e.g. /api/ingestion/connectors/summaries). */
  hourly_events?: number[];
}

/** Raw timeseries row returned by the canonical connector stats route. */
export interface _BackendStatsRow {
  connector_type: string;
  endpoint_identity: string;
  /** ISO string for hourly rollup (period=24h). */
  hour?: string;
  /** ISO date string for daily rollup (period=7d|30d). */
  day?: string;
  messages_ingested: number;
  messages_failed: number;
  /** Skip-routed volume for this bucket (bu-c48im), from connectors.filtered_events. */
  messages_filtered: number;
  /** Heartbeat-derived listening state (bu-s11n0s.5); absent on older responses. */
  listening?: ListeningState;
  uptime_pct?: number | null;
}

/**
 * Derive liveness string from last heartbeat timestamp.
 *
 * Mirrors butlers.core.liveness.derive_liveness (Python) exactly so
 * the same connector never disagrees between its detail card and any other
 * reader (bu-27dxl.6.6) -- this was previously a 30-minute
 * stale cutoff, a full 15 minutes later than the backend's, which could
 * show "stale" here for a connector every other surface already reports
 * "offline":
 * - online: heartbeat within the last 5 minutes
 * - stale: heartbeat between 5 and 15 minutes ago
 * - offline: no heartbeat, more than 15 minutes ago, or a heartbeat more
 *   than 5 minutes in the future (clock skew is never treated as online)
 */
function _deriveLiveness(lastHeartbeatAt: string | null): string {
  if (!lastHeartbeatAt) return "offline";
  const ageMs = Date.now() - new Date(lastHeartbeatAt).getTime();
  const ageMins = ageMs / 60_000;
  if (ageMins < -5) return "offline";
  if (ageMins <= 5) return "online";
  if (ageMins <= 15) return "stale";
  return "offline";
}

/** Map a canonical flat detail payload to the frontend ConnectorSummary shape. */
function _toConnectorSummary(entry: _ConnectorDetailPayload): ConnectorSummary {
  return {
    connector_type: entry.connector_type,
    endpoint_identity: entry.endpoint_identity,
    liveness: _deriveLiveness(entry.last_heartbeat_at),
    state: entry.state,
    error_message: entry.error_message,
    version: entry.version,
    uptime_s: entry.uptime_s,
    last_heartbeat_at: entry.last_heartbeat_at,
    first_seen_at: entry.first_seen_at,
    today: {
      messages_ingested: entry.today_messages_ingested,
      messages_failed: entry.today_messages_failed,
      uptime_pct: null,
    },
    // Absent counts are unreported (bu-s11n0s.5.1), never 24 fabricated zeros.
    hourly_events: entry.hourly_events ?? [],
  };
}

/** Map a canonical flat detail payload to the frontend ConnectorDetail shape. */
function _toConnectorDetail(entry: _ConnectorDetailPayload): ConnectorDetail {
  return {
    ..._toConnectorSummary(entry),
    instance_id: entry.instance_id,
    registered_via: entry.registered_via,
    checkpoint:
      entry.checkpoint_cursor != null || entry.checkpoint_updated_at != null
        ? {
            cursor: entry.checkpoint_cursor,
            updated_at: entry.checkpoint_updated_at,
          }
        : null,
    counters: {
      messages_ingested: entry.counter_messages_ingested,
      messages_failed: entry.counter_messages_failed,
      source_api_calls: entry.counter_source_api_calls,
      checkpoint_saves: entry.counter_checkpoint_saves,
      dedupe_accepted: entry.counter_dedupe_accepted,
    },
    settings: entry.settings,
    auth: entry.auth ?? null,
    scopes: entry.scopes ?? null,
  };
}

/**
 * Map a flat list of hourly/daily stats rows into the ConnectorStats shape
 * expected by the connector detail page's period-summary card.
 */
function _toConnectorStats(
  rows: _BackendStatsRow[],
  connectorType: string,
  endpointIdentity: string,
  period: IngestionPeriod,
  hourlyEventsAvailable: boolean,
  listeningAvailable: boolean,
): ConnectorStats {
  const timeseries: ConnectorStatsBucket[] = rows.map((r) => ({
    bucket: (r.hour ?? r.day ?? ""),
    messages_ingested: r.messages_ingested,
    messages_failed: r.messages_failed,
    // ?? 0 guards older cached backend rows that predate the filtered series.
    messages_filtered: r.messages_filtered ?? 0,
    // Absent (older backend) is "cannot say", never "listening".
    listening: r.listening ?? "unknown",
  }));

  const totalIngested = timeseries.reduce((s, r) => s + r.messages_ingested, 0);
  const totalFailed = timeseries.reduce((s, r) => s + r.messages_failed, 0);
  const totalProcessed = totalIngested + totalFailed;
  const errorRatePct = totalProcessed > 0 ? (totalFailed / totalProcessed) * 100 : 0;
  // Approximate avg per hour: for 24h use hourly rows directly; for 7d/30d divide total by hours
  const periodHours = period === "24h" ? 24 : period === "7d" ? 168 : 720;
  const avgPerHour = periodHours > 0 ? totalIngested / periodHours : 0;

  const summary: ConnectorStatsSummary = {
    messages_ingested: totalIngested,
    messages_failed: totalFailed,
    error_rate_pct: errorRatePct,
    uptime_pct: null,
    avg_messages_per_hour: avgPerHour,
  };

  return {
    connector_type: connectorType,
    endpoint_identity: endpointIdentity,
    period,
    summary,
    timeseries,
    hourly_events_available: hourlyEventsAvailable,
    listening_available: listeningAvailable,
  };
}

// ---------------------------------------------------------------------------
// Public API functions
// ---------------------------------------------------------------------------

/** Get full detail for a single connector. */
export async function getConnectorDetail(
  connectorType: string,
  endpointIdentity: string,
): Promise<ApiResponse<ConnectorDetail>> {
  const resp = await apiFetch<ApiResponse<_ConnectorDetailPayload>>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}`,
  );
  return {
    ...resp,
    data: _toConnectorDetail(resp.data),
  };
}

/** Get time-series statistics for a single connector. */
export async function getConnectorStats(
  connectorType: string,
  endpointIdentity: string,
  period: IngestionPeriod = "24h",
): Promise<ApiResponse<ConnectorStats>> {
  const resp = await apiFetch<ApiResponse<_BackendStatsRow[]>>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/stats?period=${period}`,
  );
  // meta.hourly_events_available is false only on a genuine backend DB-query
  // failure (bu-c48im). Absent (older cached response) must NOT read as false.
  const hourlyEventsAvailable = resp.meta?.hourly_events_available !== false;
  const listeningAvailable = resp.meta?.listening_available !== false;
  return {
    ...resp,
    data: _toConnectorStats(
      resp.data ?? [],
      connectorType,
      endpointIdentity,
      period,
      hourlyEventsAvailable,
      listeningAvailable,
    ),
  };
}

/**
 * GET /api/ingestion/connectors/summaries
 * Returns the connector list. Every field is DB-sourced — no Prometheus
 * dependency, so no `aggregates_available` flag on this response.
 */
export async function getConnectorSummaries(): Promise<
  ApiResponse<ConnectorSummariesResponse>
> {
  const resp = await apiFetch<ApiResponse<ConnectorSummariesResponse>>(
    `/ingestion/connectors/summaries`,
  );
  return resp;
}

/**
 * GET /api/ingestion/pipeline?window=24h
 * Returns pipeline funnel and independently available scrub estimates (60s TTL cache).
 * Always returns 200; aggregates_available=false when Prometheus is unreachable.
 */
export async function getPipelineStats(
  window: "1h" | "24h" | "7d" = "24h",
): Promise<PipelineStats> {
  return apiFetch<PipelineStats>(`/ingestion/pipeline?window=${window}`);
}

/**
 * GET /api/switchboard/ingestion/fanout?period=7d
 *
 * The route stays under Switchboard because it aggregates cross-butler
 * delivery. Its explicit availability flag distinguishes a measured empty
 * route set from an unreadable Prometheus source.
 */
export async function getConnectorFanout(
  period: IngestionPeriod = "7d",
): Promise<ConnectorFanoutResponse> {
  return apiFetch<ConnectorFanoutResponse>(
    `/switchboard/ingestion/fanout?period=${period}`,
  );
}

/**
 * POST /api/ingestion/events/retry/bulk
 * Bulk-retry/replay up to 100 events from both ingestion and filtered tables.
 * Each event is attempted independently — partial failures do not abort the batch.
 */
export async function bulkRetryEvents(
  eventIds: string[],
): Promise<BulkRetryEventsResponse> {
  return apiFetch<BulkRetryEventsResponse>(`/ingestion/events/retry/bulk`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ event_ids: eventIds }),
  });
}

/**
 * GET /api/ingestion/connectors/{type}/{identity}/events?limit=N
 * Returns recent events for a single connector. Default limit=20, max=100.
 * [bu-5ywn2]
 */
export async function getConnectorEvents(
  connectorType: string,
  endpointIdentity: string,
  limit = 20,
): Promise<ConnectorEventsResponse> {
  return apiFetch<ConnectorEventsResponse>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/events?limit=${limit}`,
  );
}

/**
 * GET /api/ingestion/connectors/{type}/{identity}/incidents?limit=N
 * Returns incident events (failures, errors) for a single connector. Default limit=10, max=50.
 * [bu-5ywn2]
 */
export async function getConnectorIncidents(
  connectorType: string,
  endpointIdentity: string,
  limit = 10,
): Promise<ConnectorIncidentsResponse> {
  return apiFetch<ConnectorIncidentsResponse>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/incidents?limit=${limit}`,
  );
}

/**
 * GET /api/ingestion/connectors/{type}/{identity}/routing-rules
 * Returns ingestion rules scoped to this connector (scope='connector:type:identity').
 * [bu-5ywn2]
 */
export async function getConnectorRoutingRules(
  connectorType: string,
  endpointIdentity: string,
): Promise<ConnectorRoutingRulesResponse> {
  return apiFetch<ConnectorRoutingRulesResponse>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/routing-rules`,
  );
}

/** Update connector settings (shallow merge). */
export async function updateConnectorSettings(
  connectorType: string,
  endpointIdentity: string,
  settings: Record<string, unknown>,
): Promise<ApiResponse<ConnectorDetail>> {
  const resp = await apiFetch<ApiResponse<_ConnectorDetailPayload>>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/settings`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ settings }),
    },
  );
  return {
    ...resp,
    data: _toConnectorDetail(resp.data),
  };
}

/**
 * POST /api/ingestion/connectors/{type}/{identity}/archive
 *
 * Soft-archive a superseded connector identity (audit-only, no Approvals gate).
 * Reuses the existing archive mechanism (bu-33dm2) — the archive review queue
 * (bu-u19yv) calls this for its one-click archive action. Idempotent.
 */
export async function archiveConnector(
  connectorType: string,
  endpointIdentity: string,
): Promise<ApiResponse<ConnectorArchiveResult>> {
  return apiFetch<ApiResponse<ConnectorArchiveResult>>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/archive`,
    { method: "POST" },
  );
}

/**
 * POST /api/ingestion/connectors/{type}/{identity}/unarchive
 *
 * Restore an archived connector identity back to the active roster
 * (audit-only, bu-33dm2). The backend has carried this endpoint since the
 * archive mechanism shipped; the dashboard never wired a UI path back to it
 * until bu-ep4ks.11 (the archive review queue's one-click archive had no
 * undo affordance). Idempotent.
 */
export async function unarchiveConnector(
  connectorType: string,
  endpointIdentity: string,
): Promise<ApiResponse<ConnectorArchiveResult>> {
  return apiFetch<ApiResponse<ConnectorArchiveResult>>(
    `/ingestion/connectors/${encodeURIComponent(connectorType)}/${encodeURIComponent(endpointIdentity)}/unarchive`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Unified ingestion rules (design.md D8)
// ---------------------------------------------------------------------------

/** List active ingestion rules with optional filters. */
export function getIngestionRules(
  params?: IngestionRuleListParams,
): Promise<ApiResponse<IngestionRule[]>> {
  const qs = params
    ? Object.entries(params)
        .filter(([, v]) => v !== undefined)
        .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(String(v))}`)
        .join("&")
    : "";
  return apiFetch<ApiResponse<IngestionRule[]>>(
    qs ? `/switchboard/ingestion-rules?${qs}` : "/switchboard/ingestion-rules",
  );
}

/** Create a new ingestion rule. */
export function createIngestionRule(
  body: IngestionRuleCreate,
): Promise<ApiResponse<IngestionRule>> {
  return apiFetch<ApiResponse<IngestionRule>>("/switchboard/ingestion-rules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Partially update an ingestion rule. */
export function updateIngestionRule(
  ruleId: string,
  body: IngestionRuleUpdate,
): Promise<ApiResponse<IngestionRule>> {
  return apiFetch<ApiResponse<IngestionRule>>(
    `/switchboard/ingestion-rules/${encodeURIComponent(ruleId)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

/** Soft-delete an ingestion rule. */
export function deleteIngestionRule(ruleId: string): Promise<void> {
  return apiFetch<void>(
    `/switchboard/ingestion-rules/${encodeURIComponent(ruleId)}`,
    { method: "DELETE" },
  );
}

/** Dry-run: evaluate a test envelope against active ingestion rules. */
export function testIngestionRule(
  body: IngestionRuleTestRequest,
): Promise<IngestionRuleTestResponse> {
  return apiFetch<IngestionRuleTestResponse>("/switchboard/ingestion-rules/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------------------
// Channel defaults (GET/PATCH /api/ingestion/channel-defaults/:channel)
//
// Per-channel fallback ingestion policy — public.channel_defaults. No DELETE
// surface; the backend always returns 405 for that verb.
// ---------------------------------------------------------------------------

/** Fetch a channel's default policy. Throws ApiError with status 404 if unset. */
export function getChannelDefault(channel: string): Promise<ChannelDefaultEntry> {
  return apiFetch<ChannelDefaultEntry>(
    `/ingestion/channel-defaults/${encodeURIComponent(channel)}`,
  );
}

/** Upsert a channel's default policy. */
export function updateChannelDefault(
  channel: string,
  body: ChannelDefaultUpdate,
): Promise<ChannelDefaultEntry> {
  return apiFetch<ChannelDefaultEntry>(
    `/ingestion/channel-defaults/${encodeURIComponent(channel)}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

// ---------------------------------------------------------------------------
// Priority contacts (GET/POST/DELETE /api/ingestion/priority-contacts)
//
// Runtime source of truth for priority senders — public.priority_contacts.
// ---------------------------------------------------------------------------

/** List priority contacts (global — butler-agnostic). */
export function getPriorityContacts(
  params?: PriorityContactListParams,
): Promise<PaginatedResponse<PriorityContactEntry>> {
  const sp = new URLSearchParams();
  if (params?.offset !== undefined) sp.set("offset", String(params.offset));
  if (params?.limit !== undefined) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<PriorityContactEntry>>(
    qs ? `/ingestion/priority-contacts?${qs}` : "/ingestion/priority-contacts",
  );
}

/** Add a priority contact (global — butler-agnostic). */
export function addPriorityContact(
  body: PriorityContactAddRequest,
): Promise<PriorityContactAddResponse> {
  return apiFetch<PriorityContactAddResponse>("/ingestion/priority-contacts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** Remove a priority contact (global — butler-agnostic). */
export function removePriorityContact(contactId: string): Promise<void> {
  return apiFetch<void>(
    `/ingestion/priority-contacts/${encodeURIComponent(contactId)}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Contacts identity typeahead (GET /api/contacts/search)
//
// Read-only person-entity typeahead over the cross-butler identity layer.
// Powers the People picker that links contacts to calendar events. A blank or
// unmatched query returns HTTP 200 with an empty list — never an error.
// ---------------------------------------------------------------------------

/** Search known person entities for a contact typeahead. */
export function searchContacts(
  q: string,
  options?: { limit?: number; signal?: AbortSignal },
): Promise<ContactSearchResponse> {
  const sp = new URLSearchParams({ q });
  if (options?.limit !== undefined) sp.set("limit", String(options.limit));
  return apiFetch<ContactSearchResponse>(`/contacts/search?${sp.toString()}`, {
    signal: options?.signal,
  });
}

// ---------------------------------------------------------------------------
// Ingestion event lineage (GET /api/ingestion/events/*)
// ---------------------------------------------------------------------------

/** List ingestion events with cursor pagination (GET /api/ingestion/events). */
export async function listIngestionEvents(
  params?: IngestionEventsParams,
  signal?: AbortSignal,
): Promise<CursorPage<IngestionEventSummary>> {
  const sp = new URLSearchParams();
  if (params?.limit !== undefined) sp.set("limit", String(params.limit));
  if (params?.cursor) sp.set("cursor", params.cursor);
  if (params?.channels) sp.set("channels", params.channels);
  if (params?.status) sp.set("status", params.status);
  if (params?.statuses) sp.set("statuses", params.statuses);
  if (params?.q) sp.set("q", params.q);
  if (params?.from) sp.set("from", params.from);
  if (params?.to) sp.set("to", params.to);
  if (params?.sort) sp.set("sort", params.sort);
  if (params?.trace_id) sp.set("trace_id", params.trace_id);
  const qs = sp.toString() ? `?${sp.toString()}` : "";
  return apiFetch<CursorPage<IngestionEventSummary>>(
    `/ingestion/events${qs}`,
    { signal },
  );
}

/**
 * Aggregate event/session/cost counts for the active filter window.
 * GET /api/ingestion/rollup
 *
 * Accepts the same filter shape as GET /api/ingestion/events. ``cost`` is a
 * known-priced subtotal; ``unpriced_session_count`` covers sessions whose
 * cost cannot be derived.
 */
export async function getIngestionWindowRollup(
  params?: IngestionWindowRollupParams,
  signal?: AbortSignal,
): Promise<IngestionWindowRollup> {
  const sp = new URLSearchParams();
  if (params?.from) sp.set("from", params.from);
  if (params?.to) sp.set("to", params.to);
  if (params?.channels) sp.set("channels", params.channels);
  if (params?.statuses) sp.set("statuses", params.statuses);
  if (params?.q) sp.set("q", params.q);
  if (params?.trace_id) sp.set("trace_id", params.trace_id);
  const qs = sp.toString() ? `?${sp.toString()}` : "";
  return apiFetch<IngestionWindowRollup>(`/ingestion/rollup${qs}`, { signal });
}

/**
 * Per-bucket ingestion event counts by status for a time window.
 * GET /api/ingestion/events/histogram
 *
 * Powers a status-aware timeline hour strip. `from` and `to` are required
 * UNLESS `trace_id` is set — a trace-scoped query auto-widens to the
 * trace's own event bounds server-side instead (bu-1f81d), so `from`/`to`
 * are omitted from the query string when absent rather than forcing an
 * unbounded scan the server has no default window for. Accepts the same
 * `channels`/`statuses`/`q` filters as GET /api/ingestion/events.
 *
 * The server enforces a bucket-count guardrail (422 when the range/bucket
 * combination is too wide — e.g. '1m' over a range >48h); retry with a
 * coarser `bucket` on 422. (Trace-scoped queries auto-escalate the bucket
 * server-side instead.)
 */
export async function getIngestionEventsHistogram(
  params: IngestionHistogramParams,
  signal?: AbortSignal,
): Promise<IngestionHistogramResponse> {
  const sp = new URLSearchParams();
  if (params.from) sp.set("from", params.from);
  if (params.to) sp.set("to", params.to);
  if (params.bucket) sp.set("bucket", params.bucket);
  if (params.channels) sp.set("channels", params.channels);
  if (params.statuses) sp.set("statuses", params.statuses);
  if (params.q) sp.set("q", params.q);
  if (params.trace_id) sp.set("trace_id", params.trace_id);
  return apiFetch<IngestionHistogramResponse>(
    `/ingestion/events/histogram?${sp.toString()}`,
    { signal },
  );
}

/**
 * Unanswered drops of messages from known contacts.
 * GET /api/ingestion/events/dropped-known
 *
 * Degraded-honest: `available=false` means unknown, not zero.
 */
export async function getIngestionDroppedKnown(
  window: "1h" | "24h" | "7d" = "24h",
  signal?: AbortSignal,
): Promise<IngestionDroppedKnownSummary> {
  return apiFetch<IngestionDroppedKnownSummary>(
    `/ingestion/events/dropped-known?window=${window}`,
    { signal },
  );
}

/** Get a single ingestion event by request_id (GET /api/ingestion/events/{id}). */
export async function getIngestionEvent(
  requestId: string,
  signal?: AbortSignal,
): Promise<ApiResponse<IngestionEventDetail>> {
  return apiFetch<ApiResponse<IngestionEventDetail>>(
    `/ingestion/events/${encodeURIComponent(requestId)}`,
    { signal },
  );
}

/** Get sessions for an ingestion event (GET /api/ingestion/events/{id}/sessions). */
export async function getIngestionEventSessions(
  requestId: string,
  signal?: AbortSignal,
): Promise<ApiResponse<IngestionEventSession[]>> {
  return apiFetch<ApiResponse<IngestionEventSession[]>>(
    `/ingestion/events/${encodeURIComponent(requestId)}/sessions`,
    { signal },
  );
}

/**
 * Request replay of a filtered/error/replay_failed ingestion event.
 * POST /api/ingestion/events/{id}/replay
 *
 * Returns the updated event id + new status (replay_pending).
 * Throws ApiError on 404 (unknown id) or 409 (non-replayable status).
 */
export async function replayIngestionEvent(
  requestId: string,
): Promise<IngestionEventReplayResponse> {
  return apiFetch<IngestionEventReplayResponse>(
    `/ingestion/events/${encodeURIComponent(requestId)}/replay`,
    { method: "POST" },
  );
}

/**
 * Get replay attempt history for an ingestion event.
 * GET /api/ingestion/events/{id}/replays
 */
export async function getIngestionEventReplays(
  requestId: string,
  signal?: AbortSignal,
): Promise<ApiResponse<IngestionEventReplayHistoryEntry[]>> {
  return apiFetch<ApiResponse<IngestionEventReplayHistoryEntry[]>>(
    `/ingestion/events/${encodeURIComponent(requestId)}/replays`,
    { signal },
  );
}

/**
 * Resolve sender_identity to a contact name for an ingestion event.
 * GET /api/ingestion/events/{id}/sender-contact
 */
export async function getIngestionEventSenderContact(
  requestId: string,
  signal?: AbortSignal,
): Promise<ApiResponse<IngestionEventSenderContact>> {
  return apiFetch<ApiResponse<IngestionEventSenderContact>>(
    `/ingestion/events/${encodeURIComponent(requestId)}/sender-contact`,
    { signal },
  );
}

/**
 * Get the raw inbound payload for an ingestion event.
 * GET /api/ingestion/events/{id}/payload
 *
 * Gated by audit log: the backend records an audit entry on every access.
 * Returns 403 when the caller lacks payload-access grant.
 * Callers MUST handle ApiError with status 403 and render a gated state.
 */
export async function getIngestionEventPayload(
  requestId: string,
  signal?: AbortSignal,
): Promise<ApiResponse<IngestionEventPayload>> {
  return apiFetch<ApiResponse<IngestionEventPayload>>(
    `/ingestion/events/${encodeURIComponent(requestId)}/payload`,
    { signal },
  );
}

// ---------------------------------------------------------------------------
// Model catalog
// ---------------------------------------------------------------------------

/** GET /api/settings/pricing — fetch per-model pricing map */
export function fetchPricingMap(): Promise<ApiResponse<PricingMap>> {
  return apiFetch<ApiResponse<PricingMap>>("/settings/pricing");
}

/** GET /api/settings/models — list all catalog entries */
export function listModelCatalog(): Promise<ApiResponse<ModelCatalogEntry[]>> {
  return apiFetch<ApiResponse<ModelCatalogEntry[]>>("/settings/models");
}

/** POST /api/settings/models — create a catalog entry */
export function createModelCatalogEntry(
  body: ModelCatalogCreate,
): Promise<ApiResponse<ModelCatalogEntry>> {
  return apiFetch<ApiResponse<ModelCatalogEntry>>("/settings/models", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** PUT /api/settings/models/{id} — update a catalog entry */
export function updateModelCatalogEntry(
  id: string,
  body: ModelCatalogUpdate,
): Promise<ApiResponse<ModelCatalogEntry>> {
  return apiFetch<ApiResponse<ModelCatalogEntry>>(
    `/settings/models/${encodeURIComponent(id)}`,
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** POST /api/settings/models/{id}/test — test a model config */
export function testModelCatalogEntry(
  id: string,
): Promise<ApiResponse<ModelTestResult>> {
  return apiFetch<ApiResponse<ModelTestResult>>(
    `/settings/models/${encodeURIComponent(id)}/test`,
    { method: "POST" },
  );
}

export function getModelAttention(): Promise<ApiResponse<ModelAttentionObservation>> {
  return apiFetch<ApiResponse<ModelAttentionObservation>>("/settings/models/attention");
}

export function getModelAllowance(): Promise<ApiResponse<AllowanceObservation>> {
  return apiFetch<ApiResponse<AllowanceObservation>>("/settings/models/allowance");
}

export function reissueModelAttention(
  episodeId: string,
): Promise<ApiResponse<ModelAttentionReissueResult>> {
  return apiFetch<ApiResponse<ModelAttentionReissueResult>>(
    `/settings/models/attention/${encodeURIComponent(episodeId)}/reissue`,
    { method: "POST" },
  );
}

/** DELETE /api/settings/models/{id} — delete a catalog entry */
export function deleteModelCatalogEntry(
  id: string,
): Promise<ApiResponse<{ deleted: boolean; id: string }>> {
  return apiFetch<ApiResponse<{ deleted: boolean; id: string }>>(
    `/settings/models/${encodeURIComponent(id)}`,
    { method: "DELETE" },
  );
}

/** GET /api/settings/models/{id}/delete-impact — current cascade count */
export function getModelCatalogDeleteImpact(
  id: string,
): Promise<ApiResponse<ModelDeleteImpact>> {
  return apiFetch<ApiResponse<ModelDeleteImpact>>(
    `/settings/models/${encodeURIComponent(id)}/delete-impact`,
  );
}

// ---------------------------------------------------------------------------
// Butler model overrides
// ---------------------------------------------------------------------------

/** GET /api/butlers/{name}/model-overrides — list overrides for a butler */
export function listButlerModelOverrides(
  butlerName: string,
): Promise<ApiResponse<ButlerModelOverride[]>> {
  return apiFetch<ApiResponse<ButlerModelOverride[]>>(
    `/butlers/${encodeURIComponent(butlerName)}/model-overrides`,
  );
}

/** PUT /api/butlers/{name}/model-overrides — batch upsert overrides */
export function upsertButlerModelOverrides(
  butlerName: string,
  body: ButlerModelOverridesWrite,
): Promise<ApiResponse<ButlerModelOverride[]>> {
  return apiFetch<ApiResponse<ButlerModelOverride[]>>(
    `/butlers/${encodeURIComponent(butlerName)}/model-overrides`,
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** DELETE /api/butlers/{name}/model-overrides/{overrideId} — remove a single override */
export function deleteButlerModelOverride(
  butlerName: string,
  overrideId: string,
  body: ButlerModelOverrideReason,
): Promise<ApiResponse<{ deleted: boolean; id: string }>> {
  return apiFetch<ApiResponse<{ deleted: boolean; id: string }>>(
    `/butlers/${encodeURIComponent(butlerName)}/model-overrides/${encodeURIComponent(overrideId)}`,
    { method: "DELETE", body: JSON.stringify(body) },
  );
}

/** GET /api/butlers/{name}/resolve-model?complexity=X — preview model resolution */
export function resolveButlerModel(
  butlerName: string,
  complexity: string,
): Promise<ApiResponse<ResolveModelResponse>> {
  return apiFetch<ApiResponse<ResolveModelResponse>>(
    `/butlers/${encodeURIComponent(butlerName)}/resolve-model?complexity=${encodeURIComponent(complexity)}`,
  );
}

/** PUT /api/settings/models/{id}/limits — set or update token limits */
export function setModelTokenLimits(
  id: string,
  body: TokenLimitsRequest,
): Promise<ApiResponse<TokenLimitsResponse>> {
  return apiFetch<ApiResponse<TokenLimitsResponse>>(
    `/settings/models/${encodeURIComponent(id)}/limits`,
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** POST /api/settings/models/{id}/reset-usage — reset usage window(s) */
export function resetModelUsage(
  id: string,
  body: ResetUsageRequest,
): Promise<ApiResponse<{ catalog_entry_id: string; window: string; reset: boolean }>> {
  return apiFetch<ApiResponse<{ catalog_entry_id: string; window: string; reset: boolean }>>(
    `/settings/models/${encodeURIComponent(id)}/reset-usage`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/** GET /api/settings/models/{id}/usage — detailed usage for a single entry */
export function getModelUsageDetail(
  id: string,
): Promise<ApiResponse<TokenUsageDetail>> {
  return apiFetch<ApiResponse<TokenUsageDetail>>(
    `/settings/models/${encodeURIComponent(id)}/usage`,
  );
}

/** PUT /api/settings/models/{id}/priority — adjust priority by delta */
export function updateModelPriority(
  id: string,
  body: ModelPriorityDelta,
): Promise<ApiResponse<ModelCatalogEntry>> {
  return apiFetch<ApiResponse<ModelCatalogEntry>>(
    `/settings/models/${encodeURIComponent(id)}/priority`,
    {
      method: "PUT",
      body: JSON.stringify(body),
    },
  );
}

/** POST /api/settings/models/verify-all — re-verify every enabled model */
export function verifyAllModels(): Promise<ApiResponse<VerifyAllResult>> {
  return apiFetch<ApiResponse<VerifyAllResult>>("/settings/models/verify-all", {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// Provider configuration
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// WhatsApp connector API
// ---------------------------------------------------------------------------

/** GET /api/connectors/whatsapp/status — current connection state */
export function getWhatsAppStatus(): Promise<WhatsAppStatusResponse> {
  return apiFetch<WhatsAppStatusResponse>("/connectors/whatsapp/status");
}

/** POST /api/connectors/whatsapp/pair/start — initiate QR pairing */
export function startWhatsAppPairing(): Promise<WhatsAppPairStartResponse> {
  return apiFetch<WhatsAppPairStartResponse>("/connectors/whatsapp/pair/start", {
    method: "POST",
  });
}

/** GET /api/connectors/whatsapp/pair/poll — poll pairing progress */
export function pollWhatsAppPairing(): Promise<WhatsAppPairPollResponse> {
  return apiFetch<WhatsAppPairPollResponse>("/connectors/whatsapp/pair/poll");
}

/** POST /api/connectors/whatsapp/disconnect — gracefully disconnect */
export function disconnectWhatsApp(): Promise<WhatsAppDisconnectResponse> {
  return apiFetch<WhatsAppDisconnectResponse>("/connectors/whatsapp/disconnect", {
    method: "POST",
  });
}

/** GET /api/relationship/dunbar/ranking — Dunbar tier ranking for the Plex and contacts views. */
export function getDunbarRanking(): Promise<DunbarRankingResponse> {
  return apiFetch<DunbarRankingResponse>("/relationship/dunbar/ranking");
}

// ---------------------------------------------------------------------------
// Spotify connector API
// ---------------------------------------------------------------------------

/** GET /api/spotify/status — current Spotify connection state */
export function getSpotifyStatus(): Promise<SpotifyStatusResponse> {
  return apiFetch<SpotifyStatusResponse>("/connectors/spotify/status");
}

/** POST /api/spotify/oauth/start — initiate PKCE OAuth flow, returns authorization URL */
export function startSpotifyOAuth(): Promise<SpotifyOAuthStartResponse> {
  return apiFetch<SpotifyOAuthStartResponse>("/connectors/spotify/oauth/start", {
    method: "POST",
  });
}

/** POST /api/spotify/config — store Spotify client_id */
export function saveSpotifyConfig(data: SpotifyConfigRequest): Promise<SpotifyConfigResponse> {
  return apiFetch<SpotifyConfigResponse>("/connectors/spotify/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

/** POST /api/connectors/spotify/disconnect — clear locally stored OAuth tokens and scopes */
export function disconnectSpotify(): Promise<SpotifyDisconnectResponse> {
  return apiFetch<SpotifyDisconnectResponse>("/connectors/spotify/disconnect", {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// OwnTracks connector API
// ---------------------------------------------------------------------------

/** GET /api/connectors/owntracks/status — connection state, last event, event count */
export function getOwnTracksStatus(): Promise<OwnTracksStatusResponse> {
  return apiFetch<OwnTracksStatusResponse>("/connectors/owntracks/status");
}

/** GET /api/connectors/owntracks/config — webhook URL and setup metadata */
export function getOwnTracksConfig(): Promise<OwnTracksConfigResponse> {
  return apiFetch<OwnTracksConfigResponse>("/connectors/owntracks/config");
}

/** POST /api/connectors/owntracks/token/generate — generate/regenerate bearer token */
export function generateOwnTracksToken(): Promise<OwnTracksTokenResponse> {
  return apiFetch<OwnTracksTokenResponse>("/connectors/owntracks/token/generate", {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// Home Assistant settings API
// ---------------------------------------------------------------------------

/** GET /api/settings/home-assistant — current HA connection state */
export function getHomeAssistantStatus(): Promise<HomeAssistantStatusResponse> {
  return apiFetch<HomeAssistantStatusResponse>("/settings/home-assistant");
}

/** POST /api/settings/home-assistant — validate and save HA URL + token */
export function configureHomeAssistant(
  data: HomeAssistantConfigRequest,
): Promise<HomeAssistantConfigResponse> {
  return apiFetch<HomeAssistantConfigResponse>("/settings/home-assistant", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

/** DELETE /api/settings/home-assistant — remove stored HA credentials */
export function deleteHomeAssistantConfig(): Promise<HomeAssistantDeleteResponse> {
  return apiFetch<HomeAssistantDeleteResponse>("/settings/home-assistant", {
    method: "DELETE",
  });
}

/** Submit exact private HA-person mappings as one atomic batch. */
export function submitHomePersonMappings(
  mappings: HomePersonMappingInput[],
  idempotencyKey: string,
): Promise<ApiResponse<HomePersonMappingReceipt>> {
  return apiFetch<ApiResponse<HomePersonMappingReceipt>>("/home/person-mappings", {
    method: "POST",
    headers: { "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ mappings }),
  });
}

// ---------------------------------------------------------------------------
// Dashboard conversation API
// ---------------------------------------------------------------------------

/** GET /api/butlers/{name}/conversations — paginated conversation list. */
export function listConversations(
  butlerName: string,
  params?: ConversationListParams,
): Promise<ApiResponse<ConversationSummary[]>> {
  const qs = params ? `?${new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined).map(([k, v]) => [k, String(v)])).toString()}` : "";
  return apiFetch<ApiResponse<ConversationSummary[]>>(
    `/butlers/${encodeURIComponent(butlerName)}/conversations${qs}`,
  );
}

/**
 * GET /api/conversations/{id} — cross-butler conversation identity lookup by
 * id alone, regardless of owning butler_name (bu-0ynlk.11). Backs the
 * /chat/:conversationId deep-link route and cmdk recent-thread recall.
 * Raw (unwrapped) body — the response model carries no `data` envelope.
 * Throws `ApiError` with `status === 404` when the id is unknown.
 */
export function getConversationById(conversationId: string): Promise<ConversationSummary> {
  return apiFetch<ConversationSummary>(`/conversations/${encodeURIComponent(conversationId)}`);
}

/** GET /api/butlers/{name}/conversations/{id}/messages — message list for a conversation. */
export function getConversationMessages(
  butlerName: string,
  conversationId: string,
): Promise<ApiResponse<Message[]>> {
  return apiFetch<ApiResponse<Message[]>>(
    `/butlers/${encodeURIComponent(butlerName)}/conversations/${encodeURIComponent(conversationId)}/messages`,
  );
}

/**
 * GET /api/butlers/{name}/conversations/search — full-text search across conversations.
 */
export function searchConversations(
  butlerName: string,
  query: string,
): Promise<ApiResponse<ConversationSummary[]>> {
  return apiFetch<ApiResponse<ConversationSummary[]>>(
    `/butlers/${encodeURIComponent(butlerName)}/conversations/search?q=${encodeURIComponent(query)}`,
  );
}

/**
 * GET /api/conversations/messages/search — owner-scoped, cursor-paginated
 * full-text search across every butler's dashboard messages. One row per
 * matching message, ranked by relevance then recency, with highlight ranges.
 */
export function searchMessages(
  params: MessageSearchParams,
): Promise<CursorPage<MessageSearchResult>> {
  const sp = new URLSearchParams();
  sp.set("q", params.q);
  if (params.limit !== undefined) sp.set("limit", String(params.limit));
  if (params.cursor) sp.set("cursor", params.cursor);
  if (params.channel) sp.set("channel", params.channel);
  if (params.butler) sp.set("butler", params.butler);
  if (params.from) sp.set("from", params.from);
  if (params.to) sp.set("to", params.to);
  return apiFetch<CursorPage<MessageSearchResult>>(
    `/conversations/messages/search?${sp.toString()}`,
  );
}

/**
 * POST /api/butlers/{name}/conversations — create a new conversation with SSE streaming.
 * Returns the raw Response so callers can consume the SSE body directly.
 */
export function createConversation(
  butlerName: string,
  body: CreateConversationRequest,
  signal?: AbortSignal,
): Promise<Response> {
  return ownerFetch(`${API_BASE_URL}/butlers/${encodeURIComponent(butlerName)}/conversations`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
    body: JSON.stringify(body),
    signal,
  });
}

/**
 * POST /api/butlers/{name}/conversations/{id}/messages — send a follow-up with SSE streaming.
 * Returns the raw Response so callers can consume the SSE body directly.
 */
export function sendMessage(
  butlerName: string,
  conversationId: string,
  body: SendMessageRequest,
  signal?: AbortSignal,
): Promise<Response> {
  return ownerFetch(
    `${API_BASE_URL}/butlers/${encodeURIComponent(butlerName)}/conversations/${encodeURIComponent(conversationId)}/messages`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body),
      signal,
    },
  );
}

/**
 * PATCH /api/butlers/{name}/conversations/{id} — rename, archive, or unarchive
 * one conversation of its owning butler. Returns the confirmed summary.
 */
export function updateConversation(
  butlerName: string,
  conversationId: string,
  body: ConversationUpdateRequest,
): Promise<ConversationSummary> {
  return apiFetch<ConversationSummary>(
    `/butlers/${encodeURIComponent(butlerName)}/conversations/${encodeURIComponent(conversationId)}`,
    { method: "PATCH", body: JSON.stringify(body) },
  );
}

/**
 * POST /api/butlers/{name}/conversation-turns/{messageId}/cancel — cancel
 * one immutable dashboard user turn across classifier and routed runtimes.
 * Unlike the legacy conversation-scoped endpoint, this remains precise while
 * a Switchboard handoff is still in flight and even before SSE has delivered
 * a newly-created conversation id.
 */
export function cancelConversationMessageTurn(
  butlerName: string,
  messageId: string,
): Promise<ConversationCancelResponse> {
  return apiFetch<ConversationCancelResponse>(
    `/butlers/${encodeURIComponent(butlerName)}/conversation-turns/${encodeURIComponent(messageId)}/cancel`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Telegram Session Auth
// ---------------------------------------------------------------------------

/** POST /api/telegram/session/send-code — start Telegram login, send OTP */
export function telegramSendCode(
  request: TelegramSendCodeRequest,
): Promise<TelegramSendCodeResponse> {
  return apiFetch<TelegramSendCodeResponse>("/telegram/session/send-code", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/** POST /api/telegram/session/verify — verify OTP code and persist session */
export function telegramVerifyCode(
  request: TelegramVerifyCodeRequest,
): Promise<TelegramVerifyCodeResponse> {
  return apiFetch<TelegramVerifyCodeResponse>("/telegram/session/verify", {
    method: "POST",
    body: JSON.stringify(request),
  });
}

/** GET /api/telegram/session/status — check Telegram credentials and scope consent */
export function getTelegramSessionStatus(): Promise<TelegramSessionStatusResponse> {
  return apiFetch<TelegramSessionStatusResponse>("/telegram/session/status");
}

// ---------------------------------------------------------------------------
// General settings
// ---------------------------------------------------------------------------

/** GET /api/settings/general — fetch shared prompt defaults */
export function getGeneralSettings(): Promise<ApiResponse<GeneralSettings>> {
  return apiFetch<ApiResponse<GeneralSettings>>("/settings/general");
}

// ---------------------------------------------------------------------------
// Blob storage settings
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Steam connector API
// ---------------------------------------------------------------------------

/** GET /api/steam/accounts — list all connected Steam accounts */
export function listSteamAccounts(): Promise<SteamAccountListResponse> {
  return apiFetch<SteamAccountListResponse>("/steam/accounts");
}

/** POST /api/steam/accounts — connect a new Steam account */
export function connectSteamAccount(data: SteamConnectRequest): Promise<SteamConnectResponse> {
  return apiFetch<SteamConnectResponse>("/steam/accounts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

/** DELETE /api/steam/accounts/{id} — disconnect (soft-revoke) a Steam account */
export function disconnectSteamAccount(accountId: string): Promise<SteamDisconnectResponse> {
  return apiFetch<SteamDisconnectResponse>(`/steam/accounts/${encodeURIComponent(accountId)}`, {
    method: "DELETE",
  });
}

// ---------------------------------------------------------------------------
// Healing attempts API (used by QA investigation detail page)
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// QA Staffer API
// ---------------------------------------------------------------------------

/** GET /api/qa/summary — QA staffer status, last patrol, 24h/all-time stats */
export function getQaSummary(params?: {
  since?: "24h" | "7d" | "30d" | "all";
}): Promise<ApiResponse<QaSummary>> {
  const query = new URLSearchParams();
  if (params?.since) query.set("since", params.since);
  const qs = query.toString();
  return apiFetch<ApiResponse<QaSummary>>(`/qa/summary${qs ? `?${qs}` : ""}`);
}

/** GET /api/qa/cases — paginated QA case summaries */
export function getQaCases(params?: QaCasesParams): Promise<PaginatedResponse<QaCaseSummary>> {
  const query = new URLSearchParams();
  if (params?.sev) query.set("sev", params.sev);
  if (params?.state) query.set("state", params.state);
  if (params?.since) query.set("since", params.since);
  if (params?.butler != null) {
    const butlers = Array.isArray(params.butler) ? params.butler : [params.butler];
    butlers.forEach((name) => {
      const trimmed = name?.trim();
      if (trimmed != null && trimmed !== "") {
        query.append("butler", trimmed);
      }
    });
  }
  if (params?.offset !== undefined) query.set("offset", String(params.offset));
  if (params?.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<QaCaseSummary>>(`/qa/cases${qs ? `?${qs}` : ""}`);
}

/** GET /api/qa/cases/:caseId — full case dossier */
export function getQaCase(caseId: string): Promise<ApiResponse<QaCaseDossier>> {
  return apiFetch<ApiResponse<QaCaseDossier>>(`/qa/cases/${encodeURIComponent(caseId)}`);
}

/** GET /api/qa/cases/:caseId/journal — paginated journal events */
export function getQaCaseJournal(
  caseId: string,
  params?: QaCaseJournalParams,
): Promise<PaginatedResponse<QaJournalEvent>> {
  const query = new URLSearchParams();
  if (params?.cursor) query.set("cursor", params.cursor);
  if (params?.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<QaJournalEvent>>(
    `/qa/cases/${encodeURIComponent(caseId)}/journal${qs ? `?${qs}` : ""}`,
  );
}

/** GET /api/qa/patrols — paginated patrol list */
export function getQaPatrols(params?: QaPatrolsParams): Promise<PaginatedResponse<QaPatrolSummary>> {
  const query = new URLSearchParams();
  if (params?.offset !== undefined) query.set("offset", String(params.offset));
  if (params?.limit !== undefined) query.set("limit", String(params.limit));
  if (params?.status) query.set("status", params.status);
  const qs = query.toString();
  return apiFetch<PaginatedResponse<QaPatrolSummary>>(`/qa/patrols${qs ? `?${qs}` : ""}`);
}

/** GET /api/qa/patrols/:patrolId — full patrol with nested findings */
export function getQaPatrol(patrolId: string): Promise<ApiResponse<QaPatrolDetail>> {
  return apiFetch<ApiResponse<QaPatrolDetail>>(`/qa/patrols/${encodeURIComponent(patrolId)}`);
}

/** POST /api/qa/known-issues/:fingerprint/dismiss — dismiss a known issue */
export function dismissQaKnownIssue(
  fingerprint: string,
  body?: QaDismissRequest,
): Promise<ApiResponse<QaDismissal>> {
  return apiFetch<ApiResponse<QaDismissal>>(
    `/qa/known-issues/${encodeURIComponent(fingerprint)}/dismiss`,
    {
      method: "POST",
      body: body ? JSON.stringify(body) : "{}",
    },
  );
}

/** DELETE /api/qa/dismissals/:fingerprint — remove an active dismissal */
export function removeQaDismissal(
  fingerprint: string,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/qa/dismissals/${encodeURIComponent(fingerprint)}`,
    { method: "DELETE" },
  );
}

/** GET /api/qa/investigations — paginated investigation pipeline */
export function getQaInvestigations(
  params?: QaInvestigationsParams,
): Promise<PaginatedResponse<QaInvestigation>> {
  const query = new URLSearchParams();
  if (params?.status) query.set("status", params.status);
  if (params?.offset !== undefined) query.set("offset", String(params.offset));
  if (params?.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<QaInvestigation>>(`/qa/investigations${qs ? `?${qs}` : ""}`);
}

/** POST /api/qa/force-patrol — request an immediate patrol cycle */
export function forceQaPatrol(): Promise<ApiResponse<ForcePatrolResponse>> {
  return apiFetch<ApiResponse<ForcePatrolResponse>>("/qa/force-patrol", { method: "POST" });
}

/** GET /api/qa/circuit-breaker — current circuit breaker state */
export function getQaCircuitBreaker(): Promise<ApiResponse<CircuitBreakerStatus>> {
  return apiFetch<ApiResponse<CircuitBreakerStatus>>("/qa/circuit-breaker");
}

/** POST /api/qa/circuit-breaker/reset — reset a tripped circuit breaker */
export function resetQaCircuitBreaker(
  payload: string | CircuitBreakerResetPayload,
): Promise<ApiResponse<CircuitBreakerResetResponse>> {
  const body =
    typeof payload === "string"
      ? { cause_ref: payload }
      : {
          cause_ref: payload.cause_ref,
          ...(payload.reason !== undefined ? { reason: payload.reason } : {}),
        };
  return apiFetch<ApiResponse<CircuitBreakerResetResponse>>("/qa/circuit-breaker/reset", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** GET /api/qa/settings/repo — current repo configuration */
export function getQaRepoConfig(): Promise<ApiResponse<QaRepoConfig>> {
  return apiFetch<ApiResponse<QaRepoConfig>>("/qa/settings/repo");
}

/** PUT /api/qa/settings/repo — update repo URL */
export function updateQaRepoConfig(
  body: QaRepoConfigUpdate,
): Promise<ApiResponse<QaRepoConfig>> {
  return apiFetch<ApiResponse<QaRepoConfig>>("/qa/settings/repo", {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** POST /api/qa/settings/repo/sync — trigger immediate sync */
export function syncQaRepo(): Promise<ApiResponse<QaRepoSyncResponse>> {
  return apiFetch<ApiResponse<QaRepoSyncResponse>>("/qa/settings/repo/sync", {
    method: "POST",
  });
}

/** PUT /api/qa/settings/git-author — store git author identity (name + email) */
export function updateQaGitAuthor(
  body: QaGitAuthorUpdate,
): Promise<ApiResponse<QaGitAuthorStatus>> {
  return apiFetch<ApiResponse<QaGitAuthorStatus>>("/qa/settings/git-author", {
    method: "PUT",
    body: JSON.stringify(body),
  });
}

/** GET /api/qa/settings/allowed-repos — list allowed repositories */
export function getQaAllowedRepos(): Promise<PaginatedResponse<QaAllowedRepo>> {
  return apiFetch<PaginatedResponse<QaAllowedRepo>>("/qa/settings/allowed-repos?limit=200");
}

/** POST /api/qa/settings/allowed-repos — add a repository */
export function addQaAllowedRepo(
  body: QaAllowedRepoCreate,
): Promise<ApiResponse<QaAllowedRepo>> {
  return apiFetch<ApiResponse<QaAllowedRepo>>("/qa/settings/allowed-repos", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/** PATCH /api/qa/settings/allowed-repos/{owner}/{repo} — toggle enabled */
export function patchQaAllowedRepo(
  owner: string,
  repo: string,
  body: QaAllowedRepoPatch,
): Promise<ApiResponse<QaAllowedRepo>> {
  return apiFetch<ApiResponse<QaAllowedRepo>>(
    `/qa/settings/allowed-repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
    { method: "PATCH", body: JSON.stringify(body) },
  );
}

/** DELETE /api/qa/settings/allowed-repos/{owner}/{repo} — remove */
export function deleteQaAllowedRepo(
  owner: string,
  repo: string,
): Promise<ApiResponse<Record<string, unknown>>> {
  return apiFetch<ApiResponse<Record<string, unknown>>>(
    `/qa/settings/allowed-repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Runtime Config
// ---------------------------------------------------------------------------

/** Fetch runtime config for a specific butler. */
export function getRuntimeConfig(
  name: string,
): Promise<RuntimeConfigResponse> {
  return apiFetch<RuntimeConfigResponse>(
    `/butlers/${encodeURIComponent(name)}/runtime-config`,
  );
}

/** Partially update runtime config for a butler. */
export function patchRuntimeConfig(
  name: string,
  body: RuntimeConfigPatch,
): Promise<RuntimeConfigPatchResponse> {
  return apiFetch<RuntimeConfigPatchResponse>(
    `/butlers/${encodeURIComponent(name)}/runtime-config`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

// ---------------------------------------------------------------------------
// Chronicler
// ---------------------------------------------------------------------------

/** Fetch paginated chronicler episodes. Defaults: include_tombstoned=false. */
export function getChroniclerEpisodes(
  params?: ChroniclerEpisodesParams,
): Promise<{ data: ChroniclerEpisode[]; meta: { total: number; offset: number; limit: number; has_more: boolean } }> {
  const sp = new URLSearchParams();
  if (params?.source_name) sp.set("source_name", params.source_name);
  if (params?.episode_type) sp.set("episode_type", params.episode_type);
  if (params?.start_from) sp.set("start_from", params.start_from);
  if (params?.start_to) sp.set("start_to", params.start_to);
  if (params?.overlaps_start) sp.set("overlaps_start", params.overlaps_start);
  if (params?.overlaps_end) sp.set("overlaps_end", params.overlaps_end);
  if (params?.include_tombstoned != null)
    sp.set("include_tombstoned", String(params.include_tombstoned));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch(qs ? `/chronicler/episodes?${qs}` : "/chronicler/episodes");
}

/** Fetch category aggregates for a time window. Restricted excluded by default. */
export function getChroniclerAggregateByCategory(
  params: ChroniclerAggregateByCategoryParams,
): Promise<{ data: ChroniclerCategoryBuckets; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams({ start_at: params.start_at, end_at: params.end_at });
  if (params.tz) sp.set("tz", params.tz);
  if (params.privacy_tier) sp.set("privacy_tier", params.privacy_tier);
  if (params.include_tombstoned != null)
    sp.set("include_tombstoned", String(params.include_tombstoned));
  return apiFetch(`/chronicler/aggregate/by-category?${sp.toString()}`);
}

/** Fetch time-bucketed episode durations grouped by (day, category). */
export function getChroniclerAggregateByDay(
  params: ChroniclerAggregateByDayParams,
): Promise<ChroniclerAggregateByDayRow[]> {
  const sp = new URLSearchParams({ start_at: params.start_at, end_at: params.end_at });
  if (params.tz) sp.set("tz", params.tz);
  if (params.category) sp.set("category", params.category);
  if (params.privacy_tier) sp.set("privacy_tier", params.privacy_tier);
  if (params.include_tombstoned != null)
    sp.set("include_tombstoned", String(params.include_tombstoned));
  return apiFetch(`/chronicler/aggregate/by-day?${sp.toString()}`);
}

/** Fetch source adapter state joined with projection checkpoints (singleton, sorted by source_name). */
export function getChroniclerSourceState(): Promise<{ data: ChroniclerSourceStateRow[]; meta: Record<string, unknown> }> {
  return apiFetch("/chronicler/source-state");
}

/**
 * Fetch the target day's per-lane balance annotated against the owner's
 * rolling "usual" baseline. IEA §9b — GET /api/chronicler/balance.
 */
export function getChroniclerBalance(
  params: ChroniclerBalanceParams,
): Promise<{ data: ChroniclerBalanceResponse; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams({ date: params.date });
  if (params.lookback_days != null) sp.set("lookback_days", String(params.lookback_days));
  return apiFetch(`/chronicler/balance?${sp.toString()}`);
}

/**
 * Fetch week/month-grained per-lane balance trends, streaks, and anomalies.
 * IEA §9b — GET /api/chronicler/trends.
 */
export function getChroniclerTrends(
  params?: ChroniclerTrendsParams,
): Promise<{ data: ChroniclerTrendsResponse; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams();
  if (params?.window) sp.set("window", params.window);
  if (params?.end_date) sp.set("end_date", params.end_date);
  if (params?.lookback_days != null) sp.set("lookback_days", String(params.lookback_days));
  const qs = sp.toString();
  return apiFetch(qs ? `/chronicler/trends?${qs}` : "/chronicler/trends");
}

/**
 * Fetch daily rollups + anomaly flags (with optional LLM narrative) for one
 * local day or an inclusive range. Provide either `date` alone, or
 * `start_date`+`end_date` together. GET /api/chronicler/rollups.
 */
export function getChroniclerRollups(
  params: ChroniclerRollupsParams,
): Promise<{ data: ChroniclerRollupsResponse; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams();
  if (params.date) sp.set("date", params.date);
  if (params.start_date) sp.set("start_date", params.start_date);
  if (params.end_date) sp.set("end_date", params.end_date);
  return apiFetch(`/chronicler/rollups?${sp.toString()}`);
}

/**
 * Fetch the resolved people the owner spent time with in a window, with
 * co-present time and channel. IEA §9b — GET /api/chronicler/who-you-were-with.
 */
export function getChroniclerWhoYouWereWith(
  params: ChroniclerWhoYouWereWithParams,
): Promise<{ data: ChroniclerWhoYouWereWithResponse; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams({ start_at: params.start_at, end_at: params.end_at });
  if (params.tz) sp.set("tz", params.tz);
  return apiFetch(`/chronicler/who-you-were-with?${sp.toString()}`);
}

/**
 * Fetch the evidence chain backing an activity — "why is this counted?".
 * IEA §9a — GET /api/chronicler/episodes/{id}/evidence-chain.
 */
export function getChroniclerEvidenceChain(
  episodeId: string,
): Promise<ChroniclerActivityEvidenceChain> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}/evidence-chain`);
}

/**
 * Fetch the window's low-confidence activities as correction prompts.
 * IEA §9a — GET /api/chronicler/correction-prompts.
 */
export function getChroniclerCorrectionPrompts(
  params: ChroniclerCorrectionPromptsParams,
): Promise<{ data: ChroniclerCorrectionPrompts; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams({ start_at: params.start_at, end_at: params.end_at });
  if (params.tz) sp.set("tz", params.tz);
  if (params.limit != null) sp.set("limit", String(params.limit));
  return apiFetch(`/chronicler/correction-prompts?${sp.toString()}`);
}

/**
 * Fetch the day-close cache entry for one exact local date/timezone tuple.
 * Returns fresh prose, a stale marker, or an invalid-without-prose marker.
 * 404 if no cache entry exists.
 */
export function getChroniclerDayClose(
  params: ChroniclerDayCloseParams,
): Promise<ChroniclerDayCloseResponse> {
  const sp = new URLSearchParams({ date: params.date, tz: params.tz });
  return apiFetch(`/chronicler/aggregate/day-close?${sp.toString()}`);
}

/**
 * Re-invoke the existing day-close schedule for one exact settled local-day tuple.
 * This is the only dashboard LLM-bearing action on the Chronicles surface.
 */
export function postChroniclerDayCloseRefresh(
  body: ChroniclerDayCloseRefreshRequest,
): Promise<ChroniclerDayCloseRefreshResult> {
  return apiFetch("/chronicler/aggregate/day-close/refresh", {
    method: "POST",
    body: JSON.stringify(body),
    // The endpoint awaits the existing reasoning-tier day-close session. Keep
    // the browser aligned with the dashboard's 120s butler-trigger budget
    // instead of aborting at the generic 15s read-request timeout.
    timeoutMs: 120_000,
  });
}

/** Fetch a single Chronicler episode by ID (corrected view). 404 if not found. */
export function getChroniclerEpisode(episodeId: string): Promise<ChroniclerEpisode> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}`);
}

/**
 * Fetch point events linked to an episode.
 * Returns an empty list if the episode has no linked events.
 * 404 if the episode does not exist.
 */
export function getChroniclerEpisodeEvents(episodeId: string): Promise<ChroniclerPointEvent[]> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}/events`);
}

/**
 * Fetch the correction history for an episode, sorted by created_at DESC.
 * Returns an empty list if no corrections exist.
 * 404 if the episode does not exist.
 */
export function getChroniclerEpisodeCorrections(
  episodeId: string,
): Promise<ChroniclerOverride[]> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}/corrections`);
}

/**
 * Submit an episode correction (JARVIS audit move 6, bu-86c4c.15 —
 * "episode corrections on chronicles, a manifesto-binding promise").
 *
 * Real backend: `POST /api/chronicler/episodes/{id}/corrections`, which
 * inserts a row into the existing `overrides` table honored by
 * `v_episodes_corrected` — the same read path `getChroniclerEpisode` and
 * `getChroniclerEpisodeCorrections` already consume. At least one correction
 * field or a `note` is required (422 otherwise).
 */
export function submitChroniclerEpisodeCorrection(
  episodeId: string,
  body: SubmitCorrectionRequest,
): Promise<ChroniclerOverride> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}/corrections`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/**
 * Trigger a per-episode Tier-2 LLM drilldown (rate-limited: once per 24 h per episode).
 *
 * Returns 403 when the episode is sensitive/restricted (excluded from LLM paths).
 * Returns 429 with code "episode_explain_rate_limited" when called too soon after
 * the last explain. The caller should check `error.status === 429` and disable
 * the Explain button accordingly.
 *
 * Returns 503 when the in-process spawner is not wired (standalone/test mode).
 */
export function postChroniclerEpisodeExplain(
  episodeId: string,
): Promise<ChroniclerEpisodeExplainResponse> {
  return apiFetch(`/chronicler/episodes/${encodeURIComponent(episodeId)}/explain`, {
    method: "POST",
  });
}

/** Fetch paginated Chronicler point events. Defaults: include_tombstoned=false. */
export function getChroniclerEvents(
  params?: ChroniclerEventsParams,
): Promise<{ data: ChroniclerPointEvent[]; meta: { total: number; offset: number; limit: number; has_more: boolean } }> {
  const sp = new URLSearchParams();
  if (params?.source_name) sp.set("source_name", params.source_name);
  if (params?.event_type) sp.set("event_type", params.event_type);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.include_tombstoned != null)
    sp.set("include_tombstoned", String(params.include_tombstoned));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch(qs ? `/chronicler/events?${qs}` : "/chronicler/events");
}

// ── Chronicler routines (bu-whhll.9 / bu-whhll.11) ─────────────────────────

/** List owner-reviewable weekly routines (mined + declared). */
export function getChroniclerRoutines(
  params?: { enabled_only?: boolean },
): Promise<{ data: ChroniclerRoutine[]; meta: Record<string, unknown> }> {
  const sp = new URLSearchParams();
  if (params?.enabled_only) sp.set("enabled_only", "true");
  const qs = sp.toString();
  return apiFetch(qs ? `/chronicler/routines?${qs}` : "/chronicler/routines");
}

/** Declare an owner work schedule (origin='declared'). Returns the created row. */
export function createChroniclerRoutine(
  body: ChroniclerCreateRoutineRequest,
): Promise<ChroniclerRoutine> {
  return apiFetch("/chronicler/routines", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/**
 * Enable/disable, rename, or (declared only) re-schedule a routine.
 * Rejected with 400 when schedule fields are sent for a mined routine.
 */
export function updateChroniclerRoutine(
  routineId: string,
  body: ChroniclerUpdateRoutineRequest,
): Promise<ChroniclerRoutine> {
  return apiFetch(`/chronicler/routines/${encodeURIComponent(routineId)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

/** Delete a declared routine. Returns undefined on success (HTTP 204). */
export function deleteChroniclerRoutine(routineId: string): Promise<undefined> {
  return apiFetch(`/chronicler/routines/${encodeURIComponent(routineId)}`, {
    method: "DELETE",
  });
}

// ---------------------------------------------------------------------------
// System endpoints — GET /api/system/*
// ---------------------------------------------------------------------------

/** Fetch software version, process uptime, and start timestamp. */
export function getInstanceFacts(): Promise<ApiResponse<InstanceFacts>> {
  return apiFetch<ApiResponse<InstanceFacts>>("/system/instance");
}

/** Fetch PostgreSQL catalog size facts: total size, per-schema breakdown, largest tables. */
export function getDatabaseFacts(): Promise<ApiResponse<DatabaseFacts>> {
  return apiFetch<ApiResponse<DatabaseFacts>>("/system/database");
}

/** Fetch backup recency and source reachability. Degrades gracefully (never 503). */
export function getBackupFacts(): Promise<ApiResponse<BackupFacts>> {
  return apiFetch<ApiResponse<BackupFacts>>("/system/backups");
}

/**
 * Fetch data-egress catalog (owner-only).
 *
 * Returns HTTP 403 for non-owner callers. Callers should handle `ApiError`
 * with `status === 403` gracefully rather than treating it as an unexpected error.
 */
export function getEgressCatalog(): Promise<ApiResponse<EgressCatalog>> {
  return apiFetch<ApiResponse<EgressCatalog>>("/system/egress");
}

/** Fetch per-butler liveness registry snapshots and session facts. */
export function getButlerHeartbeats(): Promise<ApiResponse<HeartbeatFacts>> {
  return apiFetch<ApiResponse<HeartbeatFacts>>("/system/butlers/heartbeat");
}

/**
 * Fetch the current state of the proactive insight delivery pipeline.
 *
 * Returns queued / delivered / failed counts and the last-delivery timestamp.
 * All counts reflect the last ~30 days (older non-pending rows are purged by
 * the delivery cycle).  An all-zero response with null last_delivery_at means
 * no delivery activity has occurred yet — that is an honest empty state, not
 * an error.
 */
export function getInsightDeliveryState(): Promise<ApiResponse<InsightDeliveryState>> {
  return apiFetch<ApiResponse<InsightDeliveryState>>("/system/insights/delivery-state");
}

/**
 * Fetch the migration-drift sentinel's current comparison (bu-9r3hd.1).
 *
 * Always returns HTTP 200. `drift_check_available: false` means the
 * comparison itself failed -- treat that as "unknown", not "clean".
 */
export function getDriftFacts(): Promise<ApiResponse<DriftFacts>> {
  return apiFetch<ApiResponse<DriftFacts>>("/system/drift");
}

/**
 * Fetch the stored-function drift comparison (bu-bi5an).
 *
 * Always returns HTTP 200. `stored_function_check_available: false` means the
 * comparison itself failed -- treat that as "unknown", not "clean".
 */
export function getStoredFunctionFacts(): Promise<ApiResponse<StoredFunctionFacts>> {
  return apiFetch<ApiResponse<StoredFunctionFacts>>("/system/stored-functions");
}

/** Params for getSystemConditions(). */
export interface SystemConditionsParams {
  /** "infra" (default) | "owner" -- bu-ep4ks.6 */
  ledger?: string;
  source?: string;
  /** "open" | "aging" | "resolved" */
  state?: string;
  /**
   * "work" | "personal" | "undeclared" -- owner ledger only (400 otherwise).
   * Narrows to commitments by the sphere the owner declared.
   */
  sphere?: string;
  offset?: number;
  limit?: number;
}

/**
 * Fetch standing conditions from GET /api/system/conditions (bu-27dxl.6.2 /
 * bu-ep4ks.3 / bu-ep4ks.6). Named distinctly from getConditions() (health
 * conditions, unrelated) to avoid a same-module symbol collision.
 *
 * `params.ledger` selects "infra" (default, infrastructure reliability) or
 * "owner" (owner-facing standing concerns) -- same envelope shape either way.
 *
 * Always returns HTTP 200 -- `data.conditions_available === false` means the
 * ledger query itself failed server-side; render "unknown", never "no active
 * conditions".
 */
export function getSystemConditions(
  params: SystemConditionsParams = {},
): Promise<ApiResponse<ConditionsFacts>> {
  const query = new URLSearchParams();
  if (params.ledger) query.set("ledger", params.ledger);
  if (params.source) query.set("source", params.source);
  if (params.state) query.set("state", params.state);
  if (params.sphere) query.set("sphere", params.sphere);
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<ApiResponse<ConditionsFacts>>(`/system/conditions${qs ? `?${qs}` : ""}`);
}

/** Params for listDelegationLedger(). */
export interface DelegationLedgerParams {
  /** "pending" | "routed" | "unroutable" | "failed" | "answered" */
  status?: string;
  asking_butler?: string;
  target_butler?: string;
  /** Only return rows stuck in callback_failed or task_conflict (bu-ep4ks.3). */
  wake_stuck?: boolean;
  offset?: number;
  limit?: number;
}

/**
 * List cross-butler delegated questions from GET /api/delegation/ledger
 * (bu-gxmfx), most-recent first.
 */
export function listDelegationLedger(
  params: DelegationLedgerParams = {},
): Promise<PaginatedResponse<DelegationLedgerEntry>> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.asking_butler) query.set("asking_butler", params.asking_butler);
  if (params.target_butler) query.set("target_butler", params.target_butler);
  if (params.wake_stuck) query.set("wake_stuck", "true");
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<DelegationLedgerEntry>>(
    `/delegation/ledger${qs ? `?${qs}` : ""}`,
  );
}

/** Params for listDomainEventSubscriptions(). */
export interface DomainEventSubscriptionsParams {
  subscriber_butler?: string;
  event_type?: string;
  active_only?: boolean;
}

/**
 * List standing (subscriber_butler, event_type) domain-event-bus
 * subscriptions from GET /api/domain-events/subscriptions (bu-317s5).
 */
export function listDomainEventSubscriptions(
  params: DomainEventSubscriptionsParams = {},
): Promise<ApiResponse<SubscriptionEntry[]>> {
  const query = new URLSearchParams();
  if (params.subscriber_butler) query.set("subscriber_butler", params.subscriber_butler);
  if (params.event_type) query.set("event_type", params.event_type);
  if (params.active_only) query.set("active_only", "true");
  const qs = query.toString();
  return apiFetch<ApiResponse<SubscriptionEntry[]>>(
    `/domain-events/subscriptions${qs ? `?${qs}` : ""}`,
  );
}

/** Params for listDomainEventDeliveries(). */
export interface DomainEventDeliveriesParams {
  subscriber_butler?: string;
  source_butler?: string;
  /** "pending" | "delivered" | "conflict" | "failed" | "failed_permanent" */
  status?: string;
  offset?: number;
  limit?: number;
}

/**
 * List domain-event-bus fan-out deliveries from GET /api/domain-events/deliveries
 * (bu-317s5), most-recent first.
 */
export function listDomainEventDeliveries(
  params: DomainEventDeliveriesParams = {},
): Promise<PaginatedResponse<DeliveryEntry>> {
  const query = new URLSearchParams();
  if (params.subscriber_butler) query.set("subscriber_butler", params.subscriber_butler);
  if (params.source_butler) query.set("source_butler", params.source_butler);
  if (params.status) query.set("status", params.status);
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<DeliveryEntry>>(
    `/domain-events/deliveries${qs ? `?${qs}` : ""}`,
  );
}

/** Atomically requeue one failed_permanent domain-event delivery. */
export function replayDomainEventDelivery(
  deliveryId: string,
): Promise<ApiResponse<{ delivery_id: string; status: string }>> {
  return apiFetch<ApiResponse<{ delivery_id: string; status: string }>>(
    `/domain-events/deliveries/${encodeURIComponent(deliveryId)}/replay`,
    { method: "POST" },
  );
}

/**
 * Fetch the full reaction trace for one domain event from
 * GET /api/domain-events/events/{event_id}/reactions (bu-6jv4m.8), oldest
 * step first -- every step every subscriber recorded, not just the outcome.
 */
export function listDomainEventReactions(
  eventId: string,
): Promise<ApiResponse<ReactionEntry[]>> {
  return apiFetch<ApiResponse<ReactionEntry[]>>(
    `/domain-events/events/${encodeURIComponent(eventId)}/reactions`,
  );
}

/** Params for listDomainEventContracts(). */
export interface DomainEventContractsParams {
  publisher?: string;
}

/**
 * List materialized publisher-owned event contracts from
 * GET /api/domain-events/contracts (bu-6jv4m.8).
 */
export function listDomainEventContracts(
  params: DomainEventContractsParams = {},
): Promise<ApiResponse<ContractEntry[]>> {
  const query = new URLSearchParams();
  if (params.publisher) query.set("publisher", params.publisher);
  const qs = query.toString();
  return apiFetch<ApiResponse<ContractEntry[]>>(
    `/domain-events/contracts${qs ? `?${qs}` : ""}`,
  );
}

/** Params for getHealingDispatchEvents(). */
export interface HealingDispatchEventsParams {
  decision?: string;
  /** Same identity public.infra_conditions uses for source=infra_state (bu-ep4ks.3). */
  fingerprint?: string;
  offset?: number;
  limit?: number;
}

/**
 * List healing/QA-dispatch gate-decision events from
 * GET /api/healing/dispatch-events -- e.g. `decision=infra_condition_open`
 * rows record a QA finding suppressed by an active standing condition with
 * the same `fingerprint` (Gate 5.5, bu-27dxl.6.4).
 */
export function getHealingDispatchEvents(
  params: HealingDispatchEventsParams = {},
): Promise<PaginatedResponse<HealingDispatchEvent>> {
  const query = new URLSearchParams();
  if (params.decision) query.set("decision", params.decision);
  if (params.fingerprint) query.set("fingerprint", params.fingerprint);
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  const qs = query.toString();
  return apiFetch<PaginatedResponse<HealingDispatchEvent>>(
    `/healing/dispatch-events${qs ? `?${qs}` : ""}`,
  );
}

/**
 * Fetch the current (most recent) deployment plus recent deployment history
 * (bu-9r3hd.3/bu-hmdqz.1).
 *
 * Always returns HTTP 200 for a legitimately empty ledger; HTTP 503 is
 * reserved for an actual query failure. `commits_behind_available: false`
 * means the GitHub compare comparison failed -- treat as "unknown", not
 * "up to date".
 */
export function getDeploymentFacts(): Promise<ApiResponse<DeploymentFacts>> {
  return apiFetch<ApiResponse<DeploymentFacts>>("/system/deployments");
}

// ---------------------------------------------------------------------------
// Dashboard briefing — GET /api/dashboard/briefing
//
// Server-composed briefing (greeting + classified headline + LLM elaboration).
// See: openspec/changes/dashboard-overview-briefing/specs/dashboard-briefing/spec.md
// ---------------------------------------------------------------------------

/**
 * Fetch the dashboard briefing for the editorial Overview surface.
 *
 * The endpoint never raises to the caller: LLM failures fall through to a
 * templated paragraph and `source` reflects which path produced the
 * elaboration. The response is per-owner cached for 5 minutes server-side.
 */
export function getDashboardBriefing(): Promise<Briefing> {
  return apiFetch<ApiResponse<Briefing>>("/dashboard/briefing").then((response) => response.data);
}

// ---------------------------------------------------------------------------
// Chronicles editorial briefing (bu-i29ix)
// GET /api/chronicler/briefing | /attention | /kpi
// ---------------------------------------------------------------------------

interface ChroniclesEditorialParams {
  date?: string;
  tz?: string;
}

function _chroniclesQs(params: ChroniclesEditorialParams | undefined): string {
  const sp = new URLSearchParams();
  if (params?.date) sp.set("date", params.date);
  if (params?.tz) sp.set("tz", params.tz);
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

export function getChroniclesBriefing(
  params?: ChroniclesEditorialParams,
): Promise<ChroniclesBriefing> {
  return apiFetch<ChroniclesBriefing>(`/chronicler/briefing${_chroniclesQs(params)}`);
}

export function getChroniclesKpi(
  params?: ChroniclesEditorialParams,
): Promise<{ data: ChroniclesKpi; meta?: Record<string, unknown> }> {
  return apiFetch(`/chronicler/kpi${_chroniclesQs(params)}`);
}

// ---------------------------------------------------------------------------
// Finance butler (GET /api/finance/*)
// ---------------------------------------------------------------------------

/** List transactions with optional filters. */
export function getFinanceTransactions(
  params?: FinanceTransactionListParams,
): Promise<PaginatedResponse<FinanceTransaction>> {
  const sp = new URLSearchParams();
  if (params?.category) sp.set("category", params.category);
  if (params?.merchant) sp.set("merchant", params.merchant);
  if (params?.since) sp.set("since", params.since);
  if (params?.until) sp.set("until", params.until);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<FinanceTransaction>>(
    qs ? `/finance/transactions?${qs}` : "/finance/transactions",
  );
}

/** List subscriptions with optional status filter. */
export function getFinanceSubscriptions(
  params?: FinanceSubscriptionListParams,
): Promise<PaginatedResponse<FinanceSubscription>> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set("status", params.status);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<FinanceSubscription>>(
    qs ? `/finance/subscriptions?${qs}` : "/finance/subscriptions",
  );
}

/** Read state-only Finance recurrence measurability. */
export function getFinanceExpectedSignals(): Promise<FinanceExpectedSignalsResponse> {
  return apiFetch<FinanceExpectedSignalsResponse>("/finance/expected-signals");
}

/** List the forward obligation ledger (bu-8cdl1.10): warn-by dates,
 * cancellation-door status, and pre-charge price-change flags per
 * subscription. Explicitly degraded (never a fabricated all-clear) when the
 * ledger read fails. */
export function getFinanceObligations(): Promise<FinanceObligationsResponse> {
  return apiFetch<FinanceObligationsResponse>("/finance/obligations");
}

/** List upcoming bills with urgency classification. */
export function getFinanceUpcomingBills(
  params?: FinanceUpcomingBillsParams,
): Promise<FinanceUpcomingBillsResponse> {
  const sp = new URLSearchParams();
  if (params?.days_ahead != null) sp.set("days_ahead", String(params.days_ahead));
  if (params?.include_overdue != null) sp.set("include_overdue", String(params.include_overdue));
  const qs = sp.toString();
  return apiFetch<FinanceUpcomingBillsResponse>(
    qs ? `/finance/upcoming-bills?${qs}` : "/finance/upcoming-bills",
  );
}

/** Aggregate spending summary over a date range. */
export function getFinanceSpendingSummary(
  params?: FinanceSpendingSummaryParams,
): Promise<FinanceSpendingSummary> {
  const sp = new URLSearchParams();
  if (params?.start_date) sp.set("start_date", params.start_date);
  if (params?.end_date) sp.set("end_date", params.end_date);
  if (params?.group_by) sp.set("group_by", params.group_by);
  const qs = sp.toString();
  return apiFetch<FinanceSpendingSummary>(
    qs ? `/finance/spending-summary?${qs}` : "/finance/spending-summary",
  );
}

/** List financial accounts with an optional type filter. */
export function getFinanceAccounts(
  params?: FinanceAccountListParams,
): Promise<PaginatedResponse<FinanceAccount>> {
  const sp = new URLSearchParams();
  if (params?.type) sp.set("type", params.type);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<FinanceAccount>>(
    qs ? `/finance/accounts?${qs}` : "/finance/accounts",
  );
}

/**
 * Apply bulk metadata overlay (normalized_merchant / inferred_category) to
 * transaction facts matching each op's ILIKE merchant pattern.
 * PATCH /api/finance/transactions/bulk-metadata.
 */
export function patchFinanceBulkMetadata(
  request: FinanceBulkUpdateRequest,
): Promise<FinanceBulkUpdateResponse> {
  return apiFetch<FinanceBulkUpdateResponse>("/finance/transactions/bulk-metadata", {
    method: "PATCH",
    body: JSON.stringify(request),
  });
}

// ---------------------------------------------------------------------------
// Travel butler endpoints (bu-0eac9)
// GET /api/travel/trips | /trips/{id} | /upcoming
// ---------------------------------------------------------------------------

/** List trips with optional status and date range filters, paginated. */
export function getTravelTrips(
  params?: TravelTripsParams,
): Promise<TravelTripsResponse> {
  const sp = new URLSearchParams();
  if (params?.status) sp.set("status", params.status);
  if (params?.from_date) sp.set("from_date", params.from_date);
  if (params?.to_date) sp.set("to_date", params.to_date);
  if (params?.offset != null) sp.set("offset", String(params.offset));
  if (params?.limit != null) sp.set("limit", String(params.limit));
  const qs = sp.toString();
  return apiFetch<TravelTripsResponse>(qs ? `/travel/trips?${qs}` : "/travel/trips");
}

/** Fetch full trip summary (legs, accommodations, reservations, docs, timeline, alerts). */
export function getTravelTripSummary(tripId: string): Promise<TravelTripSummary> {
  return apiFetch<TravelTripSummary>(`/travel/trips/${encodeURIComponent(tripId)}`);
}

/** Fetch upcoming travel with urgency-ranked pre-trip action items. */
export function getTravelUpcoming(withinDays?: number): Promise<TravelUpcomingModel> {
  const qs = withinDays != null ? `?within_days=${withinDays}` : "";
  return apiFetch<TravelUpcomingModel>(`/travel/upcoming${qs}`);
}

/** Fetch documents expiring within the given look-ahead window (default: 180 days). */
export function getTravelExpiringDocuments(
  days?: number,
): Promise<TravelExpiringDocumentsResponse> {
  const qs = days != null ? `?days=${days}` : "";
  return apiFetch<TravelExpiringDocumentsResponse>(`/travel/documents/expiring${qs}`);
}

// ---------------------------------------------------------------------------
// Home butler endpoints
// ---------------------------------------------------------------------------

export function getHomeSnapshotStatus(): Promise<HomeSnapshotStatus> {
  return apiFetch<HomeSnapshotStatus>("/home/snapshot-status");
}

/** Fetch the saved Home atmosphere location and the latest feed health. */
export function getHomeAtmosphereCurrent(): Promise<HomeAtmosphereCurrentResponse> {
  return apiFetch<HomeAtmosphereCurrentResponse>("/home/atmosphere/current");
}

/** Save Home atmosphere coordinates for the next scheduled feed refresh. */
export function updateHomeAtmosphereLocation(
  coordinates: HomeAtmosphereLocationUpdate,
): Promise<HomeAtmosphereLocationUpdate> {
  return apiFetch<HomeAtmosphereLocationUpdate>("/home/atmosphere/location", {
    method: "PATCH",
    body: JSON.stringify(coordinates),
  });
}

export function getHomeDevices(params?: {
  domain?: string;
  area?: string;
  health?: "healthy" | "offline";
  page?: number;
  page_size?: number;
}): Promise<HomeDeviceInventoryResponse> {
  const sp = new URLSearchParams();
  if (params?.domain) sp.set("domain", params.domain);
  if (params?.area) sp.set("area", params.area);
  if (params?.health) sp.set("health", params.health);
  if (params?.page != null) sp.set("page", String(params.page));
  if (params?.page_size != null) sp.set("page_size", String(params.page_size));
  const qs = sp.toString();
  return apiFetch<HomeDeviceInventoryResponse>(`/home/devices${qs ? `?${qs}` : ""}`);
}

export function getHomeMaintenance(params?: {
  category?: string;
  status?: "overdue" | "due" | "upcoming" | "ok";
}): Promise<HomeMaintenanceItem[]> {
  const sp = new URLSearchParams();
  if (params?.category) sp.set("category", params.category);
  if (params?.status) sp.set("status", params.status);
  const qs = sp.toString();
  return apiFetch<HomeMaintenanceItem[]>(`/home/maintenance${qs ? `?${qs}` : ""}`);
}

export function getHomeEnergy(params?: {
  period?: "day" | "hour";
  start?: string;
  end?: string;
}): Promise<HomeEnergyDataPoint[]> {
  const sp = new URLSearchParams();
  if (params?.period) sp.set("period", params.period);
  if (params?.start) sp.set("start", params.start);
  if (params?.end) sp.set("end", params.end);
  const qs = sp.toString();
  return apiFetch<HomeEnergyDataPoint[]>(`/home/energy${qs ? `?${qs}` : ""}`);
}

export function getHomeEnergyTopConsumers(params?: {
  start?: string;
  end?: string;
}): Promise<HomeTopConsumer[]> {
  const sp = new URLSearchParams();
  if (params?.start) sp.set("start", params.start);
  if (params?.end) sp.set("end", params.end);
  const qs = sp.toString();
  return apiFetch<HomeTopConsumer[]>(`/home/energy/top-consumers${qs ? `?${qs}` : ""}`);
}

export function getHomeCommandLog(params?: {
  limit?: number;
  domain?: string;
}): Promise<{ data: HomeCommandLogEntry[]; meta?: Record<string, unknown> }> {
  const sp = new URLSearchParams();
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.domain) sp.set("domain", params.domain);
  const qs = sp.toString();
  return apiFetch<{ data: HomeCommandLogEntry[]; meta?: Record<string, unknown> }>(
    `/home/command-log${qs ? `?${qs}` : ""}`,
  );
}

// ---------------------------------------------------------------------------
// Phase 7 — butler management (§9.2)
// ---------------------------------------------------------------------------

/** GET /api/butlers/{name}/prompt — current versioned system prompt. */
export function getButlerPrompt(name: string): Promise<ApiResponse<PromptVersion>> {
  return apiFetch<ApiResponse<PromptVersion>>(`/butlers/${name}/prompt`);
}

/** GET /api/butlers/{name}/prompt/effective — protected composed prompt + drift truth. */
export function getButlerEffectivePrompt(
  name: string,
): Promise<ApiResponse<ButlerEffectivePrompt>> {
  return apiFetch<ApiResponse<ButlerEffectivePrompt>>(
    `/butlers/${encodeURIComponent(name)}/prompt/effective`,
  );
}

/** PUT /api/butlers/{name}/prompt — update prompt, snapshots prior version. */
export function updateButlerPrompt(
  name: string,
  body: PromptUpdateRequest,
): Promise<ApiResponse<PromptVersion>> {
  return apiFetch<ApiResponse<PromptVersion>>(`/butlers/${name}/prompt`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** GET /api/butlers/{name}/prompt/history — version history newest-first. */
export function getButlerPromptHistory(
  name: string,
  params?: { limit?: number; offset?: number },
): Promise<PaginatedResponse<PromptVersion>> {
  const sp = new URLSearchParams();
  if (params?.limit != null) sp.set("limit", String(params.limit));
  if (params?.offset != null) sp.set("offset", String(params.offset));
  const qs = sp.toString();
  return apiFetch<PaginatedResponse<PromptVersion>>(
    `/butlers/${name}/prompt/history${qs ? `?${qs}` : ""}`,
  );
}

/** GET /api/butlers/{name}/memory-access — memory tier access metadata. */
export function getButlerMemoryAccess(name: string): Promise<ApiResponse<MemoryAccess>> {
  return apiFetch<ApiResponse<MemoryAccess>>(`/butlers/${name}/memory-access`);
}

/** POST /api/butlers/{name}/kill — initiate graceful shutdown. */
export function killButler(name: string, body: KillRequest): Promise<ApiResponse<KillResponse>> {
  return apiFetch<ApiResponse<KillResponse>>(`/butlers/${name}/kill`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------------------
// Secrets v2 — breaks catalogue (bu-qo3sf)
// ---------------------------------------------------------------------------

import type { BreaksCatalogueParams, BreaksCatalogueResponse } from "./types.ts";

/**
 * GET /api/secrets/breaks-catalogue
 *
 * Returns the list of butler features that depend on a given provider's
 * credential. When `?provider=` is omitted the full catalogue is returned.
 *
 * Response shape: BreaksCatalogueResponse (data: BreakEntry[], meta carries
 * the degraded-envelope `catalogue_available` flag).
 * When provider is omitted, meta.by_provider contains entries keyed by provider.
 */
export function getBreaksCatalogue(
  params?: BreaksCatalogueParams,
): Promise<BreaksCatalogueResponse> {
  const qs = params?.provider
    ? `?provider=${encodeURIComponent(params.provider)}`
    : "";
  return apiFetch<BreaksCatalogueResponse>(`/secrets/breaks-catalogue${qs}`);
}

// ---------------------------------------------------------------------------
// Secrets v2 — user credential mutations [bu-f1loa]
// ---------------------------------------------------------------------------

/** Response payload for POST /api/secrets/user/<provider>/reauthorize. */
export interface UserReauthorizeResponse {
  redirect_url: string;
}

/**
 * POST /api/secrets/user/<provider>/reauthorize?identity=<uuid>
 *
 * Initiates an OAuth reauthorization dance for a user-scoped credential.
 * Returns a redirect_url that the caller should navigate to; the OAuth
 * callback will redirect back to /secrets?focus=u:<provider>&toast=connected
 * on success.
 *
 * Spec: redesign-secrets-passport §User credential mutations
 */
export function reauthorizeUserCredential(
  provider: string,
  identity: string,
): Promise<ApiResponse<UserReauthorizeResponse>> {
  const qs = `?identity=${encodeURIComponent(identity)}`;
  return apiFetch<ApiResponse<UserReauthorizeResponse>>(
    `/secrets/user/${encodeURIComponent(provider)}/reauthorize${qs}`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Secrets v2 — inventory (bu-nrgk9)
// ---------------------------------------------------------------------------

import type {
  SecretsInventoryData,
  SecretsInventoryMeta,
  SecretsInventoryParams,
} from "./types.ts";

/** Full inventory response envelope from GET /api/secrets/inventory. */
export interface SecretsInventoryResponse {
  data: SecretsInventoryData;
  meta: SecretsInventoryMeta;
}

/**
 * GET /api/secrets/inventory?identity=<uuid>
 *
 * Returns the aggregated credential inventory for the /secrets passport page:
 * CLI runtime tokens, system secrets, and user (OAuth/token/key) credentials.
 *
 * When `identity` is provided, the `user` array is filtered to that entity.
 * When omitted, the owner entity is used (projection-lens semantics).
 *
 * Response shape: ApiResponse<InventoryData>
 */
export function getSecretsInventory(
  params?: SecretsInventoryParams,
): Promise<SecretsInventoryResponse> {
  const qs =
    params?.identity
      ? `?identity=${encodeURIComponent(params.identity)}`
      : "";
  return apiFetch<SecretsInventoryResponse>(`/secrets/inventory${qs}`);
}

// ---------------------------------------------------------------------------
// Secrets v2 — per-credential reads (bu-ayp6v.1)
// ---------------------------------------------------------------------------

import type {
  SecretsAuditEvent,
  SecretsAuditParams,
  SecretsCliDetail,
  SecretsProbeAllResponse,
  SecretsProbeResult,
  SecretsSystemCredentialDetail,
  SecretsUserDetail,
} from "./types.ts";

/**
 * GET /api/secrets/user/<provider>?identity=<uuid>
 *
 * Returns the full evidence payload for a single user-scoped credential.
 * Raw values are NEVER returned — fingerprint + evidence only.
 *
 * Returns 404 when no matching credential exists.
 */
export function getUserCredential(
  provider: string,
  identity?: string,
): Promise<ApiResponse<SecretsUserDetail>> {
  const qs = identity ? `?identity=${encodeURIComponent(identity)}` : "";
  return apiFetch<ApiResponse<SecretsUserDetail>>(
    `/secrets/user/${encodeURIComponent(provider)}${qs}`,
  );
}

/**
 * GET /api/secrets/system/<key>
 *
 * Returns the content-blind evidence payload for a single system-scoped
 * credential. Raw values are NEVER returned — fingerprint + evidence only,
 * with probe and audit free text dropped server-side.
 *
 * Returns 404 when no matching credential exists.
 */
export function getSystemCredential(
  key: string,
): Promise<ApiResponse<SecretsSystemCredentialDetail>> {
  return apiFetch<ApiResponse<SecretsSystemCredentialDetail>>(
    `/secrets/system/${encodeURIComponent(key)}`,
  );
}

/**
 * GET /api/secrets/cli/<id>
 *
 * Returns the content-blind evidence payload for a single CLI runtime token.
 * Raw values are NEVER returned — fingerprint + evidence only, with capability
 * categories in place of raw scopes.
 *
 * Returns 404 when no matching token exists.
 */
export function getCliCredential(id: string): Promise<ApiResponse<SecretsCliDetail>> {
  return apiFetch<ApiResponse<SecretsCliDetail>>(
    `/secrets/cli/${encodeURIComponent(id)}`,
  );
}

/**
 * GET /api/secrets/audit/<scope>/<key>?limit=<n>
 *
 * Returns recent audit events for a single credential.
 * `scope` must be one of "user", "system", or "cli".
 * `key` is the provider/secret-key/cli-id for the credential.
 *
 * Timestamps in `ts` are pre-formatted server-side
 * (e.g. "14:21 today", "yesterday 09:08").
 *
 * meta.deep_link points to the full audit log page for this credential.
 */
export function getCredentialAudit(
  scope: "user" | "system" | "cli",
  key: string,
  params?: SecretsAuditParams,
): Promise<ApiResponse<SecretsAuditEvent[]>> {
  const qs = params?.limit != null ? `?limit=${String(params.limit)}` : "";
  return apiFetch<ApiResponse<SecretsAuditEvent[]>>(
    `/secrets/audit/${encodeURIComponent(scope)}/${encodeURIComponent(key)}${qs}`,
  );
}

// ---------------------------------------------------------------------------
// Secrets v2 — user credential mutations (bu-ayp6v.1)
// ---------------------------------------------------------------------------

import type {
  SecretsDisconnectStatus,
  SecretsRotateUserRequest,
} from "./types.ts";

/**
 * POST /api/secrets/user/<provider>/rotate?identity=<uuid>
 *
 * Rotates (replaces) the stored value for a user-scoped credential.
 * Attempts to revoke the old OAuth token at the provider after the local
 * DB update (fire-and-forget; rotation still succeeds on revoke failure).
 * Writes a "rotated" audit row.
 *
 * Returns ApiResponse<SecretsUserDetail> (updated credential).
 * Returns 404 when no matching credential exists.
 */
export function rotateUserCredential(
  provider: string,
  body: SecretsRotateUserRequest,
  identity?: string,
): Promise<ApiResponse<SecretsUserDetail>> {
  const qs = identity ? `?identity=${encodeURIComponent(identity)}` : "";
  return apiFetch<ApiResponse<SecretsUserDetail>>(
    `/secrets/user/${encodeURIComponent(provider)}/rotate${qs}`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * POST /api/secrets/user/<provider>/disconnect?identity=<uuid>
 *
 * Disconnects (removes) a user-scoped credential.
 * Hard-deletes the matching entity_info row.
 * Writes a "disconnected" audit row.
 *
 * Returns ApiResponse<SecretsDisconnectStatus>.
 * Returns 404 when no matching credential exists.
 */
export function disconnectUserCredential(
  provider: string,
  identity?: string,
): Promise<ApiResponse<SecretsDisconnectStatus>> {
  const qs = identity ? `?identity=${encodeURIComponent(identity)}` : "";
  return apiFetch<ApiResponse<SecretsDisconnectStatus>>(
    `/secrets/user/${encodeURIComponent(provider)}/disconnect${qs}`,
    { method: "POST" },
  );
}

/**
 * POST /api/secrets/user/<provider>/probe?identity=<uuid>
 *
 * Probes a user-scoped credential and records the test result.
 * For supported providers (Google OAuth, GitHub PAT) makes a live verify call;
 * falls back to local-state check for others.
 * Writes to secret_probe_log + updates entity_info test-state columns
 * in one transaction.
 *
 * Returns ApiResponse<SecretsProbeResult> with the probe outcome.
 * Returns 404 when no matching credential exists.
 */
export function probeUserCredential(
  provider: string,
  identity?: string,
): Promise<ApiResponse<SecretsProbeResult>> {
  const qs = identity ? `?identity=${encodeURIComponent(identity)}` : "";
  return apiFetch<ApiResponse<SecretsProbeResult>>(
    `/secrets/user/${encodeURIComponent(provider)}/probe${qs}`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Secrets v2 — system credential mutations (bu-ayp6v.1)
// ---------------------------------------------------------------------------

// SecretsSystemCredentialDetail is imported by the read block above; the
// write route publishes the same payload.
import type { SecretsSystemDeleteStatus, SecretsSystemSetRequest } from "./types.ts";

/**
 * POST /api/secrets/system/<key>
 *
 * Sets (first-time create), rotates (updates existing), or overrides
 * (per-butler) a system credential.
 *
 * body.target = "shared" → writes to the switchboard butler schema.
 * body.target = "<butler>" → creates a per-butler override row.
 *
 * Audit actions: "set" (first-time), "rotated" (existing), "overrode" (override).
 *
 * Returns ApiResponse<SecretsSystemCredentialDetail> (updated) — the same
 * content-blind payload the GET route publishes for the row, so no probe
 * message, audit note, or breaks entry rides back on the write.
 * Returns 404 when target is a butler name that is not registered.
 */
export function setSystemCredential(
  key: string,
  body: SecretsSystemSetRequest,
): Promise<ApiResponse<SecretsSystemCredentialDetail>> {
  return apiFetch<ApiResponse<SecretsSystemCredentialDetail>>(
    `/secrets/system/${encodeURIComponent(key)}`,
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * POST /api/secrets/system/<key>/probe
 *
 * Probes a system credential and records the test result.
 * Derives the probe outcome from local state (no external provider calls).
 * Rate-limited to 1 call per 5 s per key (in-process guard).
 *
 * Returns ApiResponse<SecretsProbeResult>.
 * Returns 404 when no credential exists for the given key.
 * Returns 429 when the rate limit is exceeded.
 */
export function probeSystemCredential(key: string): Promise<ApiResponse<SecretsProbeResult>> {
  return apiFetch<ApiResponse<SecretsProbeResult>>(
    `/secrets/system/${encodeURIComponent(key)}/probe`,
    { method: "POST" },
  );
}

/**
 * POST /api/secrets/probe-all
 *
 * Sweeps every probeable credential (system, user, cli-auth) and returns a
 * per-row outcome. Dispatches through the exact same probe_* functions as a
 * manual per-row click, serially with a per-provider circuit breaker — see
 * butlers.jobs.secrets_staleness for the engine.
 *
 * Returns ApiResponse<SecretsProbeAllResponse>.
 * Returns 429 when a sweep is already in progress.
 */
export function probeAllCredentials(): Promise<ApiResponse<SecretsProbeAllResponse>> {
  return apiFetch<ApiResponse<SecretsProbeAllResponse>>("/secrets/probe-all", {
    method: "POST",
  });
}

/**
 * DELETE /api/secrets/system/<key>?target=<butler|shared>
 *
 * Removes a system credential row.
 * target="shared" → deletes the shared (switchboard) row; audit "disconnected".
 * target="<butler>" → deletes the per-butler override row; audit "revoked".
 *
 * Returns ApiResponse<SecretsSystemDeleteStatus>.
 * Returns 404 when the key does not exist or the target butler is not registered.
 */
export function deleteSystemCredential(
  key: string,
  target: "shared" | string = "shared",
): Promise<ApiResponse<SecretsSystemDeleteStatus>> {
  const qs = `?target=${encodeURIComponent(target)}`;
  return apiFetch<ApiResponse<SecretsSystemDeleteStatus>>(
    `/secrets/system/${encodeURIComponent(key)}${qs}`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Secrets v2 — CLI runtime mutations (bu-ayp6v.1)
// ---------------------------------------------------------------------------

import type { SecretsCliRotateResult, SecretsCliRevokeResult, SecretsCliReauthorizeResult } from "./types.ts";

/**
 * POST /api/secrets/cli/<id>/rotate
 *
 * Persists or rotates the secret value for a CLI runtime token.
 *
 * When `value` is supplied (non-empty), that exact owner-pasted value is
 * persisted verbatim — it is NOT replaced by a server-generated random one,
 * and it works even for a never_set provider (first-time save). When `value`
 * is omitted, the server generates a fresh random value (true rotate).
 *
 * The raw value is returned EXACTLY ONCE in this response.
 * No GET endpoint exposes raw values — this is the sole opportunity to copy
 * the value into local config.
 *
 * Returns ApiResponse<SecretsCliRotateResult> with {fingerprint, value}.
 */
export function rotateCliCredential(
  id: string,
  value?: string,
): Promise<ApiResponse<SecretsCliRotateResult>> {
  return apiFetch<ApiResponse<SecretsCliRotateResult>>(
    `/secrets/cli/${encodeURIComponent(id)}/rotate`,
    {
      method: "POST",
      ...(value !== undefined ? { body: JSON.stringify({ value }) } : {}),
    },
  );
}

/**
 * POST /api/secrets/cli/<id>/revoke
 *
 * Revokes (deletes) a CLI runtime token.
 * Hard-deletes the butler_secrets row (category='cli').
 * Writes a "disconnected" audit row.
 *
 * Returns ApiResponse<SecretsCliRevokeResult>.
 * Returns 404 when no matching CLI token exists.
 */
export function revokeCliCredential(id: string): Promise<ApiResponse<SecretsCliRevokeResult>> {
  return apiFetch<ApiResponse<SecretsCliRevokeResult>>(
    `/secrets/cli/${encodeURIComponent(id)}/revoke`,
    { method: "POST" },
  );
}

/**
 * POST /api/secrets/cli/<id>/reauthorize
 *
 * Initiates (or resumes) re-authentication for a device-code or api-key CLI
 * runtime credential.  Writes an 'attempted' audit row.
 *
 * device_code response: { auth_mode: "device_code", session_id, auth_url,
 *   device_code, message } — poll GET /api/cli-auth/sessions/{session_id}.
 * api_key response: { auth_mode: "api_key", env_var, prompt } — render
 *   the key-entry form and submit via PUT /api/cli-auth/{provider}/api-key.
 *
 * Returns 404 when <id> is not a known CLI auth provider.
 *
 * Spec: bu-ayp6v.10 reauthorize bridge
 */
export function reauthorizeCliCredential(
  id: string,
): Promise<ApiResponse<SecretsCliReauthorizeResult>> {
  return apiFetch<ApiResponse<SecretsCliReauthorizeResult>>(
    `/secrets/cli/${encodeURIComponent(id)}/reauthorize`,
    { method: "POST" },
  );
}

// ---------------------------------------------------------------------------
// Timeline saved views (bu-vgj88)
// ---------------------------------------------------------------------------

/**
 * GET /api/timeline/saved-views
 *
 * Returns all persisted custom saved views, newest first.
 * Returns an empty list when none exist.
 * Returns 503 when the shared database is unavailable.
 */
export function listTimelineSavedViews(): Promise<ApiResponse<TimelineSavedViewEntry[]>> {
  return apiFetch<ApiResponse<TimelineSavedViewEntry[]>>("/timeline/saved-views");
}

/**
 * POST /api/timeline/saved-views
 *
 * Creates a new saved view. Returns the created entry (HTTP 201).
 */
export function createTimelineSavedView(
  body: TimelineSavedViewCreateRequest,
): Promise<TimelineSavedViewEntry> {
  return apiFetch<TimelineSavedViewEntry>("/timeline/saved-views", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

/**
 * PATCH /api/timeline/saved-views/{id}
 *
 * Updates name and/or filter_spec of an existing saved view.
 * Returns 404 when the view does not exist.
 */
export function updateTimelineSavedView(
  id: string,
  body: TimelineSavedViewUpdateRequest,
): Promise<TimelineSavedViewEntry> {
  return apiFetch<TimelineSavedViewEntry>(`/timeline/saved-views/${encodeURIComponent(id)}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });
}

/**
 * DELETE /api/timeline/saved-views/{id}
 *
 * Deletes a saved view. Returns undefined on success (HTTP 204).
 * Returns 404 when the view does not exist.
 */
export function deleteTimelineSavedView(id: string): Promise<void> {
  return apiFetch<void>(`/timeline/saved-views/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}


export function getIdentityCandidates(entityId: string): Promise<{ facts: CandidateIdentityFact[] }> {
  return apiFetch(`/relationship/entities/${encodeURIComponent(entityId)}/identity-candidates`);
}

export function decideIdentityCandidate(entityId: string, factId: string, decision: "adopt" | "reject"):
  Promise<{ fact_id: string; decision: string; decided_at: string; replayed: boolean }> {
  return apiFetch(`/relationship/entities/${encodeURIComponent(entityId)}/identity-facts/${encodeURIComponent(factId)}/${decision}`,
    { method: "POST" });
}

export function getIdentityDecision(entityId: string, factId: string): Promise<{
  fact_id: string; decision: "adopt" | "reject"; decided_at: string; replayed: boolean;
}> {
  return apiFetch(`/relationship/entities/${encodeURIComponent(entityId)}/identity-facts/${encodeURIComponent(factId)}/decision`);
}

export function getBackgroundJobFacts(): Promise<ApiResponse<BackgroundJobFacts>> {
  return apiFetch("/system/background-jobs");
}
