"""Goal-ledger invariants survive runtime-created triggers and the blanket re-grant (bu-m1u7zy.21).

Revision ID: sw_090
Revises: sw_089

Every sw_047+ ledger table is guarded by triggers and non-FORCE RLS, but ``core_001`` (run
again for every butler schema) and ``scripts/init-db.sql`` replays grant the Switchboard
runtime role ``SELECT, INSERT, UPDATE, DELETE, TRIGGER, REFERENCES`` on every table in its
schema. TRIGGER lets that role attach its own trigger to a ledger table. A BEFORE ROW trigger
that sorts after a guard can rewrite ``NEW`` once the guard has passed it, or return NULL to
drop a row another trigger derived; and its function runs as whoever writes the row, so a
trigger on a table the owner writes runs owner code. This revision closes both, two ways:

* ``switchboard.ledger_grant_model`` is the explicit per-table grant model, one row per ledger
  table: its runtime table privileges and column-level UPDATE columns. It lives in the
  database, so a later migration that adds a ledger table inserts its row there and calls
  ``switchboard.apply_ledger_grants()``. That function, for each row, revokes everything from
  the runtime role and grants back exactly the declared privileges, never TRIGGER, REFERENCES
  or TRUNCATE; it revokes those three from every other runtime role and PUBLIC; and it
  refuses (42501) while any runtime role is a superuser, bypasses
  RLS or can assume a ledger table's owner. It runs here, and ``core_001`` and
  ``init-db.sql`` call it again after their blanket grants, in the same transaction. Called by
  anyone but the owner (or a superuser), it changes nothing. The owner's default privileges
  still give a new switchboard table TRIGGER for the runtime (init-db sets them and the
  bootstrap prerequisite check requires them), so the model row is what takes it back.
* Every row-level BEFORE INSERT/UPDATE guard on a ledger table also runs as an AFTER ROW
  constraint trigger on the final row, the sw_057 label pattern, so a guard holds even if a
  stale replay or a manual grant hands TRIGGER back. Pure derivations (defaults and label
  joins) are already re-checked by their own AFTER triggers or CHECKs.

The downgrade drops the AFTER twins, the function and the model table and leaves the narrowed
grants in place:
widening a privilege back is not a rollback anyone needs.
"""

from alembic import op

revision = "sw_090"
down_revision = "sw_089"
branch_labels = None
depends_on = None

_RUNTIME = "butler_switchboard_rw"

# Table -> (table privileges, columns the runtime may UPDATE when UPDATE is column-level).
# The declared intent of each creating migration, seeded into switchboard.ledger_grant_model;
# nothing here grants TRIGGER, REFERENCES or TRUNCATE. This dict is frozen history: a later
# ledger table joins the model by inserting its row into that table, not by editing this.
LEDGER_GRANTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # sw_047
    "goals": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    "invocations": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    "effects": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    "budgets": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    "admission_decisions": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    "goal_inbox": (("SELECT", "INSERT", "UPDATE", "DELETE"), ()),
    # sw_050, sw_056
    "admission_attempt_bindings": (("SELECT", "INSERT"), ()),
    "broker_refusals": (("SELECT", "INSERT"), ()),
    # sw_058
    "goal_handles": (("SELECT", "INSERT"), ()),
    "extraction_cache": (("SELECT", "INSERT"), ()),
    "goal_child_results": (("SELECT", "INSERT"), ("result", "returned_at")),
    "source_containments": (("SELECT", "INSERT"), ()),
    # sw_059
    "owner_policy_state": (("SELECT", "UPDATE"), ()),
    "owner_policy_terms": (("SELECT",), ()),
    "owner_policy_receipts": ((), ()),
    "owner_policy_holds": (("SELECT", "INSERT"), ()),
    # sw_062
    "goal_outcomes": (("SELECT", "INSERT", "UPDATE"), ()),
    # sw_063
    "owner_threads": (("SELECT", "INSERT"), ()),
    "goal_epochs": (("SELECT", "INSERT", "UPDATE"), ()),
    "goal_plans": (("SELECT", "INSERT"), ()),
    "wait_envelopes": (("SELECT", "INSERT", "UPDATE"), ()),
    "wait_generations": (("SELECT", "INSERT"), ()),
    "wake_intents": (("SELECT", "INSERT", "UPDATE"), ()),
    # sw_068, sw_070
    "pending_asks": (("SELECT", "INSERT", "UPDATE"), ()),
    "goal_inbox_releases": (("SELECT",), ()),
    # sw_072, sw_073, sw_075
    "decision_sets": (("SELECT", "INSERT"), ()),
    "decision_set_items": (("SELECT", "INSERT"), ()),
    "decision_set_versions": (("SELECT", "INSERT", "UPDATE"), ()),
    "owner_decisions": (("SELECT", "INSERT"), ()),
    "owner_decision_items": (("SELECT", "INSERT"), ()),
    "goal_outcome_evidence": (("SELECT", "INSERT"), ()),
    # sw_076, sw_077: no runtime privilege until activation
    "owner_mode_overlay": ((), ()),
    "owner_mode_entries": ((), ()),
    # sw_080
    "break_through_hits": (("SELECT", "INSERT"), ("claimed_at", "published_at")),
    # sw_084, sw_087
    "budget_pools": (("SELECT", "INSERT", "UPDATE"), ()),
    "pool_reservations": (("SELECT", "INSERT", "UPDATE"), ()),
    "goal_region_reads": (("SELECT", "INSERT"), ()),
    # sw_088
    "effect_attendees": (("SELECT", "INSERT"), ()),
    "effect_echoes": (
        ("SELECT", "INSERT"),
        ("response", "revision", "event_ends_at", "changed_at"),
    ),
}

