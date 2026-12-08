"""sw_091: goal-ledger invariants survive runtime-created triggers and the blanket re-grant.

Real PostgreSQL. ``core_001`` (re-run for every butler schema) and ``scripts/init-db.sql``
replays grant the Switchboard runtime TRIGGER and full DML on every switchboard table. After
sw_091 each ledger table is back on its explicit grants once either has run, every other
schema keeps exactly what ``core_001`` grants it, and a guard holds on the final row even when
TRIGGER is handed back and the runtime attaches a later-sorting BEFORE trigger that rewrites
``NEW``.
"""

from pathlib import Path

import asyncpg
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine

from butlers.testing.migration import load_migration, migration_bootstrap_db_url
from tests.migrations.test_consolidation_runs_grants import _rerun_init_db
from tests.switchboard.goal_ledger_fixtures import admit, effect

pytest_plugins = ("tests.switchboard.goal_ledger_fixtures",)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = "butler_switchboard_rw"
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
# RLS-enabled switchboard tables that predate the goal ledger and are not part of it.
PRE_LEDGER_RLS = frozenset({"butler_registry_control_plane", "butler_boot_registrations"})

# BEFORE ROW functions that derive NEW rather than check it, and the AFTER ROW function that
# re-checks their result (None: the runtime could have written that value itself; CHECKs
# bound it).
DERIVATIONS = {
    "goal_label_goal": "goal_label_settled",
    "goal_label_invocation": "goal_label_settled",
    "goal_label_effect": "goal_label_settled",
    "goal_label_inbox": "goal_label_settled",
    "goal_decision_default_kind": None,
}

_ACL = """
    SELECT n.nspname || '.' || c.relname AS relation, r.rolname,
           array_to_string(ARRAY(SELECT p FROM unnest($1::text[]) p
                WHERE has_table_privilege(r.oid, c.oid, p)), ',') AS held
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      CROSS JOIN pg_roles r
     WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition
       AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_'
       AND (r.rolname ~ '^butler_[a-z0-9_]+_rw$' OR r.rolname = 'connector_writer')
     ORDER BY 1, 2
"""


async def _acl(owner) -> dict[tuple[str, str], str]:
    return {(r["relation"], r["rolname"]): r["held"] for r in await owner.fetch(_ACL, PRIVILEGES)}


async def _model(owner) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """The live grant model: the database, not a migration's frozen dict, is the source."""
    return {
        r["relation"]: (tuple(r["privileges"]), tuple(r["update_columns"]))
        for r in await owner.fetch("SELECT * FROM switchboard.ledger_grant_model")
    }


async def _assert_model(owner) -> None:
    acl = await _acl(owner)
    for table, (privileges, columns) in (await _model(owner)).items():
        relation = f"switchboard.{table}"
        held = set(filter(None, acl[(relation, RUNTIME)].split(",")))
        assert held == set(privileges), (table, held)
        updatable = {
            row["attname"]
            for row in await owner.fetch(
                "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum > 0 "
                "AND NOT attisdropped AND has_column_privilege($2, attrelid, attnum, 'UPDATE')",
                relation,
                RUNTIME,
            )
        }
        if "UPDATE" not in privileges:
            assert updatable == set(columns), (table, updatable)
        for (rel, role), privs in acl.items():
            if rel == relation:
                assert not {"TRIGGER", "REFERENCES", "TRUNCATE"} & set(privs.split(",")), (
                    rel,
                    role,
                    privs,
                )


