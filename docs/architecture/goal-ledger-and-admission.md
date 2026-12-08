# Goal ledger and admission

RFC0038's first control-plane slice is additive and dark: nothing in ingress,
scheduling, the daemon, a module, or an API calls it. `GoalAdmission` accepts a
durable `SourceRef` and loads evidence through an injected trusted source reader.
It is not a public request model, authentication adapter, runner, broker or Stop
implementation. Actual producer integration and runtime execution remain future
work. Project references and budget pools belong to separate milestones.

`goal_admission.py` owns deterministic ceilings/exposure and the transaction;
`goal_ledger.py` owns qualified SQL. The injected `CatalogProvider` returns a verified current immutable `CatalogView`
publication in the transaction or refuses. The view is a pinned protocol snapshot.
Its publisher must validate the
real catalog's complete authorization metadata and exclude private custody and
owner-decision capabilities. Fixtures prove that protocol's consumption, not
real catalog publication. Contracts and catalog cannot be loaded from prompt
text. A later adapter must use RFC0017 verified owner-channel authorization or
the authenticated dashboard principal; successfully resolved unknown senders
are third party, while an unavailable verifier returns a typed refusal.

## Durable records

All seven tables live in Switchboard's schema:

| Table | Retained invariant |
| --- | --- |
| `goals` | Unique normalized source identity; immutable origin, admitted exposure and admitted label, ceiling and policy digests; monotone reporting label union and exposure; `thread_id` bound at most once; same-goal cause/effect FK; D11 state; immutable admitting Gmail `trigger_gmail_account`/`trigger_gmail_thread` (sw_083, a message source only, both or neither), which the broker's Gmail exposure rule binds |
| `invocations` | Same-goal parent which is a lead; depth 0/1 shape; one launching/running lead; immutable grants/scopes and finite inert turn/token caps; monotone S1 label and derived exposure (starts at the admitted label joined with its caller or predecessors), once-set `exposure_cause`; timing placeholders and token hash only |
| `effects` | Same-goal invocation FK; capability/argument digests and D11 state; immutable requesting label; verified recipient and channel recorded at reserve; exact unique delivery and finite prompt expiry set once by the committing update |
| `budgets` | One per goal; explicit finite maxima, reserved/used counters and child occupancy; sums bounded by maxima; absolute deadline and config snapshot |
| `admission_decisions` | Append-only attempts; at most one accepted association per source; fixed refusal reasons, immutable quota window/retry-after, delivery/effect and valid cause references |
| `admission_attempt_bindings` | Every returned server attempt maps immutably to its canonical decision and exact source, including a retry which reuses another attempt's accepted decision; composite FK, no extra goal/budget/decision |
| `goal_inbox` | One row per joined reply: its decision, source, delivery, same-goal prompt effect and immutable label; immutable except a once-set `consumed_at`; never deleted by the runtime |

No message body, arguments, results, bearer token, approval permission or
executable predicate is stored here. Telemetry consumers must use identifiers
and digests only. A refusal creates no goal or budget. Downgrade refuses any
persisted goal or decision history rather than discarding evidence.

## Authority and failure

Owner messages derive broad non-transact ceilings. Third-party goals begin
exposed and omit owner-authority records, actuation and administration; ordinary
communication is park-only except owner notify. An obligation requires a genuine
declaration, defaults to its owning domain's read/record plus owner notify, and
may narrow to exact declared grants. Missing creation exposure lineage is
exposed. Domain/feed inputs also need the publishing domain's typed untainted
owner-authority stamp to start unexposed. Runtime-created obligations intersect
the creator invocation's immutable grant. QA staffers always start exposed.

Staffer contract version 1 identifies staffer, owning domain, Git declaration
digest and pinned catalog digest, with a closed list of exact capability IDs,
exact resource ID sets and park-only restrictions. Missing/stale contracts,
unknown/duplicate/excluded capabilities and wildcard constraints refuse. All
ceilings exclude transact; admission never bypasses later approval policy.
Caused goals inherit the causing effect's label, intersect the declaration
with that goal's origin ceiling, and persist valid cause references even when
the configured chain limit (default two) refuses further admission.

