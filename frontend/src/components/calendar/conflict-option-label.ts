import type { ConflictIssue, ConflictResolveResponse, ResolutionOption } from "@/api/types.ts";
import { formatOwnerDateTime } from "@/components/ui/time";

/** The event an option acts on, by the entry id it names. */
function titleFor(issue: ConflictIssue, option: ResolutionOption): string {
  const entryId = option.rationale_fields.entry_id;
  return issue.events.find((e) => e.entry_id === entryId)?.title ?? "event";
}

/** The slot in the zone it was compiled in (the owner's); no time when that zone is unknown. */
function slotLabel(issue: ConflictIssue, option: ResolutionOption): string {
  const start = option.rationale_fields.slot_start;
  if (typeof start !== "string" || !issue.owner_timezone) return "";
  return formatOwnerDateTime(start, issue.owner_timezone);
}

/** Plain-language label for an option; never more than the event's own title. */
export function optionLabel(issue: ConflictIssue, option: ResolutionOption): string {
  switch (option.kind) {
    case "move_block":
    case "move_own":
      return `Move ${titleFor(issue, option)} to ${slotLabel(issue, option)}`.trimEnd();
    case "decline":
      return `Decline ${titleFor(issue, option)}`;
    case "tentative":
      return `Mark ${titleFor(issue, option)} tentative`;
    case "ask_organizer":
      return `Ask the organizer of ${titleFor(issue, option)}`;
    case "keep_both":
      return "Keep both";
  }
}

/** What the server answered to a resolve, in the owner's words (radar toast, Needs-you receipt). */
export function conflictReceiptText(result: ConflictResolveResponse): string {
  switch (result.status) {
    case "acknowledged":
    case "already_acknowledged":
      return "Kept both. This stays quiet until one of them changes.";
    case "parked":
      return "Move sent for your approval.";
    case "responded":
      if (result.response_outcome === "rejected") {
        return result.response_reason === "response_approval_expired"
          ? "That response card expired. Nothing was sent."
          : "You already rejected this response. Nothing was sent.";
      }
      return result.response_outcome === "pending_approval"
        ? "Response sent for your approval."
        : "Response recorded on your calendar.";
  }
}
