"""qa_handoffs: durable QA-to-fleet handoff outbox, finding linkage, and journal steps (bu-ejow5p.10).

Revision ID: core_396
Revises: core_395
Create Date: 2026-12-08 00:00:00.000000

Creates ``public.qa_handoffs`` as the QA-owned, structure-only handoff outbox with:

* A unique partial index on ``incident_key`` across open states
  (``pending``, ``offered``, ``merged_seen``, ``deployed``) so concurrent patrols racing on
  the same incident coalesce into one open row.
* Least-privilege ACLs (``SELECT, INSERT, UPDATE`` for ``butler_qa_rw`` only; nothing for
  ``PUBLIC`` or any other runtime role) paired with ``FORCE ROW LEVEL SECURITY`` policies so
  unrelated runtime roles remain fenced even if ``scripts/init-db.sql`` replays blanket DML.
* A nullable ``handoff_id`` foreign key on ``public.qa_findings``.
* Widened ``public.qa_investigation_events.step`` CHECK constraint accepting ``'handed_off'``
  and ``'cap_deferred'``.

The core chain runs once per butler schema over these shared ``public`` objects, so every
statement is idempotent under a transaction advisory lock and only the last schema leaving
``core_396`` tears them down (core_246 pattern).
"""

from __future__ import annotations

from alembic import op

revision = "core_396"
down_revision = "core_395"
branch_labels = None
depends_on = None

_TABLE = "public.qa_handoffs"
_QA_ROLE = "butler_qa_rw"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_396:qa_handoffs', 0))"

_CREATE_TABLE = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    id                 UUID PRIMARY KEY DEFAULT public.uuid_generate_v7(),
    incident_key       TEXT NOT NULL
                       CHECK (incident_key ~ '^[0-9a-f]{{64}}$'),
    source_butler      TEXT NOT NULL
                       CHECK (btrim(source_butler) <> ''),
    exception_type     TEXT NOT NULL
                       CHECK (btrim(exception_type) <> ''),
    call_site          TEXT NOT NULL
                       CHECK (btrim(call_site) <> ''),
    fingerprints       TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
    source_types       TEXT[] NOT NULL DEFAULT ARRAY[]::text[],
    severity_min       INTEGER NOT NULL
                       CHECK (severity_min BETWEEN 0 AND 4),
    occurrence_total   INTEGER NOT NULL DEFAULT 0
                       CHECK (occurrence_total >= 0),
    patrols_seen       INTEGER NOT NULL DEFAULT 1
                       CHECK (patrols_seen >= 1),
    first_seen         TIMESTAMPTZ NOT NULL,
    last_seen          TIMESTAMPTZ NOT NULL,
    state              TEXT NOT NULL DEFAULT 'pending'
                       CHECK (
                           state IN (
                               'pending',
                               'offered',
                               'merged_seen',
                               'deployed',
                               'verified',
                               'regressed',
                               'dismissed',
                               'expired'
                           )
                       ),
    generation         INTEGER NOT NULL DEFAULT 1
                       CHECK (generation >= 1),
    regression_of      UUID
                       REFERENCES {_TABLE}(id)
                       ON DELETE SET NULL,
    dossier_case_id    UUID,
    healing_attempt_id UUID
                       REFERENCES public.healing_attempts(id)
                       ON DELETE SET NULL,
    dismissed_until    TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

