# Google Health Connector

## Purpose

The Google Health connector is a standalone polling process that reads the owner's wellness data (sleep, heart rate, HRV, SpO2, breathing rate, steps, active minutes, VO2 max) from the Google Health API at `https://health.googleapis.com/v4/`, detects new or changed records via state diffing, normalizes events into `ingest.v1` envelopes, and submits them to the Switchboard. It reuses the existing Google OAuth infrastructure (`public.google_accounts`, `google-multi-account-oauth`). It is a pure polling-and-ingest connector and structurally mirrors `connector-spotify`.

## Requirements

### Requirement: Owner Account Discovery and Scope Verification

The connector SHALL operate against **every** `public.google_accounts` row whose `status = 'active'` and whose `granted_scopes` covers all three Google Health scope families. The canonical requested scopes are `https://www.googleapis.com/auth/googlehealth.sleep.readonly`, `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`, and `https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly`. Eligibility checks SHALL treat Google's unsuffixed token-response variants as equivalent members of the same scope families. The connector SHALL maintain independent per-account polling state and emit a heartbeat per account.

#### Scenario: Startup with one or more accounts granting Health scopes

- **WHEN** the connector starts and `public.google_accounts` contains one or more `status = 'active'` rows with all three Google Health scopes in `granted_scopes`
- **THEN** the connector SHALL spawn per-resource polling loops for each such account
- **AND** SHALL emit one heartbeat per account labelled `endpoint_identity = google_health:user:<email>`
- **AND** SHALL report aggregate health status `healthy`

#### Scenario: Startup with no health-scoped accounts

- **WHEN** no active `public.google_accounts` row carries all three Google Health scopes
- **THEN** the connector SHALL report aggregate health status `degraded`
- **AND** SHALL emit no envelopes
- **AND** SHALL re-check every 300 seconds

#### Scenario: Account added while running

- **WHEN** the connector is running and a new `google_accounts` row appears (status=active, all three Health scopes granted)
- **THEN** within `scope_recheck_s` (default 300s) the connector SHALL spawn per-resource polling loops for the new account
- **AND** SHALL emit a new heartbeat row for it

#### Scenario: Account loses health scopes mid-run

- **WHEN** the connector is running and one of the polled accounts loses any Google Health scope
- **THEN** within `scope_recheck_s` the connector SHALL stop polling that account and close its heartbeat
- **AND** SHALL continue polling any other still-eligible accounts uninterrupted

### Requirement: Owner Identity Registration via Entity Facts

The pairing flow SHALL register each owner Google Health identity as a `relationship.entity_facts` triple on the owner entity so that the canonical ingress resolver (`resolve_contact_by_channel()`, which reads `relationship.entity_facts` only) resolves a wellness envelope's `sender.identity` to the owner entity. One triple per Google account. The write MUST go through the relationship butler's central writer `relationship_assert_fact()` (direct `INSERT` into `relationship.entity_facts` is forbidden per `relationship-facts`). The connector and OAuth callback SHALL NOT write `public.contact_info` or `public.contacts`; both are vestigial and being retired, and identity resolution no longer reads them.

Because a wellness envelope's `sender.identity` is the account email (canonically the Google `google_user_id` today), the triple SHALL use the `has-email` predicate (the email channel mapping defined in `relationship-facts`) with the account email as the literal object.

#### Scenario: Entity-facts triple asserted per account

- **WHEN** the OAuth callback for `scope_set=health` completes successfully for a given Google account
- **THEN** a triple SHALL be asserted via `relationship_assert_fact()` with `subject = <owner_entity_id>`, `predicate = "has-email"`, `object = <account_email>`, `object_kind = "literal"`, `validity = "active"`
- **AND** re-running pairing for the same account SHALL be idempotent (the central writer upserts the existing active triple rather than creating a duplicate)
- **AND** multiple health-scoped accounts SHALL produce multiple `has-email` triples that share the same `subject` (the owner entity)
- **AND** no row SHALL be written to `public.contact_info` or `public.contacts`

#### Scenario: Wellness sender identity resolves via the canonical resolver

- **WHEN** a wellness envelope arrives with `sender.identity = <account_email>` for a paired health-scoped account
- **THEN** `resolve_contact_by_channel("email", <account_email>)` SHALL resolve to the owner entity via the registered `has-email` triple
- **AND** resolution SHALL NOT read `public.contact_info` or `public.contacts`

