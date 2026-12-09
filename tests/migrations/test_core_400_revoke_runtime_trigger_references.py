"""core_400: runtime roles lose TRIGGER and REFERENCES on own-schema tables (bu-d9e9do).

Real PostgreSQL. A database that still carries the legacy grants (a table grant and a default
privilege, for two schemas) is narrowed schema by schema: each core run rewrites only its own
schema's ACLs (rewriting another schema's from this run deadlocks against that schema's open
transaction, as core_339 documents). The revision replays idempotently, keeps the runtime role's
DML, hands a table created afterwards no TRIGGER or REFERENCES, and is not rolled back by the
downgrade.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from alembic import command
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import create_migration_db, load_migration, migration_db_name

pytestmark = [pytest.mark.integration, pytest.mark.db]

ROOT = Path(__file__).resolve().parents[2]
_BELOW = "core_399"
_SCHEMAS = ("general", "health")
_DML = {"SELECT", "INSERT", "UPDATE", "DELETE"}
_REVOKED = {"TRIGGER", "REFERENCES"}


def _config(db_url: str, schema: str):
    return _build_alembic_config(db_url, chains=["core"], target_schema=schema)


@pytest.fixture
def db(postgres_container):
    db_url = create_migration_db(postgres_container, migration_db_name())
    engine = create_engine(db_url, isolation_level="AUTOCOMMIT")
    yield db_url, engine
    engine.dispose()


@pytest.fixture
def admin(postgres_container, db):
    """The cluster superuser, connected to the test database."""
    _, migrator = db
    url = make_url(postgres_container.get_connection_url()).set(database=migrator.url.database)
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    yield engine
    engine.dispose()


def _role(schema: str) -> str:
    return f"butler_{schema}_rw"


def _held(engine, schema: str, table: str) -> set[str]:
    sql = text(
        "SELECT p FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRIGGER','REFERENCES']) p "
        "WHERE has_table_privilege(CAST(:role AS name), CAST(:rel AS regclass), p)"
    )
    with engine.connect() as conn:
        rows = conn.execute(sql, {"role": _role(schema), "rel": f'"{schema}"."{table}"'})
        return {row[0] for row in rows}


def _tables(engine, schema: str) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition "
                "ORDER BY 1"
            ),
            {"schema": schema},
        )
        return [row[0] for row in rows]


def _default_acl_privileges(engine, schema: str) -> set[str]:
    """Privileges the schema's default ACLs hand the runtime role on future tables."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT DISTINCT a.privilege_type FROM pg_default_acl d "
                "JOIN pg_namespace n ON n.oid = d.defaclnamespace "
                "CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
                "WHERE n.nspname = :schema AND d.defaclobjtype = 'r' "
                "AND a.grantee = CAST(:role AS regrole)"
            ),
            {"schema": schema, "role": _role(schema)},
        )
        return {row[0] for row in rows}


def _seed_legacy_grants(engine) -> None:
    """What a database migrated before core_400 holds: both forms of the TRIGGER grant."""
    with engine.connect() as conn:
        for schema in _SCHEMAS:
            role = f'"{_role(schema)}"'
            conn.execute(
                text(f'GRANT TRIGGER, REFERENCES ON ALL TABLES IN SCHEMA "{schema}" TO {role}')
            )
            # core_001's bare form and init-db's FOR ROLE form share the migrating role as
            # grantor, so one catalog row holds both; the revision revokes whichever grantor
            # the catalog names.
            conn.execute(
                text(
                    f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" '
                    f"GRANT TRIGGER, REFERENCES ON TABLES TO {role}"
                )
            )


def _migrate_to_legacy(db_url: str, engine) -> None:
    for schema in _SCHEMAS:
        command.upgrade(_config(db_url, schema), _BELOW)
    _seed_legacy_grants(engine)
    for schema in _SCHEMAS:
        assert _REVOKED <= _default_acl_privileges(engine, schema)
        assert _REVOKED <= _held(engine, schema, _tables(engine, schema)[0])


