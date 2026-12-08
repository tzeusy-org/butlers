## MODIFIED Requirements

### Requirement: Proposals Workspace Projection View

ID: REQ-calendar-event-proposals-001
Source: bu-5ii4gj.8 (Asked for your time)
Scope: v1-mandatory

The capability SHALL extend the calendar workspace read endpoint so
`GET /api/calendar/workspace?view=proposals` projects pending proposals into the
unified entry shape, tagged with the `source_type` value `"proposed_event"`.

#### Scenario: Proposals view returns pending proposals

- **WHEN** `GET /api/calendar/workspace?view=proposals` is called with a `start`/`end` range
- **THEN** each `calendar_event_proposals` row with `status="pending"` whose `start_at` falls in the range is returned as a unified entry with `source_type="proposed_event"`
- **AND** the entry is non-editable in place (`editable=false`)
- **AND** the entry's `metadata` carries `confidence`, `source_snippet`, and the `source_event_id` provenance link
- **AND** accepted and dismissed proposals are excluded

#### Scenario: Proposals view is fail-open

- **WHEN** the `calendar_event_proposals` table is absent (calendar module disabled or pre-migration) or the projection query fails
- **THEN** the endpoint still returns HTTP 200 with an empty entries list rather than HTTP 500
- **AND** the response sets `proposals_available=false`, so the dashboard shows the lane as unavailable and never as "no proposals"
- **AND** malformed rows that were skipped are counted in `proposals_dropped_rows`
- **AND** the failure is logged

#### Scenario: A malformed proposal row is counted, not hidden

- **WHEN** a pending proposal row cannot be normalised (for example it has no start or end timestamp)
- **THEN** it is left out of `entries`, `proposals_dropped_rows` counts it, and the dropped row is logged