# (table, guard function, events): every row-level BEFORE INSERT/UPDATE guard that had no
# AFTER ROW re-check. Re-running the same function on the final row is sound because each one
# only reads OLD/NEW and raises; none returns NULL to skip or assigns NEW.
AFTER_TWINS: tuple[tuple[str, str, str], ...] = (
    ("admission_attempt_bindings", "guard_admission_attempt_binding", "UPDATE"),
    ("admission_decisions", "goal_ledger_immutable", "UPDATE"),
    ("invocations", "goal_runner_invocation_immutable", "UPDATE"),
    ("goal_outcomes", "goal_outcome_resolve_once", "UPDATE"),
    *(
        (table, "goal_waiting_immutable", "UPDATE")
        for table in (
            "owner_threads",
            "goal_epochs",
            "goal_plans",
            "wait_envelopes",
            "wait_generations",
            "wake_intents",
        )
    ),
    ("goal_plans", "goal_plan_requirements", "INSERT"),
    *(
        (table, "decision_set_immutable", "UPDATE")
        for table in ("decision_sets", "decision_set_items", "decision_set_versions")
    ),
    ("decision_set_versions", "decision_set_born_open", "INSERT"),
    ("owner_mode_overlay", "owner_mode_overlay_guard", "INSERT OR UPDATE"),
    ("owner_mode_entries", "owner_mode_entries_guard", "INSERT OR UPDATE"),
    ("break_through_hits", "break_through_hits_lease_only", "UPDATE"),
    ("effect_echoes", "effect_echoes_keyed", "UPDATE"),
)


def _twin_name(function: str) -> str:
    return f"{function}_settled"


_MODEL = "switchboard.ledger_grant_model"

_MODEL_TABLE = f"""
    CREATE TABLE IF NOT EXISTS {_MODEL} (
        relation TEXT PRIMARY KEY,
        privileges TEXT[] NOT NULL
            CHECK (privileges <@ ARRAY['SELECT','INSERT','UPDATE','DELETE']::text[]),
        update_columns TEXT[] NOT NULL DEFAULT '{{}}',
        -- Column-level UPDATE only where the table-level grant has no UPDATE.
        CHECK (cardinality(update_columns) = 0 OR NOT ('UPDATE' = ANY(privileges)))
    );
    -- No policy: RLS refuses every runtime role every row, whatever a re-grant hands it.
    ALTER TABLE {_MODEL} ENABLE ROW LEVEL SECURITY;
    REVOKE ALL ON {_MODEL} FROM PUBLIC, {_RUNTIME};
"""


def _model_rows() -> str:
    def array(values: tuple[str, ...]) -> str:
        return "ARRAY[" + ",".join(f"'{v}'" for v in values) + "]::text[]"

    rows = [
        f"('{table}', {array(privileges)}, {array(columns)})"
        for table, (privileges, columns) in {
            **LEDGER_GRANTS,
            "ledger_grant_model": ((), ()),
        }.items()
    ]
    return (
        f"INSERT INTO {_MODEL} (relation, privileges, update_columns) VALUES\n    "
        + ",\n    ".join(rows)
        + "\nON CONFLICT (relation) DO NOTHING"
    )


