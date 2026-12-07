# owner-condition-ledger Specification

## Purpose
TBD - created by archiving change commitment-lifecycle. Update Purpose after archive.

## Requirements

### Requirement: Explicit Condition Resolution

The condition ledger engine SHALL support explicit resolution of an active
condition without requiring a producer snapshot. `resolve_condition()` SHALL
transition the active (`open`/`aging`) episode for a given `(source,
fingerprint)` to `resolved`, recording `resolved_at`, `recovered_after_s`,
and adding caller-supplied `resolution_metadata` to the row's `metadata` JSONB
without replacing existing top-level creation-time metadata values.

ID: REQ-owner-condition-ledger-004
Source: RFC 0026 §1 (Explicit Resolution Path)
Scope: v1-mandatory

#### Scenario: Resolving an active condition explicitly

- **WHEN** `resolve_condition()` is called with a `source` and `fingerprint`
  that match an active (`open` or `aging`) episode
- **THEN** the episode transitions to `resolved` with `resolved_at` set to
  the current time and `recovered_after_s` computed from `first_detected_at`
- **AND** new `resolution_metadata` keys are added to the row's `metadata` JSONB
- **AND** an existing metadata value wins if the caller supplies the same key

#### Scenario: Resolution metadata does not clobber creation-time metadata

- **WHEN** `resolve_condition()` is called with `resolution_metadata`
  containing keys like `evidence_closed` and `resolution_reason`
- **THEN** the resolution metadata is merged into the existing `metadata`
  JSONB using shallow, creation-wins top-level merge
  (`resolution_metadata || metadata`)
- **AND** every existing top-level metadata value, including `class`, `kind`,
  `direction`, `counterparty_entity_id`, `confidence`, `evidence_opened`, and
  `identity_payload`, retains its value on collision

#### Scenario: A post-write hook runs in the resolving transaction

- **WHEN** `resolve_condition()` is called with a `post_write` hook and an active
  episode exists
- **THEN** the hook is awaited with the resolved transition inside the same
  transaction, after the resolution write and before commit, as
  `reconcile_snapshot()` does
- **AND** an exception raised by the hook rolls the resolution back, and no
  hook runs when there is no active episode

#### Scenario: Resolving a non-existent or already-resolved condition

- **WHEN** `resolve_condition()` is called with a `source` and `fingerprint`
  that have no active episode (never existed, or already resolved)
- **THEN** the function returns `None` without modifying any row

#### Scenario: Concurrent explicit resolution and clean complete snapshot

- **WHEN** `resolve_condition()` and `reconcile_snapshot()` are called
  concurrently for the same `source`, and the complete snapshot omits the
  target fingerprint
- **THEN** exactly one succeeds atomically; the other observes the updated
  inactive state without a duplicate resolution or deadlock — both use the
  same transaction-scoped advisory lock keyed by
  `hashtext(table || ':' || source)`

#### Scenario: Re-observing an explicitly resolved identity

- **WHEN** `resolve_condition()` has resolved an episode and a later complete
  snapshot observes the same `(source, fingerprint)` identity
- **THEN** reconciliation creates the next episode rather than mutating the
  resolved row

#### Scenario: Empty complete snapshot resolves condition already resolved explicitly

- **WHEN** `resolve_condition()` resolves a condition, and subsequently
  `reconcile_snapshot(snapshot_complete=True)` is called with an empty
  observation list for the same source
- **THEN** the snapshot reconciliation finds no active episodes and produces
  no transitions — the already-resolved condition is not re-resolved or
  reopened

#### Scenario: Complete snapshot still observing a condition after explicit resolution

- **WHEN** `resolve_condition()` resolves a condition, and subsequently
  `reconcile_snapshot(snapshot_complete=True)` is called with an observation
  list that still includes the resolved condition's fingerprint
