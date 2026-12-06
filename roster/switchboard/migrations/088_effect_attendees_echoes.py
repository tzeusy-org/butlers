"""The attendees of a goal's calendar invite, and their current explicit answers.

Revision ID: sw_088
Revises: sw_087

bu-5ii4gj.8.1 S1 (Invite-and-await). A goal that sends an invite and then waits for the answer needs
to tie its effect to the attendees it invited and the provider event it produced; until now
``switchboard.effects`` kept only an argument digest, a receipt reference and one recipient.

* ``effect_attendees``: one row per attendee of a committed calendar create or update effect,
  written once in the transaction that commits the effect. An attendee is its zero-based position
  in the list the lead passed plus ``attendee_ref``, a keyed HMAC (``INVITE_ATTENDEE_REF_KEY``) that the
  calendar domain recomputes to match projected attendees (never by position: the provider does not
  keep order), with the ``key_version`` it was written under; no address, name or entity id is
  stored. The owner's own entry and a room are never recorded. ``event_ref`` and ``calendar_ref`` name the
  provider event and the owner's calendar; they are internal columns that nothing model-visible
  reads.
* ``effect_echoes``: the current answer of each recorded attendee. A closed-enum ``response`` and a
  ``revision`` that increases by one each time it changes; no comment and no other text. It holds
  the current value, not a log, and it is where the revision stays monotonic across restarts.

Both are readable and writable only by the Switchboard runtime role under row-level security.
``effect_attendees`` is insert-only; ``effect_echoes`` may change only its response, revision, end
instant and change time. Per-command policies and column grants say so, and durability triggers keep
it true after ``scripts/init-db.sql`` re-grants table-wide DML on a replay. ``event_ends_at`` is the event's end instant as the calendar reader last reported it
(a timestamp, no text); it lets the post-settle pass know when to stop watching without ever
reading the internal event reference. Each attendee row references its effect, so these rows pin the
``effects`` row: any future retention of the goal ledger has to handle them first. The downgrade
refuses while any attendee row exists.
"""

from alembic import op

revision = "sw_088"
down_revision = "sw_087"
branch_labels = None
depends_on = None

_RUNTIME = "butler_switchboard_rw"


