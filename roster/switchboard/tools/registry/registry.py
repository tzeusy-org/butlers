"""Butler registry — registration, listing, and discovery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg

from butlers.core.control_plane_identity import ExpectedDaemon, expected_from_roster
from butlers.core.liveness import CLOCK_SKEW_TOLERANCE, is_liveness_stale
from butlers.core.mcp_urls import runtime_mcp_url

logger = logging.getLogger(__name__)

ELIGIBILITY_ACTIVE = "active"
ELIGIBILITY_STALE = "stale"
ELIGIBILITY_QUARANTINED = "quarantined"
_ELIGIBILITY_STATES = frozenset(
    {
        ELIGIBILITY_ACTIVE,
        ELIGIBILITY_STALE,
        ELIGIBILITY_QUARANTINED,
    }
)

AGENT_TYPE_BUTLER = "butler"
AGENT_TYPE_STAFFER = "staffer"
_AGENT_TYPES = frozenset({AGENT_TYPE_BUTLER, AGENT_TYPE_STAFFER})

DEFAULT_LIVENESS_TTL_SECONDS = 300
DEFAULT_ROUTE_CONTRACT_VERSION = 1
_RECEIVER_ROUTE_CUTOVER_ENV = "BUTLERS_RECEIVER_DERIVED_ROUTE_CUTOVER"


def receiver_route_cutover_enabled() -> bool:
    """Use the separated receiver observations for route admission."""
    return os.environ.get(_RECEIVER_ROUTE_CUTOVER_ENV) == "1"


@dataclass(frozen=True)
class ControlPlaneTargetDecision:
    """Read-only route admission facts from L1, with no legacy projection write."""

    state: str  # ready | stale | denied
    reason: str
    expected: ExpectedDaemon
    endpoint_url: str | None = None
    boot_epoch: int | None = None
    boot_instance_id: uuid.UUID | None = None
    healthy_observed_at: datetime | None = None
    state_updated_at: datetime | None = None


def expected_route_target(
    name: str,
    *,
    required_capability: str | None = None,
    route_contract_version: int = DEFAULT_ROUTE_CONTRACT_VERSION,
) -> ExpectedDaemon | None:
    """Resolve exact Git authority, never a daemon-authored capability or URL."""
    from butlers.config import list_butlers

    configs = list_butlers()
    targets = expected_from_roster(configs)
    for config, target in zip(configs, targets, strict=True):
        if target.name != name:
            continue
        if not (
            config.runtime_seed.route_contract_min
            <= route_contract_version
            <= config.runtime_seed.route_contract_max
        ):
            return None
        allowed = set(config.modules) | {"trigger"}
        if required_capability and required_capability not in allowed:
            return None
        return target

    # Unified Super-Butler mode: resolve enabled domain plugin names to the
    # hosting Super-Butler (e.g. ``jarvis``) while preserving capability checks.
    from butlers.plugins import discover_plugins

    plugins_by_name = {plugin.name: plugin for plugin in discover_plugins() if plugin.enabled}
    plugin = plugins_by_name.get(name)
    if plugin is not None:
        for config, target in zip(configs, targets, strict=True):
            configured_plugins = getattr(config, "plugins", ()) or ()
            if not configured_plugins:
                continue
            if "*" not in configured_plugins and name not in configured_plugins:
                continue
            if f"!{name}" in configured_plugins:
                continue
            if not (
                config.runtime_seed.route_contract_min
                <= route_contract_version
                <= config.runtime_seed.route_contract_max
            ):
                return None
            allowed = set(config.modules) | set(plugin.config.modules) | {"trigger"}
            if required_capability and required_capability not in allowed:
                return None
            from dataclasses import replace

            return replace(target, name=name)
    return None


async def resolve_control_plane_target(
    pool: asyncpg.Pool,
    expected: ExpectedDaemon,
    *,
    required_capability: str | None = None,
    route_contract_version: int = DEFAULT_ROUTE_CONTRACT_VERSION,
) -> ControlPlaneTargetDecision:
    """Read separated policy/observation and select the Git-roster endpoint.

    This is the same effect-free resolver used by the prospective route cutover
    and the internal preflight.  In particular, it never calls the legacy
    resolver, which reconciles and writes ``eligibility_state`` on reads.
    """
    row = await pool.fetchrow(
        """
        SELECT c.name, c.policy_state, c.observed_state, c.boot_instance_id,
               c.boot_epoch, c.observed_boot_epoch, c.healthy_observed_at,
               c.route_compatible, c.accepting_routes, c.updated_at,
               r.liveness_ttl_seconds, r.route_contract_min, r.route_contract_max,
               r.capabilities, clock_timestamp() AS server_now
        FROM switchboard.butler_registry_control_plane AS c
        JOIN switchboard.butler_registry AS r USING (name)
        WHERE c.name = $1
        """,
        expected.name,
    )
    if row is None:
        return ControlPlaneTargetDecision("denied", "missing_target", expected)
    facts = dict(row)
    if facts.get("name") != expected.name or facts.get("policy_state") not in {
        "active",
        "paused",
        "quarantined",
        "review_required",
    }:
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)
    if facts["policy_state"] != "active":
        return ControlPlaneTargetDecision("denied", "policy_denied", expected)

    minimum, maximum = facts.get("route_contract_min"), facts.get("route_contract_max")
    if (
        type(minimum) is not int
        or type(maximum) is not int
        or not minimum <= route_contract_version <= maximum
    ):
        return ControlPlaneTargetDecision("denied", "incompatible", expected)
    if facts.get("route_compatible") is False:
        return ControlPlaneTargetDecision("denied", "incompatible", expected)
    if facts.get("accepting_routes") is False:
        return ControlPlaneTargetDecision("denied", "not_accepting", expected)
    if facts.get("route_compatible") not in (True, None) or facts.get("accepting_routes") not in (
        True,
        None,
    ):
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)
    capabilities = facts.get("capabilities")
    if isinstance(capabilities, str):
        try:
            capabilities = json.loads(capabilities)
        except json.JSONDecodeError:
            capabilities = None
    if not isinstance(capabilities, list) or any(not isinstance(v, str) for v in capabilities):
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)
    if required_capability and required_capability.lower() not in {
        value.lower() for value in capabilities
    }:
        return ControlPlaneTargetDecision("denied", "missing_capability", expected)

    epoch = facts.get("boot_epoch")
    instance_id = facts.get("boot_instance_id")
    ttl = facts.get("liveness_ttl_seconds")
    server_now = facts.get("server_now")
    healthy_at = facts.get("healthy_observed_at")
    if (
        type(epoch) is not int
        or epoch <= 0
        or not isinstance(instance_id, uuid.UUID)
        or instance_id.version != 7
        or type(ttl) is not int
        or ttl <= 0
        or not isinstance(server_now, datetime)
        or server_now.tzinfo is None
        or (
            healthy_at is not None
            and (not isinstance(healthy_at, datetime) or healthy_at.tzinfo is None)
        )
    ):
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)
    if healthy_at is not None and healthy_at > server_now:
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)
    if facts.get("observed_state") not in {"healthy", "stale", "unavailable", "observer_unknown"}:
        return ControlPlaneTargetDecision("denied", "invalid_record", expected)

    ready = (
        facts.get("observed_state") == "healthy"
        and facts.get("observed_boot_epoch") == epoch
        and facts.get("route_compatible") is True
        and facts.get("accepting_routes") is True
        and healthy_at is not None
        and (server_now - healthy_at).total_seconds() <= ttl
    )
    return ControlPlaneTargetDecision(
        "ready" if ready else "stale",
        "ready" if ready else "stale_observation",
        expected,
        endpoint_url=runtime_mcp_url(expected.port),
        boot_epoch=epoch,
        boot_instance_id=instance_id,
        healthy_observed_at=healthy_at,
        state_updated_at=facts.get("updated_at"),
    )


async def list_control_plane_candidates(
    pool: asyncpg.Pool, *, butler_only: bool = False
) -> list[dict[str, Any]]:
    """List configured targets that pass non-health route gates.

    Stale observations remain candidates: the route dispatcher owns the one
    bounded recheck before a target call. Legacy eligibility is never read or
    reconciled here, and a registry row cannot introduce an unconfigured target.
    """
    from butlers.config import ButlerType, list_butlers

    configs = list_butlers()
    registered = {
        row["name"] for row in await pool.fetch("SELECT name FROM switchboard.butler_registry")
    }
    candidates: list[dict[str, Any]] = []
    for config, expected in zip(configs, expected_from_roster(configs), strict=True):
        if config.name not in registered or (butler_only and config.type != ButlerType.BUTLER):
            continue
        if not (
            config.runtime_seed.route_contract_min
            <= DEFAULT_ROUTE_CONTRACT_VERSION
            <= config.runtime_seed.route_contract_max
        ):
            continue
        decision = await resolve_control_plane_target(pool, expected)
        if decision.state == "denied":
            continue
        candidates.append(
            {
                "name": config.name,
                "description": config.description,
                "modules": list(config.modules),
                "agent_type": config.type.value,
            }
        )
    return candidates


def _normalize_string_list(raw: Any) -> list[str]:
    if raw is None:
        return []

    data = raw
    if isinstance(raw, str):
        candidate = raw.strip()
        if not candidate:
            return []
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            data = [candidate]

    if isinstance(data, dict):
        iterable = data.keys()
    elif isinstance(data, (list, tuple, set)):
        iterable = data
    else:
        return []

    values: list[str] = []
    for value in iterable:
        if not isinstance(value, str):
            continue
        cleaned = value.strip()
        if cleaned and cleaned not in values:
            values.append(cleaned)
    return values


def _normalize_positive_int(value: Any, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _normalize_eligibility_state(value: Any) -> str:
    normalized = str(value or ELIGIBILITY_ACTIVE).strip().lower()
    if normalized not in _ELIGIBILITY_STATES:
        return ELIGIBILITY_ACTIVE
    return normalized


def _derive_eligibility_state(
    row: dict[str, Any],
    *,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(UTC)
    explicit_state = _normalize_eligibility_state(row.get("eligibility_state"))

    if explicit_state == ELIGIBILITY_QUARANTINED or row.get("quarantined_at") is not None:
        return ELIGIBILITY_QUARANTINED

    # Canonical last_seen_at + liveness_ttl_seconds staleness formula, shared
    # with InfraStateSource's heartbeat-stale QA check (bu-dvzya) so the two
    # cannot quietly diverge.
    stale = is_liveness_stale(
        row.get("last_seen_at"),
        ttl_seconds=row.get("liveness_ttl_seconds"),
        now=now,
        clock_skew_tolerance=CLOCK_SKEW_TOLERANCE,
    )
    return ELIGIBILITY_STALE if stale else ELIGIBILITY_ACTIVE


def _transition_reason(previous_state: str, new_state: str) -> str:
    if previous_state == ELIGIBILITY_QUARANTINED and new_state == ELIGIBILITY_ACTIVE:
        return "re_registered"
    if previous_state == ELIGIBILITY_STALE and new_state == ELIGIBILITY_ACTIVE:
        return "health_restored"
    if new_state == ELIGIBILITY_STALE:
        return "ttl_expired"
    if new_state == ELIGIBILITY_QUARANTINED:
        return "quarantined"
    return "eligibility_state_changed"


def _normalize_route_contract_bounds(
    route_contract_min: Any,
    route_contract_max: Any,
) -> tuple[int, int]:
    min_version = _normalize_positive_int(
        route_contract_min,
        default=DEFAULT_ROUTE_CONTRACT_VERSION,
    )
    max_version = _normalize_positive_int(
        route_contract_max,
        default=min_version,
    )
    if max_version < min_version:
        max_version = min_version
    return min_version, max_version


def _is_route_contract_compatible(
    row: dict[str, Any],
    *,
    route_contract_version: int,
) -> bool:
    min_version, max_version = _normalize_route_contract_bounds(
        row.get("route_contract_min"),
        row.get("route_contract_max"),
    )
    return min_version <= route_contract_version <= max_version


def _supports_capability(
    row: dict[str, Any],
    *,
    required_capability: str | None,
) -> bool:
    if required_capability in (None, ""):
        return True

    advertised = {cap.lower() for cap in _normalize_string_list(row.get("capabilities"))}
    if not advertised:
        # Back-compat: permissive when legacy rows do not advertise capabilities.
        return True
    return required_capability.lower() in advertised


async def _audit_eligibility_transition(
    pool: asyncpg.Pool,
    *,
    name: str,
    previous_state: str,
    new_state: str,
    reason: str,
    previous_last_seen_at: datetime | None,
    new_last_seen_at: datetime | None,
    observed_at: datetime,
) -> None:
    # Schema-qualified: this runs inside resolve_routing_target()'s call chain,
    # which deliver()'s cross-butler delivery path invokes against pools whose
    # search_path may not include the switchboard schema (e.g. secrets_lifecycle
    # on a public-only pool) — a bare reference must not depend on caller scope.
    try:
        await pool.execute(
            """
            INSERT INTO switchboard.butler_registry_eligibility_log (
                butler_name,
                previous_state,
                new_state,
                reason,
                previous_last_seen_at,
                new_last_seen_at,
                observed_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            name,
            previous_state,
            new_state,
            reason,
            previous_last_seen_at,
            new_last_seen_at,
            observed_at,
        )
    except asyncpg.UndefinedTableError:
        logger.debug(
            "butler_registry_eligibility_log missing; skipping transition audit insert",
            exc_info=True,
        )


