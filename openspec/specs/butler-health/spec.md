# Health Butler Role

## Purpose
The Health butler (port 41103) is a health tracking companion for measurements, medications, conditions, symptoms, diet, and nutrition.

## Requirements

### Requirement: Health Butler Identity and Runtime

The health butler SHALL track health data with compound JSONB values and domain-specific analysis tools.

#### Scenario: Identity and port
- **WHEN** the health butler is running
- **THEN** it operates on port 41103 with description "Health tracking assistant for measurements, medications, diet, food preferences, nutrition, meals, and symptoms"
- **AND** it uses the `codex` runtime adapter with a maximum of 3 concurrent sessions
- **AND** its database schema is `health` within the consolidated `butlers` database

#### Scenario: Module profile
- **WHEN** the health butler starts
- **THEN** it loads modules: `calendar` (Google provider, suggest conflicts policy), `contacts` (Google provider, sync enabled, 15-minute interval, 6-day full sync), `memory`, and `google_health` (no config keys required)
- **AND** `google_health` declares `dependencies = []` at the `Module` level — it does not declare a module-level dependency on `memory` and instead relies on the butler's module topological-init ordering plus the handler's runtime use of memory-module MCP tools

### Requirement: Health Butler Tool Surface

The health butler SHALL provide measurement, medication, condition, symptom, meal, and research tools.

#### Scenario: Tool inventory
- **WHEN** a runtime instance is spawned for the health butler
- **THEN** it has access to: `measurement_log`, `measurement_history`, `measurement_latest`, `medication_add`, `medication_list`, `medication_log_dose`, `medication_history`, `condition_add`, `condition_list`, `condition_update`, `symptom_log`, `symptom_history`, `symptom_search`, `meal_log`, `meal_history`, `nutrition_summary`, `research_save`, `research_search`, `health_summary`, `trend_report`, and calendar tools
- **AND** it SHALL additionally have access to: `health_sleep_latest`, `health_sleep_history`, `health_hr_history`, `health_hrv_history`, `health_spo2_history`, `health_breathing_rate_history`, `health_activity_summary`, `health_vo2_max_latest`

### Requirement: Health Data Conventions

Health data SHALL use compound JSONB values and standardized severity scales.

#### Scenario: Measurement conventions
- **WHEN** measurements are logged
- **THEN** compound JSONB values are supported (e.g., blood pressure as `{"systolic": 120, "diastolic": 80}`)
- **AND** symptom severity is rated 1-10 (1 = mild, 10 = severe)
- **AND** medication adherence is calculated based on frequency

### Requirement: Health Butler Schedules
The health butler runs health checks, memory jobs, and insight scans. The `insight-scan` job SHALL
run on a **weekly** cadence (changed from the prior monthly `0 7 15 * * *`) so cross-signal
correlation freshness meets the Insight pillar; Phase D confirms weekly stays cost-GREEN because the
job is per-deployment, not per-pageview.

#### Scenario: Scheduled task inventory
- **WHEN** the health butler daemon is running
- **THEN** it executes: `memory-consolidation` (`0 */6 * * *`, job), `memory-episode-cleanup`
  (`0 4 * * *`, job), and `insight-scan` (`0 7 * * 1`, job: evaluate health domain data and generate
  insight candidates, including cross-signal correlation candidates)
- **AND** the `insight-scan` cron MUST be weekly, not the prior monthly `0 7 15 * * *`

### Requirement: Health Butler Skills

The health butler SHALL have check-in and trend interpretation skills.

#### Scenario: Skill inventory
- **WHEN** the health butler operates
- **THEN** it has access to `health-check-in` (guided health check-in workflow covering medication adherence, vitals, symptoms, diet, and summary) and `trend-interpreter` (measurement trend interpretation and anomaly detection for BP, weight, glucose, heart rate), plus shared skills `butler-memory` and `butler-notifications`

### Requirement: Health Memory Taxonomy

The health butler SHALL use a clinical memory taxonomy with permanence based on condition chronicity.

#### Scenario: Memory classification
- **WHEN** the health butler extracts facts
- **THEN** it uses subjects like medication names, condition names, or "user"; predicates like `medication`, `medication_frequency`, `condition_status`, `symptom_pattern`, `dietary_restriction`, `allergy`; permanence `stable` for chronic conditions and allergies, `standard` for current medications and symptoms, `volatile` for acute symptoms

### Requirement: Health data stored as temporal facts

The health butler SHALL store measurements, symptoms, medication doses, medications, conditions, and research as SPO facts in the memory module's facts table rather than dedicated CRUD tables. All facts use `scope='health'` and `entity_id = owner_entity_id`, and their predicates are registered in the memory predicate registry.

#### Scenario: Measurement tools as temporal fact wrappers
- **WHEN** `measurement_log` is called to record a measurement
- **THEN** it MUST internally call `store_fact` with `predicate='measurement_{type}'`, `valid_at=measured_at`, `entity_id=owner_entity_id`, `scope='health'`, and `metadata={value, unit, notes}`
- **AND** `content` MUST be a human-readable summary (e.g. `"Weight: 72.5 kg"`)
- **AND** when `measurement_history` or `measurement_latest` is called
- **THEN** they MUST query facts with predicate matching `measurement_{type}`, ordered by `valid_at DESC`

#### Scenario: Owner measurement provenance
- **WHEN** `measurement_log` writes a new owner-supplied measurement fact
- **THEN** its metadata MUST carry the canonical `source='owner_log'` attribution key
- **AND** `measurement_update` MUST preserve any existing canonical `source` or legacy `provider` attribution while changing the measurement's editable fields

#### Scenario: Symptom tools as temporal fact wrappers
- **WHEN** `symptom_log` is called
- **THEN** it MUST internally call `store_fact` with `predicate='symptom'`, `valid_at=occurred_at`, `entity_id=owner_entity_id`, `scope='health'`, and `metadata={severity, condition_id, notes}`
- **AND** `content` MUST be the symptom name
- **AND** `symptom_history` and `symptom_search` MUST query facts with `predicate='symptom'`