### Requirement: OAuth Token Lifecycle via Shared Google Credential Pipeline

The connector SHALL NOT implement its own OAuth refresh logic. It SHALL delegate to the shared Google credential pipeline, resolving OAuth app credentials (client_id, client_secret) via `load_google_credentials()` and each account's refresh token via `google_credentials._resolve_entity_refresh_token()` (keyed by the account's companion entity_id). It SHALL NOT read `GOOGLE_OAUTH_REFRESH_TOKEN` from `CredentialStore.resolve()` or `os.environ`.

The account's stored grant MAY contain scopes shared with Gmail, Drive, Calendar, and Contacts. Each Google Health access-token refresh MUST nevertheless request only the three canonical Google Health `.readonly` scopes. Unrelated Google scopes MUST NOT be included in the minted access token because the Google Health API rejects mixed-scope access tokens.

#### Scenario: Access token acquisition

- **WHEN** the connector needs to make a Google Health API call
- **THEN** it SHALL request a fresh access token from the shared Google credential helper
- **AND** the refresh-token grant's `scope` parameter SHALL contain exactly the three canonical Google Health `.readonly` scopes
- **AND** the minted access token SHALL NOT include unrelated Google scopes from the account's stored union grant
- **AND** the connector SHALL NOT read `GOOGLE_OAUTH_REFRESH_TOKEN` from `CredentialStore` or environment directly

#### Scenario: 401 response handling

- **WHEN** a Google Health API call returns HTTP 401
- **THEN** the connector SHALL invalidate its cached access token and retry once
- **AND** if the retry also returns 401, SHALL set that account's heartbeat to `error` (error_message `token_invalid`) and stop polling it, leaving other accounts unaffected
- **AND** the shared `public.google_accounts.status` SHALL be flipped to `revoked` only when Google's token endpoint returns `invalid_grant` (a confirmed grant revocation), so a transient or scope-local API 401 never knocks the sibling Google connectors (Drive, Calendar, Gmail) offline

#### Scenario: Access tokens are never persisted

- **WHEN** the connector holds an access token
- **THEN** the token SHALL live only in memory and SHALL NOT be written to the database, logs, or any file

### Requirement: Per-Account Token Cache

The connector SHALL maintain one access-token cache per account, keyed by `google_accounts.id`. Tokens MUST be minted via the scope-restricted refresh-token grant (per the existing `Scope-Restricted Access Token Minting` requirement) using that account's own refresh token.

#### Scenario: Refresh token resolution per account

- **WHEN** the connector needs a fresh access token for a given account
- **THEN** it SHALL read the refresh token from `public.entity_info` keyed by that account's `companion_entity_id` (the existing companion-entity pattern in `google_credentials._resolve_entity_refresh_token`)
- **AND** SHALL NOT use the shared `resolve_owner_entity_info` "primary account" helper for non-primary accounts

#### Scenario: Mint isolation

- **WHEN** a mint or refresh call fails for one account (transient network error, invalidated refresh token, etc.)
- **THEN** that failure SHALL be confined to the failing account's polling loop
- **AND** SHALL NOT block mints or polls for other accounts
- **AND** the per-account heartbeat SHALL transition to `error` or `degraded` for the failing account only

### Requirement: Per-Resource Polling Loops

The connector SHALL run independent polling loops per data type bundle.

ID: REQ-connector-google-health-005
Source: bu-k5l35 (archived change 2026-04-24-google-health-connector); [Observed] `src/butlers/connectors/google_health.py` `RESOURCE_BUNDLES`
Scope: v1-mandatory

#### Scenario: Default poll intervals

- **WHEN** the connector has no per-resource overrides configured
- **THEN** it SHALL use these defaults: sleep sessions (1800s), daily activity summary (1800s), daily resting HR (1800s), daily HRV (3600s), daily SpO2 (3600s), daily breathing rate (3600s), VO2 max (86400s)

#### Scenario: First-run backfill

- **WHEN** a per-resource polling loop runs for the first time (no cursor exists)
- **THEN** the connector SHALL request the trailing `GOOGLE_HEALTH_BACKFILL_DAYS` days (default 30)
- **AND** SHALL emit an `ingest.v1` envelope per distinct record found

#### Scenario: Steady-state polling