- **THEN** a new episode is opened for that fingerprint (episode N+1) because
  the producer still observes the condition — the explicit resolution closed
  episode N, and re-observation is a new occurrence per the existing
  recurrence rule

### Requirement: Explicit Resolution MCP Tool

The Switchboard butler SHALL expose a `resolve_owner_condition` MCP tool so an
LLM-driven butler session can explicitly resolve an active owner condition
while remaining MCP-only.

ID: REQ-owner-condition-ledger-005
Source: RFC 0026 §2 (MCP Tool: resolve_owner_condition)
Scope: v1-mandatory

#### Scenario: Resolving a condition via MCP

- **WHEN** a butler session calls `resolve_owner_condition` with a valid
  `source`, `fingerprint`, and `resolution_reason`
- **THEN** the tool resolves the matching active condition and returns
  `{"status": "resolved", "episode": <n>, "fingerprint": "...",
  "resolution_reason": "..."}`

#### Scenario: Resolving a condition that does not exist

- **WHEN** `resolve_owner_condition` is called with a `source` and
  `fingerprint` that have no active episode
- **THEN** it returns `{"status": "not_found"}`

#### Scenario: Invalid resolution reason is rejected

- **WHEN** `resolve_owner_condition` receives a `resolution_reason` not in
  the allowed set (`satisfied`, `cancelled`, `superseded`, `expired`)
- **THEN** it returns `{"status": "error", "reason": "..."}` without
  attempting a database write

### Requirement: Reserved Resolution Metadata Keys

The owner condition ledger SHALL reserve the top-level `metadata` keys
`resolution_reason` and `evidence_closed` for the closing evidence written by
`resolve_condition()`. `reconcile_snapshot()` — and the
`reconcile_owner_condition` MCP tool over it — SHALL reject an observation
whose `metadata` claims either key, before any database access. Creation-wins
merging (REQ-owner-condition-ledger-004) therefore never applies to these two
keys, so resolution evidence — including the session-id provenance
REQ-owner-condition-ledger-005 requires — always lands.

ID: REQ-owner-condition-ledger-006
Source: RFC 0026 §1 (Explicit Resolution Path), complement of the creation-wins merge
Scope: v1-mandatory

#### Scenario: A producer claiming a reserved key is rejected

- **WHEN** `reconcile_owner_condition` is called with an observation whose
  `metadata` contains a top-level `resolution_reason` or `evidence_closed`
- **THEN** it returns `{"status": "error", "reason": "..."}` naming the
  offending key and the observation's fingerprint, without attempting a
  database write
- **AND** the whole snapshot is rejected, not just the offending observation,
  matching the existing all-or-nothing handling of a missing or duplicate
  fingerprint

#### Scenario: Closing evidence lands because the key cannot be pre-claimed

- **WHEN** a condition is opened through `reconcile_owner_condition` and later
  closed through `resolve_owner_condition`
- **THEN** the row's `metadata` carries the resolver's `resolution_reason` and
  `evidence_closed` values, because no accepted creation-time metadata could
  have occupied those keys

#### Scenario: Every other creation-time key still wins on collision

- **WHEN** `resolve_condition()` is called with `resolution_metadata`
  containing a non-reserved key the producer already set at creation time
- **THEN** the creation-time value is retained, unchanged from
  REQ-owner-condition-ledger-004 — the reservation narrows which keys a
  producer may claim, it does not weaken creation-wins for the keys it may

### Requirement: Owner Condition Ledger Representation

The system SHALL maintain `public.owner_conditions`, a durable append-per-
episode ledger for owner-facing standing concerns, sharing its exact
reconciliation engine and lifecycle semantics with `infra_conditions`
(the `infrastructure-reliability` capability) via `butlers.core.
condition_ledger`. At most one active (`open`/`aging`) episode SHALL exist
per `(source, fingerprint)` identity.

#### Scenario: Reconciling a new observation opens an episode

- **WHEN** `owner_conditions.reconcile_snapshot` is called with an
  observation whose fingerprint has no active episode for its `source`
