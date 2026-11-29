"""core_391 -- calendar_time_asks: the "Asked for your time" ledger (bu-5ii4gj.8 S1).

Revision ID: core_391
Revises: core_390
Create Date: 2026-11-29 00:00:00.000000

Someone asks for the owner's time; the ledger records the ask, the (at most three) slots offered
for it and the private hold placed on each, so a slot is never promised twice and every hold is
released without owner action. Three tables, each in the butler schema being migrated, like
``calendar_event_proposals`` (core_136):

``calendar_time_asks``
    One row per ask: closed vocabularies for origin, channel, mode, state and content authority,
    a ``constraints`` object closed to ``part_of_day`` and ``avoid_weekdays``, a ``version`` for
    compare-and-set, the offer revision and its ``slot_set_digest``, and the hold expiry. The
    counterparty is an entity reference; nothing a counterparty wrote is stored in any column.
``calendar_time_ask_slots``
    ``(ask_id, offer_revision, slot_no 1..3)`` with the hold's provider identity and state.
``calendar_time_ask_events``
    Append-only transition receipts (a trigger refuses UPDATE and DELETE).

Every object is per schema, so no cross-schema state is shared: upgrade is idempotent
(``IF NOT EXISTS`` and guarded constraints) and downgrade drops only this schema's objects.
"""

from __future__ import annotations

from alembic import op

revision = "core_391"
down_revision = "core_390"
branch_labels = None
depends_on = None

_ASKS = "calendar_time_asks"
_SLOTS = "calendar_time_ask_slots"
_EVENTS = "calendar_time_ask_events"
_GUARD_FN = "calendar_time_ask_events_append_only"

# ``counterparty_entity_id`` carries no foreign key to ``public.entities``: the tables are created
# as the database owner (below), which need not hold REFERENCES on another role's entity table, and
# the ledger is history that outlives an entity. The writer resolves the entity before any row.
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_391:time_asks', 0))"
# Per-schema tables are owned by the database owner; a bootstrap role that is a member of it
# must create and drop them as that owner (same block as core_390).
_ASSUME_OWNER = """DO $$ DECLARE db_owner name; BEGIN
    SELECT pg_get_userbyid(datdba) INTO STRICT db_owner FROM pg_database
        WHERE datname = current_database();
    IF db_owner <> current_user AND pg_has_role(current_user, db_owner, 'MEMBER') THEN
        EXECUTE format('SET LOCAL ROLE %I', db_owner);
    END IF;
END $$"""