#### Scenario: Medication dose tools as temporal fact wrappers
- **WHEN** `medication_log_dose` is called
- **THEN** it MUST internally call `store_fact` with `predicate='took_dose'`, `valid_at=taken_at`, `entity_id=owner_entity_id`, `scope='health'`, and `metadata={medication_id, skipped, notes}`
- **AND** `medication_history` MUST query facts with `predicate='took_dose'`
- **AND** a medication's course MUST be every `medication` fact of its subject, across all validities, created after the subject's latest retraction before it and up to and including the first retraction at or after it; an edit (which supersedes the fact with a new id) continues the course, and a delete ends it so a re-add starts a new course
- **AND** every dose read for one medication (`medication_history`, `trend_report` adherence, the adherence-dip insight scan, and the dashboard `GET /medications/{id}/doses`) MUST match doses whose `medication_id` is any fact of the medication's course; dose records MUST NOT be rewritten
- **AND** the expected-dose denominator (`trend_report` and `GET /medications/{id}/adherence`) MUST cap the window at the course start (its earliest fact's `created_at`), not the current fact's `created_at`, so adherence never exceeds 100% after an edit

#### Scenario: Medication property fact wrappers
- **WHEN** `medication_add` is called
- **THEN** it MUST internally call `store_fact` with `predicate='medication'`, `valid_at=NULL` (property fact), `entity_id=owner_entity_id`, `scope='health'`, and `metadata={name, dosage, frequency, schedule, active, notes}`
- **AND** `content` MUST be `"{name} {dosage} {frequency}"`
- **AND** `medication_list` MUST query facts with `predicate='medication'` and `validity='active'`
- **AND** multiple active medications (different names) MUST coexist because content differentiates them

#### Scenario: Condition property fact wrappers
- **WHEN** `condition_add` or `condition_update` is called
- **THEN** it MUST internally call `store_fact` with `predicate='condition'`, `valid_at=NULL`, `entity_id=owner_entity_id`, `scope='health'`, and `metadata={name, status, diagnosed_at, notes}`
- **AND** `content` MUST be `"{name}: {status}"`
- **AND** `condition_list` MUST query facts with `predicate='condition'` and `validity='active'`

#### Scenario: Research property fact wrappers
- **WHEN** `research_save` is called
- **THEN** it MUST internally call `store_fact` with `predicate='research'`, `valid_at=NULL`, `entity_id=owner_entity_id`, `scope='health'`, `content=research_content`, and `metadata={title, tags, source_url, condition_id}`
- **AND** `research_search` MUST use `memory_search` with `predicate='research'` and `scope='health'`

#### Scenario: health_summary and trend_report query facts
- **WHEN** `health_summary` is called
- **THEN** it MUST aggregate across facts with `scope='health'` and `entity_id=owner_entity_id` for all active medications, conditions, recent measurements, and recent symptoms
- **AND** when `trend_report` is called for a measurement type
- **THEN** it MUST query facts with `predicate='measurement_{type}'` and `valid_at` in the requested date range, returning the same response shape as before (data_points, trend, min, max, avg)

### Requirement: Meal tracking as bitemporal facts

The health butler SHALL store meal observations using the memory module's meal-specific temporal predicates and nutrition metadata, enabling historical meal querying and pattern analysis.

#### Scenario: Meal predicates and temporal facts
- **WHEN** the health butler logs a meal via `meal_log`
- **THEN** the meal data MUST be stored as temporal facts using predicates: `meal_breakfast`, `meal_lunch`, `meal_dinner`, or `meal_snack` (depending on meal type)
- **AND** each meal fact MUST have `valid_at` set to the meal's timestamp (when the meal was consumed)
- **AND** multiple meals of the same type on different days represent separate temporal facts with different `valid_at` values and MUST NOT supersede each other
- **AND** the subject MUST be "user" or the entity ID of the person
- **AND** the `scope` MUST be "health" to isolate meal facts

#### Scenario: Meal nutrition metadata
- **WHEN** a meal fact is stored
- **THEN** the meal `content` field MUST contain a human-readable description of the meal (e.g., "Grilled chicken salad with olive oil dressing")
- **AND** the fact's `metadata` JSONB MUST contain: `estimated_calories` (NUMBER), `macros` (OBJECT with `protein_g`, `carbs_g`, `fat_g`), `logged_at` (ISO 8601 timestamp), `meal_items` (ARRAY of food items with optional allergen tags)
- **AND** metadata MUST support optional fields: `mood_before` (1-10), `satisfaction` (1-10), `symptom_notes` (TEXT), `tags` (ARRAY of dietary markers like "low-carb", "vegetarian", "spicy")

#### Scenario: Meal tools as fact-query wrappers
- **WHEN** `meal_log` is called to record a meal
- **THEN** it MUST internally call `memory_store_fact` with the appropriate meal predicate, `valid_at`, and nutrition metadata
- **AND** when `meal_history` is called to retrieve meal observations
- **THEN** it SHOULD prefer `memory_search` or `memory_recall` with `scope='health'` and predicate filters for `meal_breakfast`, `meal_lunch`, `meal_dinner`, `meal_snack` for open-ended semantic searches
- **BUT** when the query requires predicate filtering combined with a date-range constraint (e.g., "meals between 2024-01-01 and 2024-01-07"), `meal_history` MAY use direct asyncpg SQL against the health butler's fact tables instead of `memory_search`/`memory_recall`, because those memory APIs do not expose structured date-range predicates
- **AND** `nutrition_summary` MUST aggregate nutrition metadata across multiple meal facts in a date range by sum of calories and macros; it MAY use direct SQL for this aggregation since it requires date-bounded GROUP BY queries that `memory_search`/`memory_recall` do not support

### Requirement: Health Insight Scan Job
The health butler's `insight-scan` job SHALL evaluate health domain data and produce insight
candidates covering measurement gaps, medication refill timing, symptom trend alerts, health streaks,
**and cross-signal correlations**. All candidates are submitted via the Switchboard's
`propose_insight_candidate()` MCP tool — the butler does not write to `public.insight_candidates`
directly. Cross-signal correlation runs **only** inside this scheduled job; it MUST NOT run
live-on-GET (the Phase D RED design). Correlation that requires data owned by another butler (e.g.
Home Assistant environmental sensors in the `home` butler) MUST reach that data via cross-butler
MCP/Switchboard, never a direct cross-schema DB read.

#### Scenario: Insight-scan job handler registration
- **WHEN** the health butler starts
- **THEN** it SHALL register an `insight-scan` job handler that is invokable by the scheduler's `job` dispatch mode

#### Scenario: Candidate submission via Switchboard MCP
- **WHEN** the `insight-scan` job generates a candidate
- **THEN** it SHALL submit the candidate by calling the Switchboard's `propose_insight_candidate()` MCP tool
- **AND** if the tool returns `{"status": "filtered"}`, the butler SHALL skip remaining candidates (verbosity is off)
- **AND** if the tool returns `{"status": "error"}`, the butler SHALL log the error and continue with remaining candidates

#### Scenario: Measurement gap insights
- **WHEN** the insight-scan job evaluates measurement gaps
- **THEN** it SHALL generate candidates for measurement types where the time since last measurement exceeds 2x the user's typical cadence for that measurement type
- **AND** the typical cadence SHALL be computed as the median interval between the last 10 measurements of that type
- **AND** gaps exceeding 3x the typical cadence SHALL have priority 75
- **AND** gaps exceeding 2x the typical cadence SHALL have priority 55
- **AND** the `dedup_key` SHALL be `health:measurement-gap:{measurement-type}`
- **AND** `expires_at` SHALL be 3 days from generation
- **AND** measurement types with fewer than 3 historical entries SHALL be excluded (insufficient data for cadence computation)
- **AND** before proposing a gap, the detector SHALL upsert `health:measurement-gap:{measurement-type}` through the shared expected-signals helper
- **AND** connector-backed measurements SHALL join the canonical connector liveness projection
- **AND** stale, offline, unhealthy, unknown, or unreadable producer evidence SHALL produce `unmeasurable` and no measurement-gap candidate

#### Scenario: Medication refill timing insights
- **WHEN** the insight-scan job evaluates active medications
- **THEN** it SHALL generate candidates for medications where dose logging frequency suggests the supply will run out within 14 days (based on prescribed frequency vs logged doses)
- **AND** estimated depletion within 3 days SHALL have priority 90 (time-critical)
- **AND** estimated depletion within 7 days SHALL have priority 75
- **AND** estimated depletion within 14 days SHALL have priority 60
- **AND** the `dedup_key` SHALL be `health:medication-refill:{medication-id}`
- **AND** `expires_at` SHALL be the estimated depletion date
- **AND** medications with `active=false` SHALL be excluded

#### Scenario: Symptom trend alerts
- **WHEN** the insight-scan job evaluates recent symptom logs
- **THEN** it SHALL generate candidates when the same symptom is logged 3+ times in the past 7 days
  with severity >= 3 on the 1-10 severity scale (per the Health Data Conventions; the symptoms page
  bands severity at 2/5/8 on the same 1-10 scale)
- **AND** priority SHALL be 70, `dedup_key` SHALL be
  `health:symptom-trend:{symptom-name}:{year-week}`, `expires_at` 3 days, and the message SHALL
  include count and average severity

#### Scenario: Health streak recognition
- **WHEN** the insight-scan job detects a positive health streak
- **THEN** it SHALL generate candidates for notable streaks (e.g. "7 consecutive days of logging
  meals")
- **AND** priority SHALL be 25, `dedup_key` `health:streak:{measurement-type}:{streak-milestone}`,
  `cooldown_days` 30, `expires_at` 7 days, milestones at 7/30/60/90/180/365 days
- **AND** streaks MUST be stated as observations, never framed as a reward or achievement

#### Scenario: Cross-signal correlation candidates via cross-butler MCP
- **WHEN** the insight-scan job evaluates cross-signal correlations
- **THEN** it SHALL generate candidates for co-occurrence patterns such as Home Assistant
  environment (bedroom temperature, air quality) ↔ sleep/symptom signals, adherence dips preceding
  symptom flares, and slow measurement drift
- **AND** it SHALL obtain any data owned by another butler (e.g. Home Assistant data in the `home`
  butler) via cross-butler MCP/Switchboard, never a direct cross-schema DB read
- **AND** the candidate message SHALL use **co-occurrence framing only**, never a causal claim and
  never a clinical interpretation (e.g. "on nights the bedroom ran warm, sleep ran shorter"), so it
  passes the non-diagnostic voice-lint
- **AND** correlation SHALL run only in this scheduled job and SHALL NOT be computed live-on-GET

#### Scenario: Correlation candidates surface through the insight reader
- **WHEN** a cross-signal correlation candidate is accepted into `public.insight_candidates`
- **THEN** the `/health` Overview attention index SHALL surface it by reading
  `GET /api/switchboard/insights?butler=health&status=pending` (it MUST NOT recompute the correlation on read)

### Requirement: Wellness Memory Taxonomy

The Health butler SHALL store Google-Health-derived facts using the SPO temporal-fact taxonomy established by `crud-to-spo-migration`, under `scope='health'` and `entity_id=owner_entity_id`. Measurement-shaped records SHALL use the canonical `measurement_{type}` predicate pattern; genuinely non-measurement records (sleep sessions) SHALL use their own predicates. Every new predicate SHALL be registered in the memory module's `predicate_registry`.

#### Scenario: Predicate taxonomy

- **WHEN** the Health butler ingests a `wellness/google_health` envelope
- **THEN** it SHALL store facts using one of the following predicates:
  - `sleep_session` — `valid_at` = session start timestamp, metadata includes `session_id`, `end_time`, `duration_ms`, `efficiency`, `minutes_asleep`, `minutes_awake`, `stages: {deep, light, rem, wake}`
  - `sleep_stage_summary` — `valid_at` = session start, metadata includes `session_id` and full stage breakdown
  - `measurement_resting_hr` — `valid_at` = date 00:00 in the owner's local timezone, metadata includes `value` (bpm) and `heart_rate_zones`
  - `measurement_hrv` — `valid_at` = date 00:00 local, metadata includes `daily_rmssd`, `deep_rmssd`, `coverage`
  - `measurement_spo2` — `valid_at` = date 00:00 local, metadata includes `avg`, `min`, `max`
  - `measurement_breathing_rate` — `valid_at` = date 00:00 local, metadata includes `value` (breaths per minute)
  - `measurement_steps` — `valid_at` = date 00:00 local, metadata includes `value`, `distance_km`, `floors`
  - `measurement_active_minutes` — `valid_at` = date 00:00 local, metadata includes `very_active`, `fairly_active`, `lightly_active`, `sedentary`
  - `measurement_vo2_max` — `valid_at` = date 00:00 local, metadata includes `range_low`, `range_high`, `midpoint`
- **AND** every wellness fact SHALL have `entity_id = owner_entity_id`
- **AND** every wellness fact SHALL have `scope = 'health'`
- **AND** `measurement_resting_hr` SHALL NOT collide with the pre-existing `measurement_heart_rate` predicate — `measurement_resting_hr` is a daily summary derived from continuous monitoring, whereas `measurement_heart_rate` is a point-in-time manual reading

#### Scenario: Predicate registry registration

- **WHEN** the Health butler's migrations run
- **THEN** all nine wellness predicates SHALL be upserted into the memory module's `predicate_registry` with the entity-type and cardinality metadata the registry requires
- **AND** the migration SHALL be idempotent (re-running produces no duplicates)

#### Scenario: Memory classification

- **WHEN** the Health butler classifies wellness facts for memory retention
- **THEN** it SHALL use `permanence = 'standard'` for daily summaries (they are the permanent record of a completed day)
- **AND** SHALL use `permanence = 'standard'` for sleep sessions
- **AND** SHALL NOT use `permanence = 'volatile'` for wellness data (wellness signals are historically valuable for trend analysis)

### Requirement: Wellness Envelope Ingestion Path

The Health butler SHALL receive `wellness/google_health` envelopes from the Switchboard via the standard route-execute pathway. The butler's module code SHALL translate each envelope into predicate-keyed memory facts.

#### Scenario: Route-execute entry

- **WHEN** the Switchboard dispatches an accepted `wellness/google_health` envelope to the Health butler
- **THEN** dispatch SHALL use the same pathway used for other non-interactive channels today (no per-butler ingest-handler registry)

#### Scenario: Envelope to fact translation

- **WHEN** the Health butler processes a wellness envelope
- **THEN** it SHALL extract `payload.raw` (the full Google Health API response dict)
- **AND** SHALL derive the appropriate predicate from the envelope's resource hint
- **AND** SHALL call the memory module's fact-store write tool (tool name confirmed against `src/butlers/modules/memory/tools/__init__.py` — `memory_store_fact`) with the derived predicate, `valid_at`, `entity_id = owner_entity_id`, `scope = 'health'`, and `metadata` matching the predicate taxonomy
- **AND** SHALL stamp a canonical `source` metadata key (`"google_health"`) on the fact so the reading is attributable by `GET /api/health/measurements/sources`
- **AND** SHALL be safe under replay (duplicate envelopes with the same `control.idempotency_key` SHALL NOT produce duplicate facts)

#### Scenario: Canonical source-attribution key

- **WHEN** the Health butler writes any wellness measurement fact (from either the `google_health` or `home_assistant` arm)
- **THEN** the fact's `metadata` SHALL carry a single canonical `source` key (`"google_health"` or `"home_assistant"` respectively) — the key `GET /api/health/measurements/sources` reads first
- **AND** the source endpoint SHALL resolve the source name as `COALESCE(metadata->>'source', metadata->>'provider')` so facts written before this convention (carrying only the legacy `provider` key) remain attributable without a backfill

#### Scenario: Scope revocation during in-flight envelope

- **WHEN** the translation runs but the Google Health module reports that scopes are no longer granted
- **THEN** the Health butler SHALL still store the fact (the envelope pre-dates the revocation and is legitimate data)
- **AND** SHALL NOT treat the ingest as an error

#### Scenario: Malformed payload

- **WHEN** a wellness envelope's `payload.raw` is missing expected fields for the derived predicate
- **THEN** the Health butler SHALL log a warning with the offending record identifier
- **AND** SHALL NOT crash the butler
- **AND** SHALL skip the fact without advancing any butler-side state

### Requirement: Owner identity validation for wellness ingest

The Health butler SHALL accept wellness envelopes whose `sender.identity` resolves to any active Google account in `public.google_accounts` owned by the butler's owner entity, not just the primary account.

#### Scenario: Owner account accepted (any health-scoped account)

- **WHEN** a wellness envelope arrives whose `sender.identity` matches the `google_user_id` (canonically the email today) of ANY active `public.google_accounts` row whose `entity_id` equals the owner entity AND whose `granted_scopes` contains all three Google Health scopes
- **THEN** the Health butler SHALL accept and translate the envelope as normal
- **AND** the resulting fact's `entity_id` SHALL be the owner entity (single owner; one fact graph, regardless of which Google account ingested the data)

#### Scenario: Foreign-identity rejection

- **WHEN** a wellness envelope arrives whose `sender.identity` does NOT match any active health-scoped `google_accounts` row for the owner entity
- **THEN** the Health butler SHALL reject the envelope without storing any fact
- **AND** SHALL log a warning naming the mismatched identity and listing the recognised owner identities

### Requirement: Wellness envelope translation dispatches on source provider

The Health butler's wellness ingest SHALL dispatch translation on
`source.provider`. Envelopes with `provider = "google_health"` SHALL be
translated by resource-segment parsing of `external_event_id`, the
resource→predicate table, and owner-account sender validation.
Envelopes with `provider = "home_assistant"` SHALL be translated from the
normalized `payload.raw.wellness_measurement` object. Envelopes with any other
provider SHALL be rejected with a labeled rejection metric and no fact written.

#### Scenario: Home Assistant measurement translated to a fact

- **WHEN** a wellness envelope arrives with `source.provider =
  "home_assistant"` and a well-formed `wellness_measurement` payload
  (`metric`, numeric `value`, `unit`, `valid_at`, `source_entity_id`)
- **THEN** the Health butler SHALL write exactly one fact with predicate
  `measurement_{metric}`, `scope = "health"`, `valid_at` from the payload,
  `entity_id` = the owner entity, and `metadata` containing at least
  `source` (the canonical source-attribution key, value `"home_assistant"`),
  `source_entity_id`, `unit`, and the numeric `value`
- **AND** SHALL NOT spawn an LLM session to do so

#### Scenario: Malformed Home Assistant payload rejected

- **WHEN** a wellness envelope arrives with `source.provider =
  "home_assistant"` but `wellness_measurement` is missing, non-numeric, or
  lacks `metric`/`valid_at`
- **THEN** the Health butler SHALL reject the envelope without storing any fact
- **AND** SHALL increment a rejection metric labeled with the failure reason

#### Scenario: Sender validation is provider-appropriate

- **WHEN** a `home_assistant` wellness envelope arrives with
  `sender.identity` set to the source HA entity_id (a device identifier, not
  an owner Google account)
- **THEN** the Health butler SHALL NOT apply Google-account sender validation
  to it
- **AND** SHALL accept it on the basis of `source.provider =
  "home_assistant"` plus a well-formed `wellness_measurement` payload
- **AND** Google Health envelopes SHALL continue to validate against the
  owner's health-scoped Google accounts unchanged

#### Scenario: Implausible weight held as unconfirmed

- **WHEN** a `home_assistant` wellness envelope carries a `weight` reading in kilograms and the owner has at least 3 active `measurement_weight` facts in the 30 days before its `valid_at`
- **AND** the reading deviates from the median of those facts by more than 15%
- **THEN** the Health butler SHALL store it as a fact with `validity = 'candidate'` and `metadata.held` naming the reason and baseline, so it is not asserted and no active-only reader (series, projection, briefs) sees it
- **AND** SHALL increment `health_wellness_ingest_total` with outcome `held_implausible` and return status `held_implausible`
- **AND** a reading within the threshold, or with fewer than 3 baseline readings, SHALL be stored `active` as before

#### Scenario: Implausible weights already asserted are retracted

- **WHEN** migration `health_009` runs
- **THEN** each active Home Assistant sourced `measurement_weight` fact deviating by more than 15% from the median of the other active weight facts within 15 days either side (at least 3) SHALL become `retracted`
- **AND** facts from other sources or predicates SHALL be untouched and a rerun SHALL retract nothing further

### Requirement: Cross-provider measurement idempotency

Facts translated from `home_assistant` wellness envelopes SHALL carry an
explicit provider-agnostic idempotency key derived from
`(owner_entity_id, scope, predicate, valid_at)` — excluding provider and
source episode — so that the same physical reading delivered through multiple
providers or replays at the same `valid_at` stores exactly one fact
(first-writer-wins via the existing `(tenant_id, idempotency_key)` no-op
check).

#### Scenario: Duplicate delivery stores one fact

- **WHEN** the same `home_assistant` wellness envelope is delivered twice
  (e.g. connector replay after checkpoint overlap)
- **THEN** exactly one fact SHALL exist for that
  `(predicate, valid_at)`
- **AND** the second write SHALL be a no-op returning the existing fact id

#### Scenario: Same reading from two providers stores one fact

- **WHEN** a reading with identical `predicate` and `valid_at` has already
  been stored from another wellness provider using the same provider-agnostic
  key
- **THEN** the `home_assistant` translation SHALL be a no-op
- **AND** the surviving fact SHALL be the first writer's

#### Scenario: Distinct readings are not collapsed

- **WHEN** two readings share a predicate but differ in `valid_at`
- **THEN** both SHALL be stored as separate facts

### Requirement: Dashboard dose-logging route

The health butler's dashboard API SHALL expose `POST /api/health/medications/{id}/doses` so the
owner can log a medication dose from the dashboard. The route writes the same `took_dose` temporal
fact that the `medication_log_dose` MCP tool writes — no new table and no new column.

#### Scenario: Logging a dose writes a took_dose fact

- **WHEN** the owner calls `POST /api/health/medications/{id}/doses` with an optional `taken_at`,
  `skipped` (default `false`), and `notes`
- **THEN** the route MUST store a `took_dose` fact with `valid_at = taken_at` (or now), `scope =
  'health'`, `entity_id = owner_entity_id`, and `metadata = {medication_id, skipped, notes}`
- **AND** it MUST return the created dose with HTTP 201
- **AND** it MUST invalidate the per-owner briefing cache so the next briefing reflects the dose

#### Scenario: No new schema for dose logging

- **WHEN** the dose-logging route runs
- **THEN** it MUST write to the existing `health.facts` store using the `took_dose` predicate
- **AND** it MUST NOT require any new table, column, or DDL

### Requirement: Frequency-expected adherence route

The health butler's dashboard API SHALL expose `GET /api/health/medications/{id}/adherence` that
returns adherence computed against the medication's prescribed frequency (expected doses), not a
naive taken/total ratio. The expected-dose denominator MUST be derived from the same
frequency-to-doses-per-day helper used by the insight-scan job, lifted into a shared module so the
route and the job agree on the denominator.

#### Scenario: Adherence response shape

- **WHEN** the owner calls `GET /api/health/medications/{id}/adherence?window_days=30`
- **THEN** the response MUST include `expected_doses`, `taken_doses`, `skipped_doses`, and
  `adherence_rate`
- **AND** `expected_doses` MUST be computed from the prescribed frequency over the window, not from
  the count of logged doses

#### Scenario: Shared denominator with the insight job

- **WHEN** the adherence route and the insight-scan job both compute expected doses for the same
  medication and window
- **THEN** they MUST use the same shared frequency-to-doses-per-day helper
- **AND** they MUST produce the same expected-dose denominator

### Requirement: Nutrition summary route

The health butler's dashboard API SHALL expose `GET /api/health/nutrition/summary` that aggregates
calories and macros across meal facts in a date range, exposing over HTTP the rollup the
`nutrition_summary` MCP tool already computes. No new table or column.

#### Scenario: Nutrition summary aggregation

- **WHEN** the owner calls `GET /api/health/nutrition/summary?start=&end=`
- **THEN** the response MUST include `total_calories`, total macros, a `daily_avg`, `meal_count`, and
  `days`
- **AND** the figures MUST be aggregated from existing meal facts (`meal_*` predicates) over the
  range, with no new schema

### Requirement: Owner-timezone day-boundary date filters

The health butler's dashboard API date-range filters (`since`/`until` on `GET /api/health/meals`,
`GET /api/health/measurements`, `GET /api/health/symptoms`, `GET /api/health/medications/{id}/doses`;
`start`/`end` on `GET /api/health/nutrition/summary`) compare against the `valid_at` timestamptz
column. A bare `YYYY-MM-DD` day key — the shape the dashboard sends (see
`frontend/src/lib/day-window.ts`) — MUST be interpreted as an owner-timezone calendar-day boundary,
not midnight in the database session timezone.

#### Scenario: Bare day key resolves to owner-timezone boundaries

- **WHEN** a bare `YYYY-MM-DD` day key is passed as a lower bound (`since`/`start`)
- **THEN** it MUST resolve to `00:00:00.000000` in the owner's configured timezone
- **WHEN** a bare `YYYY-MM-DD` day key is passed as an upper bound (`until`/`end`)
- **THEN** it MUST resolve to `23:59:59.999999` in the owner's configured timezone, so an entry logged
  later that same owner-day is not truncated by an inclusive `valid_at <=` comparison
- **AND** a full ISO-8601 timestamp value MUST be parsed and used as-is (unchanged from prior
  behavior) rather than reinterpreted as a day key

### Requirement: [TARGET-STATE] Health Voice briefing route

The health butler's dashboard API SHALL expose `GET /api/health/briefing`, an owner-only LLM Voice
composer that mirrors `GET /api/dashboard/briefing` (see the `dashboard-briefing` spec). It returns a
`Briefing` object (`greet`, `headline`, `elaboration`, `source`, `state_class`, `generated_at`). It
SHALL be **templated-only by default**, with LLM elaboration enabled only behind a cost flag; it
SHALL cache per owner for 5 minutes; and it SHALL never raise — any LLM, lint, or timeout failure
falls through to the deterministic templated paragraph. The `source` field is exactly one of
`"llm"` (a model-written elaboration) or `"fallback"` (the deterministic templated paragraph); the
dashboard BriefingStatus pill renders `source = "llm"` as `llm · cached` and `source = "fallback"`
as `templated`.

The briefing copy MUST pass a **non-diagnostic voice-lint** that extends the global
`voice_lint_passes`; on failure the elaboration MUST fall through to the templated fallback (never
raise). The lint MUST reject: (1) diagnosis/advice tokens — `diagnos*`, "you (may|might|could)
have", "risk of", "symptom of", "consistent with", "indicates", "should see a doctor", or any
treatment advice; (2) celebration/judgment — exclamation marks, first-person pronouns, praise tokens,
green-check/streak language; (3) future-tense markers ("will", "going to") — prediction is
diagnosis-adjacent; (4) clinical verdict adjectives ("elevated", "dangerously high") where a
measurement should instead be paired with the owner's own stored reference range.

#### Scenario: Templated-only by default

- **WHEN** the cost flag for LLM elaboration is off
- **THEN** `GET /api/health/briefing` MUST return a deterministic templated briefing with `source =
  "fallback"`
- **AND** it MUST NOT invoke an LLM

#### Scenario: Cached LLM elaboration when the flag is on

- **WHEN** the cost flag is on and an owner calls the endpoint within 5 minutes of a prior successful
  call
- **THEN** the response MUST be served from the per-owner 5-minute TTL cache
- **AND** `generated_at` MUST reflect the original cached generation time

#### Scenario: Voice-lint rejects a diagnostic line

- **WHEN** an LLM elaboration contains a diagnosis/advice token (e.g. "risk of" or "you may have")
- **THEN** the elaboration MUST be rejected and replaced with the templated fallback
- **AND** `source` MUST be `"fallback"`
- **AND** the endpoint MUST NOT raise

#### Scenario: Endpoint never raises

- **WHEN** the LLM transport is unreachable or times out
- **THEN** the response MUST be HTTP 200 with the templated fallback paragraph
- **AND** `source` MUST be `"fallback"`

#### Scenario: Owner-only access

- **WHEN** a non-owner session calls `GET /api/health/briefing`
- **THEN** the response MUST be HTTP 403 and no cache entry is read or written

### Requirement: Travel Medication Snapshot MCP Provider
The Health butler SHALL expose a purpose-specific `medication_travel_snapshot` MCP tool for travel
preparation consumers. Health SHALL remain the authoritative owner of the underlying medication data.

#### Scenario: Active medications use the versioned minimum contract
- **WHEN** `medication_travel_snapshot` is called and active medications exist
- **THEN** it SHALL return a strict `health.medication-travel.v1` response with `status = "ok"`
- **AND** each medication SHALL contain exactly `name`, `dosage`, `frequency`, and `schedule`
- **AND** the provider SHALL read the canonical Health fact surface with `predicate = 'medication'`,
  `scope = 'health'`, and active validity
- **AND** it SHALL exclude medications whose metadata has `active = false`

#### Scenario: Private and unrelated Health fields are excluded
- **WHEN** Health projects a medication into the travel snapshot
- **THEN** it MUST NOT include notes, dose history, adherence, timestamps, raw fact content, entity
  identifiers, conditions, symptoms, measurements, or any other Health data

#### Scenario: No active medications is a successful empty response
- **WHEN** `medication_travel_snapshot` finds no active medications
- **THEN** it SHALL return `status = "ok"` with `medications = []` and no error

#### Scenario: Existing Health storage is reused
- **WHEN** this provider is deployed
- **THEN** it SHALL use the existing Health medication facts and SHALL NOT require a new table,
  column, cross-schema grant, or shared medication store

### Requirement: Medication supply quantity API remains owner-recorded truth

The Health dashboard medication API SHALL accept an optional `quantity` on
medication create and update requests only when it is a strictly positive whole
number. The value SHALL remain the owner-recorded count in the current supply;
the API and Health fact tools SHALL NOT derive, round, default, or infer a
quantity from dosage, frequency, dose logs, or a conventional pack size.

#### Scenario: Creating a medication with a known supply round-trips the count

- **WHEN** the owner calls `POST /api/health/medications` with a valid positive
  integer `quantity`
- **THEN** the route SHALL pass that exact quantity to the existing
  `medication_add` fact path and return it in the created `Medication` response
- **AND** the persisted medication fact SHALL carry the quantity and a
  `quantity_updated_at` timestamp from the existing server-side write path

#### Scenario: Creating a medication without a supply keeps it unknown

- **WHEN** the owner omits `quantity` from `POST /api/health/medications`
- **THEN** the route SHALL return `quantity: null` and
  `quantity_updated_at: null` in the created response
- **AND** it SHALL NOT insert a default, zero, or inferred quantity

#### Scenario: Updating quantity records the current fill or refill

- **WHEN** the owner calls `PUT /api/health/medications/{id}` with a valid
  positive integer `quantity`
- **THEN** the route SHALL pass only the supplied quantity through the existing
  `medication_update` path
- **AND** the resulting medication SHALL expose the exact quantity and a new
  `quantity_updated_at` timestamp anchored to that server write

#### Scenario: Omitting quantity during an edit preserves existing truth

- **WHEN** the owner updates other medication fields without supplying
  `quantity`
- **THEN** the existing quantity and `quantity_updated_at` SHALL remain
  unchanged, including when the prior quantity is unknown

#### Scenario: Invalid supply values are refused before any write

- **WHEN** a create or update request supplies zero, a negative number, a
  decimal, a boolean, a numeric string, or other malformed quantity
- **THEN** the API SHALL return HTTP 422 with typed validation detail
- **AND** it SHALL NOT invoke `medication_add` or `medication_update`

#### Scenario: Health reads preserve absence as unknown

- **WHEN** a medication fact has no owner-recorded quantity
- **THEN** `GET /api/health/medications` SHALL return `quantity: null` and
  `quantity_updated_at: null`
- **AND** no Health API response in this contract SHALL substitute zero or a
  forecast for the absent value

### Requirement: Confidential Classification of Clinical Fact Writes

The Health butler SHALL classify condition, symptom, medication, and dose fact
writes as `confidential` explicitly. A guarded, idempotent core migration SHALL
reclassify historical Health facts with those predicates and remove their
already-published catalog entries. Measurement facts remain outside this
clinical classification rule.

#### Scenario: Clinical Health tools write confidential facts

- **WHEN** the Health butler records or updates a condition, symptom,
  medication, or medication dose
- **THEN** the resulting Health fact MUST have `sensitivity='confidential'`
- **AND** the tool MUST pass that classification explicitly rather than rely
  on a memory-store default

#### Scenario: Historical under-classified clinical facts are repaired

- **WHEN** the core migration runs against a schema containing an affected
  Health fact with a lower sensitivity
- **THEN** it MUST reclassify that fact as `confidential`
- **AND** it MUST remove catalog entries sourced from that affected fact
- **AND** a repeated migration execution MUST make no additional change

#### Scenario: Non-clinical measurement facts remain discoverable

- **WHEN** the migration encounters a Health measurement fact outside the
  condition, symptom, medication, and dose predicate set
- **THEN** it MUST leave that fact and any catalog entry unchanged

### Requirement: Pre-Appointment Visit Brief

The Health butler SHALL run a deterministic scheduled job (`health_visit_brief`, no model) that,
once a day, briefs the owner before each appointment Health booked. Health has no calendar of its
own: its butler-specific source is the one Butlers calendar every calendar butler shares. An
appointment is therefore identified by Health's own record of the booking, an applied
`workspace_user_create` row in `calendar_action_log` whose `origin_ref` is the provider event id,
and not by the event title, so a renamed booking is still briefed. It is a timed, non-cancelled,
non-all-day event on the butler-specific source whose butler name is `health` that the owner has
not declined; a recurring series contributes its instances. An appointment is briefed once, when it
starts within the next two days. Events on any other calendar source (primary, shared or
subscribed), other butlers' bookings, Health's own scheduled-task and reminder mirror events, and
events the owner added themselves SHALL trigger nothing (owner tags are a later slice).

The brief SHALL be one plain-text message sent only to the owner through the owner notify boundary
(the owner's resolved chat, never an address taken from event text). The job SHALL emit no
communicate effect and SHALL NOT send anything to the clinic or any other party. Event text SHALL be
used only as the appointment title shown to the owner, without the `BUTLER:` prefix or any URL, and
SHALL NOT be interpreted as an instruction. The brief SHALL NOT diagnose: it states what the owner recorded and
ends with a line saying it is a record, not medical advice.

The brief SHALL cover the period from the end of the previous Health-booked visit to now,
and when there is no earlier visit SHALL cover the last 90 days and say so. It SHALL contain
symptoms by name, severity and frequency; adherence per active medication with missed doses, using
the same missed-dose definition as the daily briefing (owner-local time, as-needed medications
without scheduled doses); weight, blood pressure and resting heart rate against the owner's own
usual range, rendered as the range the verdict itself uses (for example `usual range 69.0 to 71.6 kg`), stating when there is not enough history for a baseline; and conditions whose record
changed in the period. Every figure SHALL be traceable: the brief's stored digest records the fact
ids behind each figure. A feed with no reading in the period SHALL read "no data since <date>"
(or "no data recorded"), never zero.

Each brief SHALL be recorded in `health.visit_briefs` keyed by the calendar event id. A delivered
brief SHALL NOT be sent again; a rescheduled event SHALL re-anchor its existing record to the new
start without a second send; a suppressed or failed delivery SHALL leave the record undelivered so
a later run retries while the appointment is still within two days. Overlapping runs SHALL be
serialized by a run-scoped advisory lock held for the whole run, and a run that cannot take it
SHALL send nothing and report `skipped_concurrent`. The owner timezone for local
days SHALL be read from `public.state` (`settings.general`) with SGT as the fallback.

#### Scenario: Brief covers the days since the previous visit

- **WHEN** an appointment starts within two days and an earlier visit ended 10 days ago
- **THEN** the owner receives one brief covering the period since that visit ended
- **AND** each symptom, medication, measurement and condition figure lists the fact ids it rests on

#### Scenario: No earlier visit falls back to 90 days

- **WHEN** an appointment starts within two days and Health has no earlier booked visit
- **THEN** the brief covers the last 90 days and states that no earlier visit was found

#### Scenario: Stale feed is not zero

- **WHEN** blood pressure has no reading in the period but an older reading exists
- **THEN** the brief reads "no data since <date of the older reading>"
- **AND** it does not report a zero or an empty value

#### Scenario: Owner only

- **WHEN** a brief is delivered
- **THEN** the notify recipient is the owner's resolved chat
- **AND** no communicate effect and no message to any other party is emitted

#### Scenario: Briefed once, re-anchored on reschedule

- **WHEN** the job runs again for an already-briefed appointment, or the appointment is rescheduled
- **THEN** nothing is sent
- **AND** a reschedule updates the recorded start of the existing record

#### Scenario: Failed delivery is retried

- **WHEN** delivery is suppressed or fails
- **THEN** the record stays undelivered and the next run retries the same appointment

#### Scenario: Other events trigger nothing

- **WHEN** an event is on a primary, shared, subscribed or butler-lane calendar source, was booked
  by another butler, is one of Health's own scheduled-task or reminder mirror events (even with a
  `BUTLER:` title), was added by the owner, is all-day, is cancelled, is declined by the owner, or
  starts more than two days away
- **THEN** no brief is composed or sent

#### Scenario: Only Health bookings are briefed

- **WHEN** an appointment has an applied Health `workspace_user_create` record, whatever its current title
- **THEN** the owner receives a brief for it
- **AND** another butler's `BUTLER:` booking on the shared calendar is neither briefed nor chosen as the previous visit

#### Scenario: Overlapping runs send once

- **WHEN** two runs overlap, such as the scheduler tick and the dashboard Trigger button
- **THEN** exactly one delivery is made
- **AND** the other run reports `skipped_concurrent`

### Requirement: Last Workout Lookup

The Health butler SHALL provide a read-only `workout_last` tool that answers "when did I last
<activity>?" from active `workout_session` facts in the Health schema, without guessing.

ID: REQ-butler-health-002
Source: bu-q7vx1q.36; PR #4348 `workout_session` ingestion
Scope: v1-mandatory

#### Scenario: Latest matching workout is returned in the owner's time zone

- **WHEN** `workout_last` is called with an activity and several active `workout_session` facts match it
- **THEN** it SHALL return the fact with the latest `valid_at`
- **AND** the result SHALL include `started_at` in the owner's configured general time zone (UTC when unavailable), `started_at_utc`, `duration_minutes`, `activity`, `source`, and the fact `id`
- **AND** a start near a day boundary or a DST transition SHALL render the owner's local date and offset

#### Scenario: Activity vocabulary is explicit

- **WHEN** the activity is matched
- **THEN** wording SHALL be normalised to lowercase tokens and mapped through the alias table: `run`, `jog`, `jogging` to running; `swim` to swimming; `ride`, `bike`, `cycle`, `cycling` to biking; `walk` to walking; `hike` to hiking; `lift`, `lifting`, `weights` to weightlifting
- **AND** a stored activity matches when it contains every normalised query token
- **AND** an omitted or blank activity SHALL match any workout
- **AND** a token with no alias SHALL match only that token as written, as a whole token, so unlisted wording matches a stored activity only when it contains that exact token
- **AND** matching SHALL page through active facts newest-first until a match is found, so a match older than many newer workouts of other activities is still returned

#### Scenario: Source attribution and overlap

- **WHEN** a result is returned
- **THEN** `source` SHALL be `owner_logged` when the fact's `detection` is `manual` and `device` otherwise
- **AND** when the latest matching device record overlaps an owner-logged matching record, the owner-logged record SHALL be returned

#### Scenario: No matching workout is explicit absence

- **WHEN** no active `workout_session` fact matches
- **THEN** the tool SHALL return `found: false` with `reason: "no_workout_recorded"`
- **AND** it SHALL NOT raise an error or return a guessed workout

#### Scenario: Only active facts are read

- **WHEN** a `workout_session` fact is retracted or superseded
- **THEN** it SHALL NOT be considered

### Requirement: Visit brief terminal Telegram outcomes

ID: REQ-butler-health-004
Source: bu-z0b0ah.1 original acceptance and RFC 0038 D11/D12
Scope: v1-mandatory

A visit brief with a known Telegram prefix or actual uncertain effect SHALL persist distinct failure metadata in its existing digest, leave delivered_at unset and exclude the same event from future sends. A failed digest write SHALL retain a process-local exact-event fence and reconcile before upcoming-window selection. Stored clinical/source digest fields SHALL remain unchanged. Ordinary failed delivery retains its existing retry behavior. This does not provide a durable chunk outbox or crash-atomic provider/database guarantee.

#### Scenario: Appointment window changes after failure

- **WHEN** a terminal brief has an incomplete digest write and then leaves or re-enters the upcoming window
- **THEN** the exact terminal digest is settled without recomposition, another send, or delivered credit
