"""Record parking call lineage on non-goal pending actions (RFC 0038 D7, bu-m1u7zy.22).

Revision ID: approvals_026
Revises: approvals_025
Create Date: 2026-12-07 00:00:00.000000

Owner decision bu-m1u7zy.22-replay-lineage (2026-12-07): non-goal pending actions
replayed in-process run under an ``approved_replay`` lineage built from the
domain's locked approval row. To preserve D6 exposure and taint across park and
replay without mutating ``goal_id`` (which marks broker-owned goal effects),
every non-goal park records the parking call's exposure, origin, and D6 taint
anchor ``(park_taint_goal_id, park_taint_invocation_id)`` when present. Rows
with no recorded parking lineage keep NULL in all four columns and fail closed
as exposed on replay.

Additive: existing rows keep NULL and every existing path is unchanged. The
downgrade refuses while any row carries recorded non-goal park lineage.
"""

from __future__ import annotations

from alembic import op

revision = "approvals_026"
down_revision = "approvals_025"
branch_labels = None
depends_on = None

_PARK_ORIGINS = "'owner', 'obligation', 'third_party', 'staffer', 'approved_replay'"


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                ALTER TABLE pending_actions
                    ADD COLUMN IF NOT EXISTS park_exposed BOOLEAN,
                    ADD COLUMN IF NOT EXISTS park_origin TEXT,
                    ADD COLUMN IF NOT EXISTS park_taint_goal_id UUID,
                    ADD COLUMN IF NOT EXISTS park_taint_invocation_id UUID;
                ALTER TABLE pending_actions
                    DROP CONSTRAINT IF EXISTS pending_actions_park_lineage_check;
                ALTER TABLE pending_actions
                    ADD CONSTRAINT pending_actions_park_lineage_check CHECK (
                        (
                            park_exposed IS NULL
                            AND park_origin IS NULL
                            AND park_taint_goal_id IS NULL
                            AND park_taint_invocation_id IS NULL
                        )
                        OR (
                            goal_id IS NULL
                            AND park_exposed IS NOT NULL
                            AND (park_origin IS NULL OR park_origin IN ({_PARK_ORIGINS}))
                            AND (
                                (park_taint_goal_id IS NULL AND park_taint_invocation_id IS NULL)
                                OR (
                                    park_taint_goal_id IS NOT NULL
                                    AND park_taint_invocation_id IS NOT NULL
                                    AND park_exposed IS TRUE
                                )
                            )
                        )
                    );
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    """Refuse to discard recorded non-goal park lineage."""
    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('pending_actions') IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                     WHERE table_schema = current_schema()
                       AND table_name = 'pending_actions'
                       AND column_name = 'park_exposed'
                ) THEN
                    IF EXISTS (
                        SELECT 1 FROM pending_actions
                         WHERE park_exposed IS NOT NULL
                            OR park_origin IS NOT NULL
                            OR park_taint_goal_id IS NOT NULL
                            OR park_taint_invocation_id IS NOT NULL
                    ) THEN
                        RAISE EXCEPTION
                            'Cannot downgrade approvals_026 while non-goal park lineage exists';
                    END IF;
                END IF;
                ALTER TABLE pending_actions
                    DROP CONSTRAINT IF EXISTS pending_actions_park_lineage_check;
                ALTER TABLE pending_actions
                    DROP COLUMN IF EXISTS park_taint_invocation_id,
                    DROP COLUMN IF EXISTS park_taint_goal_id,
                    DROP COLUMN IF EXISTS park_origin,
                    DROP COLUMN IF EXISTS park_exposed;
            END IF;
        END $$;
        """
    )