- **WHEN** a per-resource polling loop runs on a subsequent tick
- **THEN** the connector SHALL request data since the last cursor
- **AND** SHALL emit envelopes only for records not already observed
- **AND** SHALL advance the cursor after successful submission

#### Scenario: Body measurement resources

- **WHEN** the connector runs its resource bundles
- **THEN** it SHALL also poll `weight` and `body_fat` bundles (`dataTypes/weight` and `dataTypes/body-fat`, authenticated GET `dataPoints:reconcile` endpoints under Reconciled Stream Consumption, within the already-requested `health_metrics_and_measurements.readonly` scope), each defaulting to 3600s
- **AND** it SHALL emit one envelope per sample, with `event.external_event_id` `google_health:<email>:weight:<physicalTime>` (or `body_fat`) and `control.idempotency_key` equal to it, so a trailing-window re-poll is idempotent per sample time
- **AND** the weight value SHALL be converted from grams to kilograms at the connector, with body fat as a percentage
- **AND** the Health ingest SHALL write `measurement_weight` or `measurement_body_fat` with `valid_at` equal to the sample time and `metadata.source='google_health'`


#### Scenario: Resource-specific provider evidence remains distinct

- **WHEN** the body-measurement operation is selected
- **THEN** `weight` SHALL use `/users/me/dataTypes/weight/dataPoints:reconcile` through the existing Google Health client: retained HTTP 200 evidence contains a `dataPoints` array, `weight.weightGrams` as a number, `weight.sampleTime.physicalTime` as a string, and `nextPageToken` as a string
- **AND** `body_fat` SHALL use `/users/me/dataTypes/body-fat/dataPoints:reconcile` through that same client: its retained HTTP 200 empty object establishes an available empty response, not the shape of a positive body-fat point
- **AND** a weight point SHALL NOT establish the body-fat percentage or sample-time shape; the existing body-fat percentage normalization requirement remains subject to its own positive provider-shape verification
- **AND** the original change's task 2.3 SHALL remain incomplete until actual permitted, content-free point-shape evidence covers both resources; empty body-fat responses and synthetic unit fixtures SHALL NOT be reported as that proof

#### Scenario: An empty response does not invent a measurement

- **WHEN** either body-measurement request succeeds with an empty object or no returned points
- **THEN** the connector SHALL emit no sample for that response and SHALL NOT substitute zero, a poll timestamp, or a fabricated body-fat shape
- **AND** it SHALL retain the last committed sample cursor rather than invent a sample identity from emptiness
- **AND** absence from that response SHALL NOT retract, delete, or overwrite a previously stored measurement

#### Scenario: Provider pages and durable sample cursors remain distinct

- **WHEN** a body-measurement, sleep-session or workout-session response carries a continuation token
- **THEN** the connector SHALL consume the complete selected resource window using the provider's verified continuation semantics for that operation before claiming the window complete
- **AND** for body measurements, verification of that continuation remains work of `ingest-google-health-body-measurements`; the retained one-page shape receipt alone SHALL NOT establish multi-page completeness
- **AND** the sleep and workout session bundles SHALL follow the same continuation and checkpoint rule (bu-u5euwb.29)
- **AND** an intermediate `nextPageToken` SHALL NOT replace the existing durable cursor keyed by account and resource
- **AND** the durable sample cursor SHALL advance only after the complete poll's required submissions succeed, retaining the existing Source Filter Gate rule that a properly recorded policy drop is handled

#### Scenario: Partial failure retains the last committed checkpoint

- **WHEN** a required provider page or sample submission fails before poll completion
- **THEN** the connector SHALL retain its last committed account/resource cursor and SHALL NOT mark the uncompleted window successfully consumed
- **AND** a submission exception or refusal SHALL NOT become successful consumption merely because the submission helper returned
- **AND** already accepted samples may be retried with their unchanged sample-time idempotency keys; this SHALL NOT claim that accepted effects were rolled back
- **AND** existing error-buffer, filtered-content privacy, replay, rate-limit and account-isolation requirements SHALL remain in force
- **AND** the only exception is a sample quarantined under the bounded poison-envelope rule below

#### Scenario: A repeatedly rejected envelope is quarantined with a receipt

