"""Dashboard API — FastAPI application factory.

Provides a single-page-of-glass REST API over the butler infrastructure.
The app factory creates a FastAPI instance with:
- CORS middleware (configurable origins)
- Lifespan handler for startup/shutdown of DB pools and MCP clients
- Health endpoints at GET /api/health and GET /health
- Router registration for future endpoint modules
- Optional static file serving for production (frontend/dist/)
"""

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from butlers.api.control_plane_carrier import carry_via_control_plane
from butlers.api.dashboard_audit_middleware import DashboardAuditMiddleware
from butlers.api.deps import (
    get_butler_configs,
    get_db_manager,
    get_discovery_diagnostics,
    get_mcp_manager,
    get_pricing,
    init_db_manager,
    init_dependencies,
    init_pricing,
    shutdown_db_manager,
    shutdown_dependencies,
    wire_qa_credentials,
)
from butlers.api.lifespan_supervisor import supervise_lifespan_loop
from butlers.api.middleware import register_error_handlers
from butlers.api.owner_auth.config import OwnerAuthConfig
from butlers.api.owner_auth.http import OwnerAuthMiddleware
from butlers.api.owner_auth.service import (
    close_owner_auth_service,
    create_owner_auth_service,
)
from butlers.api.readiness import CHECK_KEYS as _READINESS_CHECK_KEYS
from butlers.api.readiness import FleetReadiness, run_readiness_sampler_loop
from butlers.api.router_registry import build_router_registry
from butlers.api.routers.data_ops import _is_production
from butlers.api.routers.secrets_v2 import (
    resolve_staleness_window_s,
)
from butlers.api.routers.settings_console import (
    run_settings_console_delta_loop,
)
from butlers.api.vendor_door_store import VendorDoorStore, create_vendor_door_pool
from butlers.core.approval_callbacks import APPROVAL_CALLBACK_CONNECTOR_TOKEN_KEY
from butlers.core.definer_search_path import (
    compute_unpinned_definers,
    log_unpinned_definers,
)
from butlers.core.job_health import JobHealthStore
from butlers.core.stored_function_drift import (
    compute_stored_function_drift,
    log_stored_function_drift,
)
from butlers.credential_store import CredentialStore
from butlers.db import (
    check_infra_default_creds,
    has_insecure_infra_defaults,
    is_grafana_anonymous_enabled,
)
from butlers.jobs.backup_facts_snapshot import (
    DEFAULT_SNAPSHOT_INTERVAL_S,
    run_backup_facts_snapshot_loop,
)
from butlers.jobs.calendar_agreement_drift import (
    DEFAULT_CHECK_INTERVAL_S as DEFAULT_CALENDAR_AGREEMENT_DRIFT_CHECK_INTERVAL_S,
)
from butlers.jobs.calendar_agreement_drift import run_calendar_agreement_drift_loop
from butlers.jobs.calendar_overcommitment import (
    CHECK_INTERVAL_ENV as _CALENDAR_OVERCOMMITMENT_CHECK_INTERVAL_ENV,
)
from butlers.jobs.calendar_overcommitment import (
    DEFAULT_CHECK_INTERVAL_S as DEFAULT_CALENDAR_OVERCOMMITMENT_CHECK_INTERVAL_S,
)
from butlers.jobs.calendar_overcommitment import (
    resolve_lookahead_days as resolve_calendar_overcommitment_lookahead_days,
)
from butlers.jobs.calendar_overcommitment import run_calendar_overcommitment_loop
from butlers.jobs.calendar_rsvp_docket import (
    DEFAULT_CHECK_INTERVAL_S as DEFAULT_CALENDAR_RSVP_DOCKET_INTERVAL_S,
)
from butlers.jobs.calendar_rsvp_docket import docket_live, run_calendar_rsvp_docket_loop
from butlers.jobs.calendar_sync_deadman import (
    DEFAULT_CALENDAR_DEADMAN_CHECK_INTERVAL_S,
    run_calendar_sync_deadman_loop,
)
from butlers.jobs.calendar_time_asks import (
    DEFAULT_CHECK_INTERVAL_S as DEFAULT_CALENDAR_TIME_ASKS_CHECK_INTERVAL_S,
)
from butlers.jobs.calendar_time_asks import run_calendar_time_asks_loop
from butlers.jobs.capability_health import run_capability_health_loop, writer_dsn
from butlers.jobs.day_sheet_push import (
    DEFAULT_CHECK_INTERVAL_S as DEFAULT_DAY_SHEET_PUSH_INTERVAL_S,
)
from butlers.jobs.day_sheet_push import run_day_sheet_push_loop
from butlers.jobs.deploy_drift import (
    DEFAULT_DRIFT_CHECK_INTERVAL_S,
    run_migration_drift_loop,
)
from butlers.jobs.external_deadman import (
    DEFAULT_DEADMAN_CHECK_INTERVAL_S,
    EXTERNAL_DEADMAN_URL_ENV,
    run_external_deadman_loop,
)
from butlers.jobs.model_verify import (
    DEFAULT_MODEL_VERIFY_INTERVAL_S,
    run_model_verify_loop,
)
from butlers.jobs.secrets_lifecycle import (
    DEFAULT_SCAN_INTERVAL_S,
    run_secrets_lifecycle_loop,
)
from butlers.jobs.secrets_staleness import (
    DEFAULT_STALENESS_SCAN_INTERVAL_S,
    run_secrets_staleness_loop,
)

