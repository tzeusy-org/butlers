"""Asked for your time: the hold sweep and stale-ask condition (bu-5ii4gj.8 S2).

A supervised dashboard-api loop that asks the butler owning the time-ask ledger to run one
deterministic pass (``calendar_time_ask_sweep``: expire, release holds, mark lost slots, close an
ask the owner booked elsewhere), then reconciles one ``public.owner_conditions`` episode per
offered ask whose every slot is lost under source ``calendar:time_ask_stale``. No model, no
message.

Why here and not in the butler: deleting a hold needs that butler's provider, so the pass itself
runs there; the condition ledger and tick health are the dashboard-api's, as for the sibling
calendar jobs.

Completeness
------------
A tick reconciles only after a complete pass. A butler that cannot be reached, a tool that errors,
or a pass that reports ``complete=false`` (a read failed) reconciles nothing and marks the tick
incomplete, so health never reads a partial tick as clean and a condition is never resolved by
omission.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from butlers.api.db import DatabaseManager
from butlers.core.job_health import mark_tick_incomplete, record_tick
from butlers.core.owner_conditions import Observation, compute_fingerprint, reconcile_snapshot

logger = logging.getLogger(__name__)

CONDITION_SOURCE = "calendar:time_ask_stale"
IDENTITY_VERSION = 1
INITIAL_GRACE_S = 0.0
DEFAULT_CHECK_INTERVAL_S = 600
TIME_ASK_BUTLER = "relationship"


def fingerprint(ask_id: str) -> str:
    return compute_fingerprint(CONDITION_SOURCE, IDENTITY_VERSION, {"ask_id": ask_id})


def build_observations(stale_ask_ids: list[str]) -> list[Observation]:
    """One observation per ask whose every offered slot is lost. Carries ids only, no names."""
    return [
        Observation(
            fingerprint=fingerprint(ask_id),
            identity_version=IDENTITY_VERSION,
            summary="Every time you offered for an ask is taken",
            metadata={"butler": TIME_ASK_BUTLER, "ask_id": ask_id},
        )
        for ask_id in sorted(set(stale_ask_ids))
    ]


def _skip(reason: str) -> dict[str, Any]:
    mark_tick_incomplete()
    logger.warning("calendar time asks: tick not reconciled (%s)", reason)
    return {"reconciled": False, "reason": reason}


async def run_calendar_time_asks_check(db: DatabaseManager, call_tool: Any) -> dict[str, Any]:
    """One tick: sweep through the butler, then reconcile the stale-ask conditions. Never raises.

    ``call_tool(butler, tool, arguments)`` is the MCP call; injected so the tick is testable.
    """
    try:
        pool = db.pool("switchboard")
    except KeyError:
        return _skip("no_pool")
    try:
        swept = await call_tool(TIME_ASK_BUTLER, "calendar_time_ask_sweep", {})
    except Exception:
        logger.warning("calendar time asks: sweep call failed", exc_info=True)
        return _skip("sweep_unavailable")
    if not isinstance(swept, dict) or swept.get("status") == "error":
        return _skip("sweep_refused")
    # The orphan listing is separate: it feeds no condition, so only ``complete`` gates reconciling.
    complete = swept.get("complete") is True
    if not complete or swept.get("orphans_complete") is False:
        mark_tick_incomplete()
    try:
        transitions = await reconcile_snapshot(
            pool,
            source=CONDITION_SOURCE,
            observations=build_observations(list(swept.get("stale_ask_ids") or [])),
            snapshot_complete=complete,
            initial_grace_seconds=INITIAL_GRACE_S,
        )
    except Exception:
        logger.warning("calendar time asks: reconciliation failed", exc_info=True)
        return _skip("reconcile_failed")
    return {
        "reconciled": True,
        "complete": complete,
        "orphans_complete": swept.get("orphans_complete") is not False,
        "converted": swept.get("converted", 0),
        "expired": swept.get("expired", 0),
        "booked_elsewhere": swept.get("booked_elsewhere", 0),
        "lost": swept.get("lost", 0),
        "released": swept.get("released", 0),
        "pending": swept.get("pending", 0),
        "orphans_deleted": swept.get("orphans_deleted", 0),
        "orphans_pending": swept.get("orphans_pending", 0),
        "transitions": [t.transition for t in transitions],
    }


async def run_calendar_time_asks_loop(
    db: DatabaseManager, call_tool: Any, *, interval_s: float = DEFAULT_CHECK_INTERVAL_S
) -> None:
    """Run :func:`run_calendar_time_asks_check` every ``interval_s`` until cancelled."""
    if interval_s <= 0:
        raise ValueError(f"interval_s must be a positive number, got {interval_s!r}")
    while True:
        await asyncio.sleep(interval_s)
        try:
            summary = await run_calendar_time_asks_check(db, call_tool)
            await record_tick(failed=not summary["reconciled"])
            logger.info("calendar_time_asks_check: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception:
            await record_tick(failed=True)
            logger.exception("calendar_time_asks_check: tick failed")


__all__ = [
    "CONDITION_SOURCE",
    "build_observations",
    "run_calendar_time_asks_check",
    "run_calendar_time_asks_loop",
]