_STATES = (
    "draft",
    "offered",
    "picked",
    "countered",
    "booked",
    "booked_elsewhere",
    "declined",
    "expired",
    "withdrawn",
    "refused",
)


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.execute(_LOCK)
    op.execute(_ASSUME_OWNER)
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_ASKS} (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            origin text NOT NULL,
            origin_ingestion_event_id uuid,
            channel text NOT NULL,
            thread_ref_digest text,
            counterparty_entity_id uuid NOT NULL,
            counterparty_channel_ref uuid,
            duration_minutes integer NOT NULL,
            window_start timestamptz NOT NULL,
            window_end timestamptz NOT NULL,
            mode text NOT NULL DEFAULT 'unspecified',
            constraints jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            state text NOT NULL DEFAULT 'draft',
            offer_revision integer NOT NULL DEFAULT 0,
            slot_set_digest text,
            hold_expires_at timestamptz,
            picked_slot_no smallint,
            counter_start_at timestamptz,
            booked_event_ref text,
            content_authority text NOT NULL DEFAULT 'owner',
            goal_id uuid,
            version integer NOT NULL DEFAULT 1,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT chk_calendar_time_asks_origin
                CHECK (origin IN ('owner_dashboard', 'owner_chat', 'inbound_message')),
            CONSTRAINT chk_calendar_time_asks_channel
                CHECK (channel IN ('email', 'telegram', 'whatsapp', 'other')),
            CONSTRAINT chk_calendar_time_asks_duration
                CHECK (duration_minutes IN (15, 20, 30, 45, 60, 90, 120)),
            CONSTRAINT chk_calendar_time_asks_window
                CHECK (window_end > window_start
                       AND window_end - window_start <= interval '30 days'),
            CONSTRAINT chk_calendar_time_asks_mode
                CHECK (mode IN ('call', 'in_person', 'unspecified')),
            CONSTRAINT chk_calendar_time_asks_constraints
                CHECK (jsonb_typeof(constraints) = 'object'
                       AND (constraints - 'part_of_day' - 'avoid_weekdays') = '{{}}'::jsonb),
            CONSTRAINT chk_calendar_time_asks_state
                CHECK (state IN ({_quoted(_STATES)})),
            CONSTRAINT chk_calendar_time_asks_picked_slot
                CHECK (picked_slot_no IS NULL OR picked_slot_no BETWEEN 1 AND 3),
            CONSTRAINT chk_calendar_time_asks_authority
                CHECK (content_authority IN ('owner', 'third_party')),
            CONSTRAINT chk_calendar_time_asks_version CHECK (version >= 1),
            CONSTRAINT chk_calendar_time_asks_revision CHECK (offer_revision >= 0)
        )
        """
    )
    op.execute(
        f"""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_calendar_time_asks_origin_event
        ON {_ASKS} (origin_ingestion_event_id)
        WHERE origin_ingestion_event_id IS NOT NULL
        """
    )
    op.execute(
        f"""
        CREATE INDEX IF NOT EXISTS ix_calendar_time_asks_open
        ON {_ASKS} (hold_expires_at)
        WHERE state IN ('draft', 'offered', 'picked', 'countered')
        """
    )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_SLOTS} (
            ask_id uuid NOT NULL REFERENCES {_ASKS}(id) ON DELETE CASCADE,
            offer_revision integer NOT NULL,
            slot_no smallint NOT NULL,
            start_at timestamptz NOT NULL,
            end_at timestamptz NOT NULL,
            timezone text NOT NULL,
            hold_calendar_id text,
            hold_provider_event_id text,
            hold_state text NOT NULL DEFAULT 'pending',
            lost_reason text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (ask_id, offer_revision, slot_no),
            CONSTRAINT chk_calendar_time_ask_slots_no CHECK (slot_no BETWEEN 1 AND 3),
            CONSTRAINT chk_calendar_time_ask_slots_window CHECK (end_at > start_at),
            CONSTRAINT chk_calendar_time_ask_slots_state
                CHECK (hold_state IN
                       ('pending', 'placed', 'released', 'converted', 'lost', 'failed',
                        'unknown')),
            CONSTRAINT chk_calendar_time_ask_slots_lost
                CHECK (lost_reason IS NULL OR lost_reason IN
                       ('owner_deleted', 'owner_moved', 'now_busy', 'expired'))
        )
        """
    )
    op.execute(
        f"""
        CREATE INDEX IF NOT EXISTS ix_calendar_time_ask_slots_placed
        ON {_SLOTS} (start_at, end_at)
        WHERE hold_state = 'placed'
        """
    )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_EVENTS} (
            id bigserial PRIMARY KEY,
            ask_id uuid NOT NULL,
            kind text NOT NULL,
            from_state text,
            to_state text,
            actor text NOT NULL,
            offer_revision integer,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT chk_calendar_time_ask_events_actor CHECK (actor IN ('owner', 'job'))
        )
        """
    )
    op.execute(
        f"""
        CREATE INDEX IF NOT EXISTS ix_calendar_time_ask_events_ask
        ON {_EVENTS} (ask_id, id)
        """
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_GUARD_FN}() RETURNS trigger
        LANGUAGE plpgsql AS $fn$
        BEGIN
            RAISE EXCEPTION 'calendar_time_ask_events is append-only';
        END
        $fn$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS trg_{_EVENTS}_append_only ON {_EVENTS}")
    op.execute(
        f"""
        CREATE TRIGGER trg_{_EVENTS}_append_only
        BEFORE UPDATE OR DELETE ON {_EVENTS}
        FOR EACH ROW EXECUTE FUNCTION {_GUARD_FN}()
        """
    )
    op.execute("RESET ROLE")


def downgrade() -> None:
    op.execute(_LOCK)
    op.execute(_ASSUME_OWNER)
    op.execute(f"DROP TRIGGER IF EXISTS trg_{_EVENTS}_append_only ON {_EVENTS}")
    op.execute(f"DROP FUNCTION IF EXISTS {_GUARD_FN}()")
    op.execute(f"DROP TABLE IF EXISTS {_EVENTS}")
    op.execute(f"DROP TABLE IF EXISTS {_SLOTS}")
    op.execute(f"DROP TABLE IF EXISTS {_ASKS}")
    op.execute("RESET ROLE")