- **THEN** a new episode row is inserted at state `open`, escalation level
  `L0`, due for `L1` after the given grace period
- **AND** the transition is `opened` for that identity's first-ever episode,
  or `reopened` if a prior episode for the same identity already resolved

#### Scenario: A confirmed observation past its due date escalates

- **WHEN** `reconcile_snapshot` confirms an active episode whose
  `next_reescalate_at` has passed
- **THEN** the episode's escalation level advances and its state becomes
  `aging`, atomically with the confirmation, returning transition
  `escalation_due`
- **AND** the next due date follows the shared 1-day, 3-day, 7-day advance
  unless the producer passes its own `escalation_advance` ladder; the
  initial grace is always the producer's own `initial_grace_seconds`

#### Scenario: A confirmation replaces metadata unless keys are preserved

- **WHEN** `reconcile_snapshot` confirms an active episode
- **THEN** the episode's non-identity `metadata` is replaced by the
  observation's metadata, exactly as before the opt-in existed, when the
  producer passes no `preserve_metadata_keys` or the stored metadata is not
  a JSON object
- **AND** a producer that passes `preserve_metadata_keys` keeps each named
  stored key the confirmation does not carry, so a marker written by a
  concurrent path (for example `home:safety`'s `notified_at`) survives

#### Scenario: A complete snapshot resolves what it no longer observes

- **WHEN** `reconcile_snapshot` is called with `snapshot_complete=True` and
  an active episode for `source` is absent from the observations
- **THEN** that episode transitions to `resolved`, with `resolved_at` and
  `recovered_after_s` set
- **AND** a `snapshot_complete=False` call never resolves any episode by
  omission, though it still confirms evidence for what it did observe

#### Scenario: Recurrence preserves resolved history

- **WHEN** an identity that previously resolved is observed again
- **THEN** a new episode row is inserted with the next episode number for
  that identity, and the previously resolved row is never mutated

### Requirement: Owner Condition Ledger MCP Surface

The Switchboard butler SHALL expose a `reconcile_owner_condition` MCP tool
so an LLM-driven butler session can reconcile a standing owner-facing
concern while remaining MCP-only, consistent with the schema-isolation
model. A deterministic scheduled job with its own database pool SHALL call
`butlers.core.owner_conditions.reconcile_snapshot` directly and in-process
instead, mirroring the existing split between `propose_insight_candidate`'s
MCP tool and its direct-import path.

#### Scenario: An LLM-driven session reconciles a condition via MCP

- **WHEN** a butler session calls `reconcile_owner_condition` with a
  `source`, a list of observations, and `snapshot_complete`
- **THEN** the tool reconciles `public.owner_conditions` and returns
  `{"status": "accepted", "transitions": [...]}`, each transition carrying
  its fingerprint, episode, state, transition kind, and escalation level

#### Scenario: Invalid input is rejected before touching the pool

- **WHEN** `reconcile_owner_condition` receives an observation missing
  `fingerprint`, or an empty `source`
- **THEN** it returns `{"status": "error", "reason": "..."}` without
  attempting a database write

### Requirement: Finance Butler Reconciles Standing Concerns

The Finance butler's `insight-scan` scheduled job SHALL reconcile two
categories into the owner condition ledger, in-process and best-effort,
alongside (not instead of) its existing cooldown-gated insight-candidate
submission for those categories: overdue bills (`source=
"finance:bill-overdue"`, fingerprint keyed on the bill) and monthly spending
anomalies (`source="finance:spending-anomaly"`, fingerprint keyed on
category and calendar month).

#### Scenario: A bill past its due date and still pending opens a condition

- **WHEN** `run_insight_scan` observes a `finance.bills` row with
  `status='pending'` and `due_date` before today
- **THEN** it reconciles an owner condition for `finance:bill-overdue`
  identified by the bill, in addition to any existing insight-candidate
  behavior for that bill

#### Scenario: Paying an overdue bill resolves its condition

- **WHEN** a bill's status changes away from `pending` (e.g. to `paid`)
- **THEN** the next `run_insight_scan` run's complete overdue-bill snapshot
  no longer observes it, and its owner condition resolves

#### Scenario: A reconciliation failure never breaks the insight scan

- **WHEN** the owner condition ledger reconciliation raises (e.g. the table
  is unreachable or mid-migration)
- **THEN** `run_insight_scan` logs a warning and continues; insight-candidate
  submission for that run is unaffected

### Requirement: Calendar Reconciles Overcommitment Conditions

A supervised loop in the dashboard-api process SHALL scan the owner's forward calendar window
with the existing `query_calendar_conflicts` read model, its detection unchanged, and reconcile
the qualifying issues into the owner condition ledger, in-process and best-effort, with `source=
"calendar:overcommitment"`. Qualifying issues SHALL be `overlap` and `overloaded_day` issues with
`severity == "warning"`; `back_to_back` issues SHALL NOT qualify. The fingerprint SHALL be
`compute_fingerprint("calendar:overcommitment", 1, facts)` with facts `{"kind": "overlap",
"pair_id": <pair id>}` for an overlap and `{"kind": "overloaded_day", "date": <owner-local
YYYY-MM-DD>}` for an overloaded day; severity, event count and hours are evidence, never
identity. The overlap pair id SHALL be the order-independent `overlap_pair_id` UUID5 computed
over the two entries' provider identities (the `origin_ref` dedup cluster key: `origin_ref` for a
non-recurring event, `origin_ref` plus start for a recurring occurrence, or the instance id for a
row without `origin_ref`), not over their instance ids. The window SHALL be `[owner-local
midnight today, + N days)` with N defaulting to 7 and bounded 1..90, the cadence SHALL default to
1800 seconds, and both SHALL be read from the dashboard-api process environment; the detector
thresholds SHALL remain the scan's own defaults. A scan SHALL count as complete only when every
targeted schema answered (`available`); a tick whose owner timezone, Switchboard pool or dedup
rules and keep-separate pins could not be read SHALL reconcile nothing. The loop is a
deterministic job and SHALL NOT invoke a model or create an obligation admission.