_INDEXES = (
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_handoffs_open_incident_key
        ON {_TABLE} (incident_key)
        WHERE state IN ('pending', 'offered', 'merged_seen', 'deployed')
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_handoffs_state_updated
        ON {_TABLE} (state, updated_at DESC, id DESC)
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_handoffs_butler_state
        ON {_TABLE} (source_butler, state)
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_handoffs_created_at
        ON {_TABLE} (created_at DESC, id DESC)
    """,
)

_FINDINGS_ADD_COLUMN = f"""
ALTER TABLE IF EXISTS public.qa_findings
    ADD COLUMN IF NOT EXISTS handoff_id UUID
    REFERENCES {_TABLE}(id)
    ON DELETE SET NULL
"""

_FINDINGS_INDEX = """
CREATE INDEX IF NOT EXISTS idx_qa_findings_handoff_id
    ON public.qa_findings (handoff_id)
    WHERE handoff_id IS NOT NULL
"""

_WIDEN_JOURNAL_STEPS = """
DO $$
DECLARE
    _con name;
BEGIN
    IF to_regclass('public.qa_investigation_events') IS NOT NULL THEN
        FOR _con IN
            SELECT c.conname
            FROM pg_catalog.pg_constraint c
            JOIN pg_catalog.pg_attribute a
              ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'public.qa_investigation_events'::regclass
              AND c.contype = 'c'
              AND a.attname = 'step'
        LOOP
            EXECUTE format(
                'ALTER TABLE public.qa_investigation_events DROP CONSTRAINT %I',
                _con
            );
        END LOOP;
        ALTER TABLE public.qa_investigation_events
            ADD CONSTRAINT ck_qa_investigation_events_step CHECK (
                step IN (
                    'flagged',
                    'sampled',
                    'cross-checked',
                    'considered',
                    'concluded',
                    'drafted',
                    'wait',
                    'merged',
                    'tick',
                    'escalated',
                    'handed_off',
                    'cap_deferred'
                )
            );
    END IF;
END $$
"""

_RESTORE_JOURNAL_STEPS = """
DO $$
DECLARE
    _con name;
BEGIN
    IF to_regclass('public.qa_investigation_events') IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
           FROM public.qa_investigation_events
           WHERE step IN ('handed_off', 'cap_deferred')
       )
    THEN
        FOR _con IN
            SELECT c.conname
            FROM pg_catalog.pg_constraint c
            JOIN pg_catalog.pg_attribute a
              ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'public.qa_investigation_events'::regclass
              AND c.contype = 'c'
              AND a.attname = 'step'
        LOOP
            EXECUTE format(
                'ALTER TABLE public.qa_investigation_events DROP CONSTRAINT %I',
                _con
            );
        END LOOP;
        ALTER TABLE public.qa_investigation_events
            ADD CONSTRAINT qa_investigation_events_step_check CHECK (
                step IN (
                    'flagged',
                    'sampled',
                    'cross-checked',
                    'considered',
                    'concluded',
                    'drafted',
                    'wait',
                    'merged',
                    'tick',
                    'escalated'
                )
            );
    END IF;
END $$
"""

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
        GRANT SELECT, INSERT, UPDATE ON TABLE {_TABLE} TO {_QA_ROLE};
    END IF;
END $$
"""

_RLS_POLICIES = (
    (
        "qa_handoffs_owner_all",
        f"""
        CREATE POLICY qa_handoffs_owner_all ON {_TABLE}
            FOR ALL
            USING (
                current_user = (
                    SELECT pg_catalog.pg_get_userbyid(c.relowner)
                    FROM pg_catalog.pg_class c
                    WHERE c.oid = '{_TABLE}'::regclass
                )
            )
            WITH CHECK (
                current_user = (
                    SELECT pg_catalog.pg_get_userbyid(c.relowner)
                    FROM pg_catalog.pg_class c
                    WHERE c.oid = '{_TABLE}'::regclass
                )
            )
        """,
    ),
    (
        "qa_handoffs_qa_select",
        f"""
        CREATE POLICY qa_handoffs_qa_select ON {_TABLE}
            FOR SELECT
            USING (current_user = '{_QA_ROLE}')
        """,
    ),
    (
        "qa_handoffs_qa_insert",
        f"""
        CREATE POLICY qa_handoffs_qa_insert ON {_TABLE}
            FOR INSERT
            WITH CHECK (current_user = '{_QA_ROLE}')
        """,
    ),
    (
        "qa_handoffs_qa_update",
        f"""
        CREATE POLICY qa_handoffs_qa_update ON {_TABLE}
            FOR UPDATE
            USING (current_user = '{_QA_ROLE}')
            WITH CHECK (current_user = '{_QA_ROLE}')
        """,
    ),
)


def _installation_count() -> int:
    """Count schema-local core chains still at core_396 or later (core_246 pattern)."""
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
                    THEN substring(version_num FROM 6)::integer >= 396
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_CREATE_TABLE)
    for index_sql in _INDEXES:
        op.execute(index_sql)
    op.execute(_FINDINGS_ADD_COLUMN)
    op.execute(_FINDINGS_INDEX)
    op.execute(_WIDEN_JOURNAL_STEPS)
    op.execute(_CONVERGE_ACL)
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    for policy_name, policy_sql in _RLS_POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {_TABLE}")
        op.execute(policy_sql)


def downgrade() -> None:
    op.execute(_LOCK)
    # One shared table serves every schema still at core_396; only the last one tears it down.
    if _installation_count() > 1:
        return
    op.execute("DROP INDEX IF EXISTS public.idx_qa_findings_handoff_id")
    op.execute("ALTER TABLE IF EXISTS public.qa_findings DROP COLUMN IF EXISTS handoff_id")
    op.execute(_RESTORE_JOURNAL_STEPS)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