logger = logging.getLogger(__name__)

_SECRETS_LIFECYCLE_SCAN_INTERVAL_ENV = "SECRETS_LIFECYCLE_SCAN_INTERVAL_S"
_MODEL_VERIFY_INTERVAL_ENV = "MODEL_VERIFY_INTERVAL_S"
_SECRETS_STALENESS_SCAN_INTERVAL_ENV = "SECRETS_STALENESS_SCAN_INTERVAL_S"
_MIGRATION_DRIFT_CHECK_INTERVAL_ENV = "MIGRATION_DRIFT_CHECK_INTERVAL_S"
_EXTERNAL_DEADMAN_CHECK_INTERVAL_ENV = "EXTERNAL_DEADMAN_CHECK_INTERVAL_S"
_CALENDAR_SYNC_DEADMAN_CHECK_INTERVAL_ENV = "CALENDAR_SYNC_DEADMAN_CHECK_INTERVAL_S"


def _resolve_positive_float_env(env_var: str, default: float) -> float:
    """Read a positive-float env var, falling back to ``default`` (with a
    warning) when unset, non-numeric, or non-positive. Shared by the
    secrets-lifecycle and secrets-staleness interval lookups so their fallback
    behavior can never silently drift.
    """
    raw = os.environ.get(env_var, str(default))
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError("value must be a positive number")
    except ValueError:
        logger.warning(
            "%s=%r is not a valid positive number; falling back to default %s",
            env_var,
            raw,
            default,
        )
        return default
    return value


