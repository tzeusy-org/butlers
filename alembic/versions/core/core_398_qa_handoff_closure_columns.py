"""qa_handoffs closure columns: git trailer SHA, deployment linkage, verification, and cause.

Revision ID: core_398
Revises: core_397
Create Date: 2026-12-08 00:00:00.000000

bu-ejow5p.10 Component [4]. Extends ``public.qa_handoffs`` with nullable closure-tracking
columns used by QA patrol loop closure (git trailer scan, deployment ancestry, recovery
verdict, and revert/blocked-closure diagnostics):

* ``fix_commit_sha`` (40-hex commit SHA recorded on ``merged_seen``; cleared on revert)
* ``merged_seen_at`` (timestamp when the trailer commit was observed on ``main``)
* ``deployment_id`` (FK to ``public.deployments(id) ON DELETE SET NULL`` recorded on ``deployed``)
* ``deployed_sha`` (deployment ``git_sha`` that proved ancestry of ``fix_commit_sha``)
* ``deployed_at`` (timestamp when the fix deployment became active)
* ``verified_at`` (timestamp when a complete patrol with an observed opportunity verified recovery)
* ``closure_cause`` (bounded diagnostic code when a transition is held or reverted, e.g.
  ``deploy_sha_unknown``, ``clone_refresh_failed``, ``reverted``, ``no_opportunity``,
  ``incomplete_coverage``, ``recurred_after_deploy``)

The core chain runs once per butler schema over this shared ``public`` table, so every
statement is idempotent under a transaction advisory lock and only the last schema leaving
``core_398`` tears down the columns (core_246 pattern). Existing RLS policies and ACLs on
``public.qa_handoffs`` remain untouched.
"""

from __future__ import annotations

from alembic import op

revision = "core_398"
down_revision = "core_397"
branch_labels = None
depends_on = None

_TABLE = "public.qa_handoffs"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_398:qa_handoff_closure', 0))"

_ADD_COLUMNS = f"""
ALTER TABLE {_TABLE}
    ADD COLUMN IF NOT EXISTS fix_commit_sha TEXT,
    ADD COLUMN IF NOT EXISTS merged_seen_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS deployment_id UUID
        REFERENCES public.deployments(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS deployed_sha TEXT,
    ADD COLUMN IF NOT EXISTS deployed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS closure_cause TEXT
"""

_ENSURE_FIX_SHA_CHECK = f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint
        WHERE conrelid = '{_TABLE}'::regclass
          AND conname = 'ck_qa_handoffs_fix_commit_sha'
    ) THEN
        ALTER TABLE {_TABLE}
            ADD CONSTRAINT ck_qa_handoffs_fix_commit_sha CHECK (
                fix_commit_sha IS NULL OR fix_commit_sha ~ '^[0-9a-f]{{40}}$'
            );
    END IF;
END $$
"""

_CREATE_INDEX = f"""
CREATE INDEX IF NOT EXISTS idx_qa_handoffs_fix_commit_sha
    ON {_TABLE} (fix_commit_sha)
    WHERE fix_commit_sha IS NOT NULL
"""


def _installation_count() -> int:
    """Count schema-local core chains still at core_398 or later (core_246 pattern)."""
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
                    THEN substring(version_num FROM 6)::integer >= 398
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_ADD_COLUMNS)
    op.execute(_ENSURE_FIX_SHA_CHECK)
    op.execute(_CREATE_INDEX)


def downgrade() -> None:
    op.execute(_LOCK)
    if _installation_count() > 1:
        return
    op.execute("DROP INDEX IF EXISTS public.idx_qa_handoffs_fix_commit_sha")
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT IF EXISTS ck_qa_handoffs_fix_commit_sha")
    op.execute(
        f"""
        ALTER TABLE {_TABLE}
            DROP COLUMN IF EXISTS closure_cause,
            DROP COLUMN IF EXISTS verified_at,
            DROP COLUMN IF EXISTS deployed_at,
            DROP COLUMN IF EXISTS deployed_sha,
            DROP COLUMN IF EXISTS deployment_id,
            DROP COLUMN IF EXISTS merged_seen_at,
            DROP COLUMN IF EXISTS fix_commit_sha
        """
    )