def _assert_narrowed(engine) -> None:
    for schema in _SCHEMAS:
        tables = _tables(engine, schema)
        assert tables
        for table in tables:
            held = _held(engine, schema, table)
            assert not held & _REVOKED, (schema, table, held)
        assert not _default_acl_privileges(engine, schema) & _REVOKED, schema


def _legacy_in(engine, schema: str) -> bool:
    return _REVOKED <= _held(engine, schema, _tables(engine, schema)[0])


def test_a_run_narrows_only_its_own_schema_and_keeps_dml(db) -> None:
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    command.upgrade(_config(db_url, "general"), "core_400")
    # The other schema's ACLs are not rewritten from this run.
    assert _legacy_in(engine, "health")
    assert not _default_acl_privileges(engine, "general") & _REVOKED
    assert _REVOKED <= _default_acl_privileges(engine, "health")
    for table in _tables(engine, "general"):
        assert not _held(engine, "general", table) & _REVOKED, table
    # The runtime role keeps SELECT/INSERT/UPDATE/DELETE where it had them.
    assert _DML <= _held(engine, "general", _tables(engine, "general")[0])


def test_every_schema_is_narrowed_once_its_own_run_has_passed(db) -> None:
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    command.upgrade(_config(db_url, "general"), "core_400")
    before = {(s, t): _held(engine, s, t) for t in _tables(engine, "general") for s in ("general",)}
    command.upgrade(_config(db_url, "health"), "core_400")
    command.upgrade(_config(db_url, "health"), "core_400")  # a replay changes nothing
    _assert_narrowed(engine)
    assert {k: _held(engine, *k) for k in before} == before


def test_a_table_created_afterwards_gets_dml_only(db) -> None:
    """PostgreSQL gives a new table exactly its schema's default ACL for the runtime role.

    Reading ``pg_default_acl`` states that without hand-built DDL (the test-DB fixture guard).
    """
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    command.upgrade(_config(db_url, "general"), "core_400")
    command.upgrade(_config(db_url, "health"), "core_400")
    for schema in _SCHEMAS:
        assert _default_acl_privileges(engine, schema) == _DML


def test_the_runtime_role_cannot_attach_a_trigger(db) -> None:
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    command.upgrade(_config(db_url, "general"), "core_400")
    table = f"general.{_tables(engine, 'general')[0]}"
    role = _role("general")
    with engine.connect() as conn:
        conn.execute(
            text(
                "CREATE FUNCTION general.zz_core_400_noop() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RETURN NEW; END $$"
            )
        )
        conn.execute(text(f'GRANT EXECUTE ON FUNCTION general.zz_core_400_noop() TO "{role}"'))
        conn.execute(text(f'SET ROLE "{role}"'))
        try:
            with pytest.raises(Exception, match="permission denied|must be owner"):
                conn.execute(
                    text(
                        f"CREATE TRIGGER zz BEFORE INSERT ON {table} "
                        "FOR EACH ROW EXECUTE FUNCTION general.zz_core_400_noop()"
                    )
                )
        finally:
            conn.execute(text("RESET ROLE"))


def test_the_downgrade_does_not_widen_the_grants_back(db) -> None:
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    for schema in _SCHEMAS:
        command.upgrade(_config(db_url, schema), "core_400")
    command.downgrade(_config(db_url, "general"), _BELOW)
    _assert_narrowed(engine)


def test_a_migrated_database_has_no_runtime_trigger_or_references_anywhere(db) -> None:
    db_url, engine = db
    for schema in _SCHEMAS:
        command.upgrade(_config(db_url, schema), "core_400")
    with engine.connect() as conn:
        offenders = conn.execute(
            text(
                "SELECT n.nspname || '.' || c.relname || ' ' || r.rolname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN pg_roles r "
                "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition "
                "AND n.nspname = ANY(ARRAY['general', 'health']) "
                "AND r.rolname ~ '^butler_[a-z0-9_]+_rw$' AND c.relowner <> r.oid "
                "AND (has_table_privilege(r.oid, c.oid, 'TRIGGER') "
                "OR has_table_privilege(r.oid, c.oid, 'REFERENCES'))"
            )
        ).fetchall()
    assert offenders == []


