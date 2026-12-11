"""Real-Postgres: a retired butler's legacy liveness episode resolves on the signal. [bu-h1b5un]"""

from __future__ import annotations

import shutil
import uuid

import asyncpg
import pytest

from butlers.api.deps import DiscoveryDiagnostics


def _cycle(complete: bool, unready: dict[str, str], *, expected: int = 13, paused=()):
    from butlers.core.control_plane_identity import ShadowCycle, UnreadyDaemon

    daemons = tuple(
        UnreadyDaemon(name, category, "paused" if name in paused else "active")
        for name, category in unready.items()
    )
    recorded = expected if complete else expected - 1
    return ShadowCycle(complete, expected, recorded, 0, expected - len(daemons), daemons)


async def _seed_legacy_liveness(pool: asyncpg.Pool, butler: str) -> str:
    from butlers.core.infra_conditions import Observation, reconcile_snapshot

    fingerprint = uuid.uuid4().hex * 2
    await reconcile_snapshot(
        pool,
        source="infra_state",
        observations=[
            Observation(
                fingerprint=fingerprint,
                summary=f"Butler '{butler}' heartbeat is stale",
                metadata={
                    "exception_type": "ButlerHeartbeatStale",
                    "source_butler": butler,
                    "call_site": f"butler_heartbeat:{butler}",
                },
            )
        ],
        snapshot_complete=False,
        initial_grace_seconds=3600,
    )
    return fingerprint


docker_available = shutil.which("docker") is not None
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(not docker_available, reason="Docker not available"),
]

_ROSTER = frozenset({"health", "finance", "general"})


@pytest.fixture
async def switchboard_pool(db) -> asyncpg.Pool:
    return await db("core", "switchboard", schemas={"switchboard": "switchboard"}, max_size=4)


async def _state_and_reason(pool: asyncpg.Pool, fingerprint: str) -> tuple[str, str | None]:
    row = await pool.fetchrow(
        "SELECT state, metadata->>'resolution_reason' AS reason "
        "FROM public.infra_conditions WHERE fingerprint = $1",
        fingerprint,
    )
    return row["state"], row["reason"]


async def test_retired_butler_resolves_once_and_skipped_config_keeps_it_open(
    switchboard_pool: asyncpg.Pool, monkeypatch
) -> None:
    from butlers.core.fleet_conditions import reconcile_fleet_condition

    monkeypatch.setenv("BUTLERS_FLEET_CONDITION_HANDOFF", "1")
    fingerprint = await _seed_legacy_liveness(switchboard_pool, "retired")

    dirty = DiscoveryDiagnostics(
        roster_found=True, directories=frozenset(_ROSTER), failed=frozenset({"broken"})
    )
    await reconcile_fleet_condition(
        switchboard_pool, _cycle(True, {}, expected=3), _ROSTER, dirty.is_retired
    )
    assert (await _state_and_reason(switchboard_pool, fingerprint))[0] != "resolved"

    present = DiscoveryDiagnostics(roster_found=True, directories=frozenset({*_ROSTER, "retired"}))
    await reconcile_fleet_condition(
        switchboard_pool, _cycle(True, {}, expected=3), _ROSTER, present.is_retired
    )
    assert (await _state_and_reason(switchboard_pool, fingerprint))[0] != "resolved"

    clean = DiscoveryDiagnostics(roster_found=True, directories=frozenset(_ROSTER))
    await reconcile_fleet_condition(
        switchboard_pool, _cycle(True, {}, expected=3), _ROSTER, clean.is_retired
    )
    assert await _state_and_reason(switchboard_pool, fingerprint) == (
        "resolved",
        "butler_retired_from_roster",
    )

    await reconcile_fleet_condition(
        switchboard_pool, _cycle(True, {}, expected=3), _ROSTER, clean.is_retired
    )
    assert await _state_and_reason(switchboard_pool, fingerprint) == (
        "resolved",
        "butler_retired_from_roster",
    )