The fresh `switchboard.runtime_config.goal_admission_config` snapshot requires
an explicit version, all four origins exactly once, finite origin/source COUNT
quotas and fixed UTC windows, plus each origin's complete finite goal/invocation
limits. NULL, malformed or unreadable configuration cannot fall back to a cache.
No numeric launch defaults are seeded. Each admitted decision records the exact
captured window charged; waiting across a boundary never changes that window.
Only new admitted goals consume slots; joins/refusals do not. Different origins
cannot consume owner capacity. Repeated attempts return their exact decision;
after a retryable refusal, a new server attempt reuses the same durable source.
SW050 persists a binding before returning any deduped decision in that same
transaction. S/B followed by S/A therefore binds both attempts to the same
decision; T/A refuses even on a fresh connection. Historical canonical attempts
are backfilled from their actual decisions. Earlier unrecorded losing retries
cannot be reconstructed and receive no invented historical binding. Migration
050 descends from delivered 047; separately held 048/049 require reparenting
after its delivery. Downgrade refuses to discard any attempt binding.

Lock order is dedupe attempt/source keys, all referenced goals in sorted order,
then effect rows, then sorted aggregate origin/window and source/window quota
keys. Database constraints and unique indexes remain final race authority.
Future Stop, broker and budget mutators must share goal-before-effect ordering
and hold the relevant budget row while changing its counters. No such runtime
mutators are implemented here.

An owner reply joins only an exact server-held delivery/effect bound to the
verified owner entity/channel and a live goal whose prompt accepts input. Expiry
is checked after lock waits. Joining preserves origin, ceiling, cause and budget;
the goal's reporting union can only grow, no running invocation is exposed by
the join itself, and no invocation or approval is produced. The join writes one
labelled `goal_inbox` row in the same transaction; that row is the goal's only
delivery path for the reply, and the M2 runner consumes it through
`Broker.consume_inbox`, which joins its label into the reader. A `waiting`
goal (settle envelope) is not live for joins (there is no waiting -> running edge yet, so
nothing could consume its inbox row). A reply to a waiting, terminal or expired prompt creates
an ordinary verified owner goal with delivery/effect
reference and no caused-goal link. Unknown/foreign/mismatched bindings follow
ordinary message admission without guessing continuity.

### Contained sources (M7, bu-4c7nvp.1.2)

`core.source_containment.contain_source` is the owner's D13 Contain for one
admission `source_partition`. It runs only under a verified dashboard step-up
(bu-dhloi1.5) bound to kind `contain`, the partition digest and the current
containment state, consumed atomically with the `sw_058`
`switchboard.source_containments` insert. Without an admitted consumption it
writes nothing and returns the open-dashboard handoff. The trusted step-up
interface admits `contain` (bu-dhloi1.29); `contain_binding` derives the exact
binding the owner confirms, and a real step-up is spent once with the insert
(`tests/integration/test_owner_stepup_consumers.py`). No route constructs a
caller yet, so Contain stays dark.

A containment is permanent evidence: it records the goals already descended
from the partition (admitted or joined from it, then goals caused by those,
transitively) and changes none of them. After it commits, every new envelope
from the partition takes the terminal `recorded_without_goal` decision: no
goal, inbox row or wake, and replay returns that decision. There is no release.
Admission takes the per-partition lock (`contain:<partition>`) after loading
its evidence and before any decision; Contain takes the same lock before
reading descendants, so an envelope either committed first (and is a
descendant) or is recorded without a goal. Descendants follow admission and
cause lineage: S1 labels carry no per-source principal yet.

Database errors, failed decision persistence and cancellation roll back partial
writes. Commit uncertainty raises `AdmissionUnavailable`; retrying the same
durable source resolves any committed association without replenishing budget.

### Owner audio (bu-dhloi1.20, REQ-audio-authorship-001..003)