ID: REQ-owner-condition-ledger-007
Source: archived change generalize-owner-condition-ledger task 6.1; bu-60pwv6.23 shaping note; calendar-conflict-overcommitment-radar; bu-vcjgo8 task 1.1 and 1.2 findings
Scope: v1-reserved

`[decision]` (task 1.1) `calendar_event_instances.id` is stable across a resync of one schema's
copy, but the same provider event is projected into every calendar butler's schema and the
`origin_ref` dedup keeps the most recently synced copy, so the surviving instance id, and the
radar's pair id with it, rotates between schemas from scan to scan. Identity therefore uses
provider identities. A dedup-store outage falls back to the default collapse, which can change
which events exist, so such a scan is not reconciled. `[decision]` (task 1.2) A stale source keeps
its rows: it can keep a cancelled conflict observed or miss a new one, but cannot resolve a live
one. Sync death is its own `calendar_sync_deadman` condition, so freshness is not an extra
completeness gate.

#### Scenario: A double-booked pair opens a condition

- **WHEN** a complete scan inside the window reports an `overlap` issue with severity `warning`
- **THEN** the loop reconciles a `calendar:overcommitment` condition identified by that issue's
  canonical pair id
- **AND** the condition's summary and metadata carry the kind, the owner-local date, the overlap
  length in minutes and the two entry ids, and no event title, attendee or location

#### Scenario: An overloaded day opens one condition per day

- **WHEN** a complete scan reports an `overloaded_day` issue for an owner-local date
- **THEN** the loop reconciles one condition identified by that date, with the total meeting
  hours as evidence
- **AND** a `back_to_back` issue in the same scan opens nothing

