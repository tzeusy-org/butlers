"""Owner-delivery presentations record the timer-wait envelope their card showed (bu-dhloi1.305.2).

A timer wait (``at`` or ``transition``) is a follow-up the owner must approve against exactly the
terms they were shown (``core/wait_approval``). The card is rendered from a server-built fact, and
the presentation that rendered it records that fact's digest here, once, with the row. Redeeming
one of the presentation's tokens passes the column to the owner decision as the digest shown; a
presentation that showed no envelope has NULL and so approves a timer wait's effect without the
digest, which keeps the wait held.

The presentation guard is the core_317 body plus the column in the immutable identity: a recorded
digest can never be rewritten or cleared after the owner may have seen the card.

The core chain runs once per butler schema over these shared objects, so every statement is
idempotent. The downgrade keeps the column and the guard: the column is additive and another
schema's chain may still hold rows that use it.
"""

from __future__ import annotations

from alembic import op

revision = "core_401"
down_revision = "core_400"
branch_labels = None
depends_on = None

_LOCK = (
    "SELECT pg_advisory_xact_lock(hashtextextended('butlers:core_401:presentation_envelope', 0))"
)

_GUARD = """
CREATE OR REPLACE FUNCTION public.owner_delivery_presentation_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'owner-delivery presentations are durable' USING ERRCODE = '42501';
    END IF;
    IF ROW(NEW.id, NEW.subject_id, NEW.owning_schema, NEW.generation, NEW.surface,
           NEW.route_ref, NEW.retry_key, NEW.legacy_ref, NEW.created_at,
           NEW.shown_envelope_digest)
       IS DISTINCT FROM
       ROW(OLD.id, OLD.subject_id, OLD.owning_schema, OLD.generation, OLD.surface,
           OLD.route_ref, OLD.retry_key, OLD.legacy_ref, OLD.created_at,
           OLD.shown_envelope_digest) THEN
        RAISE EXCEPTION 'owner-delivery presentation identity is immutable'
            USING ERRCODE = '42501';
    END IF;
    IF OLD.provider_ref IS NOT NULL AND NEW.provider_ref IS DISTINCT FROM OLD.provider_ref THEN
        RAISE EXCEPTION 'owner-delivery provider reference is set once' USING ERRCODE = '42501';
    END IF;
    IF NEW.state <> OLD.state AND NOT (
        (OLD.state = 'pending' AND NEW.state IN ('sent', 'failed', 'unknown', 'retracted'))
        OR (OLD.state = 'unknown' AND NEW.state IN ('sent', 'failed', 'retracted'))
        OR (OLD.state = 'sent' AND NEW.state = 'retracted')
        -- A provider-proven non-delivery may be presented again; its tokens are revoked.
        OR (OLD.state = 'failed' AND NEW.state IN ('pending', 'retracted'))
    ) THEN
        RAISE EXCEPTION 'owner-delivery presentation cannot move from % to %',
            OLD.state, NEW.state USING ERRCODE = '42501';
    END IF;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END $$;
"""


def _apply() -> None:
    op.execute(_LOCK)
    op.execute(
        "ALTER TABLE public.owner_delivery_presentations "
        "ADD COLUMN IF NOT EXISTS shown_envelope_digest TEXT"
    )
    op.execute(
        "ALTER TABLE public.owner_delivery_presentations "
        "DROP CONSTRAINT IF EXISTS ck_owner_delivery_shown_envelope_digest"
    )
    op.execute(
        "ALTER TABLE public.owner_delivery_presentations "
        "ADD CONSTRAINT ck_owner_delivery_shown_envelope_digest CHECK "
        "(shown_envelope_digest IS NULL OR shown_envelope_digest ~ '^[0-9a-f]{64}$')"
    )
    op.execute(_GUARD)


def upgrade() -> None:
    _apply()


def downgrade() -> None:
    # Additive and cumulative on purpose: see the module docstring.
    pass