def _core_001_acl(url, *, hook: bool) -> None:
    """Run core_001's runtime ACL step, as it runs for any butler schema, on this database."""
    core_001 = load_migration(ROOT / "alembic/versions/core/core_001_foundation.py")
    if not hook:
        core_001._reapply_ledger_grants = lambda: None
    engine = create_engine(url.replace("postgresql://", "postgresql+psycopg2://", 1))
    try:
        with (
            engine.begin() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            core_001._apply_runtime_acl()
    finally:
        engine.dispose()


async def test_every_ledger_table_since_sw_047_is_in_the_grant_model(ledger):
    owner, _ = ledger
    fenced = {
        row["relname"]
        for row in await owner.fetch(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'switchboard' AND c.relkind IN ('r', 'p') AND c.relrowsecurity "
            "AND NOT c.relispartition"
        )
    }
    assert fenced - PRE_LEDGER_RLS == set(await _model(owner))


async def test_ledger_tables_hold_exactly_their_declared_grants(ledger):
    owner, _ = ledger
    await _assert_model(owner)


async def test_core_001_rerun_restores_the_ledger_and_leaves_other_schemas_alone(
    ledger_url, ledger
):
    owner, runtime = ledger
    _core_001_acl(ledger_url, hook=False)
    # The gap this closes: the bare blanket grant widens an insert-only ledger table to full
    # DML (it no longer hands out TRIGGER since core_400).
    assert not await owner.fetchval(
        "SELECT has_table_privilege($1, 'switchboard.goals', 'TRIGGER')", RUNTIME
    )
    assert await owner.fetchval(
        "SELECT has_table_privilege($1, 'switchboard.broker_refusals', 'UPDATE')", RUNTIME
    )
    unhooked = await _acl(owner)
    _core_001_acl(ledger_url, hook=True)
    hooked = await _acl(owner)
    await _assert_model(owner)
    ledger_relations = {f"switchboard.{t}" for t in await _model(owner)}
    others = {key for key in unhooked if key[0] not in ledger_relations}
    assert others and {k: hooked[k] for k in others} == {k: unhooked[k] for k in others}
    # Other schemas keep core_001's own-schema DML and never get TRIGGER (core_400).
    assert any(
        rel.startswith("relationship.") and role == "butler_relationship_rw" and "DELETE" in held
        for (rel, role), held in hooked.items()
    )
    assert not any(
        role == "butler_relationship_rw" and "TRIGGER" in held for (_, role), held in hooked.items()
    )
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await runtime.execute(
            "CREATE TRIGGER zz_probe BEFORE UPDATE ON switchboard.goals "
            "FOR EACH ROW EXECUTE FUNCTION switchboard.goal_ledger_immutable()"
        )


async def test_init_db_replay_restores_the_ledger_grants(postgres_container, ledger_url, ledger):
    owner, _ = ledger
    await owner.execute(f"GRANT TRIGGER, REFERENCES ON switchboard.effects TO {RUNTIME}")
    name = ledger_url.rsplit("/", 1)[1]
    _rerun_init_db(migration_bootstrap_db_url(postgres_container, name), ledger_url)
    await _assert_model(owner)


async def test_only_the_owner_moves_the_grants_and_no_runtime_may_own_the_ledger(
    postgres_container, ledger_url, ledger
):
    owner, runtime = ledger
    await owner.execute(f"GRANT TRIGGER ON switchboard.goals TO {RUNTIME}")
    try:
        # The runtime (EXECUTE is re-granted by core_001) changes nothing by calling it.
        await runtime.execute("SELECT switchboard.apply_ledger_grants()")
        assert await owner.fetchval(
            "SELECT has_table_privilege($1, 'switchboard.goals', 'TRIGGER')", RUNTIME
        )
    finally:
        await owner.execute("SELECT switchboard.apply_ledger_grants()")
    goals_owner = await owner.fetchval(
        "SELECT relowner::regrole::text FROM pg_class WHERE oid = 'switchboard.goals'::regclass"
    )
    bootstrap = migration_bootstrap_db_url(postgres_container, ledger_url.rsplit("/", 1)[1])
    admin = await asyncpg.connect(bootstrap.replace("postgresql+psycopg2://", "postgresql://", 1))
    try:
        # The owner is a member of the Switchboard runtime (SET ROLE), so the probe is a
        # fresh runtime-named role; the guard discovers runtime roles by name.
        probe = "butler_fencemember_rw"  # cluster-wide: one name per test
        await admin.execute(f'CREATE ROLE {probe} NOLOGIN IN ROLE "{goals_owner}"')
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="assume a ledger owner"):
                await owner.execute("SELECT switchboard.apply_ledger_grants()")
        finally:
            await admin.execute(f"DROP ROLE {probe}")
    finally:
        await admin.close()
    await _assert_model(owner)


async def test_every_before_row_guard_on_the_ledger_rechecks_the_final_row(ledger):
    """A guard a later-sorting BEFORE trigger could outrun also runs AFTER ROW, same function."""
    owner, _ = ledger
    triggers = await owner.fetch(
        """
        SELECT c.relname AS tbl, p.proname AS fn, (t.tgtype & 2) = 2 AS before,
               (t.tgtype & 1) = 1 AS per_row,
               ARRAY_REMOVE(ARRAY[CASE WHEN t.tgtype & 4 = 4 THEN 'INSERT' END,
                                  CASE WHEN t.tgtype & 16 = 16 THEN 'UPDATE' END], NULL) AS events
          FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid
         WHERE n.nspname = 'switchboard' AND NOT t.tgisinternal AND c.relname = ANY($1::text[])
        """,
        list(await _model(owner)),
    )
    after = {}
    for t in triggers:
        if t["per_row"] and not t["before"]:
            after.setdefault((t["tbl"], t["fn"]), set()).update(t["events"])
    missing = []
    for t in triggers:
        if not (t["per_row"] and t["before"] and t["events"]):
            continue
        if t["fn"] in DERIVATIONS:
            check = DERIVATIONS[t["fn"]]
            if check is not None and (t["tbl"], check) not in after:
                missing.append((t["tbl"], t["fn"], check))
        elif not set(t["events"]) <= after.get((t["tbl"], t["fn"]), set()):
            missing.append((t["tbl"], t["fn"], t["events"]))
    assert missing == []


