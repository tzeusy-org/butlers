"""qa_autonomy_trust_ladder: durable per-failure-class rungs, suggestions, and immutable events.

Revision ID: core_399
Revises: core_398
Create Date: 2026-12-08 00:00:00.000000

bu-ejow5p.15 Components [1] and [2]. Creates the QA-owned per-failure-class trust ladder
tables under ``public``:

* ``public.qa_autonomy_classes``: one durable row per deterministic class key
  ``(source_type, exception_type, call_site_package)`` carrying ``current_rung`` (L0..L6),
  ``max_rung`` (DB-enforced ``<= 2`` for ``exception_type = 'unknown'``), monotonic
  ``version`` for compare-and-set promotion/demotion, per-class execution failure streak
  and breaker state, minted rule metadata, step-up receipt, evidence digest, and demotion
  audit fields.
* ``public.qa_autonomy_suggestions``: deterministic promotion suggestions bound to
  ``(class_key, target_version, evidence_digest)`` with a unique partial index on
  ``step_up_nonce_hash`` for D13 step-up replay idempotence.
* ``public.qa_autonomy_events``: append-only immutable event ledger and post-merge watch
  records (linked to ``public.healing_attempts`` and ``public.deployments``) with a unique
  idempotency key so track-record projection recomputation is idempotent.

All three tables use least-privilege ACLs (``butler_qa_rw`` only; ``REVOKE ALL FROM PUBLIC``
and all non-QA runtime roles) paired with ``ENABLE ROW LEVEL SECURITY`` +
``NO FORCE ROW LEVEL SECURITY`` so unrelated runtime roles remain fenced while the table
owner (including ``pg_dump`` and dashboard API) reads cleanly.

The core chain runs once per butler schema over shared ``public`` tables, so every statement
is idempotent under a transaction advisory lock and only the last schema leaving ``core_399``
tears them down (core_246 pattern).
"""

from __future__ import annotations

from alembic import op

revision = "core_399"
down_revision = "core_398"
branch_labels = None
depends_on = None

_CLASSES = "public.qa_autonomy_classes"
_SUGGESTIONS = "public.qa_autonomy_suggestions"
_EVENTS = "public.qa_autonomy_events"
_QA_ROLE = "butler_qa_rw"
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_399:qa_autonomy_ladder', 0))"

_CREATE_CLASSES = f"""
CREATE TABLE IF NOT EXISTS {_CLASSES} (
    class_key                TEXT PRIMARY KEY
                             CHECK (btrim(class_key) <> ''),
    source_type              TEXT NOT NULL
                             CHECK (btrim(source_type) <> ''),
    exception_type           TEXT NOT NULL
                             CHECK (btrim(exception_type) <> ''),
    call_site_package        TEXT NOT NULL
                             CHECK (btrim(call_site_package) <> ''),
    current_rung             SMALLINT NOT NULL DEFAULT 1
                             CHECK (current_rung BETWEEN 0 AND 6),
    max_rung                 SMALLINT NOT NULL DEFAULT 6
                             CHECK (
                                 max_rung BETWEEN 0 AND 6
                                 AND (exception_type <> 'unknown' OR max_rung <= 2)
                             ),
    version                  BIGINT NOT NULL DEFAULT 1
                             CHECK (version >= 1),
    execution_failure_streak INTEGER NOT NULL DEFAULT 0
                             CHECK (execution_failure_streak >= 0),
    breaker_open             BOOLEAN NOT NULL DEFAULT FALSE,
    breaker_opened_at        TIMESTAMPTZ,
    breaker_cause            TEXT,
    minted_rule_id           UUID,
    minted_rule_version      BIGINT,
    step_up_receipt          JSONB,
    evidence_digest          TEXT,
    last_demoted_at          TIMESTAMPTZ,
    last_demotion_cause      TEXT,
    last_revert_sha          TEXT
                             CHECK (
                                 last_revert_sha IS NULL
                                 OR last_revert_sha ~ '^[0-9a-f]{{40}}$'
                             ),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_qa_autonomy_classes_rung_le_max CHECK (current_rung <= max_rung)
)
"""