A transcript is connector-produced text, so an owner sender alone does not make
it owner input (RFC0038 D5/D18). The accepted-source reader
(`roster/switchboard/tools/ingestion/audio_admission.py`) recognises speech-derived text
from the retained provider update (a caption-less Telegram voice/audio/video note
whose text is not the connector's descriptor) or from any transcript claim, never
from the words. Such text keeps owner authorship only when the producer's keyed
`payload.audio_authorship` binding (`butlers.audio_authorship`) verifies under the
server-held `AUDIO_AUTHORSHIP_KEY` the trusted reader is constructed with, and
every bound fact matches the accepted row: channel, endpoint, original
idempotency key and event id, sender, the update's provider media identity, a
transform declared instruction-free (`ASR_TRANSFORMS`; only the Wyoming ASR
protocol qualifies, generic HTTP/WebSocket STT does not), the exact stored text,
a `transcribed` outcome, and an update with no forward, quote, external reply,
inline-bot (`via_bot`) origin or connector span. Otherwise the owner stays the enclosing sender, the whole
transcript is fenced as data and the goal starts exposed, so its admitted label
is the unknown label. Non-owner senders stay third-party whatever their binding
says. `payload.transcription` is outcome metadata only.

A duplicate or replay of the same original identity resolves to the accepted
row, so a later binding can neither upgrade authorship nor lower exposure. An
STT failure keeps the connector's descriptor and named status, with no invented
words. Dashboard recordings have no ingress yet: any transcript claim on a
dashboard source fails closed. Without the key (the dark default) no transcript
verifies, so owner audio admits exposed.

## Isolation and verification

RFC0038 D6 tracks exposure per invocation. Since `sw_057` (bu-dhloi1.6, S1
first switch, REQ-capability-authorization-019) every goal, invocation, effect
and inbox row carries a version 1 label (`label_instr`, `label_data`,
`label_sens`) and `exposed` is derived from it:

- a goal keeps an immutable admitted label (D5's `admitted_exposed`, joined with
  the causing effect's label for a caused admission, never the causing goal's
  union) and a monotone reporting union; call policy never reads the union;
- an invocation starts from the admitted label, joined with its caller (a
  child) or with every earlier lead and recorded effect (a replacement lead).
  A clean sibling is not contaminated; `exposure_cause` records why an
  invocation first became exposed (`ingress`, `read`, `child`, `inbox`,
  `recovery`, `legacy_unknown`);
- an effect snapshots its requesting label, so park, approval, edit and retry
  never narrow it; an inbox row carries the owner reply joined with the
  answered effect's label, plus the unknown label for forwarded outside content;
- labels only grow; a Boolean-only exposure joins the unknown label (`{world}`,
  all six categories); an unknown principal or category is refused by CHECK;
- invocation and effect rows are durable: a statement-level trigger refuses
  DELETE and TRUNCATE (SQLSTATE 42501) for the runtime role and the owner, and
  their runtime DELETE policies admit nothing, so a replacement lead's
  recovery context cannot be erased first;
- every label rule also runs as an AFTER ROW constraint trigger on the final
  row: an insert must cover the label it inherits, and an update cannot narrow
  or rewrite a fixed label, whatever a later-sorting BEFORE trigger did (see
  [Ledger privilege fence](#ledger-privilege-fence-bu-m1u7zy21) for why the
  runtime can no longer attach one, and why the re-check stays);
- legacy rows keep their restriction: Boolean exposure becomes `{world}` or
  `{owner}`, every legacy row assumes all six categories, and the downgrade
  refuses while any goal exists.

`sw_059` (bu-dhloi1.10, REQ-capability-authorization-020) adds the owner's
law (`never` / `always_ask` terms) under the same non-FORCE RLS model; `sw_060`
(bu-dhloi1.29) admits a loosening only under a `policy_loosen` dashboard
step-up consumed in the same transaction. The runtime may only read the terms and the generation and append
holds. Owner changes run on the trusted owner connection from the dashboard,
behind its verified session. The broker reads the generation `FOR SHARE`
inside the goal-locked call transaction. See
[capability broker: owner law](capability-broker.md#owner-law-s1-bu-dhloi110).

The waiting lifecycle with its owner thread (bu-dhloi1.7) awaits its RFC
amendment; until then `status` keeps the D11 set and `thread_id` is an
unreferenced, bind-once column.

`sw_047` uses enabled **non-FORCE RLS** with exact `current_user` Switchboard
runtime policies, following `sw_035`. The existing trusted migration/table owner
retains ordinary administration and `row_security=off` backup authority. No new
owner, definer, public SELECT, BYPASS, runtime fallback or backup exclusion is
introduced. The service checks its actual role and rejects superuser/BYPASS or
membership in a ledger table owner before doing admission. All other butler,
connector and Chronicler runtimes must be unable to assume a ledger owner.

`tests/switchboard/test_goal_admission.py` covers deterministic boundary cases.
The PostgreSQL and migration owners exercise real migrated core+Switchboard
constraints, source/attempt dedupe, last-slot and fixed-window races, reply/Stop
serialization, rollback/cancellation, bootstrap role denial and the existing full
backup/restore scripts with exact row/owner/policy/constraint parity. Collection,
static checks or synthetic pinned catalog fixtures do not prove those database
outcomes. Activation still requires real PostgreSQL execution and independent
review, then the later catalog/producer/runtime milestones.


## Ledger privilege fence (bu-m1u7zy.21)

Three things could defeat a ledger invariant without touching its guard:

- (a) a trigger the runtime attaches itself. Before `core_400`, TRIGGER let `butler_switchboard_rw`
  add a BEFORE ROW trigger that sorts after a guard and rewrites `NEW` once the
  guard has passed it, or returns NULL to drop a row another trigger derives
  (an epoch, a projection). Its function runs as whoever writes the row, so on
  a table the owner writes (owner policy, owner modes) it runs owner code;
- (b) the blanket re-grant. `core_001`, re-run for every butler schema, and
  `scripts/init-db.sql` replays grant `SELECT, INSERT, UPDATE, DELETE` on every
  Switchboard table, undoing each migration's narrower grant (column-level UPDATE
  included). Both once granted TRIGGER and REFERENCES too; `core_400` revoked them
  fleet-wide and neither grants them any more;
- (c) a connection that is, or can become, the table owner. The owner bypasses
  non-FORCE RLS and can disable or drop any guard.

`sw_091` enforces against all three:

- `switchboard.ledger_grant_model` is the explicit per-table grant model, one
  row per ledger table (runtime table privileges and column-level UPDATE
  columns), seeded by `sw_091`. It has RLS and no policy, so no runtime role can
  read or change it. `switchboard.apply_ledger_grants()` applies it: for every
  row it revokes everything from the runtime role and grants back the declared
  privileges, never TRIGGER, REFERENCES or TRUNCATE; it revokes those three
  from every other runtime role and PUBLIC; and it refuses (42501) while any
  `butler_*_rw` or `connector_writer` role is a superuser, bypasses RLS or can
  assume a ledger table's owner. `sw_091` runs it, and `core_001` and
  `init-db.sql` call it after their blanket grants, so that refusal now fails
  `core_001` for every butler schema (fail-closed). Called by anyone but the
  owner or a superuser it changes nothing; the runtime holds EXECUTE and is
  refused by the owner check. Every other schema keeps exactly the grants
  `core_001` gives it (`tests/migrations/test_sw091_ledger_privilege_fence.py`).
  The owner's default privileges no longer give a new Switchboard table TRIGGER
  or REFERENCES for the runtime (`core_400`), but the blanket DML default still
  applies, so a new ledger table joins the model in the migration that
  creates it ([recipe](../data_and_storage/migration-patterns.md#ordinary-owner-held-goal-ledger));
  the same test fails while an RLS-enabled Switchboard table since `sw_047` is
  missing from the live model;
- every row-level BEFORE INSERT/UPDATE guard on a ledger table also runs as an
  AFTER ROW constraint trigger with the same function (`<function>_settled`),
  so a guard still holds on the final row if TRIGGER comes back through a
  stale replay or a manual grant. Derivations (label joins, the
  `reply_joined` default kind) are re-checked by `goal_label_settled` or bound
  by CHECKs. The test fails for any BEFORE guard without its AFTER twin;
- `GoalLedger.verify_role`, which admission, the broker and the runner run on
  their goal lock, refuses a connection whose role is not exactly the
  Switchboard runtime, is a superuser or BYPASSRLS, or can assume the owner of
  any Switchboard table (it used to check seven).

What stays open under (c): daemons log in as the shared migration/runtime login,
which owns the tables, and reach the runtime role with `SET ROLE` on every pool
acquire (`butlers.db.Database`). `RESET ROLE` on such a connection returns to
the owner. No database mechanism separates that from the dashboard, which writes
owner terms as the same login. The structural fix is the dark migrator-login
split ([Migrator Login](../data_and_storage/migrator-login.md)): once the shared
login owns nothing, a reset connection is an ordinary role that RLS and every
guard still bind.

Inventory, as of `sw_092`. "Rewrite" is exposure (a), "re-grant" (b); "AFTER"
names the re-check on the final row; "stmt" guards refuse every statement of
that kind and cannot be outrun by ordering.

| Table | Invariant | Guard | Exposure before sw_091 | Now |
| --- | --- | --- | --- | --- |
| `goals` | origin, ceiling, admitted label, source fixed; exposure and labels only grow; `thread_id`, `legacy_status` set once; `plan_version`, `wait_generation` monotone | `goal_ledger_immutable` BEFORE+AFTER UPDATE; `goal_label_goal` + `goal_label_settled` | rewrite: already re-checked AFTER (sw_057) | grant model; AFTER kept |
| `goals.status` | D11 transitions | application only (no DB guard) | n/a | unchanged (follow-up) |
| `invocations` | lineage, epoch (`lead_epoch`), grants, caps fixed; labels grow | `goal_ledger_immutable` BEFORE+AFTER | already re-checked | grant model |
| `invocations` | launch facts fixed, `used_calls` grows, `model_id`/`end_reason` set once | `goal_runner_invocation_immutable` BEFORE UPDATE | rewrite | + AFTER twin |
| `invocations`, `effects` | durable (no DELETE/TRUNCATE) | `durable_goal_lineage` stmt | none | grant model |
| `effects` | lineage, recipient, delivery set once at commit; label fixed | `goal_ledger_immutable` BEFORE+AFTER; `goal_label_effect` + settled | already re-checked | grant model |
| `goal_inbox` | consumption (`consumed_at`, `consumed_epoch`) once; label fixed | `goal_ledger_immutable` BEFORE+AFTER | already re-checked | grant model |
| `admission_decisions` | append-only | `goal_ledger_immutable` BEFORE UPDATE/DELETE (unconditional) | none (raises first) | + AFTER twin, grant model |
| `admission_attempt_bindings` | immutable | `guard_admission_attempt_binding` (unconditional) | none | + AFTER twin; re-grant had widened S,I to full DML |
| `goal_epochs` | epoch fencing: only `state` moves, along pending/launching/running/finished/failed | `goal_waiting_immutable` BEFORE UPDATE | rewrite; NULL-drop of `goal_epoch_track` rows | + AFTER twin; TRIGGER revoked |
| `wait_envelopes`, `wake_intents` | state machines, one wake per fire, one generation per rearm, attempts grow | `goal_waiting_immutable` | rewrite | + AFTER twin |
| `owner_threads`, `goal_plans`, `wait_generations` | append-only | `goal_waiting_immutable` (unconditional) | re-grant gave UPDATE (RLS denied it) | + AFTER twin; grant model removes UPDATE |
| `goal_plans` | well-formed requirements; owner anchors kept | `goal_plan_requirements` BEFORE INSERT | rewrite | + AFTER twin |
| `goal_outcomes` | resolved once | `goal_outcome_resolve_once` BEFORE UPDATE | rewrite | + AFTER twin |
| `goal_outcome_evidence`, `goal_inbox_releases`, `owner_decisions`, `owner_decision_items`, `effect_attendees` | append-only / durable | stmt triggers | none | grant model |
| `decision_sets`, `decision_set_items` | append-only | stmt + `decision_set_immutable` | none | + AFTER twin |
| `decision_set_versions` | born open; only `state` moves, decided only by an owner receipt | `decision_set_born_open`, `decision_set_immutable` BEFORE | rewrite | + AFTER twins |
| `goal_handles`, `extraction_cache`, `source_containments`, `goal_child_results` | immutable; a child result gains its one result | `guard_typed_boundary` BEFORE+AFTER | already re-checked; re-grant widened column UPDATE | grant model restores column grant |
| `owner_policy_*` | tighten-only, generation, durable; loosen needs a step-up | `owner_policy_tighten_only` / `_generation` AFTER, `owner_policy_durable` stmt | owner-code via a runtime trigger on owner writes | TRIGGER revoked |
| `owner_mode_overlay`, `owner_mode_entries` | versioned, loosen needs a step-up | `*_guard` BEFORE INSERT/UPDATE | rewrite of the owner's own write; owner-code | + AFTER twins; TRIGGER revoked |
| `break_through_hits` | only the lease columns move, published once | `break_through_hits_lease_only` BEFORE UPDATE | rewrite; re-grant widened column UPDATE | + AFTER twin; column grant restored |
| `effect_echoes` | keys fixed; never removed | `effect_echoes_keyed` BEFORE UPDATE, stmt | rewrite; re-grant widened column UPDATE | + AFTER twin; column grant restored |
| `broker_refusals` | immutable; bounded (sw_092) | `guard_broker_refusal` stmt | none | grant model; owner-only retention |
| `budgets`, `budget_pools`, `pool_reservations`, `pending_asks`, `goal_region_reads` | CHECK / unique constraints and RLS only | none on the row | REFERENCES/TRIGGER only | grant model |

Every guard function pins `search_path = pg_catalog`, so the runtime's CREATE on
the Switchboard schema cannot shadow what a guard calls; the runtime has no TEMP
privilege. `connector_writer` and other butler roles hold re-granted table
privileges on some ledger tables, but no RLS policy names them, so they see and
write no row.

## Conditional owner-notify catalog eligibility

The native `core.notifications` declaration carries the closed typed recipient
branch `OwnerNotifyBranch.TELEGRAM_SEND_INSIGHT_WITHOUT_PARTY`, serialized as
`recipient_params.owner_notify_branch=telegram_send_insight_without_party`.
It describes the existing Telegram send/insight fallback with no explicit
recipient, entity or inherited request context. It does not resolve a target,
make links inert, authorize an invocation or certify a call as owner-directed.

The verified fleet reader preserves this branch only for the complete,
grantable, matching-domain native notify declaration with its exact recipient
selector schema. Its existing admission projection's `owner_default` flag
means conditional eligibility: default obligations may include notify, and a
third-party ceiling need not make every possible notify call park-only. Actual
calls still pass the broker's recipient/exposure checks. Explicit non-owner,
ambiguous and inherited parties do not acquire an owner exemption from this
metadata; D4 owner resolution and approval requirements remain mandatory.

The marker is absent from serialized metadata unless declared. Old definitions
therefore retain their canonical bytes and remain readable with conservative
eligibility. Condition prose or a notify-looking name alone is insufficient;
unknown branch values refuse decoding. Publication generation and authorization
digests bind the typed marker, so changing/removing it changes currentness.
This is D4/D5 grant eligibility, not M2/D7, activation, selection/resource-value
authority or an effect receipt. The existing registry/repository/reader/admission
contract exercises real software components with a SQL protocol double; it is
not PostgreSQL/RLS/durable-publication execution evidence.