async def _attack(owner, runtime, table, body, statement, *args):
    """Hand TRIGGER back (a stale replay), attach a rewriting trigger, run a legal update."""
    await owner.execute(f"GRANT TRIGGER ON switchboard.{table} TO {RUNTIME}")
    await owner.execute(
        "CREATE OR REPLACE FUNCTION switchboard.test_rewrite() RETURNS trigger "
        f"LANGUAGE plpgsql AS $$ BEGIN {body} RETURN NEW; END $$"
    )
    try:
        await runtime.execute(
            f"CREATE TRIGGER zz_rewrite BEFORE UPDATE ON switchboard.{table} "
            "FOR EACH ROW EXECUTE FUNCTION switchboard.test_rewrite()"
        )
        await runtime.execute(statement, *args)
    finally:
        await owner.execute(f"DROP TRIGGER IF EXISTS zz_rewrite ON switchboard.{table}")
        await owner.execute("DROP FUNCTION IF EXISTS switchboard.test_rewrite()")
        await owner.execute("SELECT switchboard.apply_ledger_grants()")


async def test_a_later_before_trigger_cannot_move_invocation_launch_facts(ledger):
    owner, runtime = ledger
    goal = (await admit(runtime)).goal_id
    invocation, _ = await effect(owner, goal)
    before = await owner.fetchval(
        "SELECT max_calls FROM switchboard.invocations WHERE id=$1", invocation
    )
    with pytest.raises(asyncpg.RaiseError, match="launch facts are fixed"):
        await _attack(
            owner,
            runtime,
            "invocations",
            "NEW.max_calls := coalesce(NEW.max_calls, 0) + 100;",
            "UPDATE switchboard.invocations SET used_calls = used_calls WHERE id = $1",
            invocation,
        )
    assert (
        await owner.fetchval(
            "SELECT max_calls FROM switchboard.invocations WHERE id=$1", invocation
        )
        == before
    )


async def test_a_later_before_trigger_cannot_rewind_an_epoch(ledger):
    owner, runtime = ledger
    goal = (await admit(runtime)).goal_id
    await effect(owner, goal)  # a returned lead: its epoch is finished
    assert (
        await owner.fetchval("SELECT state FROM switchboard.goal_epochs WHERE goal_id=$1", goal)
        == "finished"
    )
    with pytest.raises(asyncpg.RaiseError, match="Illegal epoch transition"):
        await _attack(
            owner,
            runtime,
            "goal_epochs",
            "NEW.state := 'pending';",
            "UPDATE switchboard.goal_epochs SET updated_at = clock_timestamp() WHERE goal_id = $1",
            goal,
        )
    assert (
        await owner.fetchval("SELECT state FROM switchboard.goal_epochs WHERE goal_id=$1", goal)
        == "finished"
    )


async def test_the_runtime_refuses_a_connection_that_can_assume_any_ledger_owner(
    postgres_container, ledger_url, ledger
):
    """Connection-role enforcement covers every ledger table, not only the sw_047 seven."""
    from butlers.core.goal_admission import AdmissionUnavailable
    from butlers.core.goal_ledger import GoalLedger

    owner, runtime = ledger
    async with runtime.acquire() as connection:
        await GoalLedger(connection).verify_role()  # positive control
    async with owner.acquire() as connection:
        with pytest.raises(AdmissionUnavailable):
            await GoalLedger(connection).verify_role()  # the table owner itself
    previous = await owner.fetchval(
        "SELECT relowner::regrole::text FROM pg_class "
        "WHERE oid = 'switchboard.owner_policy_terms'::regclass"
    )
    bootstrap = migration_bootstrap_db_url(postgres_container, ledger_url.rsplit("/", 1)[1])
    admin = await asyncpg.connect(bootstrap.replace("postgresql+psycopg2://", "postgresql://", 1))
    try:
        probe = "fence_terms_owner"  # cluster-wide: one name per test, not runtime-named
        await admin.execute(f"CREATE ROLE {probe} NOLOGIN")
        try:
            await admin.execute(f"ALTER TABLE switchboard.owner_policy_terms OWNER TO {probe}")
            await admin.execute(f"GRANT {probe} TO {RUNTIME}")
            async with runtime.acquire() as connection:
                with pytest.raises(AdmissionUnavailable, match="must not own"):
                    await GoalLedger(connection).verify_role()
        finally:
            await admin.execute(f'ALTER TABLE switchboard.owner_policy_terms OWNER TO "{previous}"')
            await admin.execute(f"DROP OWNED BY {probe}")
            await admin.execute(f"DROP ROLE {probe}")
    finally:
        await admin.close()