_CREATE_SUGGESTIONS = f"""
CREATE TABLE IF NOT EXISTS {_SUGGESTIONS} (
    id                  UUID PRIMARY KEY DEFAULT public.uuid_generate_v7(),
    class_key           TEXT NOT NULL
                        REFERENCES {_CLASSES}(class_key)
                        ON DELETE CASCADE,
    from_rung           SMALLINT NOT NULL
                        CHECK (from_rung BETWEEN 0 AND 5),
    to_rung             SMALLINT NOT NULL
                        CHECK (to_rung BETWEEN 1 AND 6 AND to_rung > from_rung),
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'confirmed', 'superseded', 'expired')),
    target_version      BIGINT NOT NULL
                        CHECK (target_version >= 1),
    evidence_digest     TEXT NOT NULL
                        CHECK (btrim(evidence_digest) <> ''),
    step_up_nonce_hash  TEXT,
    decision_outcome    JSONB,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at         TIMESTAMPTZ
)
"""

_CREATE_EVENTS = f"""
CREATE TABLE IF NOT EXISTS {_EVENTS} (
    id               UUID PRIMARY KEY DEFAULT public.uuid_generate_v7(),
    class_key        TEXT NOT NULL
                     REFERENCES {_CLASSES}(class_key)
                     ON DELETE CASCADE,
    event_type       TEXT NOT NULL
                     CHECK (
                         event_type IN (
                             'proposal_adopted',
                             'pr_merged',
                             'red_green_passed',
                             'red_green_failed',
                             'recovery_verified',
                             'owner_rejected',
                             'commit_reverted',
                             'regression_detected',
                             'rollback_recommended',
                             'execution_failure',
                             'capability_gap',
                             'promoted',
                             'demoted',
                             'restore_reset',
                             'legacy_unverified'
                         )
                     ),
    idempotency_key  TEXT NOT NULL
                     CHECK (btrim(idempotency_key) <> ''),
    attempt_id       UUID
                     REFERENCES public.healing_attempts(id)
                     ON DELETE SET NULL,
    pr_number        INTEGER,
    squash_sha       TEXT
                     CHECK (squash_sha IS NULL OR squash_sha ~ '^[0-9a-f]{{40}}$'),
    deployment_id    UUID
                     REFERENCES public.deployments(id)
                     ON DELETE SET NULL,
    revert_sha       TEXT
                     CHECK (revert_sha IS NULL OR revert_sha ~ '^[0-9a-f]{{40}}$'),
    blast_radius     TEXT
                     CHECK (
                         blast_radius IS NULL
                         OR blast_radius IN ('low', 'medium', 'high', 'hard_stop')
                     ),
    metadata         JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    occurred_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

_INDEXES = (
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_autonomy_classes_demoted_at
        ON {_CLASSES} (last_demoted_at DESC)
        WHERE last_demoted_at IS NOT NULL
    """,
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_autonomy_suggestions_nonce_hash
        ON {_SUGGESTIONS} (step_up_nonce_hash)
        WHERE step_up_nonce_hash IS NOT NULL
    """,
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_autonomy_suggestions_pending_class
        ON {_SUGGESTIONS} (class_key, to_rung)
        WHERE status = 'pending'
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_autonomy_suggestions_class_status
        ON {_SUGGESTIONS} (class_key, status, created_at DESC)
    """,
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_autonomy_events_idempotency
        ON {_EVENTS} (class_key, event_type, idempotency_key)
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_autonomy_events_class_occurred
        ON {_EVENTS} (class_key, occurred_at DESC, id DESC)
    """,
    f"""
    CREATE INDEX IF NOT EXISTS idx_qa_autonomy_events_squash_sha
        ON {_EVENTS} (squash_sha)
        WHERE squash_sha IS NOT NULL
    """,
)


def _align_owner_sql(table: str) -> str:
    return f"""
    DO $$
    DECLARE db_owner TEXT;
    BEGIN
        SELECT r.rolname INTO db_owner FROM pg_database AS d
            JOIN pg_roles AS r ON r.oid = d.datdba WHERE d.datname = current_database();
        IF db_owner IS NOT NULL AND db_owner <> current_user
           AND pg_has_role(current_user, db_owner, 'MEMBER') THEN
            EXECUTE format('ALTER TABLE {table} OWNER TO %I', db_owner);
        END IF;
    END $$
    """


def _converge_acl_sql(table: str, qa_privileges: str) -> str:
    return f"""
    DO $$
    DECLARE
        _rel regclass := '{table}'::regclass;
        _grantee name;
    BEGIN
        REVOKE ALL PRIVILEGES ON TABLE {table} FROM PUBLIC;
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
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE {table} FROM %I', _grantee);
        END LOOP;
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_QA_ROLE}') THEN
            REVOKE ALL PRIVILEGES ON TABLE {table} FROM {_QA_ROLE};
            GRANT {qa_privileges} ON TABLE {table} TO {_QA_ROLE};
        END IF;
    END $$
    """


def _apply_rls(table: str, short_name: str, *, allow_update: bool) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    policies = [
        (
            f"{short_name}_qa_select",
            f"CREATE POLICY {short_name}_qa_select ON {table} FOR SELECT "
            f"USING (current_user = '{_QA_ROLE}')",
        ),
        (
            f"{short_name}_qa_insert",
            f"CREATE POLICY {short_name}_qa_insert ON {table} FOR INSERT "
            f"WITH CHECK (current_user = '{_QA_ROLE}')",
        ),
    ]
    if allow_update:
        policies.append(
            (
                f"{short_name}_qa_update",
                f"CREATE POLICY {short_name}_qa_update ON {table} FOR UPDATE "
                f"USING (current_user = '{_QA_ROLE}') WITH CHECK (current_user = '{_QA_ROLE}')",
            )
        )
    for policy_name, policy_sql in policies:
        op.execute(f"DROP POLICY IF EXISTS {policy_name} ON {table}")
        op.execute(policy_sql)


def _installation_count() -> int:
    """Count schema-local core chains still at core_399 or later (core_246 pattern)."""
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
                    THEN substring(version_num FROM 6)::integer >= 399
                    ELSE false END
            )
            """
        ).scalar()
        count += int(bool(installed))
    return count


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_CREATE_CLASSES)
    op.execute(_CREATE_SUGGESTIONS)
    op.execute(_CREATE_EVENTS)
    for index_sql in _INDEXES:
        op.execute(index_sql)
    op.execute(_converge_acl_sql(_CLASSES, "SELECT, INSERT, UPDATE"))
    op.execute(_converge_acl_sql(_SUGGESTIONS, "SELECT, INSERT, UPDATE"))
    op.execute(_converge_acl_sql(_EVENTS, "SELECT, INSERT"))
    _apply_rls(_CLASSES, "qa_autonomy_classes", allow_update=True)
    _apply_rls(_SUGGESTIONS, "qa_autonomy_suggestions", allow_update=True)
    _apply_rls(_EVENTS, "qa_autonomy_events", allow_update=False)
    # Transfer ownership LAST (core_378 pattern) so a non-superuser maintenance role
    # retains table ownership while converging ACLs and enabling RLS policies above.
    for table in (_CLASSES, _SUGGESTIONS, _EVENTS):
        op.execute(_align_owner_sql(table))


def downgrade() -> None:
    op.execute(_LOCK)
    if _installation_count() > 1:
        return
    op.execute(f"DROP TABLE IF EXISTS {_EVENTS}")
    op.execute(f"DROP TABLE IF EXISTS {_SUGGESTIONS}")
    op.execute(f"DROP TABLE IF EXISTS {_CLASSES}")