# Strong references to fire-and-forget background tasks spawned from lifespan.
# asyncio only holds a weak reference to a running Task once its creating
# scope returns nothing that keeps it alive; without this, a task can be
# garbage-collected mid-execution. Entries are removed via add_done_callback
# once the task completes (normally or via cancellation).
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _track_background_task(task: asyncio.Task) -> asyncio.Task:
    """Register a lifespan background task for the GC-safety keepalive above."""
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown lifecycle for DB pools and MCP clients.

    On startup: initialize resources (will be implemented in future tasks)
    On shutdown: close all connections cleanly
    """
    # Authentication has its own restricted pool and never initializes authority.
    try:
        app.state.owner_auth_service = await create_owner_auth_service(app.state.owner_auth_config)
    except Exception:
        app.state.owner_auth_service = None
        logger.warning("Owner authentication storage is unavailable")
    # The vendor-door routes get their own restricted login, never the auth pool.
    app.state.vendor_door_pool = await create_vendor_door_pool()
    app.state.vendor_door_store = VendorDoorStore(app.state.vendor_door_pool)

    # Startup
    init_dependencies(carrier=carry_via_control_plane)

    # Check infra creds for known-default values (A4 indicator: infra_creds_insecure_default).
    # Dev posture: warns loudly per credential.  Hardened posture: raises RuntimeError.
    check_infra_default_creds()

    # Check for DASHBOARD_EXPORT_SECRET env var (A4 indicator: export_secret_insecure_default).
    if os.environ.get("DASHBOARD_EXPORT_SECRET") in (None, ""):
        if _is_production():
            logger.error(
                "DASHBOARD_EXPORT_SECRET is not set (ENV=%r). "
                "Export token signing will be REFUSED at runtime. "
                "Set DASHBOARD_EXPORT_SECRET to a strong random secret before serving.",
                os.environ.get("ENV", ""),
            )
        else:
            logger.warning(
                "DASHBOARD_EXPORT_SECRET is not set; using dev-mode fallback. "
                "Export tokens are forgeable. Set DASHBOARD_EXPORT_SECRET in production."
            )

    try:
        init_pricing()
    except Exception:
        logger.warning("Failed to load pricing config; cost estimation disabled")

    # Initialize DB pools for all discovered butlers
    butler_configs = get_butler_configs()
    job_health = JobHealthStore(lambda: get_db_manager().pool("switchboard"))
    app.state.background_job_health = job_health
    secrets_lifecycle_task: asyncio.Task | None = None
    capability_health_task: asyncio.Task | None = None
    settings_console_delta_task: asyncio.Task | None = None
    secrets_staleness_task: asyncio.Task | None = None
    migration_drift_task: asyncio.Task | None = None
    calendar_deadman_task: asyncio.Task | None = None
    calendar_overcommitment_task: asyncio.Task | None = None
    calendar_agreement_drift_task: asyncio.Task | None = None
    calendar_rsvp_docket_task: asyncio.Task | None = None
    calendar_time_asks_task: asyncio.Task | None = None
    day_sheet_push_task: asyncio.Task | None = None
    backup_facts_task: asyncio.Task | None = None
    external_deadman_task: asyncio.Task | None = None
    fleet_events_bridge_task: asyncio.Task | None = None
    model_verify_task: asyncio.Task | None = None
    shadow_observer_task: asyncio.Task | None = None
    readiness_task: asyncio.Task | None = None
    try:
        await init_db_manager(butler_configs)
        wire_qa_credentials(app)
        logger.info("DatabaseManager initialized for %d butler(s)", len(butler_configs))

        # L2 receiver observation runs independently of QA and of browser
        # requests.  It writes only the separated sw_035 shadow facts; L3 alone
        # may make them route authority.  The same core prober is reused by
        # Switchboard's later on-demand path without owner credentials.  After
        # each cycle the independent fleet controller records the common-cause
        # fleet condition and QA patrol age without depending on QA itself.
        from butlers.core.control_plane_identity import run_shadow_observer_loop
        from butlers.core.fleet_conditions import controller_after_cycle

        # Semantic readiness (REQ-dashboard-api-063): a separately supervised
        # controller samples every input into one cached snapshot. Public
        # GET /ready reads only that snapshot and never probes or writes.
        readiness = FleetReadiness(
            lambda: get_db_manager().pool("switchboard"), butler_configs, job_health
        )
        app.state.readiness = readiness
        controller_pass = controller_after_cycle(
            get_db_manager().pool("switchboard"),
            butler_configs,
            get_discovery_diagnostics().is_retired,
        )

        async def _after_observer_cycle(role_view: Any, cycle: Any) -> None:
            readiness.note_cycle(cycle)
            await controller_pass(role_view, cycle)

        shadow_observer_task = _track_background_task(
            supervise_lifespan_loop(
                "fleet_shadow_observer",
                lambda: run_shadow_observer_loop(
                    get_db_manager().pool("switchboard"),
                    butler_configs,
                    after_cycle=_after_observer_cycle,
                ),
                health=job_health.recorder("fleet_shadow_observer", "periodic", 150),
            )
        )
        readiness_task = _track_background_task(
            supervise_lifespan_loop(
                "fleet_readiness",
                lambda: run_readiness_sampler_loop(readiness),
                health=job_health.recorder(
                    "fleet_readiness", "periodic", readiness.sample_interval_s
                ),
            )
        )

        # The Telegram connector authenticates only the approval-callback
        # detail/decision routes with this Tier-1 DB credential. It is separate
        # from the generic dashboard owner authority and never falls back to
        # an environment variable.
        try:
            shared_pool = get_db_manager().credential_shared_pool()
            app.state.approval_callback_connector_token = await CredentialStore(
                shared_pool
            ).resolve(APPROVAL_CALLBACK_CONNECTOR_TOKEN_KEY, env_fallback=False)
            if not app.state.approval_callback_connector_token:
                logger.warning(
                    "Telegram approval callback connector credential is not configured: %s",
                    APPROVAL_CALLBACK_CONNECTOR_TOKEN_KEY,
                )
        except Exception:
            app.state.approval_callback_connector_token = None
            logger.warning(
                "Telegram approval callback connector credential could not be loaded",
                exc_info=True,
            )

        # Restore CLI auth tokens from DB to filesystem
        try:
            from butlers.cli_auth.persistence import restore_tokens

            db_mgr = get_db_manager()
            shared_pool = db_mgr.credential_shared_pool()
            store = CredentialStore(shared_pool, system_global_pool=shared_pool)
            results = await restore_tokens(store, codex_authority=store)
            restored = sum(1 for v in results.values() if v)
            if restored:
                logger.info("Restored %d CLI auth token(s) from DB", restored)
        except Exception:
            # Keep startup degraded evidence value-free: an authority/driver
            # exception can retain serialized credential bind context.
            logger.warning("CLI auth token restoration skipped safely")

        # Proactive secrets lifecycle notifications (bu-1lb5j): a periodic
        # background scan for credentials that newly transitioned into an
        # 'expiring'/'failing'/'expired' state, pushed to the owner instead
        # of waiting for a /secrets page visit. Only started once the
        # DatabaseManager is actually available; sleeps before its first
        # scan (see run_secrets_lifecycle_loop) so it never fires mid-test.
        scan_interval_s = _resolve_positive_float_env(
            _SECRETS_LIFECYCLE_SCAN_INTERVAL_ENV, DEFAULT_SCAN_INTERVAL_S
        )
        secrets_lifecycle_task = _track_background_task(
            supervise_lifespan_loop(
                "secrets_lifecycle",
                lambda: run_secrets_lifecycle_loop(get_db_manager(), interval_s=scan_interval_s),
                health=job_health.recorder("secrets_lifecycle", "periodic", scan_interval_s),
            )
        )

        # Capability health (RFC 0038 S6): publishes system.dep through its own login as
        # perception_health_writer. No dedicated DSN means no job; readers then see unknown.
        health_dsn = writer_dsn()
        if health_dsn is not None:
            capability_health_task = _track_background_task(
                supervise_lifespan_loop(
                    "capability_health",
                    lambda: run_capability_health_loop(get_db_manager(), health_dsn),
                    health=job_health.recorder("capability_health", "periodic", 60),
                )
            )
        else:
            await job_health.recorder("capability_health", "periodic", 60).disabled()

        # Hourly automated model-catalog verification sweep (bu-hmdqz.2):
        # closes the loop left open by the manual-only "Verify all" button —
        # last_verified_ok/last_verified_at were found 23 days stale for
        # every catalog entry. Sleeps before its first sweep (see
        # run_model_verify_loop) so it never fires real LLM-CLI verification
        # calls mid-test.
        model_verify_interval_s = _resolve_positive_float_env(
            _MODEL_VERIFY_INTERVAL_ENV, DEFAULT_MODEL_VERIFY_INTERVAL_S
        )
        model_verify_task = _track_background_task(
            supervise_lifespan_loop(
                "model_verify",
                lambda: run_model_verify_loop(get_db_manager(), interval_s=model_verify_interval_s),
                health=job_health.recorder("model_verify", "periodic", model_verify_interval_s),
            )
        )

        # Fleet-events NOTIFY bridge (bu-01r64.1): daemon processes publish
        # session/spend/notification/approval/ingestion events via Postgres NOTIFY
        # (butlers.fleet_events.publish_fleet_event) because they run in a
        # separate container from this process and the in-process event bus
        # below is otherwise invisible to them (see RFC 0022). This bridges
        # those NOTIFYs back into the real emit_event() bus. Guarded in its
        # own try/except so a bridge failure never takes down DatabaseManager
        # init — daemon-originated live events degrade to "missing" rather
        # than the whole dashboard-api failing to start.
        try:
            from butlers.api.fleet_events_bridge import run_fleet_events_listener

            fleet_events_bridge_task = _track_background_task(
                supervise_lifespan_loop(
                    "fleet_events_bridge",
                    run_fleet_events_listener,
                    health=job_health.recorder("fleet_events_bridge", "continuous", 5),
                )
            )
        except Exception:
            logger.warning(
                "Failed to start fleet-events NOTIFY bridge; daemon-originated live events "
                "(session/spend/notification/approval/ingestion) will not reach "
                "WS /api/events/stream",
                exc_info=True,
            )

        # Settings Console live updates (bu-3quv8): fans header_delta /
        # attention_add / attention_remove onto the unified fleet event bus
        # (WS /api/events/stream) -- see run_settings_console_delta_loop's
        # docstring. Guarded in its own
        # try/except (rather than folded into the DatabaseManager try above)
        # so a pricing-config load failure can't misleadingly log as a DB
        # init failure; GET /api/settings/console is unaffected either way.
        try:
            settings_console_delta_task = _track_background_task(
                supervise_lifespan_loop(
                    "settings_console_delta",
                    lambda: run_settings_console_delta_loop(
                        butler_configs, get_mcp_manager(), get_pricing(), get_db_manager()
                    ),
                    health=job_health.recorder("settings_console_delta", "periodic", 5),
                )
            )
        except Exception:
            logger.warning(
                "Failed to start settings-console delta loop; header/attention bus events "
                "disabled (GET /api/settings/console is unaffected)",
                exc_info=True,
            )

        # Background credential-staleness re-probe loop (bu-a63hn): unlike the
        # lifecycle notifier above (which only pushes when a credential
        # transitions into an attention state), this loop actively re-probes
        # any credential whose last_verified is stale so the passport arrives
        # already-verified instead of waiting for a manual click. Dispatches
        # through the exact same probe_* functions the dashboard endpoints
        # use — see butlers.jobs.secrets_staleness for the shared engine.
        staleness_interval_s = _resolve_positive_float_env(
            _SECRETS_STALENESS_SCAN_INTERVAL_ENV, DEFAULT_STALENESS_SCAN_INTERVAL_S
        )
        staleness_window_s = resolve_staleness_window_s(warn_invalid=True)
        secrets_staleness_task = _track_background_task(
            supervise_lifespan_loop(
                "secrets_staleness",
                lambda: run_secrets_staleness_loop(
                    get_db_manager(),
                    interval_s=staleness_interval_s,
                    staleness_s=staleness_window_s,
                ),
                health=job_health.recorder("secrets_staleness", "periodic", staleness_interval_s),
            )
        )

        # Migration-drift sentinel (bu-9r3hd.1): hourly comparison of the
        # codebase's Alembic heads against each butler schema's applied
        # alembic_version revisions, escalating to QA once drift persists
        # more than 24h. See butlers.jobs.deploy_drift for the full design
        # rationale (why this process, not a butler daemon's scheduler).
        # Runs independently of the /api/system/drift endpoint, which
        # computes the same comparison live on each request — this loop's
        # job is the escalation side effect, not serving the page.
        try:
            drift_interval_s = _resolve_positive_float_env(
                _MIGRATION_DRIFT_CHECK_INTERVAL_ENV, DEFAULT_DRIFT_CHECK_INTERVAL_S
            )
            migration_drift_task = _track_background_task(
                supervise_lifespan_loop(
                    "migration_drift",
                    lambda: run_migration_drift_loop(get_db_manager(), interval_s=drift_interval_s),
                    health=job_health.recorder("migration_drift", "periodic", drift_interval_s),
                )
            )
        except Exception:
            logger.warning(
                "Failed to start migration-drift sentinel loop; GET /api/system/drift "
                "is unaffected (it computes the comparison live per request)",
                exc_info=True,
            )

        # Stored-function body drift (bu-bi5an): one-shot comparison of every
        # function body committed in the configured bootstrap source (by
        # default scripts/init-db.sql) against the body this database actually
        # has. Nothing in deploy/ re-runs that source, so a
        # body change reaches an installed database only when an operator runs
        # it by hand -- and before this probe, nothing anywhere said so.
        #
        # Reported, never fatal: a mismatch is one WARNING line, because
        # refusing to boot the dashboard over a cosmetic body difference would
        # be strictly worse than the drift it complains about. One-shot rather
        # than a loop: the committed side only changes on deploy, and the
        # deployed side only changes when an operator acts, so a periodic
        # re-check would repeat the same answer. GET /api/system/stored-functions
        # serves the live view.
        try:
            report = await compute_stored_function_drift(get_db_manager().pool("switchboard"))
            log_stored_function_drift(report)
        except Exception:
            logger.warning(
                "Stored-function body drift check failed; deployed function bodies were "
                "NOT compared against the configured stored-function source",
                exc_info=True,
            )

        # Definer search paths (bu-hefzis): the body comparison above cannot see
        # proconfig, so a database never re-bootstrapped after the definer pins
        # would otherwise look clean. Same shape: one line, never fatal, one-shot.
        try:
            log_unpinned_definers(
                await compute_unpinned_definers(get_db_manager().pool("switchboard"))
            )
        except Exception:
            logger.warning(
                "Definer search-path check failed; SECURITY DEFINER search paths were NOT checked",
                exc_info=True,
            )

        # Calendar sync deadman (bu-hmdqz.10): periodic cross-schema check that
        # every provider calendar source's sync cursor has stamped within 2x
        # the poll interval, escalating to QA once staleness persists past a
        # second tick. See butlers.jobs.calendar_sync_deadman for the full
        # design rationale (why this process, not a butler daemon's own sync
        # poller loop -- the loop dying silently is exactly the failure mode
        # this check exists to catch).
        try:
            calendar_deadman_interval_s = _resolve_positive_float_env(
                _CALENDAR_SYNC_DEADMAN_CHECK_INTERVAL_ENV,
                DEFAULT_CALENDAR_DEADMAN_CHECK_INTERVAL_S,
            )
            calendar_deadman_task = _track_background_task(
                supervise_lifespan_loop(
                    "calendar_sync_deadman",
                    lambda: run_calendar_sync_deadman_loop(
                        get_db_manager(), interval_s=calendar_deadman_interval_s
                    ),
                    health=job_health.recorder(
                        "calendar_sync_deadman", "periodic", calendar_deadman_interval_s
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start calendar-sync-deadman loop", exc_info=True)

        # Calendar overcommitment (bu-vcjgo8, REQ-owner-condition-ledger-007): the
        # radar's conflict scan over the owner's forward window, reconciled into the
        # owner condition ledger. See butlers.jobs.calendar_overcommitment.
        try:
            overcommitment_interval_s = _resolve_positive_float_env(
                _CALENDAR_OVERCOMMITMENT_CHECK_INTERVAL_ENV,
                DEFAULT_CALENDAR_OVERCOMMITMENT_CHECK_INTERVAL_S,
            )
            overcommitment_lookahead_days = resolve_calendar_overcommitment_lookahead_days()
            calendar_overcommitment_task = _track_background_task(
                supervise_lifespan_loop(
                    "calendar_overcommitment",
                    lambda: run_calendar_overcommitment_loop(
                        get_db_manager(),
                        interval_s=overcommitment_interval_s,
                        lookahead_days=overcommitment_lookahead_days,
                    ),
                    health=job_health.recorder(
                        "calendar_overcommitment", "periodic", overcommitment_interval_s
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start calendar-overcommitment loop", exc_info=True)

        # Invitation docket (bu-5ii4gj.9 S3): owner policies prepare exact answers, parked as
        # approvals cards. Dark until BUTLERS_CALENDAR_RSVP_DOCKET=1. See
        # butlers.jobs.calendar_rsvp_docket.
        if docket_live():
            try:
                calendar_rsvp_docket_task = _track_background_task(
                    supervise_lifespan_loop(
                        "calendar_rsvp_docket",
                        lambda: run_calendar_rsvp_docket_loop(
                            get_db_manager(),
                            get_mcp_manager,
                            interval_s=DEFAULT_CALENDAR_RSVP_DOCKET_INTERVAL_S,
                        ),
                        health=job_health.recorder(
                            "calendar_rsvp_docket",
                            "periodic",
                            DEFAULT_CALENDAR_RSVP_DOCKET_INTERVAL_S,
                        ),
                    )
                )
            except Exception:
                logger.warning("Failed to start calendar-rsvp-docket loop", exc_info=True)

        # Changed since you said yes (bu-5ii4gj.10 A-S2): accepted occurrences compared with the
        # calendar and the connector journal, reconciled into the owner condition ledger. See
        # butlers.jobs.calendar_agreement_drift.
        try:
            calendar_agreement_drift_task = _track_background_task(
                supervise_lifespan_loop(
                    "calendar_agreement_drift",
                    lambda: run_calendar_agreement_drift_loop(
                        get_db_manager(),
                        interval_s=DEFAULT_CALENDAR_AGREEMENT_DRIFT_CHECK_INTERVAL_S,
                    ),
                    health=job_health.recorder(
                        "calendar_agreement_drift",
                        "periodic",
                        DEFAULT_CALENDAR_AGREEMENT_DRIFT_CHECK_INTERVAL_S,
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start calendar-agreement-drift loop", exc_info=True)

        # Asked for your time (bu-5ii4gj.8 S2): expire and release holds, mark lost slots, and
        # reconcile the stale-ask owner condition. See butlers.jobs.calendar_time_asks.
        async def _call_time_ask_tool(butler: str, tool: str, arguments: dict) -> Any:
            from butlers.api.routers.calendar_workspace import _call_mcp_tool

            return await _call_mcp_tool(get_mcp_manager(), butler, tool, arguments)

        try:
            calendar_time_asks_task = _track_background_task(
                supervise_lifespan_loop(
                    "calendar_time_asks",
                    lambda: run_calendar_time_asks_loop(
                        get_db_manager(),
                        _call_time_ask_tool,
                        interval_s=DEFAULT_CALENDAR_TIME_ASKS_CHECK_INTERVAL_S,
                    ),
                    health=job_health.recorder(
                        "calendar_time_asks",
                        "periodic",
                        DEFAULT_CALENDAR_TIME_ASKS_CHECK_INTERVAL_S,
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start calendar-time-asks loop", exc_info=True)

        # Day sheet push (bu-5ii4gj.2 S3): tomorrow's day sheet to the owner, from the same
        # projection the dashboard serves. Dark: each tick is a no-op unless
        # DAY_SHEET_PUSH_ENABLED is set. See butlers.jobs.day_sheet_push.
        try:

            async def _switchboard_client():
                return await get_mcp_manager().get_client("switchboard")

            day_sheet_push_task = _track_background_task(
                supervise_lifespan_loop(
                    "day_sheet_push",
                    lambda: run_day_sheet_push_loop(
                        get_db_manager(),
                        client_provider=_switchboard_client,
                        interval_s=DEFAULT_DAY_SHEET_PUSH_INTERVAL_S,
                    ),
                    health=job_health.recorder(
                        "day_sheet_push", "periodic", DEFAULT_DAY_SHEET_PUSH_INTERVAL_S
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start day-sheet push loop", exc_info=True)

        # Backup facts snapshot (bu-deqpzd): this process alone mounts the dump
        # volume, so it publishes the content-free facts the QA patrol needs
        # into public.state. Always on: an unset BUTLERS_BACKUP_DIR is itself
        # published, so the patrol can tell "unconfigured" from "unseen".
        try:
            backup_facts_task = _track_background_task(
                supervise_lifespan_loop(
                    "backup_facts_snapshot",
                    lambda: run_backup_facts_snapshot_loop(
                        get_db_manager(), interval_s=DEFAULT_SNAPSHOT_INTERVAL_S
                    ),
                    health=job_health.recorder(
                        "backup_facts_snapshot", "periodic", DEFAULT_SNAPSHOT_INTERVAL_S
                    ),
                )
            )
        except Exception:
            logger.warning("Failed to start backup-facts-snapshot loop", exc_info=True)

        # External deadman: DB write/read and receiver-fleet truth gate the
        # outbound heartbeat. No configured target means no loop or HTTP.
        # See butlers.jobs.external_deadman for tick identity and failure rules.
        # Only started when EXTERNAL_DEADMAN_URL
        # is actually configured; with no target there is nothing useful to
        # do every tick, and InfraStateSource treats "unconfigured" as a
        # legitimate absence rather than a failure.
        deadman_url = os.environ.get(EXTERNAL_DEADMAN_URL_ENV, "").strip()
        if deadman_url:
            try:
                deadman_interval_s = _resolve_positive_float_env(
                    _EXTERNAL_DEADMAN_CHECK_INTERVAL_ENV, DEFAULT_DEADMAN_CHECK_INTERVAL_S
                )
                external_deadman_task = _track_background_task(
                    supervise_lifespan_loop(
                        "external_deadman",
                        lambda: run_external_deadman_loop(
                            get_db_manager(), url=deadman_url, interval_s=deadman_interval_s
                        ),
                        health=job_health.recorder(
                            "external_deadman", "periodic", deadman_interval_s
                        ),
                    )
                )
            except Exception:
                logger.warning("Failed to start external-deadman ping loop", exc_info=True)
        else:
            await job_health.recorder(
                "external_deadman", "periodic", DEFAULT_DEADMAN_CHECK_INTERVAL_S
            ).disabled()
            logger.info(
                "%s is not set; external-deadman ping loop disabled "
                "(no outside heartbeat monitor configured)",
                EXTERNAL_DEADMAN_URL_ENV,
            )

    except Exception:
        logger.warning("Failed to initialize DatabaseManager; DB endpoints will be unavailable")

    # Signal that lifespan startup has completed.  The health endpoints check
    # this flag and return 503 until startup finishes.
    app.state.ready = True

    yield

    # Shutdown
    app.state.ready = False
    if shadow_observer_task is not None:
        shadow_observer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await shadow_observer_task
    if readiness_task is not None:
        readiness_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await readiness_task
    if secrets_lifecycle_task is not None:
        secrets_lifecycle_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await secrets_lifecycle_task
    if capability_health_task is not None:
        capability_health_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await capability_health_task
    if model_verify_task is not None:
        model_verify_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await model_verify_task
    if fleet_events_bridge_task is not None:
        fleet_events_bridge_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await fleet_events_bridge_task
    if settings_console_delta_task is not None:
        settings_console_delta_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await settings_console_delta_task
    if secrets_staleness_task is not None:
        secrets_staleness_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await secrets_staleness_task
    if migration_drift_task is not None:
        migration_drift_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await migration_drift_task
    if calendar_deadman_task is not None:
        calendar_deadman_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await calendar_deadman_task
    if calendar_overcommitment_task is not None:
        calendar_overcommitment_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await calendar_overcommitment_task
    if calendar_rsvp_docket_task is not None:
        calendar_rsvp_docket_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await calendar_rsvp_docket_task
    if calendar_time_asks_task is not None:
        calendar_time_asks_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await calendar_time_asks_task
    if calendar_agreement_drift_task is not None:
        calendar_agreement_drift_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await calendar_agreement_drift_task
    if day_sheet_push_task is not None:
        day_sheet_push_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await day_sheet_push_task
    if backup_facts_task is not None:
        backup_facts_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await backup_facts_task
    if external_deadman_task is not None:
        external_deadman_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await external_deadman_task
    # Detached decision-memory writes need the pools that shutdown_db_manager closes.
    with contextlib.suppress(Exception):
        from butlers.api.routers.approvals import drain_decision_writebacks

        await asyncio.wait_for(drain_decision_writebacks(), timeout=30)
    vendor_door_pool = getattr(app.state, "vendor_door_pool", None)
    if vendor_door_pool is not None:
        await vendor_door_pool.close()
        app.state.vendor_door_pool = None
    if app.state.owner_auth_service is not None:
        await close_owner_auth_service(app.state.owner_auth_service)
        app.state.owner_auth_service = None
    await shutdown_db_manager()
    await shutdown_dependencies()


def create_app(
    cors_origins: list[str] | None = None,
    static_dir: str | Path | None = None,
    api_key: str | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Parameters
    ----------
    cors_origins:
        Allowed CORS origins. Defaults to ["http://localhost:41173"] for
        local Vite dev server.
    static_dir:
        Path to the built frontend directory (e.g. ``frontend/dist/``).
        When set, mounts a ``StaticFiles`` handler at ``/`` with
        ``html=True`` for SPA fallback.  Falls back to the
        ``DASHBOARD_STATIC_DIR`` environment variable.  When neither is
        set, no static mount is registered (development mode).
    api_key:
        Effective configured automation key, otherwise read from the environment.
        An empty value selects keyless authentication; it never disables owner
        authentication. The authoritative database mode must agree.
    """
    if cors_origins is None:
        _default = os.environ.get("DASHBOARD_CORS_ORIGINS", "http://localhost:41173")
        cors_origins = [o.strip() for o in _default.split(",") if o.strip()]

    app = FastAPI(
        title="Butlers Dashboard API",
        version="0.1.0",
        lifespan=lifespan,
    )
    # Health endpoints return 503 until lifespan startup sets this True.
    app.state.ready = False
    # Semantic readiness controller; None until lifespan wires it (fails closed).
    app.state.readiness = None
    app.state.approval_callback_connector_token = None
    app.router.redirect_slashes = False

    # OTel instrumentation (only when OTLP endpoint is configured)
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            from butlers.api.trace_redaction import redact_span_query
            from butlers.core.metrics import init_metrics
            from butlers.core.telemetry import init_telemetry

            init_telemetry("butlers-dashboard")
            init_metrics("butlers-dashboard")
            FastAPIInstrumentor().instrument_app(
                app,
                # Instrumentor wraps outside user middleware. Exclusion therefore
                # belongs here as well as at the auth boundary, before URL capture.
                # Exclusions match the path only (never the query), so credentials
                # in a query are scrubbed by the request hook on every path instead.
                server_request_hook=redact_span_query,
                excluded_urls=",".join(
                    filter(
                        None,
                        [
                            r".*/api/auth/owner(?:[/?]|$)",
                            # Ambient glance polls: any spelling of the grant route.
                            r".*/api/projections/.*glance",
                            os.environ.get(
                                "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS",
                                os.environ.get("OTEL_PYTHON_EXCLUDED_URLS", ""),
                            ),
                        ],
                    )
                ),
                http_capture_headers_sanitize_fields=[
                    *filter(
                        None,
                        os.environ.get(
                            "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS", ""
                        ).split(","),
                    ),
                    ".*authorization.*",
                    ".*cookie.*",
                    ".*token.*",
                    ".*key.*",
                    ".*secret.*",
                    ".*password.*",
                    ".*capture-intake.*",
                ],
            )
            logger.info("FastAPI OTel instrumentation enabled")
        except Exception:
            logger.warning("Failed to enable FastAPI OTel instrumentation", exc_info=True)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Audit middleware: record every non-GET /api/ mutation to dashboard_audit_log.
    # Registered after CORS so that CORS preflight (OPTIONS) is handled first
    # and audit only fires on genuine mutating requests.
    app.add_middleware(DashboardAuditMiddleware)

    effective_key = os.environ.get("DASHBOARD_API_KEY") if api_key is None else api_key
    _effective_api_key = effective_key or None
    app.state.owner_auth_config = OwnerAuthConfig.from_env(effective_key or "")
    app.state.owner_auth_service = None
    # None selects the shared-pool PostgresProjectionGrantStore at request time.
    app.state.projection_grant_store = None

    register_error_handlers(app)
    # Last registration is outermost: authentication precedes general audit,
    # CORS, exception reflection, routers and protected body reads.
    app.add_middleware(OwnerAuthMiddleware, config=app.state.owner_auth_config)

    registrations = build_router_registry()
    app.state.router_registry = registrations
    app.state.butler_routers = [
        (entry.butler_name, entry.module)
        for entry in registrations
        if entry.butler_name is not None
    ]
    for entry in registrations:
        app.include_router(entry.router)
        if entry.butler_name is not None:
            logger.info(
                "Mounted butler router: %s (prefix=%s)", entry.butler_name, entry.router.prefix
            )

    @app.get("/ready", include_in_schema=False)
    async def ready() -> JSONResponse:
        """Content-blind semantic readiness from the cached controller snapshot.

        Exact ``GET /ready`` is the sole public owner-auth exception for
        readiness. It reads memory only: no database query, daemon call, route
        preflight, or evidence write happens on the request path. A pass
        proves control-plane selection and reachability, not transactional
        ``route.execute`` acceptance. ``/health`` stays process-only.
        """
        readiness = getattr(app.state, "readiness", None)
        if readiness is None:
            is_ready, checks = False, dict.fromkeys(_READINESS_CHECK_KEYS, False)
        else:
            is_ready, checks = readiness.verdict()
        headers = {"Cache-Control": "no-store"}
        if is_ready:
            return JSONResponse(status_code=200, content={"ready": True}, headers=headers)
        return JSONResponse(
            status_code=503, content={"ready": False, "checks": checks}, headers=headers
        )

    @app.get("/api/health")
    @app.get("/health")
    async def health():
        if not app.state.ready:
            return JSONResponse(status_code=503, content={"status": "starting"})
        # Security-posture booleans — NEVER include secret values here.
        #
        # auth.api_key_auth_enabled: True only for the configured-key mode.
        # Owner authentication remains enabled in keyless mode.
        #   _effective_api_key is resolved once at create_app() time and
        #   captured via closure, matching exactly what the middleware uses.
        #
        # auth.export_secret_insecure_default: True when DASHBOARD_EXPORT_SECRET
        #   is absent.  In dev the signer falls back to a known constant (forgeable
        #   tokens); in production it refuses to sign.  Either way the posture is
        #   insecure.  Read from env each call so live changes are reflected.
        #
        # security.insecure_infra_defaults: True when any infra credential is at
        #   its known default (absent env var = docker-compose default applies) OR
        #   when Grafana anonymous access is configured in this process.
        #   Clears only when all infra creds are overridden AND anon access is
        #   disabled. This is a configuration diagnostic, not fleet attestation.
        #
        # security.role_enforcement_disabled: True when SET ROLE schema-isolation
        #   is NOT active for the managed database connections. The API
        #   has its own authority boundary (no DB role configured
        #   on the API pools); this clears only when all managed pools have an
        #   active, verified DB role.  Read from the DatabaseManager singleton
        #   so it reflects real connection state established at startup.
        try:
            db_mgr = get_db_manager()
            # Use bool() to guard against non-bool values (e.g. a MagicMock
            # leaked from a test's module-level singleton patch) reaching the
            # JSON response, which would cause a RecursionError in FastAPI's
            # jsonable_encoder.
            role_enforcement_disabled: bool = bool(db_mgr.role_enforcement_disabled)
        except RuntimeError:
            # DatabaseManager not yet initialized (startup path / tests that
            # don't wire a DB).  Conservative default: report as disabled.
            role_enforcement_disabled = True
        return {
            "status": "ok",
            "auth": {
                "owner_auth_enabled": True,
                "owner_auth_available": (
                    (await app.state.owner_auth_service.status())["state"] != "unavailable"
                    if app.state.owner_auth_service is not None
                    else False
                ),
                "api_key_auth_enabled": bool(_effective_api_key),
                "export_secret_insecure_default": not bool(
                    os.environ.get("DASHBOARD_EXPORT_SECRET")
                ),
            },
            "security": {
                "insecure_infra_defaults": has_insecure_infra_defaults()
                or is_grafana_anonymous_enabled(),
                "role_enforcement_disabled": role_enforcement_disabled,
            },
        }

    # --- Static file serving (production) ---
    # Mount AFTER all API routes so /api/* always takes precedence.
    resolved_static = static_dir or os.environ.get("DASHBOARD_STATIC_DIR")
    if resolved_static is not None:
        dist_path = Path(resolved_static)
        if dist_path.is_dir():
            app.mount(
                "/",
                StaticFiles(directory=str(dist_path), html=True),
                name="frontend",
            )
            logger.info("Mounted frontend static files from %s", dist_path)
        else:
            logger.warning("static_dir %s does not exist; skipping static mount", dist_path)

    return app
