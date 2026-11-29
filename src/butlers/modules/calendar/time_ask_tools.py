"""Owner-only time-ask tools the dashboard calls (bu-5ii4gj.8 S1).

Three deterministic tools over the ledger in ``time_asks``: preview (open or refresh a draft and
return three spread slots with the copy text), offer (place the private holds, mark offered) and
withdraw (release the holds). They send nothing, book nothing and write no attendee: the owner
copies the rendered text. Declared ``administer`` with owner authority in the presentation
inventory, so no model context holds them.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from . import time_ask_sweep, time_asks

if TYPE_CHECKING:
    from . import CalendarModule


def register_time_ask_tools(
    module: CalendarModule, mcp: Any, _tool: Callable[..., Any], butler_name: str
) -> None:
    @_tool("core")
    async def calendar_time_ask_preview(
        counterparty_entity_id: str,
        duration_minutes: int,
        window_start: datetime,
        window_end: datetime,
        mode: str = "unspecified",
        constraints: dict[str, Any] | None = None,
        ask_id: str | None = None,
    ) -> dict[str, Any]:
        """Open (or refresh) a draft time ask and return three spread-out slots plus the copy text.

        Writes only the ledger row. Refuses an unresolved, ``no_contact`` or ``deceased``
        counterparty and a full ledger with a typed reason; ``available=false`` when free/busy
        cannot be read. No hold is placed and nothing is sent.
        """
        return await time_asks.preview(
            module,
            counterparty_entity_id=uuid.UUID(counterparty_entity_id),
            duration_minutes=duration_minutes,
            window_start=window_start,
            window_end=window_end,
            mode=mode,
            constraints=constraints,
            ask_id=uuid.UUID(ask_id) if ask_id else None,
        )

    @_tool("core")
    async def calendar_time_ask_offer(
        ask_id: str, slot_set_digest: str, version: int
    ) -> dict[str, Any]:
        """Place one private tentative hold per previewed slot on the Butlers calendar.

        Recomputes the slots first: a changed calendar returns ``status="stale"`` with the new
        slots and writes nothing. A failed hold leaves the ask a draft; a retry completes only the
        missing holds. No attendee, no message, no primary-calendar write.
        """
        return await time_asks.offer(
            module,
            ask_id=uuid.UUID(ask_id),
            slot_set_digest=slot_set_digest,
            version=version,
        )

    @_tool("core")
    async def calendar_time_ask_withdraw(ask_id: str, version: int) -> dict[str, Any]:
        """Withdraw an open ask and delete its placed holds (a failed delete stays pending)."""
        return await time_asks.withdraw(module, ask_id=uuid.UUID(ask_id), version=version)

    @_tool("core")
    async def calendar_time_ask_sweep() -> dict[str, Any]:
        """Run one expiry, release and lost-detection pass over the time-ask ledger.

        Deterministic: deletes holds of expired or closed asks, marks slots lost, closes an ask the
        owner booked elsewhere. Reports ``complete=false`` when a read failed, so the caller never
        treats a partial pass as clean. Sends nothing.
        """
        return await time_ask_sweep.sweep(module)