- **WHEN** the Switchboard replies refusing the same envelope with an ingest error status (its envelope-validation refusal) on 5 consecutive submission attempts
- **THEN** the connector SHALL quarantine that envelope: it SHALL record a `connectors.filtered_events` row with `status="error"`, `filter_reason="poison_quarantine"` and the full envelope, which is the receipt an operator replays from
- **AND** it SHALL count the quarantine on `connector_google_health_quarantined_envelopes_total` and treat the sample as consumed, so the rest of the window can commit
- **AND** a submission exception (a transport failure, dropped session or MCP tool error, any of which may be transient) SHALL NOT count toward quarantine and SHALL keep holding the checkpoint; a handled submission of that envelope resets its count
- **AND** the count is held in memory, so a restart can grant a poison envelope at most one further run of attempts

#### Scenario: Persistent poll failures are alertable

- **WHEN** a resource's poll fails
- **THEN** the connector SHALL publish that resource's consecutive-failure streak on the `connector_google_health_resource_consecutive_failures` gauge, reset to 0 by its next successful poll
- **AND** a poll window that needs more provider pages than the connector's page cap SHALL fail without advancing the checkpoint and SHALL increment `connector_google_health_window_page_cap_exceeded_total`, so an always-oversized window alerts instead of failing silently

#### Scenario: Reconciliation does not create local mutation authority

- **WHEN** the connector re-polls a sample or the provider returns a changed or absent reading
- **THEN** the existing account/resource/physical-time external identity and idempotency key SHALL remain unchanged; a same-key replay retains the existing deduplication behavior
- **AND** selecting the reconciled stream SHALL NOT be represented as a verified update/deletion changefeed or authority to replace or retract local fact history
- **AND** no replacement, retraction, deletion, value-derived identity or changed-payload policy is introduced by this endpoint correction; any such behavior requires an exact adopted contract before implementation
- **AND** Health SHALL retain sample-time `valid_at`, `metadata.source='google_health'` and the existing owner-local-day dominance rule, with device rows preserved and owner-logged readings retaining precedence

### Requirement: Reconciled Stream Consumption

The connector SHALL consume each supported data-type bundle through its
Reconciled Stream endpoint rather than through raw per-source data points.

#### Scenario: Reconciled stream preference

- **WHEN** the connector fetches a data type bundle that supports the Reconciled Stream
- **THEN** the connector SHALL use the Reconciled Stream by calling the resource's `dataPoints:reconcile` method endpoint (daily-summary and sleep bundles poll `:reconcile` paths; the activity bundle uses `:dailyRollUp`)

### Requirement: Ingest Envelope Construction

The connector SHALL produce `ingest.v1` envelopes conformant with the shared connector contract, whose identity fields disambiguate by account.

#### Scenario: External event identity includes account scope

- **WHEN** the connector emits any envelope
- **THEN** `event.external_event_id` SHALL be `google_health:<email>:<resource>:<record_id>` (sleep) or `google_health:<email>:<resource>:<YYYY-MM-DD>` (daily summaries)
- **AND** `source.endpoint_identity` SHALL be `google_health:user:<email>`
- **AND** `control.idempotency_key` SHALL be `google_health:<email>:<resource>:<record_id>`

#### Scenario: Wellness envelope shape

- **WHEN** the connector emits any envelope
- **THEN** the envelope SHALL have: `source.channel = "wellness"`, `source.provider = "google_health"`, `source.endpoint_identity = "google_health:user:<email>"`, `control.idempotency_key = "google_health:<email>:<resource>:<record_id>"`, `control.policy_tier = "default"`, `control.ingestion_tier = "full"`

#### Scenario: Sleep session envelope

- **WHEN** the connector emits a sleep session event
- **THEN** `event.external_event_id = "google_health:<email>:sleep_session:<session_id>"`
- **AND** `payload.normalized_text` SHALL be `"Slept <Xh Ym> (<efficiency>% efficiency)"`

#### Scenario: Daily summary envelope

- **WHEN** the connector emits a daily summary event
- **THEN** `event.external_event_id = "google_health:<email>:<resource>:<YYYY-MM-DD>"`
- **AND** `payload.normalized_text` SHALL be a human-readable summary

### Requirement: Checkpoint Persistence

The connector SHALL persist per-resource cursors that disambiguate by account, so per-account polling state survives restarts without cross-account collisions.

#### Scenario: Cursor key includes account identifier

