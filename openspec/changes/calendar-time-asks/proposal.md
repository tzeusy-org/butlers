## Why

Someone asks for the owner's time ("can we find 30 minutes next week?"). Today the owner reads
the message, opens the calendar, picks slots, remembers that they were promised and types a reply.
Nothing records that a slot was offered, so the same hour is offered twice, and nothing frees the
slots when the other person never answers. The free/busy finder is read-only and tiles back to
back, and a proposal carries one inferred event. bu-5ii4gj.8 (calendar pursuit run 26 move 8,
"Asked for your time") closes the loop with a ledger: each ask is one row, three well-spread slots
are held privately, the owner gets the exact reply text to paste, and every hold goes away on its
own at booking, decline or expiry.

This change is the spec for slices S1 and S2 only: the ledger, the deterministic slot picker, the
private holds, the owner-only dashboard routes and strip, and the job that releases and
reconciles. Detecting an ask in an inbound message, binding the counterparty's answer and sending
the reply wait on the goal-runtime switch (RFC 0038, bu-kqme7f.6, bu-jv1moa.28) and are out of
scope here.

## What changes

- **A time-ask ledger.** Two tables in the calendar schema of the butler that owns people
  scheduling: `calendar_time_asks` (one row per ask, with a closed state machine, a version for
  compare-and-set, an expiry and no third-party free text) and `calendar_time_ask_slots` (up to
  three offered slots per offer revision, each with its hold's provider identity and state).
- **`offer_slots`.** A pure function beside the existing free-slot tiling that picks `k = 3`
  slots on distinct local days, spread across parts of the day, honoring the owner's scheduling
  preferences and a new `min_notice_hours` preference, with deterministic tie-breaks and a
  `slot_set_digest` that binds the offer to the free/busy it was computed from.
- **Private holds.** The hold writer places each offered slot as a tentative, opaque,
  attendee-less event on the Butlers subcalendar only, with a server-composed title, private
  markers and a request id that makes a retried offer idempotent. Holds never touch the primary
  calendar.
- **Owner-only routes and strip.** Dashboard routes list, open, preview, offer (copy) and withdraw
  asks; the calendar gets an "Asked for your time" strip and hatched hold blocks on the time grid.
  The copy text is rendered by the server from a fixed template; no model text enters it.
- **A deterministic job.** `calendar_time_asks` releases holds at expiry, marks a slot lost when
  something else now occupies it, detects an ask the owner booked themselves, raises one
  `calendar:time_ask_stale` owner condition when every offered slot is lost, and reports tick
  health.
- **Spec deltas.** `module-calendar` gains `offer_slots` and `min_notice_hours` in the free-slot
  requirement and a hold-writer requirement; `calendar-event-proposals` stops promising a silent
  empty list when its source fails.
- **Manifesto.** The Relationship manifesto's "Smart scheduling" line gains the conforming
  sentence below, adopted under the owner's recorded conforming-text decision.

## Decisions fixed by this change

- **Hold lifetime:** a hold lives 72 hours from the offer and is released at that time. The value
  is `time_asks.hold_hours` in the butler's `runtime_config`, default 72.
- **Where holds live:** only on the Butlers subcalendar. Projecting a hold onto the owner's primary
  calendar is the sibling "Defended time" substrate and is not built here.
- **Template wording:** the default `time_offer` template is fixed in the capability spec.
- **Manifesto text:** under "Smart scheduling" in `roster/relationship/MANIFESTO.md`: "When someone
  asks for your time, I find and hold good options, draft your reply from your own template, and
  never send or book without your approval."

## Out of scope

No message to another person, no booking and no calendar invite: this change only copies text for
the owner to paste. No inbound detection, no `calendar_time_ask_open`, `calendar_time_ask_answer`
or `calendar_time_ask_for_origin` tool, no answer binding and no `calendar_create_event` with an
attendee (S3 to S5, waiting on the goal-runtime switch). No public booking page or guest writes
(bu-ida6uc stays won't-do), no group polling, no travel buffers, no holds on the primary
calendar, no auto-decline, no model in any path, and no third-party text in any title, row or
copy beyond the owner-verified entity display name. The invite-and-await sibling (the second
design in the packet) is a separate change.
