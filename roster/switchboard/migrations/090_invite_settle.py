"""A wait on the goal's own invite can settle the goal on accept, with no model launch.

Revision ID: sw_090
Revises: sw_089

bu-5ii4gj.8.1 S3 (Invite-and-await, REQ-calendar-invite-await-006).

* ``wait_envelopes.settle_reply_effect_id``: the committed owner-delivered reply effect a
  ``conditions`` wait was registered to settle on, or NULL. It is an envelope flag, not part of the
  predicate, and the envelope's existing immutability trigger keeps it fixed across generations.
  It names an effect of the same goal (foreign key) and only a ``conditions`` wait may carry one.
* ``goal_outcomes.relied_echo_revision`` and ``relied_echo_index``: the revision and attendee
  position of the echo a settle relied on, written with the outcome, NULL for every other
  outcome. A later reading of that echo that is no longer ``accepted`` is a flip.
* ``wake_intents.not_admitted_reason`` gains ``settled``: the fire that settled the goal is
  answered by a not-admitted intent, so no lead launches and the sweep does not offer it again.

The downgrade refuses while any settle marker, relied revision or ``settled`` intent exists.
"""

from alembic import op

revision = "sw_090"
down_revision = "sw_089"
branch_labels = None
depends_on = None

_REASONS = (
    "'stopped','expired','cap_reached','goal_not_waiting','envelope_not_open',"
    "'stale_generation','admit_error'"
)


def upgrade() -> None:
    op.execute("LOCK TABLE switchboard.effects IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""
        ALTER TABLE switchboard.wait_envelopes ADD COLUMN settle_reply_effect_id UUID;
        ALTER TABLE switchboard.wait_envelopes ADD CONSTRAINT fk_envelope_settle_reply
            FOREIGN KEY (goal_id, settle_reply_effect_id)
            REFERENCES switchboard.effects(goal_id, id);
        ALTER TABLE switchboard.wait_envelopes ADD CONSTRAINT ck_envelope_settle_kind
            CHECK (settle_reply_effect_id IS NULL OR kind = 'conditions');
        ALTER TABLE switchboard.goal_outcomes ADD COLUMN relied_echo_revision INTEGER
            CHECK (relied_echo_revision IS NULL OR relied_echo_revision >= 1);
        ALTER TABLE switchboard.goal_outcomes ADD COLUMN relied_echo_index INTEGER
            CHECK ((relied_echo_index IS NULL) = (relied_echo_revision IS NULL)
                   AND (relied_echo_index IS NULL OR relied_echo_index BETWEEN 0 AND 49));
        ALTER TABLE switchboard.wake_intents
            DROP CONSTRAINT IF EXISTS wake_intents_not_admitted_reason_check;
        ALTER TABLE switchboard.wake_intents ADD CONSTRAINT wake_intents_not_admitted_reason_check
            CHECK (not_admitted_reason IN ({_REASONS},'settled'));
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM switchboard.wait_envelopes
                       WHERE settle_reply_effect_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM switchboard.goal_outcomes
                          WHERE relied_echo_revision IS NOT NULL)
               OR EXISTS (SELECT 1 FROM switchboard.wake_intents
                          WHERE not_admitted_reason = 'settled') THEN
                RAISE EXCEPTION 'Cannot discard invite settle records';
            END IF;
        END $$;
        ALTER TABLE switchboard.wake_intents
            DROP CONSTRAINT IF EXISTS wake_intents_not_admitted_reason_check;
        ALTER TABLE switchboard.wake_intents ADD CONSTRAINT wake_intents_not_admitted_reason_check
            CHECK (not_admitted_reason IN ({_REASONS}));
        ALTER TABLE switchboard.goal_outcomes DROP COLUMN relied_echo_index;
        ALTER TABLE switchboard.goal_outcomes DROP COLUMN relied_echo_revision;
        ALTER TABLE switchboard.wait_envelopes DROP CONSTRAINT ck_envelope_settle_kind;
        ALTER TABLE switchboard.wait_envelopes DROP CONSTRAINT fk_envelope_settle_reply;
        ALTER TABLE switchboard.wait_envelopes DROP COLUMN settle_reply_effect_id;
    """)
