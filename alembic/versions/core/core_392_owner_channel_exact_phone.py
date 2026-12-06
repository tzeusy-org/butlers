"""Owner-channel phone match is exact: no suffix or length-window lookalikes (bu-m1u7zy.14).

Revision ID: core_392
Revises: core_391
Create Date: 2026-12-06 00:00:00.000000

``public.resolve_owner_triple('owner-channel', ...)`` matched a ``phone-digits:`` candidate to a
stored ``has-phone`` fact by the core_145-era suffix rule: both sides at least eight digits, a
length difference of at most two, and one a suffix of the other. A WhatsApp JID such as
``1<owner digits>@s.whatsapp.net`` therefore classified as the owner, and so did a number two
digits longer or shorter than the owner's. Every caller that asks "is this recipient the owner?"
(core notify, the capability broker's recipient checks, the approval gate) shares this definer, so
the weakness reached all of them.

The candidate now matches a stored phone only when their digits are equal (``+65 8765 0123`` and
``6587650123`` are the same number; ``87650123``, ``006587650123`` and ``16587650123`` are not).
Email and handle (Telegram chat id, exact JID) matching were already exact. Everything else in
the resolver is the core_296 body unchanged: ambiguity refusal, the trailing-eight-digit custody
hold equivalence (deliberately wider, it fails closed), the exact legacy predicate mode, the
SECURITY DEFINER posture and the pinned search path. The owner's own differently spelled number
needs its own ``has-phone`` fact to be recognized; that is the intended cost of exactness.

The resolver is a single shared ``public`` function, so upgrade and downgrade take core_293's
advisory lock and replace it as its owner (core_296's mechanism), and re-running either is
idempotent (``CREATE OR REPLACE``). Downgrade restores core_296's body exactly.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import op

revision = "core_392"
down_revision = "core_391"
branch_labels = None
depends_on = None


def _core_296():
    """core_296's module: its resolver body, install lock and owner-assumption are reused."""
    path = Path(__file__).with_name("core_296_custody_phone_hold_transitive.py")
    spec = importlib.util.spec_from_file_location("_core_296_custody_phone_hold_transitive", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The suffix/length-window clause of core_296's has-phone candidate match (verbatim).
_SUFFIX_RULE = """\
                                  AND length(regexp_replace(ef.object, '\\D', '', 'g')) >= 8
                                  AND abs(
                                      length(regexp_replace(ef.object, '\\D', '', 'g'))
                                      - length(normalized.digits)
                                  ) <= 2
                                  AND (
                                      regexp_replace(ef.object, '\\D', '', 'g')
                                          LIKE '%' || normalized.digits
                                      OR normalized.digits LIKE '%'
                                          || regexp_replace(ef.object, '\\D', '', 'g')
                                  )
"""

# Exact normalized digits: the whole number, nothing shorter or longer.
_EXACT_RULE = """                                  AND regexp_replace(ef.object, '\\D', '', 'g')
                                      = normalized.digits
"""


def _exact_resolver(core_296_body: str) -> str:
    assert core_296_body.count(_SUFFIX_RULE) == 1, "core_296 phone clause moved"
    return core_296_body.replace(_SUFFIX_RULE, _EXACT_RULE)


def _replace_resolver(core_296, definition: str) -> None:
    op.execute(core_296._LOCK)
    op.execute(core_296._ASSUME_RESOLVER_OWNER)
    op.execute(definition)
    op.execute("RESET ROLE")


def upgrade() -> None:
    core_296 = _core_296()
    _replace_resolver(core_296, _exact_resolver(core_296._TRANSITIVE_RESOLVE))


def downgrade() -> None:
    core_296 = _core_296()
    _replace_resolver(core_296, core_296._TRANSITIVE_RESOLVE)