#### Scenario: A cleared conflict resolves automatically

- **WHEN** a later complete scan no longer reports an issue that has an active condition (the
  event moved, was cancelled or declined, became transparent, or its day left the window)
- **THEN** that condition resolves by snapshot omission
- **AND** an explicit `resolve_owner_condition` still resolves it earlier, and a still-observed
  identity opens the next episode per the ledger recurrence rule

#### Scenario: A degraded or partial scan never resolves

- **WHEN** `query_calendar_conflicts` returns `available=false` (a total fan-out failure, or a
  partial per-butler failure whose responders returned issues)
- **THEN** the loop reconciles with `snapshot_complete=false` (or skips reconciliation on a
  total failure) so no active condition resolves by omission
- **AND** observed issues from the responding schemas still confirm their conditions

#### Scenario: A resync that changes the surviving copy keeps the condition

- **WHEN** two consecutive complete scans report the same double-booking, but a resync between
  them made another schema's copy of one event the dedup survivor, so its entry id changed
- **THEN** both scans observe the same pair identity and the condition is confirmed, not
  resolved and reopened

#### Scenario: An unread dedup store never reconciles

- **WHEN** the dedup rules or keep-separate pins could not be read, so the scan collapsed
  duplicates with the defaults
- **THEN** the loop reconciles nothing for that tick and every active condition stays as it was

#### Scenario: A reconciliation failure never breaks the loop

- **WHEN** the ledger reconciliation raises (for example the table is unreachable or
  mid-migration) or the Switchboard pool is unavailable
- **THEN** the loop logs a warning and waits for its next tick; the radar endpoint and the other
  loops in the process are unaffected

#### Scenario: Concurrent scans are idempotent

- **WHEN** two scans of the same calendar state reconcile at the same time
- **THEN** the per-source advisory lock serializes them and the deterministic fingerprints yield
  confirmations, never a duplicate active episode

### Requirement: Home Reconciles Device Threshold Conditions

The Home butler's `device_health_check` scheduled job SHALL reconcile device threshold crossings
into the owner condition ledger, in-process and best-effort, alongside (not instead of) its
existing notification path, with `source="home:device-threshold"`. The fingerprint SHALL be
`compute_fingerprint("home:device-threshold", 1, {"entity_id": <entity_id>, "issue":
"battery" | "offline"})`. Qualifying inputs SHALL be exactly the battery and offline
classifications the job already produces from `ha_entity_snapshot` whose severity is `critical`
or `warning`, using the thresholds in the state store under `home:thresholds:*`; an `info`
battery issue (default at or below 30%) SHALL NOT qualify, and the producer SHALL add no
threshold of its own. Severity and the current level SHALL be evidence, not identity; offline
issues SHALL be keyed without a level. A battery entity whose state is not numeric
(`unavailable`, `unknown`) SHALL carry its active battery condition forward with `confirm_only`
and SHALL NOT resolve it without a numeric reading, and the producer SHALL NOT reconcile when
the job returns early on an empty `ha_entity_snapshot`.

ID: REQ-owner-condition-ledger-008
Source: archived change generalize-owner-condition-ledger task 6.2; bu-60pwv6.23 shaping note; bu-60pwv6.24
Scope: v1-reserved

`[Unknown]` Whether a stale snapshot `last_updated` on a battery sensor should count as
unmeasured instead of low (verify task 2.1). `[decision]` Crossings are detected at job cadence
(every 4 hours), not at the Home Assistant write path.

#### Scenario: A low battery opens a condition

- **WHEN** `run_device_health_check` classifies an entity's battery as `warning` or `critical`
- **THEN** it reconciles a `home:device-threshold` condition for that entity with `issue=
  "battery"`, in addition to the existing notification behavior

#### Scenario: A recovered or replaced device resolves

- **WHEN** a later run, with a healthy Home Assistant source, reads the same entity's battery
  as a number above its warning threshold (including an `info`-level reading such as 25%) or no
  longer lists it as offline
