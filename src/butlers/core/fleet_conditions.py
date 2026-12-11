"""Independent fleet conditions controller.

Runs from the dashboard process after each shadow-observer cycle, recording
the common-cause fleet liveness condition and resolving superseded legacy
per-butler liveness conditions once a complete cycle is healthy.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any, Final

from butlers.core.control_plane_identity import ShadowCycle
from butlers.core.infra_conditions import (
    ConditionTransition,
    Observation,
    compute_fingerprint,
    reconcile_snapshot,
    resolve_condition,
)
from butlers.core.job_health import mark_tick_incomplete

logger = logging.getLogger(__name__)

FLEET_SOURCE: Final[str] = "control_plane_fleet"
IDENTITY_VERSION: Final[int] = 1
FLEET_FINGERPRINT: Final[str] = compute_fingerprint(
    FLEET_SOURCE, IDENTITY_VERSION, {"condition": "receiver_fleet_unready"}
)

LEGACY_LIVENESS_EXCEPTION_TYPE: Final[str] = "ButlerHeartbeatStale"
_LEGACY_SOURCE: Final[str] = "infra_state"
_HANDOFF_ENV: Final[str] = "BUTLERS_FLEET_CONDITION_HANDOFF"
_CONDITION_INITIAL_GRACE_S: Final[float] = 3600.0
_MAX_AFFECTED_EVIDENCE: Final[int] = 100

_ACTIVE_ATTENTION_CONDITIONS_SQL: Final[str] = """
    SELECT id FROM public.infra_conditions
    WHERE state IN ('open', 'aging')
      AND source = $1 AND fingerprint = $2
    ORDER BY first_detected_at
"""
_APPEND_ATTENTION_SQL: Final[str] = "SELECT public.append_runtime_attention_condition($1)"

_ACTIVE_LEGACY_LIVENESS_SQL: Final[str] = """
    SELECT id, fingerprint, summary, metadata, metadata->>'source_butler' AS butler
    FROM public.infra_conditions
    WHERE source = $1 AND state IN ('open', 'aging')
      AND metadata->>'exception_type' = $2
    ORDER BY first_detected_at
"""


def fleet_condition_handoff_enabled() -> bool:
    return os.environ.get(_HANDOFF_ENV) == "1"


async def active_legacy_liveness_conditions(pool: Any) -> list[Any]:
    """Return open per-butler liveness episodes the fleet condition supersedes."""
    return list(
        await pool.fetch(
            _ACTIVE_LEGACY_LIVENESS_SQL, _LEGACY_SOURCE, LEGACY_LIVENESS_EXCEPTION_TYPE
        )
    )


async def reconcile_fleet_condition(
    pool: Any,
    cycle: ShadowCycle,
    expected_names: frozenset[str],
    is_retired: Callable[[str], bool] | None = None,
) -> list[ConditionTransition]:
    """Record one fleet condition from a receiver cycle; resolve only on complete health."""
    affected = sorted(
        (d for d in cycle.unready if d.policy_state != "paused"), key=lambda d: d.name
    )
    unready_names = {d.name for d in cycle.unready}
    legacy = await active_legacy_liveness_conditions(pool)

    if cycle.complete and fleet_condition_handoff_enabled():
        for row in legacy:
            if row["butler"] in expected_names and row["butler"] not in unready_names:
                await resolve_condition(
                    pool,
                    source=_LEGACY_SOURCE,
                    fingerprint=row["fingerprint"],
                    resolution_metadata={
                        "resolution_reason": "complete_receiver_snapshot_healthy",
                        "fleet_condition_fingerprint": FLEET_FINGERPRINT,
                    },
                )
            elif (
                row["butler"] is not None
                and row["butler"] not in expected_names
                and is_retired is not None
                and is_retired(row["butler"])
            ):
                await resolve_condition(
                    pool,
                    source=_LEGACY_SOURCE,
                    fingerprint=row["fingerprint"],
                    resolution_metadata={
                        "resolution_reason": "butler_retired_from_roster",
                        "fleet_condition_fingerprint": FLEET_FINGERPRINT,
                    },
                )

    if not affected and not cycle.complete:
        return []
    observations = []
    if affected:
        names = [d.name for d in affected]
        observations.append(
            Observation(
                fingerprint=FLEET_FINGERPRINT,
                summary=(
                    f"{len(affected)} of {cycle.expected_count} expected daemons are not "
                    f"receiver-ready: {', '.join(names)}"
                )[:500],
                metadata={
                    "affected": [
                        {"name": d.name, "category": d.category, "policy_state": d.policy_state}
                        for d in affected[:_MAX_AFFECTED_EVIDENCE]
                    ],
                    "affected_count": len(affected),
                    "expected_count": cycle.expected_count,
                    "snapshot_complete": cycle.complete,
                    "linked_legacy_conditions": [
                        {"condition_id": str(row["id"]), "butler": row["butler"]}
                        for row in legacy[:_MAX_AFFECTED_EVIDENCE]
                    ],
                },
                identity_version=IDENTITY_VERSION,
            )
        )
    return await reconcile_snapshot(
        pool,
        source=FLEET_SOURCE,
        observations=observations,
        snapshot_complete=cycle.complete,
        initial_grace_seconds=_CONDITION_INITIAL_GRACE_S,
    )


async def append_due_condition_attention(pool: Any, producer: Any) -> list[Any]:
    """Append or repair one attention episode per active paging condition."""
    rows = await pool.fetch(
        _ACTIVE_ATTENTION_CONDITIONS_SQL,
        FLEET_SOURCE,
        FLEET_FINGERPRINT,
    )
    episodes: list[Any] = []
    for row in rows:
        try:
            episodes.append(await producer.fetchval(_APPEND_ATTENTION_SQL, row["id"]))
        except Exception as exc:  # noqa: BLE001 - reduced to a typed log
            mark_tick_incomplete()
            logger.warning(
                "Fleet condition controller: attention append failed (category=%s)",
                type(exc).__name__,
            )
    return episodes


async def run_controller_pass(
    pool: Any,
    policy_reader: Any,
    cycle: ShadowCycle,
    expected_names: frozenset[str],
    is_retired: Callable[[str], bool] | None = None,
) -> None:
    """Reconcile fleet liveness and append due attention."""
    try:
        await reconcile_fleet_condition(pool, cycle, expected_names, is_retired)
    except Exception:
        mark_tick_incomplete()
        logger.exception("Fleet condition controller: fleet reconciliation failed")
    try:
        await append_due_condition_attention(pool, policy_reader)
    except Exception:
        mark_tick_incomplete()
        logger.exception("Fleet condition controller: attention append failed")


def controller_after_cycle(
    pool: Any,
    configs: list[Any],
    is_retired: Callable[[str], bool] | None = None,
) -> Callable[[Any, ShadowCycle], Awaitable[None]]:
    """Bind the controller to the exact Git roster for the observer's ``after_cycle``."""
    expected_names = frozenset(config.name for config in configs)

    async def after_cycle(policy_reader: Any, cycle: ShadowCycle) -> None:
        await run_controller_pass(pool, policy_reader, cycle, expected_names, is_retired)

    return after_cycle
