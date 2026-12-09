"""The one place a goal runtime's broker and its domain parking are built together.

``Broker`` records an invited attendee's keyed ref and ``ApprovalsParking`` reads it back through
the calendar domain, so both must hold the same ``InviteKey``. The key is resolved here once from
the shared credential store (``INVITE_ATTENDEE_REF_KEY``, ``env_fallback=False``) and handed to
both constructors; with no key both stay without one and the invite feature fails closed
(bu-dhloi1.305.5, calendar-invite-await task 2.4a).

Nothing in the product calls this yet: the go-live wiring that builds the runtime is the owner-gated
cutover, which should construct its broker through ``build_goal_broker`` so the two cannot differ.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from butlers.core.invite_ref import resolve_invite_key

from .domains import ApprovalsParking
from .service import Broker


async def build_goal_broker(
    pool: Any,
    catalog: Any,
    signer: Any,
    *,
    domain_pools: Mapping[str, Any],
    credential_store: object,
    forwarder: Any = None,
    **broker_options: Any,
) -> Broker:
    """A ``Broker`` and its ``ApprovalsParking`` sharing one resolved invite key (or none)."""
    key = await resolve_invite_key(credential_store)
    domains = ApprovalsParking(domain_pools, forwarder, invite_key=key)
    return Broker(pool, catalog, domains, signer, invite_key=key, **broker_options)
