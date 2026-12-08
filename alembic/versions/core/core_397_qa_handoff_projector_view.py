"""v_qa_handoff_packets: structure-only read view for the QA handoff ConfigMap projector.

Revision ID: core_397
Revises: core_396
Create Date: 2026-12-08 00:00:00.000000

bu-ejow5p.10 Component [2]. Creates ``public.v_qa_handoff_packets`` with
``security_barrier = true`` and ``OFFSET 0`` (strictly non-updatable by construction)
projecting ONLY the structure-only allowlist columns of open and pending
``public.qa_handoffs`` rows, aligns view ownership to ``public.qa_handoffs``'s ordinary owner,
and grants ``SELECT`` exclusively to the dedicated narrow ``qa_handoff_projector`` capability
role (plus the view owner).

Because PostgreSQL views execute under the view owner's privileges by default
(``security_invoker = false``), ``qa_handoff_projector`` can read ``public.v_qa_handoff_packets``
without holding any privilege on ``public.qa_handoffs`` or any other table, and aligning the
view owner to ``public.qa_handoffs`` ensures the view never runs as superuser and stays visible
to the ordinary migration/dashboard owner login. All runtime roles and ``PUBLIC`` are revoked
on the view (both here and after every ``scripts/init-db.sql`` replay).

The core chain runs once per butler schema over this shared ``public`` view, so every statement
is idempotent under a transaction advisory lock and only the last schema leaving ``core_397``
drops the view (core_246 pattern).
"""

from __future__ import annotations

from alembic import op

revision = "core_397"
down_revision = "core_396"
branch_labels = None
depends_on = None

_VIEW = "public.v_qa_handoff_packets"
_BASE_TABLE = "public.qa_handoffs"
_PROJECTOR_ROLE = "qa_handoff_projector"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_397:qa_handoff_projector', 0))"

_CREATE_VIEW = f"""
CREATE OR REPLACE VIEW {_VIEW}
WITH (security_barrier = true) AS
SELECT
    id AS handoff_id,
    incident_key,
    source_butler,
    exception_type,
    call_site,
    fingerprints,
    source_types,
    severity_min,
    occurrence_total,
    patrols_seen,
    first_seen,
    last_seen,
    state,
    generation,
    regression_of,
    dossier_case_id,
    offered_at,
    created_at,
    updated_at
FROM {_BASE_TABLE}
WHERE state IN ('offered', 'merged_seen', 'deployed', 'pending')
OFFSET 0
"""

_ALIGN_OWNER = f"""
DO $$
DECLARE
    _base_owner oid;
    _view_owner oid;
    _owner_name name;
BEGIN
    SELECT c.relowner, pg_catalog.pg_get_userbyid(c.relowner)
      INTO STRICT _base_owner, _owner_name
      FROM pg_catalog.pg_class c
     WHERE c.oid = '{_BASE_TABLE}'::regclass;
    SELECT c.relowner
      INTO STRICT _view_owner
      FROM pg_catalog.pg_class c
     WHERE c.oid = '{_VIEW}'::regclass;
    IF _view_owner IS DISTINCT FROM _base_owner THEN
        EXECUTE format('ALTER VIEW {_VIEW} OWNER TO %I', _owner_name);
    END IF;
END $$
"""

_ENSURE_ROLE_AND_ACL = f"""
DO $$
DECLARE
    _rel regclass := '{_VIEW}'::regclass;
    _grantee name;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_PROJECTOR_ROLE}') THEN
        BEGIN
            CREATE ROLE {_PROJECTOR_ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEROLE
                NOCREATEDB NOREPLICATION NOBYPASSRLS;
        EXCEPTION
            WHEN insufficient_privilege THEN NULL;
            WHEN duplicate_object THEN NULL;
        END;
    END IF;

    REVOKE ALL PRIVILEGES ON TABLE {_VIEW} FROM PUBLIC;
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
        WHERE r.rolname <> '{_PROJECTOR_ROLE}'
    LOOP
        EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE {_VIEW} FROM %I', _grantee);
    END LOOP;

    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_PROJECTOR_ROLE}') THEN
        BEGIN
            GRANT USAGE ON SCHEMA public TO {_PROJECTOR_ROLE};
        EXCEPTION
            WHEN insufficient_privilege THEN NULL;
        END;
        REVOKE ALL PRIVILEGES ON TABLE {_VIEW} FROM {_PROJECTOR_ROLE};
        GRANT SELECT ON TABLE {_VIEW} TO {_PROJECTOR_ROLE};
    END IF;
END $$
"""


def _installation_count() -> int:
    """Count schema-local core chains still at core_397 or later (core_246 pattern)."""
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
                    THEN substring(version_num FROM 6)::integer >= 397
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_CREATE_VIEW)
    op.execute(_ALIGN_OWNER)
    op.execute(_ENSURE_ROLE_AND_ACL)


def downgrade() -> None:
    op.execute(_LOCK)
    if _installation_count() > 1:
        return
    op.execute(f"DROP VIEW IF EXISTS {_VIEW}")