_UNMODELLED = """
    SELECT c.relname, c.relacl::text AS acl,
           (SELECT a.attname FROM pg_attribute a
             WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum DESC LIMIT 1) AS attname
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'switchboard' AND c.relkind = 'r' AND NOT c.relrowsecurity
       AND c.relname NOT IN (SELECT relation FROM switchboard.ledger_grant_model)
     ORDER BY c.relname LIMIT 1
"""
_RELACL = (
    "SELECT ARRAY(SELECT a::text FROM pg_class, unnest(relacl) a "
    "WHERE oid = $1::regclass ORDER BY 1)"
)


async def _restore_acl(owner, relation: str, acl: str | None) -> None:
    """Put a table's non-owner grants back to a captured ``relacl``."""
    grants = await owner.fetch(
        "SELECT CASE WHEN g.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(r.rolname) END AS who, "
        "g.privilege_type, g.is_grantable "
        "FROM aclexplode($1::text::aclitem[]) g LEFT JOIN pg_roles r ON r.oid = g.grantee "
        "WHERE g.grantee <> (SELECT relowner FROM pg_class WHERE oid = $2::regclass)",
        acl or "{}",
        relation,
    )
    current = await owner.fetch(
        "SELECT DISTINCT CASE WHEN g.grantee = 0 THEN 'PUBLIC' "
        "ELSE quote_ident(r.rolname) END AS who "
        "FROM pg_class c, aclexplode(c.relacl) g LEFT JOIN pg_roles r ON r.oid = g.grantee "
        "WHERE c.oid = $1::regclass AND g.grantee <> c.relowner",
        relation,
    )
    for row in current:
        await owner.execute(f"REVOKE ALL ON {relation} FROM {row['who']}")
    for row in grants:
        option = " WITH GRANT OPTION" if row["is_grantable"] else ""
        await owner.execute(f"GRANT {row['privilege_type']} ON {relation} TO {row['who']}{option}")


async def test_a_new_ledger_table_joins_the_live_model_without_trigger(ledger):
    """The extension recipe: a later migration inserts its model row and applies it."""
    owner, runtime = ledger
    # Stand-in for the new table: an existing Switchboard table outside the model, so the test
    # adds no hand-built DDL. Its ACL is restored exactly afterwards.
    probe = await owner.fetchrow(_UNMODELLED)
    table, column, before = probe["relname"], probe["attname"], probe["acl"]
    relation_acl = await owner.fetchval(_RELACL, f"switchboard.{table}")
    relation = f"switchboard.{table}"
    try:
        # core_001's grants no longer hand it TRIGGER (core_400); the model still sets its DML.
        assert not await owner.fetchval(
            "SELECT has_table_privilege($1, $2::regclass, 'TRIGGER')", RUNTIME, relation
        )
        await owner.execute(
            "INSERT INTO switchboard.ledger_grant_model (relation, privileges, update_columns) "
            "VALUES ($1, ARRAY['SELECT','INSERT'], ARRAY[$2])",
            table,
            column,
        )
        await owner.execute(f"GRANT ALL ON {relation} TO {RUNTIME}")
        await owner.execute("SELECT switchboard.apply_ledger_grants()")
        await _assert_model(owner)
        # The runtime cannot write the model itself, re-grant or not.
        await owner.execute(f"GRANT ALL ON switchboard.ledger_grant_model TO {RUNTIME}")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await runtime.execute(
                "INSERT INTO switchboard.ledger_grant_model (relation, privileges) "
                "VALUES ('goals', ARRAY['SELECT'])"
            )
    finally:
        await owner.execute("DELETE FROM switchboard.ledger_grant_model WHERE relation = $1", table)
        await owner.execute(f"REVOKE ALL ON switchboard.ledger_grant_model FROM {RUNTIME}")
        await _restore_acl(owner, relation, before)
        await owner.execute("SELECT switchboard.apply_ledger_grants()")
        assert await owner.fetchval(_RELACL, relation) == relation_acl