_APPLY = f"""
    CREATE OR REPLACE FUNCTION switchboard.apply_ledger_grants()
    RETURNS void LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
    DECLARE
        owner_oid oid;
        runtime_roles text[];
        missing text;
        model record;
        other text;
    BEGIN
        SELECT c.relowner INTO owner_oid FROM pg_class c
         WHERE c.oid = to_regclass('{_MODEL}');
        -- Only the ledger owner (or a superuser, who acts as it) may change these grants;
        -- anyone else, the runtime role included, changes nothing.
        IF owner_oid IS NULL OR NOT pg_has_role(current_user, owner_oid, 'USAGE') THEN
            RETURN;
        END IF;
        SELECT string_agg(relation, ', ') INTO missing FROM {_MODEL}
         WHERE to_regclass('switchboard.' || quote_ident(relation)) IS NULL;
        IF missing IS NOT NULL THEN
            RAISE EXCEPTION 'Ledger grant model names missing tables: %', missing;
        END IF;
        SELECT array_agg(rolname ORDER BY rolname) INTO runtime_roles FROM pg_roles
         WHERE rolname ~ '^butler_[a-z0-9_]+_rw$' OR rolname = 'connector_writer';
        -- Grants mean nothing if a runtime role can step past RLS or into the owner.
        IF EXISTS (
            SELECT 1 FROM pg_roles r, {_MODEL} m
             WHERE r.rolname = ANY(runtime_roles)
               AND (r.rolsuper OR r.rolbypassrls OR pg_has_role(r.oid,
                    (SELECT relowner FROM pg_class
                      WHERE oid = to_regclass('switchboard.' || quote_ident(m.relation))),
                    'MEMBER'))) THEN
            RAISE EXCEPTION 'A runtime role may not bypass RLS or assume a ledger owner'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        FOR model IN SELECT * FROM {_MODEL} ORDER BY relation LOOP
            EXECUTE format('REVOKE ALL ON switchboard.%I FROM {_RUNTIME}', model.relation);
            EXECUTE format('REVOKE TRIGGER, REFERENCES, TRUNCATE ON switchboard.%I FROM PUBLIC',
                           model.relation);
            FOREACH other IN ARRAY coalesce(runtime_roles, ARRAY[]::text[]) LOOP
                EXECUTE format(
                    'REVOKE TRIGGER, REFERENCES, TRUNCATE ON switchboard.%I FROM %I',
                    model.relation, other);
            END LOOP;
            IF cardinality(model.privileges) > 0 THEN
                EXECUTE format('GRANT %s ON switchboard.%I TO {_RUNTIME}',
                               array_to_string(model.privileges, ', '), model.relation);
            END IF;
            IF cardinality(model.update_columns) > 0 THEN
                EXECUTE format('GRANT UPDATE (%s) ON switchboard.%I TO {_RUNTIME}',
                               (SELECT string_agg(quote_ident(c), ', ')
                                  FROM unnest(model.update_columns) c),
                               model.relation);
            END IF;
        END LOOP;
    END $fn$;
    REVOKE ALL ON FUNCTION switchboard.apply_ledger_grants() FROM PUBLIC;
"""


def _twins_sql() -> str:
    statements = []
    for table, function, events in AFTER_TWINS:
        name = _twin_name(function)
        statements.append(f"DROP TRIGGER IF EXISTS {name} ON switchboard.{table}")
        statements.append(
            f"CREATE CONSTRAINT TRIGGER {name} AFTER {events} ON switchboard.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION switchboard.{function}()"
        )
    return ";\n".join(statements)


def upgrade() -> None:
    op.execute(_MODEL_TABLE)
    op.execute(_model_rows())
    op.execute(_APPLY)
    op.execute("SELECT switchboard.apply_ledger_grants()")
    op.execute(_twins_sql())


def downgrade() -> None:
    for table, function, _ in AFTER_TWINS:
        op.execute(f"DROP TRIGGER IF EXISTS {_twin_name(function)} ON switchboard.{table}")
    op.execute("DROP FUNCTION IF EXISTS switchboard.apply_ledger_grants()")
    op.execute(f"DROP TABLE IF EXISTS {_MODEL}")
