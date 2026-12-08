"""Tighten public.qa_publication_exports read privileges and RLS to least privilege (bu-ejow5p.17).

Revision ID: core_395
Revises: core_394
Create Date: 2026-12-08 00:00:00.000000

core_294 granted ``SELECT`` on ``public.qa_publication_exports`` to every runtime role and
installed ``qa_publication_exports_read`` with ``USING (true)``, so every butler and connector
could read retained QA patch bytes. Only two principals read the table today:

* ``butler_qa_rw`` (QA butler retention, reconciliation, dispatch breaker/hold queries, and
  ``core_302``'s ``qa_publication_refusal_admissible`` check).
* The table owner (dashboard API case dossier and breaker/liveness queries, plus Alembic
  downgrade refusal checks under ``core_294`` and ``core_301``).

No dedicated QA publisher/apply role exists yet; when one lands it will widen grants and RLS
explicitly in its own migration.

``upgrade()`` converges the table ACL to least privilege (revoking ``PUBLIC`` and every
non-owner grantee other than ``butler_qa_rw``, while preserving ``butler_qa_rw``'s table-level
``SELECT, INSERT`` and ``core_301``'s column-level ``UPDATE (objects, pruned_at)``) and replaces
``qa_publication_exports_read`` under ``FORCE ROW LEVEL SECURITY`` so only ``butler_qa_rw`` and
the table owner can select rows, even after ``scripts/init-db.sql`` replays blanket public DML.
``core_301``'s retention triggers, ``ck_qa_publication_exports_pruned``,
``qa_publication_exports_prune``, ``qa_publication_exports_insert`` and ``core_362``'s
``sealed_before_isolation`` guard remain untouched.

The core chain runs once per butler schema over one shared table, so every statement is
idempotent under a transaction advisory lock and only the last schema leaving ``core_395``
restores the ``core_294`` read grants and ``USING (true)`` read policy.
"""

from __future__ import annotations

from alembic import op
from butlers.db_authority.roles import runtime_roles

revision = "core_395"
down_revision = "core_394"
branch_labels = None
depends_on = None

_TABLE = "public.qa_publication_exports"
_QA_ROLE = "butler_qa_rw"
_POLICY = "qa_publication_exports_read"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_395:qa-exports-read', 0))"

_CONVERGE_ACL = f"""
DO $$
DECLARE
    _rel regclass := '{_TABLE}'::regclass;
    _grantee name;
BEGIN
    REVOKE ALL PRIVILEGES ON TABLE {_TABLE} FROM PUBLIC;
    FOR _grantee IN
        SELECT DISTINCT r.rolname
        FROM (
            SELECT a.grantee
            FROM pg_catalog.pg_class c
            CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
            WHERE c.oid = _rel AND a.grantee <> c.relowner
            UNION
            SELECT a.grantee
            FROM pg_catalog.pg_attribute att
            JOIN pg_catalog.pg_class c ON c.oid = att.attrelid
            CROSS JOIN LATERAL aclexplode(COALESCE(att.attacl, ARRAY[]::aclitem[])) a
            WHERE att.attrelid = _rel
              AND att.attnum > 0
              AND NOT att.attisdropped
              AND att.attacl IS NOT NULL
              AND a.grantee <> c.relowner
        ) g
        JOIN pg_catalog.pg_roles r ON r.oid = g.grantee
        WHERE r.rolname <> '{_QA_ROLE}'
    LOOP
        EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE {_TABLE} FROM %I', _grantee);
    END LOOP;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_QA_ROLE}') THEN
        REVOKE ALL PRIVILEGES ON TABLE {_TABLE} FROM {_QA_ROLE};
        GRANT SELECT, INSERT ON TABLE {_TABLE} TO {_QA_ROLE};
        GRANT UPDATE (objects, pruned_at) ON TABLE {_TABLE} TO {_QA_ROLE};
    END IF;
END $$
"""

_READ_POLICY = f"""
CREATE POLICY {_POLICY} ON {_TABLE}
    FOR SELECT
    USING (
        current_user = '{_QA_ROLE}'
        OR current_user = (
            SELECT pg_catalog.pg_get_userbyid(c.relowner)
            FROM pg_catalog.pg_class c
            WHERE c.oid = '{_TABLE}'::regclass
        )
    )
"""


def _installation_count() -> int:
    """Count schema-local core chains still at core_395 or later (core_246 pattern)."""
    bind = op.get_bind()
    schemas = bind.exec_driver_sql(
        """
        SELECT namespace.nspname
        FROM pg_class version_table
        JOIN pg_namespace namespace ON namespace.oid = version_table.relnamespace
        WHERE version_table.relname = 'alembic_version'
          AND version_table.relkind IN ('r', 'p')
          AND left(namespace.nspname, 3) <> 'pg_'
          AND namespace.nspname <> 'information_schema'
        """
    ).scalars()
    quote = bind.dialect.identifier_preparer.quote
    count = 0
    for schema in schemas:
        installed = bind.exec_driver_sql(
            f"""
            SELECT EXISTS (
                SELECT 1 FROM {quote(schema)}.alembic_version
                WHERE CASE WHEN version_num ~ '^core_[0-9]+$'
                    THEN substring(version_num FROM 6)::integer >= 395
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_CONVERGE_ACL)
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS {_POLICY} ON {_TABLE}")
    op.execute(_READ_POLICY)


def downgrade() -> None:
    op.execute(_LOCK)
    # One shared table serves every schema still at core_395; only the last one widens it back.
    if _installation_count() > 1:
        return
    op.execute(
        f"""
        DO $$
        BEGIN
            IF to_regclass('{_TABLE}') IS NOT NULL THEN
                DROP POLICY IF EXISTS {_POLICY} ON {_TABLE};
                CREATE POLICY {_POLICY} ON {_TABLE} FOR SELECT USING (true);
            END IF;
        END $$
        """
    )
    for role in runtime_roles():
        if role == _QA_ROLE:
            continue
        op.execute(
            f"""
            DO $$
            BEGIN
                IF to_regclass('{_TABLE}') IS NOT NULL
                   AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN
                    GRANT SELECT ON TABLE {_TABLE} TO {role};
                END IF;
            END $$
            """
        )