def upgrade() -> None:
    op.execute("LOCK TABLE switchboard.effects IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        CREATE TABLE IF NOT EXISTS switchboard.effect_attendees (
            effect_id UUID NOT NULL,
            goal_id UUID NOT NULL,
            attendee_index INTEGER NOT NULL CHECK (attendee_index BETWEEN 0 AND 49),
            attendee_ref TEXT NOT NULL CHECK (attendee_ref ~ '^[0-9a-f]{64}$'),
            key_version TEXT NOT NULL CHECK (key_version ~ '^[0-9a-f]{8}$'),
            event_ref TEXT NOT NULL,
            calendar_ref TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (effect_id, attendee_index),
            CONSTRAINT fk_effect_attendee_effect FOREIGN KEY (goal_id, effect_id)
                REFERENCES switchboard.effects(goal_id, id)
        );
        CREATE INDEX IF NOT EXISTS ix_effect_attendees_goal
            ON switchboard.effect_attendees (goal_id);
        CREATE TABLE IF NOT EXISTS switchboard.effect_echoes (
            effect_id UUID NOT NULL,
            attendee_index INTEGER NOT NULL,
            goal_id UUID NOT NULL,
            response TEXT NOT NULL
                CHECK (response IN ('accepted','declined','tentative','cancelled','reset')),
            revision INTEGER NOT NULL CHECK (revision >= 1),
            event_ends_at TIMESTAMPTZ,
            changed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (effect_id, attendee_index),
            CONSTRAINT fk_effect_echo_attendee FOREIGN KEY (effect_id, attendee_index)
                REFERENCES switchboard.effect_attendees(effect_id, attendee_index)
        );
    """)
    op.execute(f"""
        ALTER TABLE switchboard.effect_attendees ENABLE ROW LEVEL SECURITY;
        ALTER TABLE switchboard.effect_echoes ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON switchboard.effect_attendees FROM PUBLIC, {_RUNTIME};
        REVOKE ALL ON switchboard.effect_echoes FROM PUBLIC, {_RUNTIME};
        GRANT SELECT, INSERT ON switchboard.effect_attendees TO {_RUNTIME};
        GRANT SELECT, INSERT ON switchboard.effect_echoes TO {_RUNTIME};
        GRANT UPDATE (response, revision, event_ends_at, changed_at) ON switchboard.effect_echoes TO {_RUNTIME};
        CREATE POLICY effect_attendees_read ON switchboard.effect_attendees
            FOR SELECT TO {_RUNTIME} USING (current_user = '{_RUNTIME}');
        CREATE POLICY effect_attendees_insert ON switchboard.effect_attendees
            FOR INSERT TO {_RUNTIME} WITH CHECK (current_user = '{_RUNTIME}');
        CREATE POLICY effect_echoes_read ON switchboard.effect_echoes
            FOR SELECT TO {_RUNTIME} USING (current_user = '{_RUNTIME}');
        CREATE POLICY effect_echoes_insert ON switchboard.effect_echoes
            FOR INSERT TO {_RUNTIME} WITH CHECK (current_user = '{_RUNTIME}');
        CREATE POLICY effect_echoes_update ON switchboard.effect_echoes
            FOR UPDATE TO {_RUNTIME} USING (current_user = '{_RUNTIME}')
            WITH CHECK (current_user = '{_RUNTIME}');

        -- scripts/init-db.sql re-grants table-wide DML on every replay, so the privilege set above
        -- does not survive it. These triggers do: an attendee is never changed or removed, and an
        -- echo is never removed nor re-keyed.
        CREATE FUNCTION switchboard.effect_attendees_durable()
        RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'Invite attendees are durable'
                USING ERRCODE = 'insufficient_privilege';
        END $$;
        CREATE TRIGGER effect_attendees_durable
            BEFORE UPDATE OR DELETE OR TRUNCATE ON switchboard.effect_attendees
            FOR EACH STATEMENT EXECUTE FUNCTION switchboard.effect_attendees_durable();

        CREATE FUNCTION switchboard.effect_echoes_durable()
        RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
        BEGIN
            RAISE EXCEPTION 'Invite echoes are durable'
                USING ERRCODE = 'insufficient_privilege';
        END $$;
        CREATE TRIGGER effect_echoes_durable
            BEFORE DELETE OR TRUNCATE ON switchboard.effect_echoes
            FOR EACH STATEMENT EXECUTE FUNCTION switchboard.effect_echoes_durable();

        CREATE FUNCTION switchboard.effect_echoes_keyed()
        RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
        BEGIN
            IF NEW.goal_id IS DISTINCT FROM OLD.goal_id
               OR NEW.effect_id IS DISTINCT FROM OLD.effect_id
               OR NEW.attendee_index IS DISTINCT FROM OLD.attendee_index THEN
                RAISE EXCEPTION 'Invite echo keys are fixed'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER effect_echoes_keyed
            BEFORE UPDATE ON switchboard.effect_echoes
            FOR EACH ROW EXECUTE FUNCTION switchboard.effect_echoes_keyed();
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE switchboard.effects IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM switchboard.effect_attendees) THEN
                RAISE EXCEPTION 'Cannot discard recorded invite attendees';
            END IF;
        END $$;
        DROP TABLE IF EXISTS switchboard.effect_echoes;
        DROP TABLE IF EXISTS switchboard.effect_attendees;
        DROP FUNCTION IF EXISTS switchboard.effect_attendees_durable();
        DROP FUNCTION IF EXISTS switchboard.effect_echoes_durable();
        DROP FUNCTION IF EXISTS switchboard.effect_echoes_keyed();
    """)
