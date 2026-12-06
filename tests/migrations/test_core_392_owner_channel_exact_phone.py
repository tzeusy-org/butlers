"""core_392: the owner-channel definer matches phones and JIDs exactly (bu-m1u7zy.14).

Before core_392 a ``phone-digits:`` candidate matched a stored ``has-phone`` fact by suffix with
a length window of two, so a lookalike WhatsApp JID classified as the owner. The text-level test
runs without a database; the behaviour tests need the migrated PostgreSQL.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from butlers.identity import resolve_owner_channel_via_definer

_VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "core"
_OWNER_PHONE = "+65 8765 0123"
_OWNER_DIGITS = "6587650123"


def _resolver_sql(filename: str, operation: str) -> list[str]:
    spec = importlib.util.spec_from_file_location(
        filename.removesuffix(".py"), _VERSIONS / filename
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    fake_op = MagicMock()
    fake_op.execute.side_effect = statements.append
    with patch.object(module, "op", fake_op):
        getattr(module, operation)()
    return [s for s in statements if "FUNCTION public.resolve_owner_triple" in s]


def test_downgrade_restores_the_core_296_resolver() -> None:
    core_296 = _resolver_sql("core_296_custody_phone_hold_transitive.py", "upgrade")
    upgraded = _resolver_sql("core_392_owner_channel_exact_phone.py", "upgrade")
    restored = _resolver_sql("core_392_owner_channel_exact_phone.py", "downgrade")

    assert restored == core_296
    assert len(upgraded) == 1 and upgraded != core_296
    assert "= normalized.digits" in upgraded[0]
    assert "abs(" not in upgraded[0]


@pytest.fixture
async def owned(db):
    """A migrated pool (core and relationship) with an owner holding one phone and a chat id."""
    pool = await db("core", "relationship", schemas={"relationship": "relationship"})
    owner_id = await pool.fetchval(
        "INSERT INTO public.entities (canonical_name, roles) VALUES ('Test Owner', '{owner}') "
        "RETURNING id"
    )
    await pool.execute(
        """
        INSERT INTO relationship.entity_facts
            (subject, predicate, object, object_kind, src, "primary", validity)
        VALUES ($1, 'has-phone', $2, 'literal', 'test', true, 'active'),
               ($1, 'has-handle', '123456789', 'literal', 'test', false, 'active')
        """,
        owner_id,
        _OWNER_PHONE,
    )
    return pool, owner_id


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
class TestExactOwnerChannel:
    async def _owner(self, fixture, channel: str, value: str) -> bool:
        pool, owner_id = fixture
        result = await resolve_owner_channel_via_definer(pool, channel, value)
        return result is not None and result[0].entity_id == owner_id

    async def test_exact_jid_resolves_owner(self, owned) -> None:
        assert await self._owner(owned, "whatsapp", f"{_OWNER_DIGITS}@s.whatsapp.net")

    @pytest.mark.parametrize(
        "digits",
        [
            f"1{_OWNER_DIGITS}",  # lookalike: one extra leading digit
            f"00{_OWNER_DIGITS}",  # two extra leading digits
            _OWNER_DIGITS[2:],  # two digits short (still 8 digits)
            _OWNER_DIGITS[1:],  # one digit short
        ],
    )
    async def test_lookalike_and_off_by_two_jids_are_not_owner(self, owned, digits) -> None:
        assert not await self._owner(owned, "whatsapp", f"{digits}@s.whatsapp.net")

    async def test_exact_chat_id_resolves_owner(self, owned) -> None:
        assert await self._owner(owned, "telegram", "123456789")
        assert not await self._owner(owned, "telegram", "1234567890")
