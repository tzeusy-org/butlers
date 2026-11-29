/**
 * Calendar workspace: an operator view over the user's provider calendars and
 * the butlers' scheduled tasks and reminders. Provider events are read-only
 * here (owner decision bu-kf3n4i = A); butlers and chat keep the calendar
 * writes through the calendar MCP tools. The page composes the data hooks in
 * `pages/calendar/` with the header, toolbar, canvas and dialogs.
 */

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { format } from "date-fns";

import { CalendarAgendaView } from "@/components/calendar/CalendarAgendaView";
import { CalendarDocketPanel } from "@/components/calendar/CalendarDocketPanel";
import { CalendarProposalsPanel } from "@/components/calendar/CalendarProposalsPanel";
import { CalendarQuarantinePanel } from "@/components/calendar/CalendarQuarantinePanel";
import { CalendarTimeAsksStrip } from "@/components/calendar/CalendarTimeAsksStrip";
import { CalendarResponsePanelView } from "@/components/calendar/CalendarResponsePanel";
import { NeedsYouQueue } from "@/components/calendar/NeedsYouQueue";
import { useOfferTimeAsk, useOpenTimeAsk, useTimeAsks, useWithdrawTimeAsk } from "@/hooks/use-time-asks";
import { useInvitationResponses } from "@/components/calendar/use-invitation-responses";
import { CalendarVerdictOpener } from "@/components/calendar/CalendarVerdictOpener";
import { DayBriefingCard } from "@/components/calendar/DayBriefingCard";
import { SourceDegradedNote } from "@/components/ui/query-boundary";
import { scrollHourFor } from "@/lib/calendar-doors";
import { HOUR_HEIGHT_PX } from "@/lib/calendar-grid";
import { CalendarActivityPanel } from "@/pages/calendar/CalendarActivityPanel";
import { CalendarCanvas } from "@/pages/calendar/CalendarCanvas";
import { CalendarConflictRadar } from "@/pages/calendar/CalendarConflictRadar";
import { CalendarEntryDetailPanel } from "@/pages/calendar/CalendarEntryDetailPanel";
import { CalendarHeader } from "@/pages/calendar/CalendarHeader";
import { CalendarSearchPalette } from "@/pages/calendar/CalendarSearchPalette";
import { CalendarToolbar } from "@/pages/calendar/CalendarToolbar";
import { ButlerEventDialog } from "@/pages/calendar/ButlerEventDialog";
import { QuickAddBar } from "@/pages/calendar/QuickAddBar";
import { SourcesDialog } from "@/pages/calendar/SourcesDialog";
import { useButlerEventEditor } from "@/pages/calendar/use-butler-event-editor";
import { useButlerLaneActions } from "@/pages/calendar/use-butler-lane-actions";
import { useCalendarCommands } from "@/pages/calendar/use-calendar-commands";
import { useCalendarContextData } from "@/pages/calendar/use-calendar-context-data";
import { AUDIT_PAGE_SIZE, useCalendarPanels } from "@/pages/calendar/use-calendar-panels";
import { useCalendarSync } from "@/pages/calendar/use-calendar-sync";
import {
  useCalendarUrlState,
  useSourceSelectionGuard,
} from "@/pages/calendar/use-calendar-url-state";
import { useCalendarWorkspaceData } from "@/pages/calendar/use-calendar-workspace-data";
import { usePendingMeetingDebriefs } from "@/hooks/use-meeting-debriefs";
import { useConflictResolution } from "@/pages/calendar/use-conflict-resolution";
import { useNeedsYouQueue } from "@/pages/calendar/use-needs-you-queue";
import { useChangesSeenCursor } from "@/pages/calendar/use-changes-seen-cursor";
import { useCalendarChanges } from "@/hooks/use-calendar-workspace";
import { useEntrySelection } from "@/pages/calendar/use-entry-selection";
import { useQuickAddCreate } from "@/pages/calendar/use-quick-add-create";
import { headlineLabel } from "@/pages/calendar/workspace-model";
import { overlayFreshnessNotes } from "@/lib/calendar-overlays";

