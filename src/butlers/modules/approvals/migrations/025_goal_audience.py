"""Record the full audience a parked goal calendar update will reach (RFC 0038 D13).

Revision ID: approvals_025
Revises: approvals_024
Create Date: 2026-12-07 00:00:00.000000

bu-m1u7zy.24: the owner approves a goal effect by its arguments, which name the parties the
lead chose. A calendar update also reaches the event's existing attendees, its organizer and its
rooms, none of which the arguments name. At park time the broker reads that audience from the
calendar domain's own projection and stamps it here, so the owner sees it and the calendar's party
gate can accept exactly those parties at dispatch.

``goal_audience`` is a JSON array of normalised addresses, or an ``{"unavailable": ...}`` marker
(``unread`` or ``too_many``) saying why no list exists, and NULL for any action that records none.
It is write-once, and only while the action is still pending: a trigger refuses to change a
recorded audience, and refuses to record one on a decided action, so nothing the runtime does after
the owner decides can widen it. It is never part of ``tool_args`` (the broker's arguments digest
binds the raw wire arguments) and it never comes from the model or the call.

Additive: existing rows keep NULL and every existing path is unchanged. The downgrade refuses
while any row records an audience.
"""

from __future__ import annotations

from alembic import op

revision = "approvals_025"
down_revision = "approvals_024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS goal_audience JSONB;
                ALTER TABLE pending_actions
                    DROP CONSTRAINT IF EXISTS pending_actions_goal_audience_check;
                ALTER TABLE pending_actions
                    ADD CONSTRAINT pending_actions_goal_audience_check CHECK (
                        goal_audience IS NULL
                        OR (
                            goal_id IS NOT NULL
                            AND (
                                jsonb_typeof(goal_audience) = 'array'
                                OR goal_audience IN (
                                    '{"unavailable": "unread"}'::jsonb,
                                    '{"unavailable": "too_many"}'::jsonb
                                )
                            )
                        )
                    );
            END IF;
        END $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION guard_pending_action_goal_audience()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.goal_audience IS DISTINCT FROM OLD.goal_audience THEN
                IF OLD.goal_audience IS NOT NULL THEN
                    RAISE EXCEPTION 'goal_audience is write-once';
                END IF;
                IF OLD.status <> 'pending' OR NEW.status <> 'pending' THEN
                    RAISE EXCEPTION 'goal_audience is recorded only while the action is pending';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                DROP TRIGGER IF EXISTS trg_pending_action_goal_audience ON pending_actions;
                CREATE TRIGGER trg_pending_action_goal_audience
                    BEFORE UPDATE ON pending_actions
                    FOR EACH ROW
                    EXECUTE FUNCTION guard_pending_action_goal_audience();
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    """Refuse to discard a recorded audience."""
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                     WHERE table_schema = current_schema()
                       AND table_name = 'pending_actions' AND column_name = 'goal_audience'
                ) THEN
                    IF EXISTS (SELECT 1 FROM pending_actions WHERE goal_audience IS NOT NULL) THEN
                        RAISE EXCEPTION
                            'Cannot downgrade approvals_025 while goal audiences are recorded';
                    END IF;
                END IF;
                DROP TRIGGER IF EXISTS trg_pending_action_goal_audience ON pending_actions;
                ALTER TABLE pending_actions
                    DROP CONSTRAINT IF EXISTS pending_actions_goal_audience_check;
                ALTER TABLE pending_actions DROP COLUMN IF EXISTS goal_audience;
            END IF;
        END $$;
        """
    )
    op.execute("DROP FUNCTION IF EXISTS guard_pending_action_goal_audience()")
