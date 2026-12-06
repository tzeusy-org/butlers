"""An owner approval records the wait envelope its card showed.

Revision ID: sw_093
Revises: sw_092

bu-dhloi1.305 PR5c, tap slice T1 (RFC 0038 S2.1, bu-qlx055 = A). A timer or evidence wait is a
follow-up the goal schedules, so it wakes only under the owner's approval of an effect whose card
showed the wait's envelope. ``owner_decision_items.envelope_digest`` is that record: the digest
(``butlers.core.wait_approval.envelope_digest``) of the envelope the approved card showed, or NULL
for every decision that showed none. Additive; nothing writes it until the card does (T2), so no
timer wait can wake before then.

``wait_envelopes`` gains ``ck_envelope_timer_tap``: a ``conditions`` envelope whose predicate holds an
``at`` or ``transition`` leaf must name its approval effect and carry its approval digest, so the
tap is enforced from the stored predicate and not from whether the writer remembered to set it.

``wake_intents.cancelled_reason`` also admits ``rejected``: an owner rejection of the effect a timer
wait rode on cancels that wait's unlaunched intents with it, distinct from a stop.

The receipt tables stay append-only (their existing triggers are untouched). The downgrade refuses
while any receipt holds a digest.
"""

from alembic import op

revision = "sw_093"
down_revision = "sw_092"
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
        ALTER TABLE switchboard.wait_envelopes DROP CONSTRAINT IF EXISTS ck_envelope_timer_tap;
        ALTER TABLE switchboard.wait_envelopes ADD CONSTRAINT ck_envelope_timer_tap CHECK (
            kind <> 'conditions'
            OR NOT jsonb_path_exists(
                predicate, '$.** ? (@.tag == "at" || @.tag == "transition")')
            OR (approval_effect_id IS NOT NULL AND approval_digest IS NOT NULL));
        DO $$ DECLARE c TEXT; BEGIN
            FOR c IN SELECT conname FROM pg_constraint
                     WHERE conrelid = 'switchboard.wake_intents'::regclass AND contype = 'c'
                       AND pg_get_constraintdef(oid) LIKE '%cancelled_reason = ANY%' LOOP
                EXECUTE format('ALTER TABLE switchboard.wake_intents DROP CONSTRAINT %I', c);
            END LOOP;
        END $$;
        ALTER TABLE switchboard.wake_intents
            DROP CONSTRAINT IF EXISTS wake_intents_cancelled_reason_check;
        ALTER TABLE switchboard.wake_intents ADD CONSTRAINT wake_intents_cancelled_reason_check
            CHECK (cancelled_reason IN ('stopped','expired','superseded','rejected'));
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
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM switchboard.wake_intents
                       WHERE cancelled_reason = 'rejected') THEN
                RAISE EXCEPTION 'Cannot discard wake intents cancelled as rejected';
            END IF;
        END $$;
        ALTER TABLE switchboard.wake_intents DROP CONSTRAINT IF EXISTS wake_intents_cancelled_reason_check;
        ALTER TABLE switchboard.wake_intents ADD CONSTRAINT wake_intents_cancelled_reason_check
            CHECK (cancelled_reason IN ('stopped','expired','superseded'));
        ALTER TABLE switchboard.wait_envelopes DROP CONSTRAINT IF EXISTS ck_envelope_timer_tap;
        ALTER TABLE switchboard.owner_decision_items
            DROP CONSTRAINT IF EXISTS ck_owner_decision_envelope_digest;
        ALTER TABLE switchboard.owner_decision_items DROP COLUMN IF EXISTS envelope_digest;
    """)
