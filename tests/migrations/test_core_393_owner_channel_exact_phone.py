"""core_393: the owner-channel definer matches phones and JIDs exactly (bu-m1u7zy.14).

Before core_393 a ``phone-digits:`` candidate matched a stored ``has-phone`` fact by suffix with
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
    upgraded = _resolver_sql("core_393_owner_channel_exact_phone.py", "upgrade")
    restored = _resolver_sql("core_393_owner_channel_exact_phone.py", "downgrade")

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


_LOOKALIKES = (f"1{_OWNER_DIGITS}", f"00{_OWNER_DIGITS}", _OWNER_DIGITS[2:])


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
class TestIngressNeverFuzzyMatchesTheOwner:
    """The ingress, quiet-hours and discretion resolver keeps its tolerance for contacts only."""

    async def test_exact_owner_jid_resolves_owner_through_every_path(self, owned) -> None:
        from butlers.connectors.discretion import ContactWeightResolver
        from butlers.core.break_through import _resolve_sender
        from butlers.identity import resolve_contact_by_channel, resolve_contacts_by_channel_bulk
        from butlers.modules.memory.content_authority import OWNER, classify_routing_context
        from butlers.roster_imports import roster_module

        pool, owner_id = owned
        jid = f"{_OWNER_DIGITS}@s.whatsapp.net"
        contact = await resolve_contact_by_channel(pool, "whatsapp", jid)
        assert contact is not None and contact.entity_id == owner_id
        inject = roster_module("switchboard", "tools/identity/inject")
        assert inject._result_from_resolved_contact(contact, "whatsapp").is_owner
        assert (
            classify_routing_context({"source_entity_id": str(owner_id)}, owner_id).authority
            == OWNER
        )
        bulk = await resolve_contacts_by_channel_bulk(pool, [("whatsapp", jid)])
        assert bulk[("whatsapp", jid)].entity_id == owner_id
        assert (await _resolve_sender(pool, "whatsapp", jid))[0] == owner_id
        assert await ContactWeightResolver(pool).resolve("whatsapp", jid) == 1.0

    @pytest.mark.parametrize("digits", _LOOKALIKES)
    async def test_a_lookalike_sender_is_not_the_owner_anywhere(self, owned, digits) -> None:
        from butlers.connectors.discretion import ContactWeightResolver, WeightTier
        from butlers.core.break_through import _resolve_sender
        from butlers.identity import resolve_contact_by_channel, resolve_contacts_by_channel_bulk

        pool, owner_id = owned
        jid = f"{digits}@s.whatsapp.net"
        assert await resolve_contact_by_channel(pool, "whatsapp", jid) is None
        bulk = await resolve_contacts_by_channel_bulk(pool, [("whatsapp", jid)])
        assert bulk[("whatsapp", jid)] is None
        assert await _resolve_sender(pool, "whatsapp", jid) == (None, None)
        weight = await ContactWeightResolver(pool).resolve("whatsapp", jid)
        assert weight == WeightTier().unknown

    async def test_a_local_number_contact_still_resolves_fuzzily(self, owned) -> None:
        from butlers.identity import resolve_contact_by_channel

        pool, owner_id = owned
        friend = await pool.fetchval(
            "INSERT INTO public.entities (canonical_name, roles) VALUES ('Friend', '{}') "
            "RETURNING id"
        )
        await pool.execute(
            """INSERT INTO relationship.entity_facts
                   (subject, predicate, object, object_kind, src, "primary", validity)
               VALUES ($1, 'has-phone', '+65 9123 4567', 'literal', 'test', false, 'active')""",
            friend,
        )
        contact = await resolve_contact_by_channel(pool, "whatsapp", "6591234567@s.whatsapp.net")
        assert contact is not None and contact.entity_id == friend
        contact = await resolve_contact_by_channel(pool, "whatsapp", "91234567@s.whatsapp.net")
        assert contact is not None and contact.entity_id == friend


def test_two_schemas_downgrade_restores_the_old_rule_only_when_the_last_one_leaves(fresh_db):
    """The resolver is shared; one schema leaving core_393 must not loosen it for its peer."""
    import asyncio

    from alembic import command
    from butlers.migrations import _build_alembic_config

    url = fresh_db("core")
    peer = _build_alembic_config(url, chains=["core"], target_schema="general")
    first = _build_alembic_config(url, chains=["core"])

    def body(sync_url: str) -> str:
        import psycopg2

        with psycopg2.connect(sync_url.replace("postgresql+psycopg2://", "postgresql://")) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_get_functiondef('public.resolve_owner_triple(text, text[])'"
                    "::regprocedure)"
                )
                return cur.fetchone()[0]

    def is_exact() -> bool:
        return "= normalized.digits" in body(url)

    asyncio.run(asyncio.to_thread(command.upgrade, peer, "core@head"))
    assert is_exact()
    asyncio.run(asyncio.to_thread(command.downgrade, first, "core_392"))
    assert is_exact(), "a peer schema still at core_393 keeps the exact rule"
    asyncio.run(asyncio.to_thread(command.downgrade, peer, "core_392"))
    assert not is_exact(), "the last schema out restores core_296's suffix rule"
    asyncio.run(asyncio.to_thread(command.upgrade, first, "core@head"))
    assert is_exact()


@pytest.mark.db
@pytest.mark.asyncio(loop_scope="session")
class TestBrokerAgainstTheRealDefiner:
    """The broker's recipient rule reads the shared definer, not a copy of it."""

    @pytest.mark.parametrize("digits", (_OWNER_DIGITS, *_LOOKALIKES))
    async def test_whatsapp_recipient_classification(self, owned, digits) -> None:
        from butlers.capability_broker.recipients import classify_recipients
        from butlers.core.tool_catalog import RecipientParameters
        from tests.capability_broker.helpers import capability

        pool, _ = owned
        cap = capability(
            "whatsapp_send_message",
            "communicate",
            "whatsapp",
            recipient_params=RecipientParameters(argument_names=("recipient",)),
        )
        args = {"recipient": f"{digits}@s.whatsapp.net"}
        async with pool.acquire() as connection:
            expected = "owner" if digits == _OWNER_DIGITS else "non_owner"
            assert await classify_recipients(connection, cap, args) == expected