export default function CalendarWorkspacePage() {
  const {
    view,
    range,
    anchor,
    selectedSourceKey,
    selectedCalendarId,
    selectedStatus,
    selectedSourceType,
    overlaysEnabled,
    entryParam,
    updateQuery,
  } = useCalendarUrlState();
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

  const data = useCalendarWorkspaceData({
    view,
    range,
    anchor,
    timezone,
    selectedSourceKey,
    selectedCalendarId,
    selectedStatus,
    selectedSourceType,
  });
  const {
    metaQuery,
    connectedSources,
    freshnessPlaque,
    defaultTimezone,
    start,
    end,
    queryStart,
    queryEnd,
    userSources,
    sourceControls,
    workspaceQuery,
    entries,
    availableButlers,
  } = data;
  const context = useCalendarContextData({
    range,
    queryStart,
    queryEnd,
    timezone,
    overlaysEnabled,
    workspaceFetching: workspaceQuery.isFetching,
  });
  const panels = useCalendarPanels({ queryStart, queryEnd, timezone });
  const debriefsQuery = usePendingMeetingDebriefs();
  const sync = useCalendarSync();
  const queryClient = useQueryClient();
  const selection = useEntrySelection({
    entries,
    workspaceFetching: workspaceQuery.isFetching,
    updateQuery,
    entryParam,
  });
  const butlerEditor = useButlerEventEditor({ timezone, availableButlers });
  const { butlerMutation, openButlerCreateDialog } = butlerEditor;
  const laneActions = useButlerLaneActions(butlerMutation, defaultTimezone);
  const quickAdd = useQuickAddCreate({
    submittableCalendars: data.submittableCalendars,
    selectedSourceKey,
    defaultTimezone,
  });

  const timeAsksQuery = useTimeAsks();
  const previewTimeAsk = useOpenTimeAsk();
  const offerTimeAsk = useOfferTimeAsk();
  const withdrawTimeAsk = useWithdrawTimeAsk();
  const [timeAskComposerOpen, setTimeAskComposerOpen] = useState(false);
  // No data (loading or failed) means no hold overlays; the strip shows the degraded note.
  const timeAskPage = timeAsksQuery.isError ? undefined : timeAsksQuery.data;
  const timeAskItems = Array.isArray(timeAskPage?.items) ? timeAskPage.items : [];
  const timeAskHolds = timeAskItems.flatMap((ask) =>
    ask.slots
      .filter((slot) => slot.hold_state === "placed")
      .map((slot) => ({
        key: `${ask.id}-${slot.slot_no}`,
        label: `Held for ${ask.counterparty_name.split(" ")[0]} ${slot.slot_no}/${ask.slots.length}`,
        start_at: slot.start_at,
        end_at: slot.end_at,
      })),
  );
  const [sourcesDialogOpen, setSourcesDialogOpen] = useState(false);
  const [agendaOpen, setAgendaOpen] = useState(false);
  const { selectedEntry, searchOpen, setSearchOpen } = selection;

  useSourceSelectionGuard({
    view,
    selectedSourceKey,
    selectedCalendarId,
    userSources,
    updateQuery,
  });
  useCalendarCommands({
    view,
    range,
    anchor,
    updateQuery,
    openButlerCreateDialog: () => openButlerCreateDialog(),
    openSearch: () => setSearchOpen(true),
    openTimeAskComposer: () => setTimeAskComposerOpen(true),
  });

  // Scroll the time grid to the default hour when it mounts or the window moves, or to a
  // `time=HH:mm` deep link (a verdict door to a free window).
  const timeGridRef = useRef<HTMLDivElement>(null);
  const [timeSearchParams] = useSearchParams();
  const timeParam = timeSearchParams.get("time");
  useEffect(() => {
    if ((range === "week" || range === "day") && timeGridRef.current) {
      timeGridRef.current.scrollTop = scrollHourFor(timeParam) * HOUR_HEIGHT_PX;
    }
  }, [range, anchor, timeParam]);

  const { invitationsQuery, overlaysQuery, dayBriefingQuery } = context;
  const overlayNotes = overlayFreshnessNotes(
    overlaysQuery.data?.data.overlay_freshness,
    defaultTimezone,
  );
  const responses = useInvitationResponses({
    entries: context.invitations ?? [],
    onObserved: (receipt) => {
      if (receipt.status === "applied" && receipt.projection_available) {
        void queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] });
        void queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] });
        void queryClient.invalidateQueries({ queryKey: ["calendar-workspace-audit"] });
      }
    },
    unavailable:
      !context.invitationsAvailable || invitationsQuery.isPending || invitationsQuery.isPlaceholderData,
  });
  const changesCursor = useChangesSeenCursor();
  const changesQuery = useCalendarChanges(changesCursor.since);
  const [overlapSelected, setOverlapSelected] = useState(false);
  const conflictResolution = useConflictResolution({ start: queryStart, end: queryEnd });
  const needsYou = useNeedsYouQueue({
    invitations: {
      rows: context.invitations,
      complete:
        context.invitationsAvailable &&
        !invitationsQuery.isError &&
        (context.invitationSourcesDegraded?.length ?? 0) === 0 &&
        !invitationsQuery.hasNextPage,
    },
    conflicts: {
      rows: context.conflictIssues,
      complete: context.radarEnabled && !context.conflictsQuery.isError && context.conflictsAvailable,
      notRead: !context.radarEnabled,
    },
    proposals: { rows: panels.proposalRows, complete: !panels.proposalsError },
    changes: {
      rows: changesQuery.data?.data.changes,
      complete:
        !changesQuery.isError &&
        changesQuery.data?.data.changes_available === true &&
        !changesQuery.data.data.truncated,
    },
    debriefs: {
      rows: debriefsQuery.data?.debriefs,
      complete: !debriefsQuery.isError && debriefsQuery.data?.debriefs_available === true,
    },
  });
  const dayBriefing = dayBriefingQuery.data?.data;
  const canvasHidden = panels.activityOpen || panels.proposalsOpen || panels.docketOpen;

  return (
    <div className="flex h-full flex-col overflow-hidden" data-shell-scroll-owner="route">
      <CalendarHeader
        view={view}
        range={range}
        timezone={timezone}
        anchor={anchor}
        start={start}
        end={end}
        entryCount={entries.length}
        sync={sync}
        hiddenSourceCount={sourceControls.hiddenSources.size}
        butlerPending={butlerMutation.isPending}
        onSearch={() => setSearchOpen(true)}
        onAgenda={() => setAgendaOpen(true)}
        onSources={() => setSourcesDialogOpen(true)}
        onCreateButlerEvent={() => openButlerCreateDialog()}
      />

      <CalendarVerdictOpener
        dayVerdict={{
          data: context.dayVerdictQuery.data?.data,
          isLoading: context.dayVerdictQuery.isLoading,
          isError: context.dayVerdictQuery.isError,
        }}
        workspaceLoading={workspaceQuery.isLoading}
        workspaceError={workspaceQuery.isError || !data.entriesSourceAvailable}
        sourceFreshnessLoading={metaQuery.isPending}
        sourceFreshnessError={
          metaQuery.isError || metaQuery.data?.data.sources_available === false
        }
        freshnessDetail={freshnessPlaque?.detail ?? null}
        conflictScanEnabled={context.radarEnabled}
        conflictLoading={context.conflictsQuery.isLoading}
        conflictError={context.conflictsQuery.isError}
        conflictsAvailable={context.conflictsAvailable}
        conflicts={context.conflictIssues}
        invitations={context.invitations}
        invitationsLoading={invitationsQuery.isPending || invitationsQuery.isPlaceholderData}
        invitationsRefreshing={invitationsQuery.isFetching}
        invitationsError={invitationsQuery.isError}
        invitationsAvailable={context.invitationsAvailable}
        invitationConflictsAvailable={context.invitationConflictsAvailable}
        invitationSourcesDegraded={context.invitationSourcesDegraded}
        invitationsHasMore={invitationsQuery.hasNextPage}
        invitationsLoadingMore={invitationsQuery.isFetchingNextPage}
        onMoreInvitations={() => {
          void invitationsQuery.fetchNextPage();
        }}
        onOpenInvitation={(entryId) => {
          void selection.openInvitation(entryId);
        }}
        proposalCount={panels.proposalCount}
        proposalsLoading={panels.proposalsLoading}
        proposalsError={panels.proposalsError}
        debriefCount={
          debriefsQuery.data?.debriefs_available ? debriefsQuery.data.debriefs.length : null
        }
        debriefsLoading={debriefsQuery.isLoading}
        debriefsError={debriefsQuery.isError || debriefsQuery.data?.debriefs_available === false}
        invitationDetailLoading={selection.invitationDetailLoading}
      />

      <CalendarTimeAsksStrip
        page={timeAsksQuery.data}
        isLoading={timeAsksQuery.isLoading}
        isError={timeAsksQuery.isError}
        timezone={defaultTimezone}
        composerOpen={timeAskComposerOpen}
        onComposerOpenChange={setTimeAskComposerOpen}
        onPreview={previewTimeAsk.mutateAsync}
        onOffer={offerTimeAsk.mutateAsync}
        onWithdraw={withdrawTimeAsk.mutateAsync}
      />

      <CalendarQuarantinePanel
        items={context.quarantinedInvitations}
        unavailable={
          !context.invitationsAvailable ||
          invitationsQuery.isPending ||
          invitationsQuery.isPlaceholderData
        }
        onDecided={() =>
          Promise.all([
            queryClient.invalidateQueries({ queryKey: ["calendar-invitations"] }),
            queryClient.invalidateQueries({ queryKey: ["calendar-workspace"] }),
          ])
        }
      />

      <NeedsYouQueue
        queue={needsYou}
        invitations={context.invitations ?? []}
        responses={responses}
        timezone={timezone}
        changesMayIncludeOwn={changesQuery.data?.data.owners_complete === false}
        conflicts={context.conflictIssues}
        onResolveConflict={conflictResolution.resolve}
        isResolvingConflict={conflictResolution.isResolving}
        conflictReceipts={conflictResolution.receipts}
        onOverlapSelectedChange={setOverlapSelected}
        onMarkChangesSeen={changesCursor.markSeen}
        onOpenEntry={(entryId, kind) => {
          void selection.openInvitation(entryId, kind === "invitation" ? "Invitation details" : "Event details");
        }}
        onAcceptProposal={(proposalId) => panels.acceptProposalMutation.mutate({ proposalId })}
        onDismissProposal={(proposalId) => panels.dismissProposalMutation.mutate({ proposalId })}
      />

      <CalendarResponsePanelView controller={responses} />

      {freshnessPlaque ? (
        <SourceDegradedNote
          testId="calendar-freshness-plaque"
          label="Calendar sync"
          detail={freshnessPlaque.detail}
          onRetry={sync.handleSyncAll}
          retryLabel={sync.syncButtonLabel}
          className="mb-4"
        />
      ) : null}

      <CalendarToolbar
        view={view}
        range={range}
        anchor={anchor}
        updateQuery={updateQuery}
        panels={{
          activity: panels.activityOpen,
          proposals: panels.proposalsOpen,
          docket: panels.docketOpen,
        }}
        onTogglePanel={panels.togglePanel}
        selectedStatus={selectedStatus}
        selectedSourceType={selectedSourceType}
        selectedCalendarId={selectedCalendarId}
        selectedSourceKey={selectedSourceKey}
        overlaysEnabled={overlaysEnabled}
        overlaysError={
          overlaysQuery.isError || overlaysQuery.data?.data.overlays_available === false
        }
        overlaysFetched={overlaysQuery.isFetched}
        hasDomainContext={context.hasDomainContext}
        userSources={userSources}
        calendarFilterOptions={data.calendarFilterOptions}
      />

      {overlaysEnabled && overlayNotes.length > 0 ? (
        <p
          data-testid="overlay-lane-stale"
          role="status"
          className="border-b border-[var(--border)] py-2 font-mono text-[11px] text-[var(--red-text)]"
        >
          {overlayNotes.join("; ")}. Overlay items from these are shown as not current.
        </p>
      ) : null}

      {/* Natural-language quick-add (parse-then-confirm): the one provider-event
          write the dashboard still makes. User view only. */}
      {view === "user" ? (
        <div className="flex items-start border-b border-[var(--border)] py-3">
          <QuickAddBar
            timezone={defaultTimezone}
            butlerName={quickAdd.quickAddButlerName}
            disabled={!quickAdd.canCreateUserEvents}
            onConfirm={quickAdd.confirmQuickAddDraft}
          />
        </div>
      ) : null}

      {/* Day-briefing card ("tomorrow at a glance"), shown with the overlays layer. */}
      {overlaysEnabled ? (
        <div className="border-b border-[var(--border)] py-3">
          <DayBriefingCard
            heading={`Tomorrow · ${format(context.briefingDate, "EEE, MMM d")}`}
            isLoading={dayBriefingQuery.isLoading}
            isFetching={dayBriefingQuery.isFetching && !dayBriefingQuery.isLoading}
            isError={dayBriefingQuery.isError}
            error={dayBriefingQuery.error instanceof Error ? dayBriefingQuery.error : null}
            groups={dayBriefing?.groups ?? []}
            unavailable={dayBriefing?.overlays_available === false}
            freshness={dayBriefing?.overlay_freshness ?? []}
            timezone={dayBriefing?.timezone ?? defaultTimezone}
            hasDomainContext={dayBriefing?.has_domain_context ?? false}
            hasEntries={dayBriefing?.has_entries ?? false}
            onSelectEntry={selection.handleBriefingSelect}
          />
        </div>
      ) : null}

      {panels.activityOpen ? (
        <div className="flex min-h-0 flex-1 flex-col pt-5">
          <CalendarActivityPanel
            auditQuery={panels.auditQuery}
            offset={panels.auditOffset}
            limit={AUDIT_PAGE_SIZE}
            onPageChange={panels.setAuditOffset}
          />
        </div>
      ) : null}

      {panels.proposalsOpen ? (
        <div className="flex min-h-0 flex-1 flex-col pt-5">
          <CalendarProposalsPanel
            entries={panels.proposalEntries}
            isLoading={panels.proposalsQuery.isLoading}
            isError={panels.proposalsQuery.isError}
            error={
              panels.proposalsQuery.error instanceof Error ? panels.proposalsQuery.error : null
            }
            unavailable={panels.proposalsUnavailable}
            droppedRows={panels.proposalsDroppedRows}
            acceptMutation={panels.acceptProposalMutation}
            dismissMutation={panels.dismissProposalMutation}
            timezone={defaultTimezone}
          />
        </div>
      ) : null}

      {panels.docketOpen ? (
        <div className="flex min-h-0 flex-1 flex-col pt-5">
          <CalendarDocketPanel
            docket={panels.docketQuery.data}
            isLoading={panels.docketQuery.isLoading}
            isError={panels.docketQuery.isError}
            error={panels.docketQuery.error instanceof Error ? panels.docketQuery.error : null}
            timezone={defaultTimezone}
            onSubmit={panels.submitDocketMutation.mutateAsync}
            submitting={panels.submitDocketMutation.isPending}
          />
        </div>
      ) : null}

      <div className={canvasHidden ? "hidden" : "flex min-h-0 flex-1"}>
        <CalendarCanvas
          view={view}
          range={range}
          data={data}
          context={context}
          overlaysEnabled={overlaysEnabled}
          laneActions={laneActions}
          butlerPending={butlerMutation.isPending}
          radar={
            <CalendarConflictRadar
              issues={context.conflictIssues}
              available={context.conflictsAvailable}
              conflictsQuery={context.conflictsQuery}
              scanWindow={{ start: queryStart, end: queryEnd }}
              yieldDigits={overlapSelected}
            />
          }
          timeGridRef={timeGridRef}
          holds={timeAskHolds}
          onAddButlerEvent={openButlerCreateDialog}
          onOpenDetail={selection.openDetailPanel}
          updateQuery={updateQuery}
        />

        {selectedEntry ? (
          <aside
            data-testid="entry-detail-panel-aside"
            className="flex min-h-0 w-80 shrink-0 flex-col border-l border-[var(--border)] pl-5 pt-5"
          >
            <CalendarEntryDetailPanel
              key={selectedEntry.entry_id}
              entry={selectedEntry}
              onClose={selection.closeDetailPanel}
              butlerMutation={butlerMutation}
              timezone={defaultTimezone}
            />
          </aside>
        ) : null}
      </div>

      {searchOpen ? (
        <CalendarSearchPalette
          open={searchOpen}
          onOpenChange={setSearchOpen}
          view={view}
          timezone={timezone}
          displayTimezone={defaultTimezone}
          onJump={selection.handleSearchJump}
        />
      ) : null}

      {agendaOpen ? (
        <CalendarAgendaView
          entries={entries}
          rangeLabel={headlineLabel(range, start, end)}
          timezone={timezone}
          view={view === "butler" ? "butler" : "user"}
          onClose={() => setAgendaOpen(false)}
        />
      ) : null}

      <SourcesDialog
        open={sourcesDialogOpen}
        onOpenChange={setSourcesDialogOpen}
        connectedSources={connectedSources}
        metaLoading={metaQuery.isLoading}
        primaryCalendarId={data.primaryCalendarId}
        controls={sourceControls}
        sync={sync}
      />

      <ButlerEventDialog
        editor={butlerEditor}
        availableButlers={availableButlers}
        defaultTimezone={defaultTimezone}
      />
    </div>
  );
}
