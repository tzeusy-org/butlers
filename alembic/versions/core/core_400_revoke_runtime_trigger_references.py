"""Runtime roles lose TRIGGER and REFERENCES on every own-schema table (bu-d9e9do).

Revision ID: core_400
Revises: core_399
Create Date: 2026-12-08 00:00:00.000000

``core_001`` and ``scripts/init-db.sql`` granted each butler runtime role ``SELECT, INSERT,
UPDATE, DELETE, TRIGGER, REFERENCES`` on every table of its own schema, and as a default
privilege on tables created later. TRIGGER lets a runtime role attach a trigger to a table the
owner or the dashboard writes; the trigger function then runs as whoever writes the row, so
runtime-authored code runs with that writer's authority. REFERENCES lets it pin rows of a table
it does not own with a foreign key. No runtime path needs either: migrations run as the owner
role, and the runtime partition-creation functions are ``SECURITY DEFINER``.

This revision revokes both privileges from every runtime role on every table of every butler
schema, and removes them from the default privileges so a table created later never gets them.
Default privileges have two forms, one per grantor: the bare ``ALTER DEFAULT PRIVILEGES`` that
``core_001`` ran as the migrating role, and the ``FOR ROLE <migration user>`` form that
``init-db.sql`` sets. Every ``pg_default_acl`` row that still holds either privilege for a
runtime role is revoked under its own grantor, so both forms converge. ``core_001`` and
``init-db.sql`` no longer grant them, so a later replay cannot bring them back.

The Switchboard goal-ledger tables are already fenced by ``sw_091``'s model, and the blanket
revoke here agrees with it.

The core chain runs once per butler schema, and those runs can overlap, each in one transaction.
Revoking another schema's table ACLs from this run would wait on that schema's own open
transaction while holding this chain's serialization locks (core_311's advisory lock), which
deadlocks (core_339 hit the same trap). Each run therefore narrows only its own schema
(``current_schema()``) and that schema's role, so a database is fully narrowed once every butler
schema's chain has passed here, and it is idempotent. Tables a runtime role created itself are
owned by it and keep the owner's own privileges.

The downgrade is deliberately a no-op: widening a privilege back is not a rollback anyone needs,
the same call ``sw_091`` makes for the ledger grants.
"""

from __future__ import annotations

from alembic import op

revision = "core_400"
down_revision = "core_399"
branch_labels = None
depends_on = None

# No literal percent sign or colon-prefixed name: this statement goes through text().
_REVOKE = """
DO $revoke$
DECLARE
    schema_name text := current_schema();
    role_name text := 'butler_' || current_schema() || '_rw';
    entry record;
BEGIN
    -- Only a butler schema has a ``butler_<schema>_rw`` runtime role (connectors has none).
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
        RETURN;
    END IF;
    -- One statement per table: a table the migrator cannot touch (one the runtime role created
    -- and owns) must not discard the revoke for every other table, and is never skipped quietly.
    FOR entry IN
        SELECT c.relname AS table_name FROM pg_class c
         WHERE c.relnamespace = to_regnamespace(quote_ident(schema_name))
           AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
         ORDER BY c.relname
    LOOP
        BEGIN
            EXECUTE 'REVOKE TRIGGER, REFERENCES ON TABLE ' || quote_ident(schema_name) || '.'
                || quote_ident(entry.table_name) || ' FROM ' || quote_ident(role_name);
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING USING MESSAGE = 'core_400 could not revoke TRIGGER, REFERENCES on '
                || schema_name || '.' || entry.table_name || ' from ' || role_name;
        END;
    END LOOP;
    FOR entry IN
        SELECT DISTINCT grantor.rolname AS grantor_name
          FROM pg_default_acl d
          JOIN pg_namespace n ON n.oid = d.defaclnamespace
          JOIN pg_roles grantor ON grantor.oid = d.defaclrole
          JOIN pg_roles runtime ON runtime.rolname = role_name
          CROSS JOIN LATERAL aclexplode(d.defaclacl) a
         WHERE n.nspname = schema_name
           AND d.defaclobjtype = 'r'
           AND a.grantee = runtime.oid
           AND a.privilege_type IN ('TRIGGER', 'REFERENCES')
    LOOP
        BEGIN
            EXECUTE 'ALTER DEFAULT PRIVILEGES FOR ROLE ' || quote_ident(entry.grantor_name)
                || ' IN SCHEMA ' || quote_ident(schema_name)
                || ' REVOKE TRIGGER, REFERENCES ON TABLES FROM ' || quote_ident(role_name);
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING USING MESSAGE = 'core_400 could not revoke the default privileges of '
                || entry.grantor_name || ' in ' || schema_name || ' from ' || role_name;
        END;
    END LOOP;
END
$revoke$;
"""


def upgrade() -> None:
    op.execute(_REVOKE)


def downgrade() -> None:
    # Deliberately not rolled back: see the module docstring (sw_091 precedent).
    pass
