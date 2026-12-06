"""An invite echo's revision only moves forward, and only with its answer.

Revision ID: sw_089
Revises: sw_088

bu-5ii4gj.8.1 S2. ``sw_088`` fixed the echo's key columns; this revision also guards its revision.
A wait is armed against a revision (REQ-calendar-invite-await-008), so a revision that could go
back, stand still while the answer changes, or move without an answer changing would let an old
value fire a new wake. An UPDATE of ``switchboard.effect_echoes`` is refused unless the revision
rises when ``response`` changes and is unchanged when it does not (``event_ends_at`` and
``changed_at`` may change on their own). The downgrade restores the ``sw_088`` function.
"""

from alembic import op

revision = "sw_089"
down_revision = "sw_088"
branch_labels = None
depends_on = None

_KEYED = """
CREATE OR REPLACE FUNCTION switchboard.effect_echoes_keyed()
RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF NEW.goal_id IS DISTINCT FROM OLD.goal_id
       OR NEW.effect_id IS DISTINCT FROM OLD.effect_id
       OR NEW.attendee_index IS DISTINCT FROM OLD.attendee_index THEN
        RAISE EXCEPTION 'Invite echo keys are fixed'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    %s
    RETURN NEW;
END $$
"""

_GUARD = """IF NEW.response IS DISTINCT FROM OLD.response THEN
        IF NEW.revision <= OLD.revision THEN
            RAISE EXCEPTION 'Invite echo revision only rises'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NEW.revision IS DISTINCT FROM OLD.revision THEN
        RAISE EXCEPTION 'Invite echo revision follows its answer'
            USING ERRCODE = 'insufficient_privilege';
    END IF;"""


def upgrade() -> None:
    op.execute(_KEYED % _GUARD)


def downgrade() -> None:
    op.execute(_KEYED % "")
