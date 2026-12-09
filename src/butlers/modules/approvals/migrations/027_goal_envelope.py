"""A goal effect's card carries the timer-wait envelope fact (bu-dhloi1.305.2).

Revision ID: approvals_027
Revises: approvals_026
Create Date: 2026-12-09 00:00:00.000000

The Switchboard builds the terms of a timer wait (horizon, wake cap, leaf kinds, digest) and hands
them to the owning domain, which stores them on the parked effect's row so the dashboard card can
show them and the presentation can record the digest it showed. The column holds only that closed
fact (``core/wait_approval.envelope_fact``); it is NULL for every other action.

Additive: existing rows keep NULL and every existing path is unchanged.
"""

from __future__ import annotations

from alembic import op

revision = "approvals_027"
down_revision = "approvals_026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS goal_envelope JSONB;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                ALTER TABLE pending_actions DROP COLUMN IF EXISTS goal_envelope;
            END IF;
        END $$;
        """
    )
