"""Bounded unauthenticated broker refusals and an owner-sanctioned retention path (bu-m1u7zy.20).

Revision ID: sw_092
Revises: sw_091

Anyone who can reach the goal endpoint can make the broker refuse an unauthenticated call, and
each refusal wrote one immutable ``switchboard.broker_refusals`` row, so the table grew with
the request rate and only a migration could clean it up.

* Dedupe in the store: a partial unique index keeps at most one unauthenticated refusal
  (``goal_id IS NULL``) per reason per UTC hour. The broker inserts those rows with
  ``ON CONFLICT DO NOTHING``, so a flood writes at most one row per reason per hour, whatever
  the caller, process count or restart; the per-call log line still records each refusal.
  Authenticated refusals are unchanged: one row per call, tied to the goal's lineage.
* Retention: ``switchboard.prune_broker_refusals(keep interval)`` deletes unauthenticated
  refusals older than ``keep`` (at least 30 days) and returns how many. Only the ledger owner
  (the migration login, or a superuser) can run it: the immutability trigger now admits a
  DELETE only from a member of the table owner inside that function's transaction-local
  sanction. UPDATE and TRUNCATE stay refused for everyone, and the runtime role still cannot
  UPDATE, DELETE or TRUNCATE, even with table DML re-granted. Authenticated refusals are never
  pruned: they are goal lineage, as durable as the goals.

The table is dark (nothing constructs a broker yet), so no existing duplicate can stop the
unique index. The downgrade drops the function and index and restores the sw_056 trigger.
"""

from alembic import op

revision = "sw_092"
down_revision = "sw_091"
branch_labels = None
depends_on = None

_MINIMUM_KEEP = "30 days"

_GUARD = """
    CREATE OR REPLACE FUNCTION switchboard.guard_broker_refusal()
    RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
    BEGIN
        -- prune_broker_refusals() is the one sanctioned DELETE: the table owner, inside the
        -- sanction that function sets for its own transaction.
        IF TG_OP = 'DELETE'
           AND current_setting('switchboard.refusal_retention', true) = 'sanctioned'
           AND pg_has_role(current_user,
                           (SELECT relowner FROM pg_class WHERE oid = TG_RELID), 'USAGE') THEN
            RETURN NULL;
        END IF;
        RAISE EXCEPTION 'Broker refusal records are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END $$;
"""

_GUARD_SW_056 = """
    CREATE OR REPLACE FUNCTION switchboard.guard_broker_refusal()
    RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
    BEGIN
        RAISE EXCEPTION 'Broker refusal records are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END $$;
"""

_PRUNE = f"""
    CREATE OR REPLACE FUNCTION switchboard.prune_broker_refusals(keep interval)
    RETURNS bigint LANGUAGE plpgsql SET search_path=pg_catalog AS $$
    DECLARE
        pruned bigint;
    BEGIN
        IF keep IS NULL OR keep < interval '{_MINIMUM_KEEP}' THEN
            RAISE EXCEPTION 'Refusal retention keeps at least {_MINIMUM_KEEP}'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF NOT pg_has_role(current_user, (SELECT relowner FROM pg_class
                WHERE oid = 'switchboard.broker_refusals'::regclass), 'USAGE') THEN
            RAISE EXCEPTION 'Only the ledger owner prunes broker refusals'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        PERFORM set_config('switchboard.refusal_retention', 'sanctioned', true);
        DELETE FROM switchboard.broker_refusals
         WHERE goal_id IS NULL AND created_at < clock_timestamp() - keep;
        GET DIAGNOSTICS pruned = ROW_COUNT;
        PERFORM set_config('switchboard.refusal_retention', '', true);
        RETURN pruned;
    END $$;
    REVOKE ALL ON FUNCTION switchboard.prune_broker_refusals(interval) FROM PUBLIC;
"""


def upgrade() -> None:
    op.execute("LOCK TABLE switchboard.broker_refusals IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_broker_refusals_unauthenticated
            ON switchboard.broker_refusals (reason, date_trunc('hour', created_at, 'UTC'))
            WHERE goal_id IS NULL
    """)
    op.execute(_GUARD)
    op.execute(_PRUNE)


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS switchboard.prune_broker_refusals(interval)")
    op.execute(_GUARD_SW_056)
    op.execute("DROP INDEX IF EXISTS switchboard.uq_broker_refusals_unauthenticated")