- **WHEN** a polling loop successfully submits an envelope
- **THEN** the connector SHALL persist via `cursor_store.save_cursor(pool, connector_type="google_health", endpoint_identity="google_health:user:<email>:<account_uuid>:<resource>", cursor_value=...)`
- **AND** the per-account dimension SHALL be encoded into the `endpoint_identity` between the email and the resource

### Requirement: Rate-Limit Discipline

The connector SHALL respect Google Health API rate limits, backing off without
advancing its cursor and capturing the rate-limit headers it observes as
metrics.

#### Scenario: 429 response handling

- **WHEN** the Google Health API returns HTTP 429
- **THEN** the connector SHALL honour a finite, nonnegative `Retry-After` delay expressed in seconds
- **AND** SHALL NOT advance the cursor for the failed request

#### Scenario: 429 response lacks a usable retry delay

- **WHEN** the Google Health API returns HTTP 429 with a missing or unreadable `Retry-After` delay, a negative number, or a non-finite number
- **THEN** the connector SHALL use exponential backoff with jitter
- **AND** SHALL NOT advance the cursor for the failed request

#### Scenario: Rate-limit header capture

- **WHEN** any Google Health API response carries rate-limit headers
- **THEN** the connector SHALL capture the values as Prometheus metrics labelled by resource

### Requirement: Health Status Reporting

The connector SHALL report health status via the shared heartbeat mechanism. Allowed states are `healthy | degraded | error` (no `broken` state). With multiple accounts, the connector SHALL report one heartbeat row per account AND a connector-level aggregate.

#### Scenario: Per-account heartbeat

- **WHEN** the connector runs polling loops for a given account
- **THEN** it SHALL emit a heartbeat row to `switchboard.connector_registry` with `connector_type = "google_health"` and `endpoint_identity = "google_health:user:<email>"`
- **AND** the per-account `state` and `error_message` fields SHALL reflect only that account's polling outcome

#### Scenario: Aggregate state computation

- **WHEN** computing the connector-level aggregate `state` exposed on the connector's `/health` endpoint
- **THEN** it SHALL be the worst-of state across all per-account heartbeats (`error` > `degraded` > `healthy`)
- **AND** the per-account heartbeat rows SHALL remain individually queryable

#### Scenario: Healthy heartbeat

- **WHEN** the connector has successfully fetched and submitted at least one envelope in the last 2 poll intervals
- **THEN** the heartbeat SHALL report `status = "healthy"`

#### Scenario: Degraded heartbeat

- **WHEN** the connector is running in degraded mode (missing scopes, no primary account, or consecutive API failures)
- **THEN** the heartbeat SHALL report `status = "degraded"` with a structured reason code

#### Scenario: Error heartbeat

- **WHEN** the connector has detected refresh-token invalidation (confirmed 401 after refresh)
- **THEN** the heartbeat SHALL report `status = "error"` with `error_message` set to `"scope_revoked"` or `"token_invalid"`

### Requirement: Source Filter Gate

The connector SHALL evaluate every `ingest.v1` envelope against the source
filter gate before submission, and SHALL treat a dropped envelope as handled
for cursor purposes.

#### Scenario: Source filter gate evaluation

- **WHEN** the connector is about to submit an `ingest.v1` envelope
- **THEN** it SHALL invoke `IngestionPolicyEvaluator` with scope `connector:google_health:<endpoint_identity>`
- **AND** if the evaluator returns `drop`, the envelope SHALL be recorded in the filtered-events buffer and the cursor SHALL still advance

### Requirement: Filtered Event Flush

The connector SHALL record every envelope the source filter gate drops and
flush those records at the end of the poll cycle.

#### Scenario: Filtered envelope recording

- **WHEN** the source filter gate drops an envelope
- **THEN** the connector SHALL buffer a record with `connector_type="google_health"`, `source_channel="wellness"`, `status="filtered"`, and flush to `connectors.filtered_events` at end of poll cycle

### Requirement: Replay Queue Drain

The connector SHALL drain pending replay requests targeting it before doing
new work in a poll cycle.

#### Scenario: Replay drain on each poll cycle

- **WHEN** a poll cycle begins
- **THEN** the connector SHALL first drain any pending replay requests targeting `connector_type="google_health"`

### Requirement: Structural Cost Gates Not Applicable

Wellness is a single-owner passive signal. The connector SHALL NOT invoke participant-count or chat-metadata structural cost gates.