- **THEN** the complete snapshot no longer observes it and its condition resolves

#### Scenario: An unavailable battery sensor never resolves its condition

- **WHEN** an entity with an active `battery` condition reports a state that is not numeric
  (`unavailable` or `unknown`), so the job produces no battery issue for it
- **THEN** the producer carries that condition forward with `confirm_only` and does not
  resolve it, until a numeric reading above the warning threshold is seen
- **AND** an `info`-severity battery issue never opens a condition

#### Scenario: An empty entity snapshot does not reconcile

- **WHEN** `run_device_health_check` finds `ha_entity_snapshot` empty and returns early
- **THEN** the producer performs no reconciliation and every active condition stays active

#### Scenario: An offline escalation keeps one episode

- **WHEN** an offline device moves from `warning` to `critical`
- **THEN** the same `{entity_id, "offline"}` episode is confirmed with the new level as
  evidence, and no second episode opens

#### Scenario: An unmeasurable Home Assistant source never resolves

- **WHEN** `_require_ha_source_healthy` raises `HASourceUnmeasurableError`, so the job skips its
  checks
- **THEN** the producer performs no reconciliation for that run, and every active condition
  stays active

#### Scenario: A reconciliation failure never breaks the device health check

- **WHEN** the ledger reconciliation raises
- **THEN** `run_device_health_check` logs a warning and continues; its notification and memory
  fact behavior for that run is unaffected

#### Scenario: Condition text carries no more than the owner surface shows

- **WHEN** a condition is reconciled
- **THEN** its summary and metadata carry the entity id, a friendly name when one exists, the
  issue kind, the severity and, for battery only, the percentage level, and no other
  attribute of the entity

### Requirement: Finance Reconciles Budget Threshold Conditions

The Finance butler's `insight-scan` scheduled job SHALL reconcile budget threshold crossings into
the owner condition ledger, in-process and best-effort, alongside its existing cooldown-gated
budget insight candidate, with `source="finance:budget-threshold"`. The fingerprint SHALL be
`compute_fingerprint("finance:budget-threshold", 1, {"category": <category>, "period":
<period>, "period_start": <ISO date>})`. Qualifying inputs SHALL be the `budget_status()` items
whose status is `warning` or `exceeded`; the owner-configured warn and alert thresholds of each
budget remain the only thresholds. The status SHALL be evidence, not identity, so a warning that
crosses into exceeded within the same window confirms and updates the same episode.

ID: REQ-owner-condition-ledger-010
Source: archived change generalize-owner-condition-ledger task 6.2; bu-60pwv6.23 shaping note; bu-60pwv6.24; finance-insight budget thresholds
Scope: v1-reserved

#### Scenario: Crossing a budget's warn threshold opens a condition

- **WHEN** `run_insight_scan` observes a `budget_status()` item with status `warning`
- **THEN** it reconciles a `finance:budget-threshold` condition identified by the category,
  period and period start, in addition to the existing candidate behavior

#### Scenario: Escalation to exceeded updates the same episode

- **WHEN** a later scan in the same window observes that item with status `exceeded`
- **THEN** the same episode is confirmed with the new status as evidence, and no second episode
  opens

#### Scenario: A new period or a lower total resolves

- **WHEN** a later complete scan no longer observes the item (the period rolled over, the budget
  was raised or removed, or a transaction was deleted)
- **THEN** its condition resolves

#### Scenario: A failing budget status never resolves

- **WHEN** `budget_status()` raises
- **THEN** the producer skips this source's reconciliation (or passes `snapshot_complete=false`)
  and no active condition resolves

#### Scenario: A reconciliation failure never breaks the insight scan

- **WHEN** the ledger reconciliation raises
- **THEN** `run_insight_scan` logs a warning and continues; insight-candidate submission and the
  other two ledger sources for that run are unaffected
