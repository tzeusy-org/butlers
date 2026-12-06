"""The predicate language gains the ``attendee_response`` leaf.

Revision ID: core_392
Revises: core_391
Create Date: 2026-11-30 00:00:00.000000

bu-5ii4gj.8.1 S2 (Invite-and-await). A goal may wait on a third party's closed-enum answer to its
own calendar invite: ``attendee_response {effect_id, attendee_index, response_in}``. The language
is mirrored in ``conditions/predicate.py`` and ``perception_private.valid_predicate``; all three
change together, or a predicate accepted by one is refused by another. The definition lives in the
fixed ``scripts/init-db.sql`` installer, as for core_322 and core_328: this revision re-runs that
installer and then proves, read-only, that the bootstrap really applied the new ``valid_predicate``
body. A database whose bootstrap predates this change fails here, loudly, instead of silently
keeping the old language.

Nothing is converted: the leaf is new, so no stored predicate can already name it. Downgrade is the
existing history-preserving rollback; the older body comes back with the older bootstrap, not from
this revision.
"""

from __future__ import annotations

from alembic import op

revision = "core_392"
down_revision = "core_391"
branch_labels = None
depends_on = None

_VALID_PREDICATE_SHA = "e2993fba23383c7282e590800b2799fe48a1dd4f9bd8e780a61e20f302d702aa"
_APPLIED_SQL = f"""
SELECT EXISTS (
    SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'perception_private' AND p.proname = 'valid_predicate'
      AND encode(sha256(convert_to(p.prosrc, 'UTF8')), 'hex') = '{_VALID_PREDICATE_SHA}')
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("SELECT perception_admin.install_interface()")
    if not op.get_bind().exec_driver_sql(_APPLIED_SQL).scalar():
        raise RuntimeError(
            "attendee_response predicate leaf not applied: re-run the fixed bootstrap "
            "(scripts/init-db.sql) before migrating"
        )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("SELECT perception_admin.rollback_interface()")
