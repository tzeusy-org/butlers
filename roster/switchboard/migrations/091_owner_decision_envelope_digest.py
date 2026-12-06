"""An owner approval records the wait envelope its card showed.

Revision ID: sw_091
Revises: sw_090

bu-dhloi1.305 PR5c, tap slice T1 (RFC 0038 S2.1, bu-qlx055 = A). A timer or evidence wait is a
follow-up the goal schedules, so it wakes only under the owner's approval of an effect whose card
showed the wait's envelope. ``owner_decision_items.envelope_digest`` is that record: the digest
(``butlers.core.wait_approval.envelope_digest``) of the envelope the approved card showed, or NULL
for every decision that showed none. Additive; nothing writes it until the card does (T2), so no
timer wait can wake before then.

The receipt tables stay append-only (their existing triggers are untouched). The downgrade refuses
while any receipt holds a digest.
"""

from alembic import op

revision = "sw_091"
down_revision = "sw_090"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE switchboard.owner_decision_items
            ADD COLUMN IF NOT EXISTS envelope_digest TEXT;
        ALTER TABLE switchboard.owner_decision_items
            DROP CONSTRAINT IF EXISTS ck_owner_decision_envelope_digest;
        ALTER TABLE switchboard.owner_decision_items
            ADD CONSTRAINT ck_owner_decision_envelope_digest
            CHECK (envelope_digest IS NULL OR envelope_digest ~ '^[0-9a-f]{64}$');
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_schema = 'switchboard' AND table_name = 'owner_decision_items'
                         AND column_name = 'envelope_digest')
               AND EXISTS (SELECT 1 FROM switchboard.owner_decision_items
                           WHERE envelope_digest IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot discard the envelope digests owner approvals recorded';
            END IF;
        END $$;
        ALTER TABLE switchboard.owner_decision_items
            DROP CONSTRAINT IF EXISTS ck_owner_decision_envelope_digest;
        ALTER TABLE switchboard.owner_decision_items DROP COLUMN IF EXISTS envelope_digest;
    """)