async def _reconcile_eligibility_state(
    pool: asyncpg.Pool,
    row: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    previous_state = _normalize_eligibility_state(row.get("eligibility_state"))
    current_state = _derive_eligibility_state(row, now=now)
    row["eligibility_state"] = current_state

    if current_state == previous_state:
        return row

    # Schema-qualified — see resolve_routing_target()'s docstring note above.
    await pool.execute(
        """
        UPDATE switchboard.butler_registry
        SET eligibility_state = $2,
            eligibility_updated_at = $3
        WHERE name = $1
        """,
        row["name"],
        current_state,
        now,
    )
    row["eligibility_updated_at"] = now
    await _audit_eligibility_transition(
        pool,
        name=row["name"],
        previous_state=previous_state,
        new_state=current_state,
        reason=_transition_reason(previous_state, current_state),
        previous_last_seen_at=row.get("last_seen_at"),
        new_last_seen_at=row.get("last_seen_at"),
        observed_at=now,
    )
    return row


def _normalize_agent_type(value: Any) -> str:
    normalized = str(value or AGENT_TYPE_BUTLER).strip().lower()
    if normalized not in _AGENT_TYPES:
        return AGENT_TYPE_BUTLER
    return normalized


def _normalized_registry_row(row: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(row)
    normalized["modules"] = _normalize_string_list(normalized.get("modules"))
    normalized["capabilities"] = _normalize_string_list(normalized.get("capabilities"))
    min_version, max_version = _normalize_route_contract_bounds(
        normalized.get("route_contract_min"),
        normalized.get("route_contract_max"),
    )
    normalized["route_contract_min"] = min_version
    normalized["route_contract_max"] = max_version
    normalized["liveness_ttl_seconds"] = _normalize_positive_int(
        normalized.get("liveness_ttl_seconds"),
        default=DEFAULT_LIVENESS_TTL_SECONDS,
    )
    normalized["eligibility_state"] = _normalize_eligibility_state(
        normalized.get("eligibility_state")
    )
    normalized["agent_type"] = _normalize_agent_type(normalized.get("agent_type"))
    return normalized


def _record_to_dict(row: Any) -> dict[str, Any]:
    """Convert an asyncpg.Record (or dict) to a plain dict."""
    if isinstance(row, dict):
        return dict(row)

    try:
        return dict(row)
    except (TypeError, ValueError):
        return {}


async def register_butler(
    pool: asyncpg.Pool,
    name: str,
    endpoint_url: str,
    description: str | None = None,
    modules: list[str] | None = None,
    *,
    capabilities: list[str] | None = None,
    route_contract_min: int = DEFAULT_ROUTE_CONTRACT_VERSION,
    route_contract_max: int = DEFAULT_ROUTE_CONTRACT_VERSION,
    liveness_ttl_seconds: int = DEFAULT_LIVENESS_TTL_SECONDS,
    agent_type: str = AGENT_TYPE_BUTLER,
) -> None:
    """Register or update a butler in the registry.

    Parameters
    ----------
    agent_type:
        ``'butler'`` (default) or ``'staffer'``.  Staffers are excluded from
        user-message routing classification but remain reachable for
        butler-to-staffer routing via notify() and direct dispatch.
    """
    now = datetime.now(UTC)
    module_list = _normalize_string_list(modules or [])
    capability_values = capabilities if capabilities is not None else module_list
    capability_list = _normalize_string_list(capability_values)
    if "trigger" not in {cap.lower() for cap in capability_list}:
        capability_list.append("trigger")
    min_version, max_version = _normalize_route_contract_bounds(
        route_contract_min,
        route_contract_max,
    )
    ttl_seconds = _normalize_positive_int(
        liveness_ttl_seconds,
        default=DEFAULT_LIVENESS_TTL_SECONDS,
    )
    normalized_type = _normalize_agent_type(agent_type)

    existing = await pool.fetchrow(
        "SELECT eligibility_state, last_seen_at FROM switchboard.butler_registry WHERE name = $1",
        name,
    )
    previous_state = (
        _normalize_eligibility_state(existing["eligibility_state"])
        if existing is not None
        else None
    )
    previous_last_seen_at = existing["last_seen_at"] if existing is not None else None

    stored = await pool.fetchrow(
        """
        INSERT INTO switchboard.butler_registry (
            name,
            endpoint_url,
            description,
            modules,
            last_seen_at,
            eligibility_state,
            liveness_ttl_seconds,
            quarantined_at,
            quarantine_reason,
            route_contract_min,
            route_contract_max,
            capabilities,
            eligibility_updated_at,
            agent_type
        )
        VALUES (
            $1,
            $2,
            $3,
            $4::jsonb,
            $5,
            $6,
            $7,
            NULL,
            NULL,
            $8,
            $9,
            $10::jsonb,
            $11,
            $12
        )
        ON CONFLICT (name) DO UPDATE SET
            endpoint_url = EXCLUDED.endpoint_url,
            description = EXCLUDED.description,
            modules = EXCLUDED.modules,
            last_seen_at = EXCLUDED.last_seen_at,
            eligibility_state = EXCLUDED.eligibility_state,
            liveness_ttl_seconds = EXCLUDED.liveness_ttl_seconds,
            quarantined_at = NULL,
            quarantine_reason = NULL,
            route_contract_min = EXCLUDED.route_contract_min,
            route_contract_max = EXCLUDED.route_contract_max,
            capabilities = EXCLUDED.capabilities,
            eligibility_updated_at = EXCLUDED.eligibility_updated_at,
            agent_type = EXCLUDED.agent_type
        RETURNING eligibility_state, last_seen_at
        """,
        name,
        endpoint_url,
        description,
        module_list,
        now,
        ELIGIBILITY_ACTIVE,
        ttl_seconds,
        min_version,
        max_version,
        capability_list,
        now,
        normalized_type,
    )

    # sw_035's compatibility trigger can retain a restrictive operator policy
    # even though this legacy UPSERT requests "active".  Audit the committed
    # projection, not the request we attempted.
    stored_state = _normalize_eligibility_state(stored["eligibility_state"])
    if previous_state is not None and previous_state != stored_state:
        await _audit_eligibility_transition(
            pool,
            name=name,
            previous_state=previous_state,
            new_state=stored_state,
            reason=_transition_reason(previous_state, stored_state),
            previous_last_seen_at=previous_last_seen_at,
            new_last_seen_at=stored["last_seen_at"],
            observed_at=now,
        )


async def register_boot(
    pool: asyncpg.Pool,
    name: str,
    instance_id: uuid.UUID,
) -> int:
    """Commit a successor epoch through the role-bound database operation."""
    return int(
        await pool.fetchval(
            "SELECT public.register_butler_boot($1, $2)",
            name,
            instance_id,
        )
    )


async def reserve_probe(pool: asyncpg.Pool, name: str) -> tuple[int, int] | None:
    """Reserve one database-owned sequence for a receiver observation."""
    row = await pool.fetchrow(
        "SELECT boot_epoch, probe_sequence FROM public.reserve_butler_probe($1)",
        name,
    )
    if row is None:
        return None
    return int(row["boot_epoch"]), int(row["probe_sequence"])


async def record_probe(
    pool: asyncpg.Pool,
    name: str,
    *,
    boot_epoch: int,
    probe_sequence: int,
    healthy: bool,
    compatible: bool | None,
    accepting: bool | None,
    failure_class: str | None = None,
) -> bool:
    """Record a fenced attempt without accepting caller-authored timestamps."""
    return bool(
        await pool.fetchval(
            "SELECT public.record_butler_probe($1, $2, $3, $4, $5, $6, $7)",
            name,
            boot_epoch,
            probe_sequence,
            healthy,
            compatible,
            accepting,
            failure_class,
        )
    )


async def set_operator_policy(pool: asyncpg.Pool, name: str, policy: str) -> str:
    """Set server-attributed policy and return the legacy eligibility projection."""
    return str(
        await pool.fetchval(
            "SELECT public.set_butler_registry_policy($1, $2)",
            name,
            policy,
        )
    )


async def get_control_plane_state(pool: asyncpg.Pool, name: str) -> dict[str, Any] | None:
    """Read separated facts alongside the unchanged legacy route projection."""
    row = await pool.fetchrow(
        """
        SELECT c.*, r.eligibility_state AS legacy_eligibility_state
        FROM switchboard.butler_registry_control_plane AS c
        JOIN switchboard.butler_registry AS r USING (name)
        WHERE c.name = $1
        """,
        name,
    )
    return dict(row) if row is not None else None


async def resolve_routing_target(
    pool: asyncpg.Pool,
    name: str,
    *,
    required_capability: str | None = None,
    route_contract_version: int = DEFAULT_ROUTE_CONTRACT_VERSION,
    allow_stale: bool = False,
    allow_quarantined: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    # Schema-qualified: resolve_routing_target() is on deliver()'s cross-butler
    # delivery path (called via route()), invoked against pools whose
    # search_path may not include the switchboard schema (e.g.
    # secrets_lifecycle on a public-only pool) — a bare reference silently
    # resolves to nothing instead of finding the row.
    row = await pool.fetchrow(
        """
        SELECT
            name,
            endpoint_url,
            description,
            modules,
            last_seen_at,
            registered_at,
            eligibility_state,
            liveness_ttl_seconds,
            quarantined_at,
            quarantine_reason,
            route_contract_min,
            route_contract_max,
            capabilities,
            eligibility_updated_at,
            agent_type
        FROM switchboard.butler_registry
        WHERE name = $1
        """,
        name,
    )
    if row is None:
        return None, f"Butler '{name}' not found in registry"

    normalized = _normalized_registry_row(_record_to_dict(row))
    normalized = await _reconcile_eligibility_state(pool, normalized)

    eligibility_state = normalized["eligibility_state"]
    if eligibility_state == ELIGIBILITY_STALE and not allow_stale:
        return None, f"Butler '{name}' is stale and cannot be routed by default policy"
    if eligibility_state == ELIGIBILITY_QUARANTINED and not allow_quarantined:
        quarantine_reason = normalized.get("quarantine_reason")
        if quarantine_reason:
            return (
                None,
                f"Butler '{name}' is quarantined and cannot be routed ({quarantine_reason})",
            )
        return None, f"Butler '{name}' is quarantined and cannot be routed"

    if not _is_route_contract_compatible(
        normalized,
        route_contract_version=route_contract_version,
    ):
        return (
            None,
            (
                "Route contract mismatch for "
                f"'{name}': target supports v{normalized['route_contract_min']}"
                f"..v{normalized['route_contract_max']}, requested v{route_contract_version}"
            ),
        )

    if not _supports_capability(normalized, required_capability=required_capability):
        return (
            None,
            f"Butler '{name}' does not advertise required capability '{required_capability}'",
        )

    return normalized, None


async def validate_route_target(
    pool: asyncpg.Pool,
    name: str,
    *,
    required_capability: str | None = None,
    route_contract_version: int = DEFAULT_ROUTE_CONTRACT_VERSION,
    allow_stale: bool = False,
    allow_quarantined: bool = False,
) -> str | None:
    _target, error = await resolve_routing_target(
        pool,
        name,
        required_capability=required_capability,
        route_contract_version=route_contract_version,
        allow_stale=allow_stale,
        allow_quarantined=allow_quarantined,
    )
    return error


async def list_butlers(
    pool: asyncpg.Pool,
    *,
    routable_only: bool = False,
    butler_only: bool = False,
) -> list[dict[str, Any]]:
    """Return registered agents, with optional filtering.

    Parameters
    ----------
    routable_only:
        When True, only return agents with eligibility_state == 'active'.
    butler_only:
        When True, exclude staffer-typed agents from the result.  Use this
        when building the user-message routing candidate set — staffers must
        never appear as routing targets for user messages.
    """
    rows = await pool.fetch(
        """
        SELECT
            name,
            endpoint_url,
            description,
            modules,
            last_seen_at,
            registered_at,
            eligibility_state,
            liveness_ttl_seconds,
            quarantined_at,
            quarantine_reason,
            route_contract_min,
            route_contract_max,
            capabilities,
            eligibility_updated_at,
            agent_type
        FROM switchboard.butler_registry
        ORDER BY name
        """
    )
    butlers: list[dict[str, Any]] = []
    for row in rows:
        normalized = _normalized_registry_row(dict(row))
        if butler_only and normalized["agent_type"] != AGENT_TYPE_BUTLER:
            continue
        normalized = await _reconcile_eligibility_state(pool, normalized)
        if routable_only and normalized["eligibility_state"] != ELIGIBILITY_ACTIVE:
            continue
        butlers.append(normalized)
    return butlers


async def discover_butlers(
    pool: asyncpg.Pool,
    butlers_dir: Path,
) -> list[dict[str, str]]:
    """Discover butler configs from the butlers/ directory and register them.

    Scans for butler.toml files, registers each butler with its endpoint URL
    based on name and port from the config.
    """
    from butlers.config import load_config

    butlers_dir = Path(butlers_dir)
    discovered: list[dict[str, str]] = []
    if not butlers_dir.is_dir():
        return discovered
    for config_dir in sorted(butlers_dir.iterdir()):
        toml_path = config_dir / "butler.toml"
        if toml_path.exists():
            try:
                config = load_config(config_dir)
                endpoint_url = runtime_mcp_url(config.port)
                modules = list(config.modules.keys())
                capabilities = sorted(set(modules) | {"trigger"})
                await register_butler(
                    pool,
                    config.name,
                    endpoint_url,
                    config.description,
                    modules,
                    capabilities=capabilities,
                    agent_type=config.type.value,
                )
                discovered.append({"name": config.name, "endpoint_url": endpoint_url})
            except Exception:
                logger.exception("Failed to discover butler in %s", config_dir)
    return discovered


def _roster_config_dirs(butlers_dir: Path) -> list[Path]:
    """Sorted roster directories that hold a ``butler.toml`` (blocking filesystem scan)."""
    return [d for d in sorted(butlers_dir.iterdir()) if (d / "butler.toml").is_file()]


async def seed_missing_roster_butlers(pool: asyncpg.Pool, butlers_dir: Path) -> int:
    """Insert only absent Git-roster identities before L2 boot registration.

    Existing legacy rows, policy projections, and boot epochs are never updated
    here.  A concurrent daemon registration can safely retry after this INSERT
    commits; sw_035's insert trigger creates its unknown control-plane row.
    """
    from butlers.config import load_config
    from butlers.plugins.spec import discover_plugins

    inserted = 0
    butler_configs = [
        load_config(config_dir)
        for config_dir in await asyncio.to_thread(_roster_config_dirs, Path(butlers_dir))
    ]
    for config in butler_configs:
        modules = sorted(config.modules)
        capabilities = sorted(set(modules) | {"trigger"})
        status = await pool.execute(
            """
            INSERT INTO switchboard.butler_registry (
                name, endpoint_url, description, modules, capabilities,
                liveness_ttl_seconds, route_contract_min, route_contract_max,
                agent_type
            ) VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7, $8, $9)
            ON CONFLICT (name) DO NOTHING
            """,
            config.name,
            runtime_mcp_url(config.port),
            config.description,
            modules,
            capabilities,
            config.runtime_seed.liveness_ttl_seconds,
            config.runtime_seed.route_contract_min,
            config.runtime_seed.route_contract_max,
            config.type.value,
        )
        inserted += int(status.endswith(" 1"))

    # Also seed enabled domain plugins (roster/*/plugin.toml) pointing at their
    # hosting Super-Butler's endpoint so role-bound boot registration and control
    # plane lookups observe every active domain identity.
    seeded_names = {config.name for config in butler_configs}
    host_config = next((cfg for cfg in butler_configs if getattr(cfg, "plugins", ())), None)
    if host_config is not None:
        plugins = await asyncio.to_thread(discover_plugins, Path(butlers_dir))
        for plugin in plugins:
            if not plugin.enabled or plugin.name in seeded_names:
                continue
            modules = sorted(set(host_config.modules) | set(plugin.config.modules))
            capabilities = sorted(set(modules) | {"trigger"})
            status = await pool.execute(
                """
                INSERT INTO switchboard.butler_registry (
                    name, endpoint_url, description, modules, capabilities,
                    liveness_ttl_seconds, route_contract_min, route_contract_max,
                    agent_type
                ) VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6, $7, $8, $9)
                ON CONFLICT (name) DO NOTHING
                """,
                plugin.name,
                runtime_mcp_url(host_config.port),
                plugin.description,
                modules,
                capabilities,
                host_config.runtime_seed.liveness_ttl_seconds,
                host_config.runtime_seed.route_contract_min,
                host_config.runtime_seed.route_contract_max,
                "butler",
            )
            inserted += int(status.endswith(" 1"))
    return inserted


_DEFAULT_ROSTER_DIR = Path(__file__).resolve().parents[3]


async def load_available_butlers(pool: Any) -> list[dict[str, Any]]:
    """Load butler-typed agents eligible for user-message routing.

    Staffer-typed agents are excluded from the candidate set — they are
    never valid targets for user-message classification.  They remain
    reachable via butler-to-staffer routing paths (e.g., notify → messenger).
    """
    if receiver_route_cutover_enabled():
        # Receiver-derived admission keeps an otherwise eligible stale target
        # visible so route() can perform its single bounded identity recheck.
        return await list_control_plane_candidates(pool, butler_only=True)

    butlers = await list_butlers(pool, routable_only=True, butler_only=True)
    if butlers:
        return butlers

    try:
        await discover_butlers(pool, _DEFAULT_ROSTER_DIR)
        butlers = await list_butlers(pool, routable_only=True, butler_only=True)
    except Exception:
        logger.exception(
            "Failed to auto-discover butlers from %s",
            _DEFAULT_ROSTER_DIR,
        )

    return butlers
