"""PostgreSQL integration rehearsal for scripts/migrate_fleet_to_jarvis.sql.

Runs real Alembic migrations across legacy per-butler schemas and the target
unified schema, seeds realistic operational/memory/approvals/calendar records
(including FK cycles, self-FK chains, duplicate calendar source keys, colliding
KV state keys, and chronicler.episodes vs chronicler_mem.episodes), runs the
consolidation script TWICE, and asserts zero row loss, exact source_domain
provenance, idempotency, and untouched personal domain tables.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from butlers.migrations import run_migrations
from butlers.testing.migration import create_migration_db, migration_db_name

docker_available = shutil.which("docker") is not None
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not docker_available, reason="Docker not available"),
]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION_SQL = _REPO_ROOT / "scripts" / "migrate_fleet_to_jarvis.sql"


def _execute_sql_file(db_url: str, sql: str, *, target_schema: str | None = None) -> None:
    engine = create_engine(db_url)
    try:
        raw = engine.raw_connection()
        try:
            raw.autocommit = True
            with raw.cursor() as cur:
                if target_schema is not None:
                    cur.execute(
                        "SELECT set_config('butlers.target_schema', %s, false)", (target_schema,)
                    )
                cur.execute(sql)
        finally:
            raw.close()
    finally:
        engine.dispose()


def _migrate_schema(db_url: str, schema: str, chains: tuple[str, ...]) -> None:
    for chain in chains:
        asyncio.run(run_migrations(db_url, chain=chain, schema=schema))


def test_fleet_to_jarvis_consolidation_is_lossless_and_idempotent(postgres_container) -> None:
    db_url = create_migration_db(postgres_container, migration_db_name())

    # Provision target (`public`) + legacy schemas (`health`, `finance`,
    # `switchboard`, `chronicler`, `chronicler_mem`) via real Alembic chains.
    for schema in ("public", "switchboard", "health", "finance", "chronicler"):
        _migrate_schema(db_url, schema, ("core",))
    for schema in ("public", "switchboard", "health", "finance", "chronicler_mem"):
        _migrate_schema(db_url, schema, ("memory",))
    for schema in ("public", "switchboard", "health", "finance"):
        _migrate_schema(db_url, schema, ("approvals",))
    _migrate_schema(db_url, "health", ("health",))
    _migrate_schema(db_url, "finance", ("finance",))
    _migrate_schema(db_url, "chronicler", ("chronicler",))

    # Deterministic IDs for verification.
    now = datetime.now(UTC).replace(microsecond=0)
    later = now + timedelta(hours=1)
    sess_health = uuid.uuid4()
    sess_finance = uuid.uuid4()
    sess_switchboard = uuid.uuid4()

    ep_health = uuid.uuid4()
    ep_finance = uuid.uuid4()
    ep_chronicler_mem = uuid.uuid4()

    fact_old = uuid.uuid4()
    fact_new = uuid.uuid4()
    fact_finance = uuid.uuid4()
    fact_chronicler = uuid.uuid4()

    rule_health = uuid.uuid4()
    approval_rule_health = uuid.uuid4()
    approval_rule_retained = uuid.uuid4()
    pending_action_health = uuid.uuid4()
    pruned_action_health = uuid.uuid4()
    pending_action_finance = uuid.uuid4()
    approval_event_health = uuid.uuid4()
    approval_event_retained = uuid.uuid4()

    cal_src_health = uuid.uuid4()
    cal_src_finance = uuid.uuid4()
    cal_evt_health = uuid.uuid4()
    cal_evt_finance = uuid.uuid4()
    cal_inst_finance = uuid.uuid4()

    med_id = uuid.uuid4()
    txn_id = uuid.uuid4()
    chron_lived_ep_id = uuid.uuid4()

    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            # --- Sessions ---
            for schema, sid, prompt in (
                ("health", sess_health, "log blood pressure"),
                ("finance", sess_finance, "summarize monthly bills"),
                ("switchboard", sess_switchboard, "route incoming message"),
            ):
                conn.execute(
                    text(
                        f"INSERT INTO {schema}.sessions (id, prompt, trigger_source, request_id) "
                        "VALUES (:id, :prompt, 'trigger', :req)"
                    ),
                    {"id": sid, "prompt": prompt, "req": f"req-{schema}"},
                )

            # --- Scheduled tasks (unique domain names + colliding system name) ---
            conn.execute(
                text(
                    "INSERT INTO health.scheduled_tasks (name, cron, prompt, dispatch_mode) "
                    "VALUES ('health_med_check', '0 9 * * *', 'check meds', 'prompt'), "
                    "       ('memory_consolidation', '0 3 * * *', 'consolidate', 'prompt')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO finance.scheduled_tasks (name, cron, prompt, dispatch_mode) "
                    "VALUES ('finance_bill_digest', '0 8 * * *', 'digest bills', 'prompt'), "
                    "       ('memory_consolidation', '0 3 * * *', 'consolidate', 'prompt')"
                )
            )

            # --- State (existing public key + colliding key across health & finance) ---
            conn.execute(
                text("INSERT INTO public.state (key, value) VALUES ('general_settings', :val)"),
                {"val": json.dumps({"timezone": "Asia/Singapore"})},
            )
            conn.execute(
                text(
                    "INSERT INTO health.state (key, value) VALUES "
                    "('last_sync', :v1), ('health_only_key', :v2)"
                ),
                {"v1": json.dumps({"from": "health"}), "v2": json.dumps({"ok": True})},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.state (key, value) VALUES "
                    "('last_sync', :v1), ('general_settings', :v2)"
                ),
                {"v1": json.dumps({"from": "finance"}), "v2": json.dumps({"currency": "SGD"})},
            )

            # --- Memory episodes (including chronicler_mem) ---
            for schema, eid, butler, content in (
                ("health", ep_health, "health", "Owner ran 5km"),
                ("finance", ep_finance, "finance", "Paid electricity bill"),
                ("chronicler_mem", ep_chronicler_mem, "chronicler", "Memorable day summary"),
            ):
                conn.execute(
                    text(
                        f"INSERT INTO {schema}.episodes (id, butler, content) "
                        "VALUES (:id, :butler, :content)"
                    ),
                    {"id": eid, "butler": butler, "content": content},
                )

            # --- Memory facts (including supersedes_id self-FK chain) ---
            conn.execute(
                text(
                    "INSERT INTO health.facts "
                    "(id, subject, predicate, content, source_butler, source_episode_id, validity) "
                    "VALUES (:id, 'owner', 'resting_hr', '62 bpm', 'health', :ep, 'superseded')"
                ),
                {"id": fact_old, "ep": ep_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.facts "
                    "(id, subject, predicate, content, source_butler, source_episode_id, "
                    " supersedes_id, validity) "
                    "VALUES (:id, 'owner', 'resting_hr', '58 bpm', 'health', :ep, :sup, 'active')"
                ),
                {"id": fact_new, "ep": ep_health, "sup": fact_old},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.facts "
                    "(id, subject, predicate, content, source_butler, source_episode_id, validity) "
                    "VALUES (:id, 'owner', 'primary_bank', 'DBS', 'finance', :ep, 'active')"
                ),
                {"id": fact_finance, "ep": ep_finance},
            )
            conn.execute(
                text(
                    "INSERT INTO chronicler_mem.facts "
                    "(id, subject, predicate, content, source_butler, source_episode_id, validity) "
                    "VALUES (:id, 'owner', 'chronicle_note', 'Visited park', 'chronicler', :ep, 'active')"
                ),
                {"id": fact_chronicler, "ep": ep_chronicler_mem},
            )

            # --- Memory rules + memory_links ---
            conn.execute(
                text(
                    "INSERT INTO health.rules (id, content, source_butler, source_episode_id) "
                    "VALUES (:id, 'Always include units on vitals', 'health', :ep)"
                ),
                {"id": rule_health, "ep": ep_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.memory_links "
                    "(source_type, source_id, target_type, target_id, relation) "
                    "VALUES ('fact', :src, 'episode', :tgt, 'derived_from')"
                ),
                {"src": fact_new, "tgt": ep_health},
            )

            # --- Approvals (finance pending action) ---
            conn.execute(
                text(
                    "INSERT INTO finance.pending_actions "
                    "(id, tool_name, tool_args, status) "
                    "VALUES (:id, 'send_email', '{}'::jsonb, 'pending')"
                ),
                {"id": pending_action_finance},
            )

            # --- Calendar (same external source_key across health & finance!) ---
            conn.execute(
                text(
                    "INSERT INTO health.calendar_sources (id, source_key, source_kind) "
                    "VALUES (:id, 'google:primary', 'provider_event')"
                ),
                {"id": cal_src_health},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.calendar_sources (id, source_key, source_kind) "
                    "VALUES (:id, 'google:primary', 'provider_event')"
                ),
                {"id": cal_src_finance},
            )
            conn.execute(
                text(
                    "INSERT INTO health.calendar_events "
                    "(id, source_id, origin_ref, title, timezone, starts_at, ends_at, source_butler) "
                    "VALUES (:id, :src, 'evt-dentist', 'Dentist', 'UTC', :s, :e, 'health')"
                ),
                {"id": cal_evt_health, "src": cal_src_health, "s": now, "e": later},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.calendar_events "
                    "(id, source_id, origin_ref, title, timezone, starts_at, ends_at, source_butler) "
                    "VALUES (:id, :src, 'evt-tax', 'File taxes', 'UTC', :s, :e, 'finance')"
                ),
                {"id": cal_evt_finance, "src": cal_src_finance, "s": now, "e": later},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.calendar_event_instances "
                    "(id, event_id, source_id, origin_instance_ref, timezone, starts_at, ends_at) "
                    "VALUES (:id, :evt, :src, 'inst-tax-1', 'UTC', :s, :e)"
                ),
                {
                    "id": cal_inst_finance,
                    "evt": cal_evt_finance,
                    "src": cal_src_finance,
                    "s": now,
                    "e": later,
                },
            )

            # --- Raw personal domain tables (MUST stay 100% untouched!) ---
            conn.execute(
                text(
                    "INSERT INTO health.medications (id, name, dosage, frequency, schedule) "
                    "VALUES (:id, 'Vitamin D', '1000 IU', 'daily', '[]'::jsonb)"
                ),
                {"id": med_id},
            )
            conn.execute(
                text(
                    "INSERT INTO finance.transactions "
                    "(id, posted_at, merchant, amount, currency, direction, category) "
                    "VALUES (:id, :ts, 'Coffee Roasters', 6.50, 'SGD', 'debit', 'dining')"
                ),
                {"id": txn_id, "ts": now},
            )
            conn.execute(
                text(
                    "INSERT INTO chronicler.source_adapter_state "
                    "(source_name, chronicler_compatibility) "
                    "VALUES ('test_adapter', 'supported') ON CONFLICT DO NOTHING"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO chronicler.episodes "
                    "(id, source_name, source_ref, episode_type, start_at, end_at, title) "
                    "VALUES (:id, 'test_adapter', 'walk-1', 'activity', :s, :e, 'Morning walk')"
                ),
                {"id": chron_lived_ep_id, "s": now, "e": later},
            )

        # --- Health approvals (dedicated transaction so search_path stays `health, public`
        #     through COMMIT when deferred approvals_009 constraint triggers fire) ---
        with engine.begin() as conn:
            conn.execute(text("SET CONSTRAINTS ALL DEFERRED"))
            conn.execute(text("SET LOCAL search_path TO health, public"))
            conn.execute(
                text(
                    "INSERT INTO health.approval_rules "
                    "(id, tool_name, arg_constraints, description, created_from) "
                    "VALUES (:id, 'notify', '{}'::jsonb, 'Allow health alerts', :pa)"
                ),
                {"id": approval_rule_health, "pa": pending_action_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.pending_actions "
                    "(id, tool_name, tool_args, status, approval_rule_id) "
                    "VALUES (:id, 'notify', '{}'::jsonb, 'approved', :rule)"
                ),
                {"id": pending_action_health, "rule": approval_rule_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.approval_events "
                    "(event_id, action_id, rule_id, event_type, actor) "
                    "VALUES (:eid, :aid, :rid, 'action_approved', 'owner')"
                ),
                {
                    "eid": approval_event_health,
                    "aid": pending_action_health,
                    "rid": approval_rule_health,
                },
            )
            conn.execute(
                text(
                    "INSERT INTO health.pending_actions "
                    "(id, tool_name, tool_args, status) "
                    "VALUES (:id, 'notify', '{}'::jsonb, 'expired')"
                ),
                {"id": pruned_action_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.approval_rules "
                    "(id, tool_name, arg_constraints, description, created_from) "
                    "VALUES (:id, 'notify', '{}'::jsonb, 'Standing rule after pruning', :pa)"
                ),
                {"id": approval_rule_retained, "pa": pruned_action_health},
            )
            conn.execute(
                text(
                    "INSERT INTO health.approval_events "
                    "(event_id, action_id, event_type, actor) "
                    "VALUES (:eid, :aid, 'action_expired', 'system')"
                ),
                {"eid": approval_event_retained, "aid": pruned_action_health},
            )

        # Simulate terminal-action retention pruning in a separate transaction
        # (leaves valid retained rule + audit event referencing pruned_action_health).
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM health.pending_actions WHERE id = :id"),
                {"id": pruned_action_health},
            )

        sql_text = _MIGRATION_SQL.read_text(encoding="utf-8")

        # --- Run 1 ---
        _execute_sql_file(db_url, sql_text)

        def _snapshot() -> dict[str, int]:
            with engine.connect() as conn:
                tables = (
                    "sessions",
                    "scheduled_tasks",
                    "state",
                    "episodes",
                    "facts",
                    "rules",
                    "memory_links",
                    "approval_rules",
                    "pending_actions",
                    "approval_events",
                    "calendar_sources",
                    "calendar_events",
                    "calendar_event_instances",
                )
                return {
                    t: int(conn.execute(text(f"SELECT count(*) FROM public.{t}")).scalar_one())
                    for t in tables
                }

        snap1 = _snapshot()
        assert snap1["sessions"] == 3
        assert snap1["scheduled_tasks"] == 3  # 2 unique domain + 1 deduplicated system task
        assert (
            snap1["state"] == 5
        )  # general_settings, finance:general_settings, last_sync, finance:last_sync, health_only_key
        assert (
            snap1["episodes"] == 3
        )  # health + finance + chronicler_mem (NOT chronicler.episodes!)
        assert snap1["facts"] == 4
        assert snap1["rules"] == 1
        assert snap1["memory_links"] == 1
        assert snap1["approval_rules"] == 2  # live circular rule + retention-pruned creator rule
        assert snap1["pending_actions"] == 2
        assert snap1["approval_events"] == 2  # live event + retention-pruned historical event
        assert snap1["calendar_sources"] == 1  # deduplicated shared google:primary
        assert (
            snap1["calendar_events"] == 2
        )  # both events kept, finance remapped to shared source_id
        assert snap1["calendar_event_instances"] == 1

        with engine.connect() as conn:
            # Verify source_domain tagging + chronicler_mem -> 'chronicler' mapping.
            ep_domains = dict(
                conn.execute(text("SELECT id, source_domain FROM public.episodes")).fetchall()
            )
            assert ep_domains == {
                ep_health: "health",
                ep_finance: "finance",
                ep_chronicler_mem: "chronicler",
            }
            assert chron_lived_ep_id not in ep_domains

            # Verify facts.supersedes_id self-FK restored cleanly.
            sup_id = conn.execute(
                text("SELECT supersedes_id FROM public.facts WHERE id = :id"),
                {"id": fact_new},
            ).scalar_one()
            assert sup_id == fact_old

            # Verify chronicler_mem fact tagged with source_domain='chronicler'.
            chron_fact_domain = conn.execute(
                text("SELECT source_domain FROM public.facts WHERE id = :id"),
                {"id": fact_chronicler},
            ).scalar_one()
            assert chron_fact_domain == "chronicler"

            # Verify state collision-safe keys preserved all 5 rows.
            state_keys = {
                row[0]: row[1]
                for row in conn.execute(
                    text("SELECT key, source_domain FROM public.state")
                ).fetchall()
            }
            assert state_keys == {
                "general_settings": "public",
                "finance:general_settings": "finance",
                "last_sync": "health",
                "finance:last_sync": "finance",
                "health_only_key": "health",
            }

            # Verify circular approval FK + append-only & retained historical events preserved.
            rule_created_from = conn.execute(
                text("SELECT created_from FROM public.approval_rules WHERE id = :id"),
                {"id": approval_rule_health},
            ).scalar_one()
            assert rule_created_from == pending_action_health
            event_ids = {
                row[0]
                for row in conn.execute(
                    text("SELECT event_id FROM public.approval_events")
                ).fetchall()
            }
            assert event_ids == {approval_event_health, approval_event_retained}

            # Verify live-insert reference guards are re-enabled after consolidation.
            trig_states = dict(
                conn.execute(
                    text(
                        "SELECT tgname, tgenabled FROM pg_trigger "
                        "WHERE ("
                        "  tgrelid = 'public.approval_events'::regclass "
                        "  AND tgname IN ("
                        "    'trg_approval_events_action_reference', "
                        "    'trg_approval_events_rule_reference'"
                        "  )"
                        ") OR ("
                        "  tgrelid = 'public.approval_rules'::regclass "
                        "  AND tgname = 'trg_approval_rules_created_from_reference'"
                        ")"
                    )
                ).fetchall()
            )
            assert trig_states == {
                "trg_approval_events_action_reference": "O",
                "trg_approval_events_rule_reference": "O",
                "trg_approval_rules_created_from_reference": "O",
            }

            # Verify calendar_events FK remapped to the deduplicated source_id.
            shared_src_id = conn.execute(
                text("SELECT id FROM public.calendar_sources WHERE source_key = 'google:primary'")
            ).scalar_one()
            finance_evt_src = conn.execute(
                text("SELECT source_id FROM public.calendar_events WHERE id = :id"),
                {"id": cal_evt_finance},
            ).scalar_one()
            assert finance_evt_src == shared_src_id

            # Verify raw personal domain tables are 100% untouched.
            assert conn.execute(text("SELECT count(*) FROM health.medications")).scalar_one() == 1
            assert conn.execute(text("SELECT count(*) FROM finance.transactions")).scalar_one() == 1
            assert conn.execute(text("SELECT count(*) FROM chronicler.episodes")).scalar_one() == 1

        # Verify live-insert provenance guard still blocks bogus new inserts.
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO public.approval_events "
                        "(event_id, action_id, event_type, actor) "
                        "VALUES (:eid, :aid, 'action_approved', 'owner')"
                    ),
                    {"eid": uuid.uuid4(), "aid": uuid.uuid4()},
                )

        # --- Run 2: strict idempotency ---
        _execute_sql_file(db_url, sql_text)
        snap2 = _snapshot()
        assert snap2 == snap1

        # --- Custom target schema (`switchboard`) ---
        _execute_sql_file(db_url, sql_text, target_schema="switchboard")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM switchboard.sessions")).scalar_one() == 3
            assert conn.execute(text("SELECT count(*) FROM switchboard.episodes")).scalar_one() == 3
            assert conn.execute(text("SELECT count(*) FROM switchboard.facts")).scalar_one() == 4
            assert (
                conn.execute(text("SELECT count(*) FROM switchboard.approval_events")).scalar_one()
                == 2
            )
    finally:
        engine.dispose()
