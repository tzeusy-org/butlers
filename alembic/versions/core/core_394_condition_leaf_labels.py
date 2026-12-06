"""Condition instances keep the label each latched data leaf was held with.

Revision ID: core_394
Revises: core_393
Create Date: 2026-12-06 00:00:00.000000

bu-dhloi1.305 PR5c, gate T. A condition leaf latches true and stays true, but a fire joined only
the labels of the events of its own batch. A leaf latched by a tainted event and later re-held by a
clean one therefore fired clean. ``condition_instances.leaf_labels`` persists, per leaf path, the
join of the labels of the events that latched it (``{path: {v, i, d, c}}``); a fire joins it, so
taint sticks. It only ever widens, and an instance that predates this revision has none, which the
evaluator reads as missing provenance (the unknown label), never as clean.

The column is guarded to widen only: ``condition_leaf_labels_guard`` keeps every recorded path
with the same version and requires each recorded label's instruction, data and category sets to be
supersets of the old ones, as core_324 makes the instance label immutable. Otherwise the column is
the only change. ``condition_instance_guard`` (core_323) already allows ``leaves`` to
move, and the label guard (core_324) covers only the label columns, so this one is updatable.
The core chain runs once per butler schema over this shared table, so the add is idempotent, and
only the last schema to leave core_394 drops it, and only while no instance holds provenance.
"""

from __future__ import annotations

from alembic import op

revision = "core_394"
down_revision = "core_393"
branch_labels = None
depends_on = None

_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_394:leaf-labels', 0))"
_ROLLBACK_REFUSAL = (
    "core_394 cannot drop leaf labels while an instance holds them; keep core_394 installed."
)


def _installation_count() -> int:
    """Count schema-local core chains that still depend on the leaf label column."""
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
                    THEN substring(version_num FROM 6)::integer >= 394
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


_GUARD = """
CREATE OR REPLACE FUNCTION public.condition_leaf_labels_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $guard$
DECLARE
    path TEXT;
    old_label JSONB;
    new_label JSONB;
BEGIN
    FOR path, old_label IN SELECT key, value FROM jsonb_each(OLD.leaf_labels) LOOP
        new_label := NEW.leaf_labels -> path;
        IF new_label IS NULL
           OR (new_label -> 'v') IS DISTINCT FROM (old_label -> 'v')
           OR NOT ((new_label -> 'i') @> (old_label -> 'i'))
           OR NOT ((new_label -> 'd') @> (old_label -> 'd'))
           OR NOT ((new_label -> 'c') @> (old_label -> 'c')) THEN
            RAISE EXCEPTION 'condition leaf labels only widen' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END
$guard$
"""


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(
        """
        ALTER TABLE public.condition_instances
            ADD COLUMN IF NOT EXISTS leaf_labels JSONB NOT NULL DEFAULT '{}'::jsonb
        """
    )
    op.execute(
        "ALTER TABLE public.condition_instances "
        "DROP CONSTRAINT IF EXISTS condition_instances_leaf_labels_check"
    )
    op.execute(
        "ALTER TABLE public.condition_instances "
        "ADD CONSTRAINT condition_instances_leaf_labels_check "
        "CHECK (jsonb_typeof(leaf_labels) = 'object')"
    )
    op.execute(_GUARD)
    op.execute("DROP TRIGGER IF EXISTS condition_leaf_labels_guard ON public.condition_instances")
    op.execute(
        "CREATE TRIGGER condition_leaf_labels_guard BEFORE UPDATE ON public.condition_instances "
        "FOR EACH ROW EXECUTE FUNCTION public.condition_leaf_labels_guard()"
    )


def downgrade() -> None:
    op.execute(_LOCK)
    if _installation_count() > 1:
        return
    op.execute(
        f"""
        DO $$
        BEGIN
            IF to_regclass('public.condition_instances') IS NOT NULL
               AND EXISTS (SELECT 1 FROM public.condition_instances
                           WHERE leaf_labels <> '{{}}'::jsonb) THEN
                RAISE EXCEPTION '{_ROLLBACK_REFUSAL}';
            END IF;
        END
        $$
        """
    )
    op.execute("DROP TRIGGER IF EXISTS condition_leaf_labels_guard ON public.condition_instances")
    op.execute("DROP FUNCTION IF EXISTS public.condition_leaf_labels_guard()")
    op.execute("ALTER TABLE public.condition_instances DROP COLUMN IF EXISTS leaf_labels")