#### Scenario: Structural cost gates are not invoked

- **WHEN** the connector prepares a wellness envelope for submission
- **THEN** it SHALL NOT invoke participant-count or chat-metadata structural cost gates

### Requirement: Chronicler Compatibility Deferred

The Google Health connector SHALL defer direct raw-event projection to
Chronicler and SHALL defer Google Health workout ingestion. Its supported
sleep and daily-summary envelopes continue through the Health fact pipeline,
where Chronicler may read approved durable facts asynchronously after Health
`mem_011` applies its scoped `SELECT` read grant.

ID: REQ-connector-google-health-015
Source: RFC 0014 Amendment 1; [Observed] `src/butlers/connectors/google_health.py`

#### Scenario: Google Health not projected by Chronicler initially

- **WHEN** the Google Health connector emits wellness envelopes
- **THEN** Chronicler SHALL NOT receive those raw connector events directly
- **AND** any Chronicler projection SHALL run asynchronously from its
  approved `health.facts` read surface, enabled by the existing Health
  `mem_011` grant, rather than from a connector route
- **AND** the connector SHALL NOT claim that its envelopes alone establish a
  Chronicler source adapter

#### Scenario: Workout ingestion remains deferred

- **WHEN** the connector runs its configured resource bundles
- **THEN** it SHALL NOT emit a workout resource or a wellness envelope that
  maps to `workout_session`
- **AND** it SHALL NOT write a `workout_session` Health fact through its
  current ingest contract
- **AND** the existence of a Chronicler adapter for a separately present
  `workout_session` fact SHALL NOT be represented as Google Health connector
  workout support

### Requirement: Helm startup waits for Health route acceptance

The Helm-managed Google Health connector SHALL wait for Health's route acceptance before starting its polling process, after the existing OAuth and Switchboard startup gates. This deployment gate SHALL leave runtime account discovery and polling profiles unchanged and SHALL NOT add target gates to other connectors.

ID: REQ-connector-google-health-016
Source: vision.md Non-Negotiable Rules 4 and 7; RFC 0008 Internal Observer and Deployment Readiness Boundary; daemon _identity_facts; bu-1jkc89; owner decision bu-un8ey6 (verified HTTPS in the opt-in Health TLS mode)
Scope: v1-mandatory

#### Scenario: Expected Health identity releases startup

- **WHEN** the existing Google Health initialization gates have completed
- **THEN** a further gate SHALL poll `http://butlers-up:41103/internal/control-plane/identity` in both split and unsplit control-plane deployments when Health service TLS is disabled
- **AND** when Health service TLS is enabled, it SHALL poll `https://butlers-up:41103/internal/control-plane/identity` with the configured Health CA and service hostname verification
- **AND** it SHALL release startup only for HTTP 200 containing a JSON object with `schema_version=butler.control.v1`, `butler_name=health`, an exact integer positive `boot_epoch`, and literal boolean `accepting_routes=true`
- **AND** a transient refusal followed by qualifying readiness SHALL allow startup within the remaining deadline

#### Scenario: Missing or invalid readiness keeps polling stopped

- **WHEN** Health reports HTTP success without the required identity and route acceptance, including false, absent or string readiness, a wrong name or schema, nonpositive or noninteger epoch, malformed JSON, oversized response or unavailable endpoint
- **THEN** the init container SHALL NOT release the connector polling process
- **AND** it SHALL retry within its finite startup deadline without logging response bodies or exception content

#### Scenario: Deadline failure remains bounded

- **WHEN** Health never supplies qualifying readiness before the startup deadline
- **THEN** the gate SHALL exit nonzero, permitting Kubernetes to retry the init container
- **AND** the default overall deadline SHALL be 300 seconds, polling interval five seconds, each entire HTTP attempt at most five seconds and the remaining deadline, and each response at most 2 KiB
- **AND** redirects and environment proxy routing SHALL NOT bypass the configured endpoint
- **AND** missing or invalid HTTPS trust configuration, an untrusted certificate, or a service hostname mismatch SHALL prevent startup

#### Scenario: Startup observation has no recovery authority

- **WHEN** the startup gate succeeds or fails
- **THEN** it SHALL NOT change inboxes, cursors, delivery records, replay state or connector runtime retry behavior
- **AND** its success SHALL NOT claim recovery of already accepted ingestion or guarantee availability after startup