def test_a_default_acl_row_of_a_second_grantor_is_removed_too(db, admin) -> None:
    db_url, engine = db
    grantor = f"zz_core_400_grantor_{uuid4().hex[:8]}"
    migrator = engine.url.username
    _migrate_to_legacy(db_url, engine)
    with admin.connect() as conn:
        conn.execute(text(f'CREATE ROLE "{grantor}"'))
        conn.execute(text(f'GRANT "{grantor}" TO "{migrator}" WITH INHERIT TRUE'))
        conn.execute(
            text(
                f'ALTER DEFAULT PRIVILEGES FOR ROLE "{grantor}" IN SCHEMA general '
                f'GRANT TRIGGER, REFERENCES ON TABLES TO "{_role("general")}"'
            )
        )
    try:
        with engine.connect() as conn:
            seeded = conn.execute(
                text(
                    "SELECT count(*) FROM pg_default_acl d JOIN pg_roles r ON r.oid = d.defaclrole "
                    "WHERE r.rolname = :grantor AND d.defaclacl::text <> '{}'"
                ),
                {"grantor": grantor},
            ).scalar()
        assert seeded == 1
        command.upgrade(_config(db_url, "general"), "core_400")
        with engine.connect() as conn:
            left = conn.execute(
                text(
                    "SELECT count(*) FROM pg_default_acl d JOIN pg_roles r ON r.oid = d.defaclrole "
                    "CROSS JOIN LATERAL aclexplode(d.defaclacl) a "
                    "WHERE r.rolname = :grantor AND a.privilege_type IN ('TRIGGER', 'REFERENCES') "
                    "AND a.grantee = CAST(:runtime AS regrole)"
                ),
                {"grantor": grantor, "runtime": _role("general")},
            ).scalar()
        assert left == 0
        assert not _default_acl_privileges(engine, "general") & _REVOKED
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP OWNED BY "{grantor}"'))
            conn.execute(text(f'DROP ROLE "{grantor}"'))


def test_a_table_the_migrator_cannot_touch_is_skipped_loudly_not_everything(db, admin) -> None:
    """One table the migrator cannot touch must not discard the revoke for every other table."""
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    tables = [t for t in _tables(engine, "general") if t != "alembic_version"]
    foreign, others = tables[0], tables[1:]
    assert others
    # A table the runtime role created and owns, while the migrator is not a member of that
    # role: PostgreSQL refuses the migrator's REVOKE on it ("permission denied for table").
    runtime = _role("general")
    with admin.connect() as conn:
        conn.execute(text(f'REVOKE "{runtime}" FROM "{engine.url.username}"'))
        conn.execute(text(f'ALTER TABLE general."{foreign}" OWNER TO "{runtime}"'))
    migration = load_migration(
        ROOT / "alembic/versions/core/core_400_revoke_runtime_trigger_references.py"
    )
    raw = engine.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("SET search_path TO general")
        cursor.execute(migration._REVOKE)
        raw.commit()
        notices = [n for n in raw.notices if "core_400" in n]
    finally:
        raw.close()
    # The table is named in a warning, never skipped quietly ...
    assert any(f"general.{foreign}" in n for n in notices), notices
    # ... and every other table is still narrowed.
    for table in others:
        assert not _held(engine, "general", table) & _REVOKED, table
    assert not _default_acl_privileges(engine, "general") & _REVOKED


def test_views_are_narrowed_too(db) -> None:
    """The ALL TABLES form reached views, and a view's TRIGGER allows INSTEAD OF triggers."""
    db_url, engine = db
    _migrate_to_legacy(db_url, engine)
    with engine.connect() as conn:
        views = [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'general' AND c.relkind IN ('v', 'm') ORDER BY 1"
                )
            )
        ]
    assert views, "general has no view to prove the loop covers views"
    assert all(_REVOKED <= _held(engine, "general", view) for view in views)
    command.upgrade(_config(db_url, "general"), "core_400")
    for view in views:
        assert not _held(engine, "general", view) & _REVOKED, view
