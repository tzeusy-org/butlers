"""Spawner — invokes ephemeral AI runtime instances for a butler.

The spawner is responsible for:
1. Generating a locked-down MCP config pointing exclusively at this butler
2. Invoking a runtime adapter (e.g. Claude Code) with that config
3. Passing only declared credentials to the runtime environment
4. Reading the butler's system prompt via the adapter
5. Enforcing serial dispatch (one instance at a time per butler)
6. Logging sessions before and after invocation
7. Passing the configured model to the SDK when set
8. Resolving models dynamically from the catalog, failing closed for live dispatches
9. Enforcing a process-wide global concurrency cap across all butlers

Global concurrency cap
----------------------
A module-level ``asyncio.Semaphore`` (``_global_semaphore``) limits the total
number of concurrently running LLM sessions across **all** Spawner instances in
the process.  This prevents runaway parallelism when many butlers are triggered
simultaneously.

The cap defaults to 3 and can be overridden via the
``BUTLERS_MAX_GLOBAL_SESSIONS`` environment variable.  Per-butler concurrency
limits (``max_concurrent_sessions`` in butler.toml) remain unchanged and still
apply — the global cap is an additional outer constraint.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg
from opentelemetry import trace
from opentelemetry.context import Context

from butlers.config import ButlerConfig
from butlers.core import session_timing
from butlers.core.audit import write_audit_entry
from butlers.core.child_env import without_owner_auth
from butlers.core.conversation_sessions import (
    conversation_clear_provider_session,
    conversation_get_provider_session,
    conversation_set_provider_session,
    resolve_resume_handle,
)
from butlers.core.dashboard_turns import (
    acknowledge_cancel,
    claim_invoke,
    complete_session,
    mark_terminal,
    register_session_and_check_cancel,
    release_invoke,
)
from butlers.core.dispatch_intent import (
    DispatchIntent,
    FitVerdict,
    derive_dispatch_intent,
    evaluate_fit,
)
from butlers.core.dispatch_outcomes import (
    DispatchUsageEvidence,
    bound_resolution_receipt,
    record_dispatch_attempt,
    usage_is_measured,
)
from butlers.core.dispatch_outcomes import (
    project_resolution_receipt as _attempt_resolution_receipt,
)
from butlers.core.failover_classifier import (
    FailoverContext,
    classify_failover_eligibility,
    usage_limit_signal,
)
from butlers.core.logging import resolve_log_root
from butlers.core.mcp_urls import (
    canonical_runtime_mcp_url,
    prefer_ipv4_loopback_url,
    runtime_mcp_url,
)
from butlers.core.metrics import ButlerMetrics
from butlers.core.model_capabilities import ModelFeature, adapter_capability_baseline
from butlers.core.model_routing import (
    ALLOWANCE_OUTCOME,
    BREAKER_OPEN_RULE_OVERRIDE_OUTCOME,
    BREAKER_OPEN_RULE_OVERRIDE_REASON_PREFIX,
    CEILING_DENIAL_REASON_PREFIX,
    CEILING_UNAVAILABLE_REASON,
    SPEND_RULES_UNAVAILABLE_REASON,
    CandidateOutcome,
    Complexity,
    DispatchResolution,
    SpendRoutingResult,
    SpendRulesUnavailable,
    TierQuotaExhausted,
    apply_spend_routing_rules,
    check_monthly_ceiling,
    check_token_quota,
    clear_allowance_exhaustion,
    mark_allowance_exhausted,
    next_same_tier_candidate,
    resolve_model_with_effective_tier,
)
from butlers.core.permissions import SPAWN_PERMISSION, check_permission, denial_message
from butlers.core.purpose_lane import (
    PURPOSE_LANE_PRIVATE_CONTENT,
    PURPOSE_LANE_STANDARD,
    PurposeLane,
    purpose_lane_from_routing_context,
)
from butlers.core.qa.executor_profile import (
    EXECUTOR_ENV_UNFIT_OUTCOME,
    executor_prompt_receipt,
    is_executor_trigger,
)
from butlers.core.route_inbox import RouteInboxLeaseLost
from butlers.core.runtimes import DEFAULT_RUNTIME_TYPE
from butlers.core.runtimes.base import (
    QaJobLaunch,
    RuntimeAdapter,
    validated_session_timeout_overhead_s,
)
from butlers.core.runtimes.codex import MCPToolDiscoveryError
from butlers.core.runtimes.served_identity import TerminalResultError, snapshot, unknown
from butlers.core.session_process_logs import write as session_process_log_write
from butlers.core.sessions import session_complete, session_create
from butlers.core.skills import read_system_prompt_with_sources

# ---------------------------------------------------------------------------
# Seam imports — functions extracted to focused sub-modules.
# Re-exported here so existing callers and test patches that reference
# ``butlers.core.spawner.<name>`` continue to resolve correctly.
# ---------------------------------------------------------------------------
from butlers.core.spawner_context import (
    ComposedPrompt,
    _is_missing_memory_table_error,  # noqa: F401 — re-export for test patches
    _log_missing_memory_table_once,  # noqa: F401 — re-export for test patches
    _memory_context_token_budget,
    _memory_module_enabled,
    compose_effective_system_prompt_receipt,
    compose_prompt_digest,
    fetch_blind_spot_preamble,
    fetch_general_timezone_instruction,
    fetch_memory_context,
    fetch_routing_instructions,
    fetch_situational_context_preamble,
    fetch_system_prompt_override,
    store_session_episode,
)
from butlers.core.spawner_env import (
    _build_env,  # noqa: F401 — re-export for test patches
    _capture_pipeline_routing_context,  # noqa: F401 — re-export for test patches
    _with_workload_egress,
)
from butlers.core.spawner_guardrails import (
    _check_degenerate_tool_loop,
    _check_token_budget,
    _check_tool_call_budget,
    _check_undelivered_interactive_reply,
)
from butlers.core.spawner_provider import (
    _derive_llm_provider,  # noqa: F401 — re-export for test patches
    resolve_provider_config,  # noqa: F401 — re-export for test patches
)
from butlers.core.spawner_tool_calls import (
    _dedup_tool_calls_by_id,  # noqa: F401 — re-export for test patches
    _has_mcp_tool_calls,
    _is_mcp_tool_call,
    _looks_like_mcp_endpoint_alias,  # noqa: F401 — re-export for test patches
    _merge_tool_call_records,
    _normalize_tool_name,  # noqa: F401 — re-export for test patches
)
from butlers.core.telemetry import (
    clear_active_session_context,
    get_traceparent_env,
    set_active_session_context,
    tag_butler_span,
)
from butlers.core.tool_call_capture import (
    clear_runtime_session_routing_context,
    consume_runtime_session_tool_calls,
    ensure_runtime_session_capture,
    set_runtime_session_routing_context,
)
from butlers.core.utils import generate_uuid7_string
from butlers.credential_store import CredentialStore
from butlers.routing_guidance import _INTERACTIVE_ROUTE_CHANNELS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Global spawn concurrency cap
# ---------------------------------------------------------------------------

_DEFAULT_MAX_GLOBAL_SESSIONS = 3
_global_semaphore: asyncio.Semaphore | None = None

# Lazily-populated pricing config cache — loaded once from pricing.toml on first
# session close that emits a spend event, then reused for the process lifetime.
# Avoids disk I/O on every session completion.
_cached_pricing: object | None = None  # PricingConfig when populated

# Last-resort session timeout and null model sentinel for the explicit pool-free
# direct-adapter mode used by isolated harnesses. Live daemons always supply a
# database pool and fail closed when catalog resolution is unavailable.
_DIRECT_RUNTIME_MODEL_ID: None = None
_DEFAULT_SESSION_TIMEOUT_S = 1800
_MAX_FAILOVER_ATTEMPTS = 10
_MAX_MODEL_RESOLUTION_ERROR_CHARS = 1024
_MAX_FIT_FINDING_DETAIL_CHARS = 128

# Runtime adapters own subprocess timeout handling because they can kill child
# processes and preserve adapter-specific diagnostics. The spawner keeps an
# outer guard only as a backstop for adapters that ignore the timeout.
_RUNTIME_TIMEOUT_MIN_CLEANUP_GRACE_S = 1.0
_RUNTIME_TIMEOUT_MAX_CLEANUP_GRACE_S = 10.0
_RUNTIME_TIMEOUT_CLEANUP_GRACE_FRACTION = 0.05

# Session ``error`` column value written when a session is terminated via
# Spawner.cancel_session() (owner-initiated Stop). There is no DB status enum
# for sessions -- outcome is entirely success/error text, matching the
# existing timeout convention -- so this exact string is the contract readers
# (dashboard API, frontend) match against to render a "Cancelled" terminal
# state distinct from a generic failure.
SESSION_CANCELLED_ERROR = "Cancelled by owner"


class DashboardTurnControlError(RuntimeError):
    """A durable dashboard-turn gate could not safely authorize invocation."""


# ---------------------------------------------------------------------------
# Guardrail budget defaults
# ---------------------------------------------------------------------------

# Default maximum number of tool calls allowed per session.
# 0 means disabled (no limit enforced). This is the safe default so that
# existing deployments without explicit config are not affected.
_DEFAULT_MAX_TOOL_CALLS = 0

# Number of consecutive identical (name, input) tool call signatures that
# triggers a degenerate-loop guardrail. A conservative threshold keeps
# false-positive rates very low while catching true runaway loops.
# Only adjacent duplicates count — a loop requires the same call repeatedly
# without any different call in between.
_DEGENERATE_TOOL_LOOP_CONSECUTIVE_THRESHOLD = 6


def _runtime_timeout_guard_s(timeout_s: float) -> float:
    grace_s = min(
        _RUNTIME_TIMEOUT_MAX_CLEANUP_GRACE_S,
        max(
            _RUNTIME_TIMEOUT_MIN_CLEANUP_GRACE_S,
            timeout_s * _RUNTIME_TIMEOUT_CLEANUP_GRACE_FRACTION,
        ),
    )
    return timeout_s + grace_s


def _get_global_semaphore() -> asyncio.Semaphore:
    """Return the process-wide spawn concurrency semaphore (lazy init).

    The cap is read from the ``BUTLERS_MAX_GLOBAL_SESSIONS`` environment
    variable on first call.  Defaults to 3 when the variable is absent or
    unparseable.  The semaphore is shared across **all** Spawner instances,
    so concurrent LLM sessions across every butler in the process are
    collectively bounded by this limit.
    """
    global _global_semaphore
    if _global_semaphore is None:
        raw = os.environ.get("BUTLERS_MAX_GLOBAL_SESSIONS", "")
        try:
            cap = int(raw)
            if cap < 1:
                raise ValueError("must be >= 1")
        except (ValueError, TypeError):
            cap = _DEFAULT_MAX_GLOBAL_SESSIONS
            if raw:
                logger.warning(
                    "BUTLERS_MAX_GLOBAL_SESSIONS=%r is not a valid positive integer; "
                    "defaulting to %d",
                    raw,
                    cap,
                )
        _global_semaphore = asyncio.Semaphore(cap)
        logger.info(
            "Global spawn concurrency cap initialised: max_global_sessions=%d",
            cap,
        )
    return _global_semaphore


def _reset_global_semaphore() -> None:
    """Reset the module-level global semaphore (for testing only)."""
    global _global_semaphore
    _global_semaphore = None


@dataclass
class SpawnerResult:
    """Result of a spawner invocation."""

    output: str | None = None
    success: bool = False
    tool_calls: list[dict] = field(default_factory=list)
    error: str | None = None
    duration_ms: int = 0
    model: str | None = None
    session_id: uuid.UUID | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Prompt-free explanation of model selection. Populated on pre-invocation
    # resolution failures so callers do not lose the no-winner receipt.
    resolution_receipt: dict[str, Any] | None = None


@dataclass(frozen=True)
class _AdmittedFailoverCandidate:
    """One same-tier candidate that passed intent fit and runtime preparation."""

    runtime_type: str
    model: str
    extra_args: list[str]
    catalog_entry_id: uuid.UUID
    timeout_s: int
    runtime: RuntimeAdapter
    resolution_receipt: dict[str, Any] | None


class ModelResolutionError(RuntimeError):
    """The model catalog could not produce a safe invocation candidate."""


def _fit_summary(intent: DispatchIntent, verdict: FitVerdict) -> str:
    """Return a bounded, content-blind summary of one failed capability fit."""
    required = ",".join(sorted(str(feature) for feature in intent.required_features)) or "none"
    exclusions = (
        ",".join(
            sorted(
                f"{finding.code}:"
                f"{(finding.detail or 'unspecified')[:_MAX_FIT_FINDING_DETAIL_CHARS]}"
                for finding in verdict.exclusions
            )
        )
        or "none"
    )
    return f"required_features={required}; exclusions={exclusions}"[
        :_MAX_MODEL_RESOLUTION_ERROR_CHARS
    ]


def _no_selection_error(resolution: DispatchResolution) -> ModelResolutionError:
    """Classify a no-winner receipt without exposing prompts or candidate identifiers."""
    candidates = tuple(getattr(resolution, "candidates", ()))
    if candidates and all(
        candidate.outcome is CandidateOutcome.EXCLUDED_BREAKER for candidate in candidates
    ):
        return ModelResolutionError(
            f"all_candidates_breaker_open: candidate_count={len(candidates)}"
        )
    if candidates and all(
        candidate.outcome is CandidateOutcome.EXCLUDED_ALLOWANCE for candidate in candidates
    ):
        return ModelResolutionError(
            f"all_candidates_allowance_exhausted: candidate_count={len(candidates)}"
        )

    requested_intent = resolution.requested_intent
    required = (
        ",".join(sorted(str(feature) for feature in requested_intent.required_features)) or "none"
    )
    exclusions = sorted(
        {
            f"{finding.code}:{(finding.detail or 'unspecified')[:_MAX_FIT_FINDING_DETAIL_CHARS]}"
            for candidate in candidates
            for finding in candidate.exclusions
        }
    )
    exclusion_text = ",".join(exclusions) or "none"
    detail = (
        "no_fitting_candidate: "
        f"required_features={required}; exclusions={exclusion_text}; "
        f"candidate_count={len(candidates)}"
    )
    return ModelResolutionError(detail[:_MAX_MODEL_RESOLUTION_ERROR_CHARS])


_FIT_ELIGIBLE_RECEIPT_OUTCOMES = frozenset(
    {
        "selected",
        "eligible",
        "not_top_priority",
        "excluded_quota",
        "excluded_breaker",
        "excluded_allowance",
    }
)


def _receipt_candidate_fit_eligible(
    receipt: dict[str, Any] | None,
    *,
    catalog_entry_id: uuid.UUID,
    effective_tier: str,
) -> bool | None:
    """Return the initial intent-fit verdict for one failover candidate.

    ``None`` is reserved for legacy/test resolutions that emitted no receipt.
    A present but truncated/missing candidate fails closed: required capability
    fit must not be guessed during failover.
    """
    if receipt is None:
        return None
    candidates = receipt.get("candidates")
    if not isinstance(candidates, list):
        return False
    expected_id = str(catalog_entry_id)
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("catalog_entry_id") != expected_id:
            continue
        exclusions = candidate.get("exclusions", [])
        if not isinstance(exclusions, list):
            return False
        return (
            candidate.get("effective_tier") == effective_tier
            and candidate.get("outcome") in _FIT_ELIGIBLE_RECEIPT_OUTCOMES
            and not exclusions
        )
    return False


def _suppressed_candidate_receipt(
    base: dict[str, Any] | None,
    *,
    attempt_index: int,
    previous_failure_class: str,
) -> dict[str, Any] | None:
    """Attach attempt provenance without rewriting a hard-fit exclusion as selected."""
    if base is None:
        return None
    receipt = deepcopy(base)
    receipt["attempt_index"] = attempt_index
    receipt["failover"] = {
        "from_attempt_index": max(0, attempt_index - 1),
        "failure_class": previous_failure_class,
    }
    return bound_resolution_receipt(receipt)


def _composed_prompt_ledger_kwargs(digest: ComposedPrompt | None) -> dict[str, int | None]:
    """Expand a composed-prompt digest into record_token_usage()'s per-layer kwargs.

    ``None`` (no composition happened this dispatch, e.g. the guardrail
    early-write before a resume outcome is known) maps every column to
    ``None`` rather than a fabricated 0.
    """
    if digest is None:
        return {
            "base_prompt_tokens": None,
            "timezone_instruction_tokens": None,
            "context_preamble_tokens": None,
            "routing_instructions_tokens": None,
            "memory_context_tokens": None,
        }
    return {
        "base_prompt_tokens": digest.base_prompt_tokens,
        "timezone_instruction_tokens": digest.timezone_instruction_tokens,
        "context_preamble_tokens": digest.context_preamble_tokens,
        "routing_instructions_tokens": digest.routing_instructions_tokens,
        "memory_context_tokens": digest.memory_context_tokens,
    }


def _append_runtime_session_query(
    url: str,
    runtime_session_id: str | None,
    trigger_source: str | None = None,
) -> str:
    """Append runtime_session_id and trigger_source query params to MCP URL."""
    if not runtime_session_id and not trigger_source:
        return url

    parsed = urlsplit(url)
    query_items = parse_qsl(parsed.query, keep_blank_values=True)
    if runtime_session_id:
        query_items.append(("runtime_session_id", runtime_session_id))
    if trigger_source:
        query_items.append(("trigger_source", trigger_source))
    new_query = urlencode(query_items)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def _estimate_worst_case_call_cost(
    model: str | None,
    max_token_budget: int | None,
) -> float | None:
    """Estimate the worst-case USD cost of a single call for per-call cap enforcement.

    The cap must be checked BEFORE the call runs, so no real token counts exist yet.
    The tightest defensible pre-spawn bound is the resolved model's input price applied
    to this dispatch's input-token budget (``max_token_budget``).  Output tokens are
    unbounded and therefore not included — the estimate intentionally bounds only the
    guaranteed-capped portion of the call, so a cap is enforced only when even the input
    side alone would exceed it.

    Returns
    -------
    float | None
        The estimated worst-case input cost in USD, or ``None`` when it cannot be
        computed (no token budget, no model, unpriced model, or any pricing error) —
        in which case the caller must not enforce the cap (fail-open).
    """
    if not model or max_token_budget is None or max_token_budget <= 0:
        return None
    try:
        from butlers.core.pricing import load_pricing

        global _cached_pricing
        if _cached_pricing is None:
            _cached_pricing = load_pricing()
        # estimate_cost returns None for unknown models; treat all budgeted tokens as
        # input tokens to bound the input-side cost.
        cost = _cached_pricing.estimate_cost(model, max_token_budget, 0)  # type: ignore[attr-defined]
    except Exception:
        logger.debug(
            "Per-call cap cost estimate failed for model=%s budget=%s (non-fatal)",
            model,
            max_token_budget,
            exc_info=True,
        )
        return None
    return cost


async def _write_dispatch_attempt(
    pool: asyncpg.Pool,
    *,
    catalog_entry_id: uuid.UUID,
    butler: str,
    outcome: str,
    attempt_index: int,
    session_id: uuid.UUID | None = None,
    failure_reason: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    tool_call_count: int | None = None,
    logical_session_id: str | None = None,
    duration_ms: int | None = None,
    purpose_lane: PurposeLane = PURPOSE_LANE_STANDARD,
    produce_fleet_halt: bool = False,
    usage: dict[str, Any] | None = None,
    usage_purpose: str | None = None,
    resume_outcome: str | None = None,
    composed_prompt: ComposedPrompt | None = None,
    invoked: bool = False,
    resolution_receipt: dict[str, Any] | None = None,
    served_identity: dict[str, Any] | None = None,
    attempt_key: uuid.UUID | None = None,
) -> int | None:
    """Write one attempt row to public.model_dispatch_attempts (best-effort).

    ``outcome`` must be one of:
    - ``'quota_skip'``    — candidate skipped before invocation due to quota
    - ``'runtime_failure'`` — adapter raised a failover-eligible error
    - ``'resume_failure'`` — a failed provider resume will retry the same candidate cold
    - ``'suppressed'``    — failover decision was ineligible (side effects / unknown)
    - ``'exhausted'``     — all same-tier candidates tried, none succeeded
    - ``'success'``       — this attempt produced the final successful result

    ``duration_ms`` is the wall-clock time of the runtime invocation this
    attempt represents (from the top of the per-attempt failover loop
    iteration to the outcome that produced this row). It is ``None`` for
    outcomes that never invoked a runtime (``quota_skip``, breaker-open rule
    overrides) — a duration would be fabricated, not measured, for those.
    Consumed by ``model_routing.get_routing_evidence`` for evidence-based
    routing (bu-ep4ks.13).

    Invoked outcomes commit their measured or explicitly unmeasurable usage in
    the same transaction. Synthetic outcomes omit ``invoked`` and retain
    lightweight best-effort persistence. Never raises, so provenance
    degradation cannot disrupt the caller-visible runtime result.
    """
    if not invoked and served_identity is None and resolution_receipt is not None:
        runtime_type = (resolution_receipt.get("winner") or {}).get("runtime_type", "unknown")
        served_identity = unknown(runtime_type, state="not_invoked")
        attempt_key = attempt_key or uuid.uuid4()
    usage_evidence = None
    if invoked:
        composed_kwargs: dict[str, Any] = _composed_prompt_ledger_kwargs(composed_prompt)
        measured = usage_is_measured(usage)
        usage_evidence = DispatchUsageEvidence(
            input_tokens=usage.get("input_tokens") if measured else None,
            output_tokens=(usage.get("output_tokens") or 0) if measured else None,
            cached_input_tokens=(usage.get("cache_read_input_tokens") or 0) if measured else None,
            cache_creation_tokens=(usage.get("cache_creation_input_tokens") or 0)
            if measured
            else None,
            purpose=usage_purpose,
            resume_outcome=resume_outcome,
            usage_source="measured" if measured else "unmeasurable",
            **composed_kwargs,
        )
    return await record_dispatch_attempt(
        pool,
        catalog_entry_id=catalog_entry_id,
        butler=butler,
        outcome=outcome,
        attempt_index=attempt_index,
        session_id=session_id,
        failure_reason=failure_reason,
        error_code=error_code,
        error_message=error_message,
        tool_call_count=tool_call_count,
        logical_session_id=logical_session_id,
        duration_ms=duration_ms,
        purpose_lane=purpose_lane,
        produce_fleet_halt=produce_fleet_halt,
        usage_evidence=usage_evidence,
        resolution_receipt=resolution_receipt,
        served_identity=served_identity,
        attempt_key=attempt_key,
    )


class Spawner:
    """Core component that invokes ephemeral AI runtime instances for a butler.

    Each butler has exactly one Spawner. An asyncio.Semaphore with a configurable
    concurrency limit controls dispatch — at most ``max_concurrent_sessions``
    runtime instances may run simultaneously per butler. When
    ``max_concurrent_sessions`` is 1 (the default), behaviour is identical to
    the previous asyncio.Lock-based implementation (serial dispatch).

    Parameters
    ----------
    config:
        The butler's parsed ButlerConfig.
    config_dir:
        Path to the butler's config directory (containing CLAUDE.md, etc.).
    pool:
        asyncpg connection pool for session logging.
    runtime:
        A RuntimeAdapter instance to use for invocation. When not provided,
        a default ClaudeCodeAdapter is created.
    audit_pool:
        Optional asyncpg pool pointed at the switchboard database for writing
        daemon-side audit log entries.
    credential_store:
        Optional CredentialStore instance for DB-first credential resolution.
        When provided, credentials are resolved from the database before
        falling back to environment variables. When None, credentials are
        resolved exclusively from environment variables (for backwards
        compatibility and unit tests without a DB pool).
    """

    def __init__(
        self,
        config: ButlerConfig,
        config_dir: Path,
        pool: asyncpg.Pool | None = None,
        runtime: RuntimeAdapter | None = None,
        audit_pool: asyncpg.Pool | None = None,
        credential_store: CredentialStore | None = None,
        runtime_config_accessor: Any | None = None,
    ) -> None:
        self._config = config
        self._config_dir = config_dir
        self._pool = pool
        self._audit_pool = audit_pool
        self._credential_store = credential_store
        self._runtime_config_accessor = runtime_config_accessor

        # Cold fields: read from accessor (DB) if available, else fall back to the runtime seed.
        if runtime_config_accessor is not None and runtime_config_accessor._cache is not None:
            _max_concurrent = runtime_config_accessor._cache.max_concurrent
            _max_queued = runtime_config_accessor._cache.max_queued
        else:
            _max_concurrent = config.runtime_seed.max_concurrent_sessions
            _max_queued = config.runtime_seed.max_queued_sessions
        self._session_semaphore = asyncio.Semaphore(_max_concurrent)
        self._max_queued_sessions = _max_queued
        self._accepting = True
        self._in_flight: set[asyncio.Task] = set()
        self._in_flight_event = asyncio.Event()
        self._in_flight_event.set()  # Initially no in-flight sessions
        # session_id (str) -> the asyncio.Task currently running runtime.invoke()
        # for that session. Populated only while a runtime invocation attempt is
        # actually in flight (see the failover loop in _run) so an owner-initiated
        # cancel_session() call can reach the live invocation without needing a
        # cross-process handle -- the API process talks to this via the
        # cancel_session MCP tool, not directly.
        self._invoke_tasks_by_session: dict[str, asyncio.Task] = {}
        # session_ids explicitly cancelled via cancel_session() (owner Stop).
        # _run's CancelledError handler consults this to distinguish an
        # owner-initiated cancel (absorb -> honest SpawnerResult) from
        # drain()'s shutdown-timeout cancellation of the *outer* task (must
        # keep propagating so drain()'s callers observe real cancellation).
        self._owner_cancelled_sessions: set[str] = set()
        # session_ids for which the session row has been created (session_
        # create() has run) but the runtime invoke_task has not yet been
        # registered in _invoke_tasks_by_session -- the pre-invocation window
        # in _run that spans several real awaits (system-prompt/situational-
        # context/memory-context fetches, credential/env building, MCP
        # warmup). An owner Stop click landing in this window has no live
        # task to cancel; cancel_session() consults this set to recognize the
        # session as real-but-not-yet-invoked and record the cancel intent
        # here instead of falsely reporting "already finished". Cleared
        # once the invoke_task is registered (see _run) or, defensively, in
        # _run's own finally block on any exit path.
        self._pending_invoke_sessions: set[str] = set()
        # Dashboard-turn invocations additionally expose a completion event so
        # the cancel_session MCP tool can wait for the runtime coroutine and
        # its durable ``invoke_active`` release before claiming Stop succeeded.
        self._dashboard_invoke_released_events: dict[str, asyncio.Event] = {}
        self._dashboard_cancel_acknowledged_events: dict[str, asyncio.Event] = {}
        # Created before the durable session-registration call, so an owner
        # Stop that races the tiny claim-invoke → invoke-task window can wait
        # for this exact runtime to write its durable cancellation outcome.
        self._dashboard_cancel_settled_events: dict[str, asyncio.Event] = {}
        self._metrics = ButlerMetrics(butler_name=config.name)
        self._metrics.ensure_registered()
        self._mcp_warmup_lock = asyncio.Lock()
        self._warmed_mcp_urls: set[str] = set()
        # url -> (tool_count, schema_bytes) from the warmup tools/list; feeds
        # per-session stage timings (bu-dhloi1.180). Counts and sizes only.
        self._mcp_tool_surface: dict[str, tuple[int, int]] = {}

        if runtime is not None:
            self._runtime = runtime
            # Seed the adapter pool with the injected runtime under the default
            # adapter type. Tests that inject a mock adapter get a one-entry
            # pool keyed by the fixed default type; per-session runtime types
            # are resolved lazily via :meth:`_get_or_create_adapter`.
            self._adapter_pool: dict[str, RuntimeAdapter] = {
                DEFAULT_RUNTIME_TYPE: runtime,
            }
            self._adapter_pool_cfg: dict[str, str] = {DEFAULT_RUNTIME_TYPE: ""}
        else:
            # Default: create a ClaudeCodeAdapter with the real SDK query
            from butlers.core.runtimes.claude_code import ClaudeCodeAdapter

            log_root = resolve_log_root(config.logging.log_root)
            self._runtime = ClaudeCodeAdapter(
                butler_name=config.name,
                log_root=log_root,
                credential_store=credential_store,
            )
            self._adapter_pool = {
                DEFAULT_RUNTIME_TYPE: self._runtime,
            }
            self._adapter_pool_cfg = {DEFAULT_RUNTIME_TYPE: ""}

    @property
    def codex_auth_authority(self) -> CredentialStore | None:
        """Return the daemon-selected global Codex authority, if explicitly set.

        Scheduled deterministic jobs must receive this object by injection;
        they may not infer a Codex authority from their local module pool.
        """
        if self._credential_store is None:
            return None
        try:
            return (
                self._credential_store
                if self._credential_store.has_system_global_authority
                else None
            )
        except Exception:
            return None

    async def _resolve_provider_config(
        self, model_id: str | None
    ) -> dict[str, dict[str, Any]] | None:
        """Look up provider base URL from ``public.provider_config``.

        Delegates to the module-level :func:`resolve_provider_config`.
        """
        return await resolve_provider_config(self._pool, model_id)

    def _get_or_create_adapter(
        self,
        runtime_type: str,
        provider_config: dict[str, dict[str, Any]] | None = None,
    ) -> RuntimeAdapter:
        """Return a cached parent adapter for *runtime_type*, creating one lazily if needed.

        The TOML-configured adapter is seeded at construction time.  When the
        catalog resolves a *different* runtime type, this method instantiates a
        new adapter via :func:`~butlers.core.runtimes.base.create_adapter` and
        caches it.  The caller is responsible for calling ``.create_worker()``
        on the result.
        """
        cfg_str = str(provider_config) if provider_config else ""
        if runtime_type in self._adapter_pool:
            if self._adapter_pool_cfg.get(runtime_type, "") == cfg_str:
                return self._adapter_pool[runtime_type]

        from butlers.core.runtimes.registry import build_runtime_adapter

        adapter = build_runtime_adapter(
            runtime_type,
            codex_authority=self._credential_store,
            provider_config=provider_config,
            butler_name=self._config.name,
            log_root=resolve_log_root(self._config.logging.log_root),
            credential_store=self._credential_store,
        )
        self._adapter_pool[runtime_type] = adapter
        self._adapter_pool_cfg[runtime_type] = cfg_str
        logger.debug("Lazily instantiated adapter for runtime_type=%s", runtime_type)
        return adapter

    async def _next_admissible_failover_candidate(
        self,
        *,
        effective_tier: str,
        attempted_ids: list[uuid.UUID],
        attempt_index: int,
        previous_failure_class: str,
        base_resolution_receipt: dict[str, Any] | None,
        selection_reason: str | None,
        session_id: uuid.UUID | None,
        logical_session_id: str,
        purpose_lane: PurposeLane,
    ) -> tuple[_AdmittedFailoverCandidate | None, int]:
        """Return the next fit-eligible, registered same-tier candidate.

        Capability admission and non-invoked provenance are deliberately shared by
        quota and runtime failover. Keeping those paths on one policy prevents a
        candidate rejected for the original dispatch intent from becoming eligible
        merely because the preceding attempt failed for a different reason.
        """
        if self._pool is None:
            return None, attempt_index

        while attempt_index < _MAX_FAILOVER_ATTEMPTS:
            candidate = await next_same_tier_candidate(
                self._pool,
                self._config.name,
                effective_tier,
                attempted_ids,
            )
            if candidate is None:
                return None, attempt_index

            runtime_type, model, extra_args, entry_id, timeout_s = candidate
            fit_eligible = _receipt_candidate_fit_eligible(
                base_resolution_receipt,
                catalog_entry_id=entry_id,
                effective_tier=effective_tier,
            )
            if fit_eligible is False:
                failure_reason = (
                    "intent_mismatch: candidate was not fit-eligible in the initial "
                    "dispatch resolution"
                )
                logger.warning(
                    "Skipping failover candidate that did not satisfy the original "
                    "dispatch intent for butler=%s catalog_entry_id=%s tier=%s",
                    self._config.name,
                    entry_id,
                    effective_tier,
                )
                attempted_ids.append(entry_id)
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=entry_id,
                    butler=self._config.name,
                    outcome="suppressed",
                    attempt_index=attempt_index,
                    session_id=session_id,
                    failure_reason=failure_reason,
                    error_code="ModelResolutionError",
                    error_message=failure_reason,
                    tool_call_count=0,
                    logical_session_id=logical_session_id,
                    purpose_lane=purpose_lane,
                    resolution_receipt=_suppressed_candidate_receipt(
                        base_resolution_receipt,
                        attempt_index=attempt_index,
                        previous_failure_class=previous_failure_class,
                    ),
                    invoked=False,
                )
                attempt_index += 1
                continue

            resolution_receipt = _attempt_resolution_receipt(
                base_resolution_receipt,
                catalog_entry_id=entry_id,
                runtime_type=runtime_type,
                model_id=model,
                effective_tier=effective_tier,
                attempt_index=attempt_index,
                previous_failure_class=previous_failure_class,
                selection_reason=selection_reason,
            )
            provider_config = await self._resolve_provider_config(model)
            try:
                runtime = self._get_or_create_adapter(runtime_type, provider_config).create_worker()
            except ValueError:
                failure_reason = (
                    "runtime_config_error: unregistered failover runtime before invocation"
                )
                logger.warning(
                    "Skipping unregistered failover runtime_type=%s for butler=%s "
                    "catalog_entry_id=%s",
                    runtime_type,
                    self._config.name,
                    entry_id,
                )
                attempted_ids.append(entry_id)
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=entry_id,
                    butler=self._config.name,
                    outcome="runtime_failure",
                    attempt_index=attempt_index,
                    session_id=session_id,
                    failure_reason=failure_reason,
                    error_code="ModelResolutionError",
                    error_message=failure_reason,
                    tool_call_count=0,
                    logical_session_id=logical_session_id,
                    purpose_lane=purpose_lane,
                    resolution_receipt=resolution_receipt,
                    invoked=False,
                )
                attempt_index += 1
                continue

            return (
                _AdmittedFailoverCandidate(
                    runtime_type=runtime_type,
                    model=model,
                    extra_args=extra_args,
                    catalog_entry_id=entry_id,
                    timeout_s=timeout_s,
                    runtime=runtime,
                    resolution_receipt=resolution_receipt,
                ),
                attempt_index,
            )

        return None, attempt_index

    async def trigger(
        self,
        prompt: str,
        trigger_source: str,
        context: str | None = None,
        max_turns: int = 20,
        parent_context: Context | None = None,
        request_id: str | None = None,
        complexity: Complexity = Complexity.WORKHORSE,
        cwd: str | None = None,
        bypass_butler_semaphore: bool = False,
        max_token_budget: int | None = None,
        max_tool_calls: int = _DEFAULT_MAX_TOOL_CALLS,
        env_override: dict[str, str] | None = None,
        timeout_override: int | None = None,
        ingestion_event_id: str | None = None,
        conversation_id: uuid.UUID | None = None,
        dashboard_turn_id: uuid.UUID | None = None,
        route_lease_lost: asyncio.Event | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        qa_job_launch: QaJobLaunch | None = None,
    ) -> SpawnerResult:
        """Spawn an ephemeral runtime instance.

        Acquires a slot in the per-butler concurrency pool (semaphore), generates
        the MCP config, invokes the runtime via the adapter, and logs the session.

        Parameters
        ----------
        prompt:
            The prompt to send to the runtime instance.
        trigger_source:
            What caused this invocation. Expected values are ``tick``,
            ``external``, ``trigger``, ``route``, or ``schedule:<task-name>``.
        context:
            Optional text to prepend to the prompt. If provided and non-empty,
            this will be prepended to the prompt with two newlines separating them.
        max_turns:
            Maximum number of turns for the runtime session. Defaults to 20.
        parent_context:
            Optional OpenTelemetry context for trace propagation. When provided,
            the spawned session's span will be a child of the parent trace.
        request_id:
            Optional request ID from ingestion request_context (UUIDv7 format).
            For non-ingestion triggers (scheduler, tick), this should be None.
        complexity:
            Task complexity tier used to select a model from the catalog.
            Defaults to ``Complexity.WORKHORSE``.  The catalog is queried with this
            tier. Live pooled dispatches fail closed when no catalog entry fits;
            only pool-free test harnesses use direct-adapter mode.
        cwd:
            Optional working directory for the runtime invocation. When ``None``,
            defaults to the butler's config directory. Used by the self-healing
            dispatcher to set the CWD to an isolated worktree path.
        bypass_butler_semaphore:
            When ``True``, skip the per-butler ``_session_semaphore`` and run the
            session directly after acquiring the global semaphore. Intended for
            the self-healing dispatcher, which manages its own concurrency cap and
            must not block behind ordinary butler sessions.
        max_token_budget:
            Optional per-session token budget (input tokens). When set and the
            completed session's ``input_tokens`` exceeds this value, a
            ``RuntimeError("token_budget_exceeded: ...")`` is raised so the
            failover classifier treats this as a guardrail termination and
            suppresses any same-tier retry.
        max_tool_calls:
            Maximum number of tool calls allowed per session. ``0`` disables
            the limit (default). When exceeded, a
            ``RuntimeError("tool_call_budget_exceeded: ...")`` is raised,
            which the failover classifier suppresses from same-tier retry.
        env_override:
            When provided, replaces the automatically-built credential/env dict
            with this explicit environment map. Used by the QA dispatcher to pass
            a sandboxed environment that strips dangerous variables.
        timeout_override:
            When provided, overrides the resolved per-session timeout for this
            invocation (in seconds). Used by the self-healing and QA dispatchers
            whose workflow watchdog caps may differ from the catalog/default
            session timeout.
        ingestion_event_id:
            Optional UUID of the ``public.ingestion_events`` row that caused
            this trigger. Set by the route handler so the resulting session
            row joins back to the ingestion event (for chronicler contact
            resolution and downstream provenance). Internally-triggered
            sessions (tick, scheduler, manual trigger) leave this as ``None``.
        conversation_id:
            Optional ``public.dashboard_conversations`` anchor id for this
            dispatch (bu-ep4ks.8 follow-up, bu-bkthr). When set on a
            conversational-turn dispatch (``trigger_source == "route"``) and
            the resolved adapter supports it, the spawner opportunistically
            resumes the conversation's last provider-native session instead of
            cold-starting, and persists whatever session id this turn reports
            back onto the conversation for the next turn. ``None`` (the
            default) for every non-route trigger source and for route
            dispatches with no thread-anchored conversation.
        dashboard_turn_id:
            Immutable dashboard user-message id for the durable Stop protocol.
            When present, registration and an atomic pre-invocation claim must
            both succeed before this Spawner may call ``runtime.invoke``.
        route_lease_lost:
            Optional route-inbox ownership signal.  A loss cancels this local
            invocation, but for a dashboard turn it deliberately leaves the
            durable session unresolved so recovery can surface ambiguity rather
            than inventing a failed terminal outcome.
        attachments:
            Optional ``IngestAttachment``-shaped dicts (``media_type``,
            ``storage_ref``, ...) carried by the triggering message
            (bu-2jtfw.7). When any entry's ``media_type`` starts with
            ``"image/"``, the derived :class:`~butlers.core.dispatch_intent.DispatchIntent`
            requires :attr:`~butlers.core.model_capabilities.ModelFeature.VISION`,
            so a catalog with no vision-capable model resolves this dispatch as
            unmeetable rather than silently handing the image to a text-only
            model that would hallucinate a description.

        Returns
        -------
        SpawnerResult
            The result of the runtime invocation.

        Raises
        ------
        RuntimeError
            If the spawner has been stopped and is no longer accepting triggers.
        ValueError
            If ``qa_job_launch`` is given with a non-executor ``trigger_source``.
        """
        if qa_job_launch is not None and not is_executor_trigger(trigger_source):
            # A caller that asked for per-attempt isolation must never get an in-daemon run.
            raise ValueError("qa_job_launch is only valid for an executor trigger source")

        if route_lease_lost is not None and route_lease_lost.is_set():
            raise RouteInboxLeaseLost("route inbox processing lease was already lost")

        if not self._accepting:
            if dashboard_turn_id is not None:
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error="Spawner is shutting down; not accepting new triggers",
                    model=None,
                )
            raise RuntimeError("Spawner is shutting down; not accepting new triggers")

        # Prevent self-trigger deadlocks: an in-flight trigger-sourced session can
        # invoke the trigger tool again via MCP. Waiting on the semaphore here
        # when all slots are occupied would deadlock the runtime call graph.
        # We only reject when every concurrency slot is taken.
        # With n > 1 a free slot may still be available, so we allow the call.
        #
        # Implementation note: we access asyncio.Semaphore._value (a CPython
        # internal) because the public locked() method returns True even when
        # there are waiters but _value > 0 — i.e. free slots still exist. Using
        # locked() would over-reject when concurrent sessions are waiting but a
        # slot is genuinely available. _value has been stable across CPython
        # releases and the access is intentional. Alternatively, track a
        # separate counter if this ever becomes fragile.
        if trigger_source == "trigger" and self._session_semaphore._value == 0:
            error_msg = (
                "Runtime invocation rejected: trigger tool cannot be called while "
                "another session is in flight"
            )
            logger.warning(error_msg)
            return await self._dashboard_preflight_failure(
                dashboard_turn_id=dashboard_turn_id,
                error=error_msg,
                model=None,
            )

        # Implementation note: queue-depth checks read Semaphore._waiters, which
        # is also a CPython internal. We intentionally pair this with _value so
        # backpressure only rejects when no active slot is available and the
        # waiter queue has reached max_queued_sessions. Revisit if asyncio internals
        # change or cross-interpreter portability becomes a requirement.
        raw_waiters = getattr(self._session_semaphore, "_waiters", None)
        queued_waiters = len(raw_waiters or ())
        if self._session_semaphore._value == 0 and queued_waiters >= self._max_queued_sessions:
            error_msg = (
                "Runtime invocation rejected: spawner queue is full "
                f"(max_queued_sessions={self._max_queued_sessions})"
            )
            logger.warning(error_msg)
            return await self._dashboard_preflight_failure(
                dashboard_turn_id=dashboard_turn_id,
                error=error_msg,
                model=None,
            )

        self._in_flight_event.clear()
        task = asyncio.current_task()
        if task is not None:
            self._in_flight.add(task)
        _global_semaphore_acquired = False
        _semaphore_acquired = False
        global_sem = _get_global_semaphore()
        try:
            # Acquire the process-wide global cap first.
            # When all global slots are taken, log at INFO so operators can see
            # that spawns are being queued (metric: spawner_global_queue_depth).
            if global_sem._value == 0:
                logger.info(
                    "Spawn queued waiting for global cap (butler=%s, prompt=%.60r)",
                    self._config.name,
                    prompt,
                )
            self._metrics.spawner_global_queue_depth_inc()
            try:
                await global_sem.acquire()
                _global_semaphore_acquired = True
            finally:
                self._metrics.spawner_global_queue_depth_dec()

            if bypass_butler_semaphore:
                # Healing path: skip per-butler semaphore to avoid deadlock with
                # in-flight ordinary sessions. The healing dispatcher enforces its
                # own concurrency cap (Gate 8) before reaching here.
                _semaphore_acquired = True
                self._metrics.spawner_active_sessions_inc()
                try:
                    return await self._run(
                        prompt,
                        trigger_source,
                        context,
                        max_turns,
                        parent_context,
                        request_id,
                        complexity,
                        cwd=cwd,
                        max_token_budget=max_token_budget,
                        max_tool_calls=max_tool_calls,
                        env_override=env_override,
                        timeout_override=timeout_override,
                        ingestion_event_id=ingestion_event_id,
                        conversation_id=conversation_id,
                        dashboard_turn_id=dashboard_turn_id,
                        route_lease_lost=route_lease_lost,
                        attachments=attachments,
                        qa_job_launch=qa_job_launch,
                    )
                finally:
                    self._metrics.spawner_active_sessions_dec()
            else:
                # Track triggers waiting for the per-butler semaphore slot only
                # (after the global cap is acquired, so the metric reflects
                # per-butler queue depth, not global backpressure wait time).
                self._metrics.spawner_queued_triggers_inc()
                async with self._session_semaphore:
                    # Slot acquired — no longer queued, now active
                    _semaphore_acquired = True
                    self._metrics.spawner_queued_triggers_dec()
                    self._metrics.spawner_active_sessions_inc()
                    try:
                        return await self._run(
                            prompt,
                            trigger_source,
                            context,
                            max_turns,
                            parent_context,
                            request_id,
                            complexity,
                            cwd=cwd,
                            max_token_budget=max_token_budget,
                            max_tool_calls=max_tool_calls,
                            env_override=env_override,
                            timeout_override=timeout_override,
                            ingestion_event_id=ingestion_event_id,
                            conversation_id=conversation_id,
                            dashboard_turn_id=dashboard_turn_id,
                            route_lease_lost=route_lease_lost,
                            attachments=attachments,
                            qa_job_launch=qa_job_launch,
                        )
                    finally:
                        self._metrics.spawner_active_sessions_dec()
        finally:
            # Release global semaphore if acquired (not released via context manager).
            if _global_semaphore_acquired:
                global_sem.release()
            # If the global semaphore was acquired but the per-butler semaphore was not
            # (e.g. cancelled after global acquire but before/during per-butler acquire),
            # queued_triggers_dec was never called inside the async-with block;
            # decrement here to keep the gauge accurate.
            # Skip this in bypass mode: spawner_queued_triggers was never incremented.
            if (
                _global_semaphore_acquired
                and not _semaphore_acquired
                and not bypass_butler_semaphore
            ):
                self._metrics.spawner_queued_triggers_dec()
            if task is not None:
                self._in_flight.discard(task)
            if not self._in_flight:
                self._in_flight_event.set()

    def stop_accepting(self) -> None:
        """Stop accepting new trigger requests.

        Existing in-flight sessions continue until they complete or are
        cancelled via :meth:`drain`.
        """
        self._accepting = False
        logger.info("Spawner stopped accepting new triggers")

    async def drain(self, timeout: float = 30.0) -> None:  # noqa: ASYNC109 - RFC 0001 contract tests pin it
        """Wait for in-flight runtime sessions to complete, up to *timeout* seconds.

        If sessions are still running after the timeout, they are cancelled.

        Parameters
        ----------
        timeout:
            Maximum seconds to wait for in-flight sessions to finish.
        """
        if not self._in_flight:
            logger.info("No in-flight sessions to drain")
            return

        logger.info(
            "Draining %d in-flight session(s) (timeout=%.1fs)",
            len(self._in_flight),
            timeout,
        )
        try:
            await asyncio.wait_for(self._in_flight_event.wait(), timeout=timeout)
            logger.info("All in-flight sessions drained successfully")
        except TimeoutError:
            remaining = len(self._in_flight)
            logger.warning(
                "Drain timeout after %.1fs; cancelling %d in-flight session(s)",
                timeout,
                remaining,
            )
            for task in list(self._in_flight):
                task.cancel()
            # Give cancelled tasks a moment to clean up
            if self._in_flight:
                await asyncio.sleep(0.1)
            self._in_flight.clear()
            self._in_flight_event.set()

    @property
    def in_flight_count(self) -> int:
        """Return the number of currently in-flight runtime sessions."""
        return len(self._in_flight)

    def cancel_session(self, session_id: str) -> bool:
        """Cancel an in-flight session's runtime invocation, if one is running.

        Called from the ``cancel_session`` MCP tool (in-process, same event
        loop) when the dashboard owner clicks Stop. Cancelling the
        ``invoke_task`` unwinds it through the runtime adapter's own
        ``CancelledError`` handler, which kills the underlying CLI subprocess
        -- this is what makes Stop actually stop, rather than merely
        detaching the watching client.

        A Stop click can also land in the pre-invocation window: the session
        row exists (``session_create()`` has run) but ``_run`` hasn't reached
        ``asyncio.create_task(runtime.invoke(...))`` yet, so there is no live
        task here to cancel. ``_pending_invoke_sessions`` (populated by
        ``_run`` as soon as the session row is created) lets this method
        recognize that case and record the cancel intent instead of
        reporting a false "already finished" -- ``_run`` checks it just
        before creating the invoke_task and skips invocation entirely.

        Returns
        -------
        bool
            ``True`` if a running invocation was found and cancelled, or the
            session is real but still in the pre-invocation window (recorded
            for ``_run`` to skip invoking the runtime).
            ``False`` if the session is not currently in flight and not
            pending invocation (already completed, failed, or unknown) --
            callers must treat ``False`` as a benign no-op, not an error.
        """
        session_key = str(session_id)
        task = self._invoke_tasks_by_session.get(session_key)
        if task is not None and not task.done():
            self._owner_cancelled_sessions.add(session_key)
            task.cancel()
            return True
        if session_key in self._pending_invoke_sessions:
            self._owner_cancelled_sessions.add(session_key)
            return True
        return False

    async def cancel_session_and_wait(self, session_id: str, *, timeout_s: float = 25.0) -> bool:
        """Cancel a runtime and wait for its durable owner-cancel acknowledgement.

        ``cancel_session`` is intentionally synchronous for in-process callers,
        but an MCP caller must not report ``cancelled=True`` merely because a
        task received ``.cancel()``.  This method waits for the runtime coroutine
        to finish. A dashboard-controlled session also must record an exact
        cancellation acknowledgement; releasing ``invoke_active`` alone only
        proves that an attempt stopped being live, not why it stopped.
        """
        session_key = str(session_id)
        task = self._invoke_tasks_by_session.get(session_key)
        acknowledged_event = self._dashboard_cancel_acknowledged_events.get(session_key)
        settled_event = self._dashboard_cancel_settled_events.get(session_key)
        if task is None or task.done():
            if session_key in self._pending_invoke_sessions:
                self._owner_cancelled_sessions.add(session_key)
                if settled_event is not None:
                    try:
                        await asyncio.wait_for(settled_event.wait(), timeout=timeout_s)
                    except TimeoutError:
                        logger.warning(
                            "Timed out waiting for pending dashboard Stop to settle "
                            "(session_id=%s)",
                            session_id,
                        )
                        return False
                return True
            return False

        self._owner_cancelled_sessions.add(session_key)
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except asyncio.CancelledError:
            # The invoke task's expected cancellation reaches awaiters as a
            # CancelledError.  A cancellation of *this* MCP handler must still
            # propagate so FastMCP can stop the request normally.
            if not task.done():
                raise
            if not task.cancelled():
                return False
        except TimeoutError:
            logger.warning("Timed out waiting for runtime Stop (session_id=%s)", session_id)
            return False
        except Exception:
            # A non-cancellation failure proves only that the runtime ended.
            # It cannot be reported as an owner-confirmed Stop.
            return False
        else:
            # The adapter returned normally despite .cancel(); that is not an
            # acknowledgement that it stopped for this owner request.
            return False

        if settled_event is not None:
            try:
                await asyncio.wait_for(settled_event.wait(), timeout=timeout_s)
            except TimeoutError:
                logger.warning(
                    "Timed out waiting for dashboard Stop to settle (session_id=%s)",
                    session_id,
                )
                return False
        elif acknowledged_event is not None:
            try:
                await asyncio.wait_for(acknowledged_event.wait(), timeout=timeout_s)
            except TimeoutError:
                logger.warning(
                    "Timed out waiting for dashboard cancel acknowledgement (session_id=%s)",
                    session_id,
                )
                return False
        return True

    async def _dashboard_preflight_failure(
        self,
        *,
        dashboard_turn_id: uuid.UUID | None,
        error: str,
        model: str | None,
        resolution_receipt: dict[str, Any] | None = None,
    ) -> SpawnerResult:
        """Record a pre-invocation dashboard failure before returning it."""
        if dashboard_turn_id is not None and self._pool is not None:
            try:
                terminal = await mark_terminal(
                    self._pool,
                    message_id=dashboard_turn_id,
                    state="failed",
                )
            except Exception:
                logger.exception(
                    "Could not record dashboard pre-invocation failure (message=%s, butler=%s)",
                    dashboard_turn_id,
                    self._config.name,
                )
            else:
                if terminal.outcome not in {"finished", "cancelled"}:
                    logger.warning(
                        "Dashboard pre-invocation failure did not become terminal "
                        "(message=%s, outcome=%s)",
                        dashboard_turn_id,
                        terminal.outcome,
                    )
        return SpawnerResult(
            success=False,
            error=error,
            model=model,
            resolution_receipt=resolution_receipt,
        )

    @staticmethod
    def _normalize_mcp_warmup_url(url: str) -> str | None:
        """Return a canonical warmup URL without per-session query params."""
        if not isinstance(url, str) or not url.strip():
            return None
        parsed = urlsplit(prefer_ipv4_loopback_url(canonical_runtime_mcp_url(url.strip())))
        if not parsed.scheme or not parsed.netloc:
            return None
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", ""))

    async def _ensure_mcp_endpoints_warmed(self, mcp_servers: dict[str, Any]) -> None:
        """Best-effort one-time MCP warmup before the first MCP-backed spawn.

        Daemon startup also schedules background warmup, but that task is
        intentionally fire-and-forget. A session triggered immediately after
        boot can therefore still beat the background task and hit a cold MCP
        server. Warm once on the spawn path so the first real Codex session
        does not depend on startup timing.
        """
        if not mcp_servers:
            return

        candidate_urls = [
            normalized
            for normalized in (
                self._normalize_mcp_warmup_url(server_cfg.get("url", ""))
                for server_cfg in mcp_servers.values()
                if isinstance(server_cfg, dict)
            )
            if normalized is not None
        ]
        if not candidate_urls:
            return

        async with self._mcp_warmup_lock:
            pending_urls = [
                url for url in dict.fromkeys(candidate_urls) if url not in self._warmed_mcp_urls
            ]
            if not pending_urls:
                return

            try:
                from butlers.core.mcp_warmup import warmup_mcp_urls

                results = await warmup_mcp_urls(self._config.name, pending_urls)
            except Exception:
                logger.warning(
                    "Pre-spawn MCP warmup failed for butler=%s; continuing without warmup",
                    self._config.name,
                    exc_info=True,
                )
                return

            warmed_now = 0
            for result in results:
                url = result.get("url")
                if result.get("success") and isinstance(url, str) and url:
                    self._warmed_mcp_urls.add(url)
                    warmed_now += 1
                    count = result.get("tool_count")
                    size = result.get("tool_schema_bytes")
                    if isinstance(count, int) and isinstance(size, int):
                        self._mcp_tool_surface[url] = (count, size)

            if warmed_now:
                logger.debug(
                    "Pre-spawn MCP warmup completed for butler=%s warmed_urls=%d",
                    self._config.name,
                    warmed_now,
                )

    def _fire_speculative_prewarm(self, *, resolved_runtime_type: str, trigger_source: str) -> None:
        """Fire-and-forget prewarm kicked off from the routing/classification decision.

        Slice 4 of bu-ep4ks.13's follow-up (bu-k9te9): MCP/codex warmup previously ran
        lazily on the spawn critical path even though the resolved runtime_type (this
        dispatch's "classification decision") was already known well before invocation.
        This is called as soon as that decision settles -- immediately after model
        resolution and any spend-rule override, well before the permission/quota/ceiling
        gates, provider-config resolution, system-prompt/situational-context/memory-context
        fetches, and credential/env building that ``_run`` still has to do regardless. By
        the time ``_run`` reaches its own on-path warmup calls (``_ensure_mcp_endpoints_warmed``
        here, and ``CodexAdapter.invoke()``'s pre-warm check), this task has typically
        already finished, so those on-path calls become no-ops (cache hits) instead of
        real work.

        STRICTLY off the critical path:
        - Never awaited by the caller (``asyncio.create_task``, fire-and-forget).
        - Every operation inside is independently wrapped and swallows its own
          exceptions -- a prewarm failure can, at worst, leave the LATER on-path warmup
          calls doing the same real work they would have done anyway; it can never fail,
          delay, or alter the dispatch itself.
        - Writes no ``public.model_dispatch_attempts`` provenance -- this is plumbing
          warmup, not a dispatch attempt, and must never appear on that trail.
        - Uses only the butler's own base MCP URL (no runtime_session_id query param,
          which is not yet minted this early) -- ``_ensure_mcp_endpoints_warmed``
          normalizes to scheme://netloc/path before deduping
          (``_normalize_mcp_warmup_url``), so the later on-path call's fully-qualified
          URL still matches this entry in ``self._warmed_mcp_urls``.
        """

        async def _prewarm() -> None:
            if trigger_source not in ("healing", "qa"):
                # healing/qa sessions never attach MCP servers (see the mirrored
                # condition in _run); nothing to speculatively warm for them.
                try:
                    await self._ensure_mcp_endpoints_warmed(
                        {self._config.name: {"url": runtime_mcp_url(self._config.port)}}
                    )
                except Exception:
                    logger.debug(
                        "Speculative MCP warmup failed for butler=%s (non-fatal)",
                        self._config.name,
                        exc_info=True,
                    )
            try:
                adapter = self._get_or_create_adapter(resolved_runtime_type)
                await adapter.speculative_prewarm()
            except Exception:
                logger.debug(
                    "Speculative runtime prewarm failed for butler=%s runtime_type=%s (non-fatal)",
                    self._config.name,
                    resolved_runtime_type,
                    exc_info=True,
                )

        asyncio.create_task(_prewarm())

    async def _run(
        self,
        prompt: str,
        trigger_source: str,
        context: str | None = None,
        max_turns: int = 20,
        parent_context: Context | None = None,
        request_id: str | None = None,
        complexity: Complexity = Complexity.WORKHORSE,
        cwd: str | None = None,
        max_token_budget: int | None = None,
        max_tool_calls: int = _DEFAULT_MAX_TOOL_CALLS,
        env_override: dict[str, str] | None = None,
        timeout_override: int | None = None,
        ingestion_event_id: str | None = None,
        conversation_id: uuid.UUID | None = None,
        dashboard_turn_id: uuid.UUID | None = None,
        route_lease_lost: asyncio.Event | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        qa_job_launch: QaJobLaunch | None = None,
    ) -> SpawnerResult:
        """Internal: run the runtime invocation (called under lock)."""
        session_id: uuid.UUID | None = None
        fact_invocation_token: str | None = None
        runtime_session_id: str | None = None
        spawner_result: SpawnerResult | None = None
        runtime_invoked = False
        # Set once the current attempt's invoked row is written, so the
        # cancellation handler never double-records it.
        _invoked_attempt_recorded = False
        dashboard_turn_session_registered = False
        # Direct cancellation of trigger() normally means daemon drain and
        # must propagate.  A route-inbox worker instead gives us this explicit
        # event so the same cancellation can preserve an unprovable dashboard
        # predecessor for recovery instead of finalizing it as failed.
        dashboard_route_lease_lost = False
        dashboard_cancel_settled_event: asyncio.Event | None = None
        dashboard_owner_cancel_acknowledged = False
        # The durable registration gate can raise CancelledError before the
        # failover loop initializes its per-attempt variables.  Keep this
        # outer state defined for the cancellation handler in that early path.
        dashboard_invoke_claimed = False
        # When the MCPToolDiscoveryError handler consumes the runtime-session
        # tool-call buffer, it stores the result here so the failure-path
        # exception handler does not re-consume an empty buffer.
        preconsumed_runtime_tool_calls: list[dict[str, Any]] | None = None
        # Set to True when the failover loop already ran classify_failover_eligibility
        # and emitted the suppressed metric for this exception.  The outer except
        # block skips classification for exceptions that are already classified.
        _failover_already_classified: bool = False
        _terminal_executor_env_unfit: bool = False
        routing_context = _capture_pipeline_routing_context()
        purpose_lane = purpose_lane_from_routing_context(routing_context)
        # Ledger token tracking: set as soon as the adapter reports usage so that
        # ledger recording in the finally block captures tokens even when post-invoke
        # processing fails (e.g. session_complete raises). Tokens are consumed by the
        # upstream provider on invocation regardless of later failure.
        _ledger_input_tokens: int | None = None
        _ledger_output_tokens: int | None = None
        _ledger_cached_input_tokens: int = 0
        _ledger_cache_creation_tokens: int = 0
        # Resume-outcome tracking (bu-hz0g0): set only when a conversational
        # (trigger_source == "route") turn on a resume-capable adapter actually
        # attempts a provider-native session resume. Stays None for every
        # other dispatch -- see record_token_usage()'s resume_outcome docstring
        # for the exact vocabulary.
        _resume_outcome: str | None = None
        _composed_prompt_digest: ComposedPrompt | None = None

        # Prepend context to prompt if provided
        final_prompt = prompt
        if context:
            final_prompt = f"{context}\n\n{prompt}"

        if route_lease_lost is not None and route_lease_lost.is_set():
            raise RouteInboxLeaseLost("route inbox processing lease was already lost")

        if dashboard_turn_id is not None and self._pool is None:
            return await self._dashboard_preflight_failure(
                dashboard_turn_id=dashboard_turn_id,
                error="Dashboard turn control requires a database pool before invocation.",
                model=None,
            )

        # Resolve model from the catalog. A populated catalog whose candidates
        # all fail hard fit is an explicit refusal, not a reason to bypass the
        # dispatch intent through a hidden model. When the catalog itself is
        # empty/unavailable, a live daemon fails before invocation: proceeding
        # without a catalog entry would bypass permission, quota, ceiling,
        # breaker, and dispatch-provenance gates keyed by catalog_entry_id.
        # Pool-free direct-adapter mode remains available for isolated harnesses
        # and still checks the adapter baseline against the required intent.
        # resolve_model_with_effective_tier returns a 6-tuple including the effective tier
        # needed to restrict same-tier failover attempts.
        direct_runtime_type = DEFAULT_RUNTIME_TYPE
        direct_runtime_model = _DIRECT_RUNTIME_MODEL_ID
        catalog_result = None
        _resolution_receipts = []
        _catalog_resolution_error: Exception | None = None
        # ---------------------------------------------------------------------------
        # Quota gate fold (bu-ep4ks.13 follow-up / bu-k9te9): quota_aware=True folds
        # the pre-spawn token-quota check for the top-priority tier candidate into
        # this same round trip (see resolve_model_with_effective_tier's docstring for
        # the exact equivalence argument). True whenever the fold could PROVE the
        # winning tier's top-priority candidate(s) all have quota headroom -- in that
        # case the sequential check_token_quota/next_same_tier_candidate loop below is
        # entirely skipped as redundant. Left False (the pre-fold, always-run-the-loop
        # behavior) whenever the fold could not prove that: TierQuotaExhausted was
        # raised (a top-priority candidate is quota-blocked; catalog_result gets the
        # quota-unaware tie-break winner instead, i.e. exactly what a quota_aware=False
        # call would have returned), or a spend rule reroutes the model afterward (the
        # fold's quota_ok data applies to the pre-rule candidate, not the rule's
        # target).
        _initial_quota_confirmed = False
        # Dispatch intent (bu-6jv4m.7): what this particular spawn actually needs from a
        # model, derived deterministically from the trigger source and complexity -- no
        # LLM, no prompt content. Its load-bearing job here is capability fit: every
        # trigger source except ``healing``/``qa`` gets MCP tool wiring below, and a
        # runtime that cannot accept tools (``ApiAdapter`` raises on non-empty
        # ``mcp_servers``) must be disqualified during resolution rather than at invoke
        # time, when the session has already been created and the fallback is a failure.
        _has_image_attachment = bool(attachments) and any(
            str(att.get("media_type", "")).startswith("image/") for att in attachments
        )
        _vision_required = (ModelFeature.VISION,) if _has_image_attachment else ()
        dispatch_intent = derive_dispatch_intent(
            trigger_source,
            complexity,
            deadline_s=timeout_override,
            extra_required_features=_vision_required,
            purpose_lane=purpose_lane,
        )
        if self._pool is not None:
            try:
                catalog_result = await resolve_model_with_effective_tier(
                    self._pool,
                    self._config.name,
                    complexity,
                    # An executor resolves at its exact rung: no silent downgrade to a
                    # cheaper, specialty or local entry (RFC 0038 D16/D18, bu-ejow5p.5).
                    allow_tier_fallthrough=not is_executor_trigger(trigger_source),
                    quota_aware=True,
                    intent=dispatch_intent,
                    receipt_sink=_resolution_receipts,
                )
                _initial_quota_confirmed = catalog_result is not None
            except TierQuotaExhausted as _quota_exc:
                catalog_result = _quota_exc.representative
                _initial_quota_confirmed = False
            except Exception as exc:
                _catalog_resolution_error = exc
                logger.warning(
                    "Catalog model resolution failed for butler=%s complexity=%s; "
                    "live dispatch will fail closed (error_class=%s)",
                    self._config.name,
                    complexity,
                    type(exc).__name__,
                )

        # Only trust the catalog result when it is a properly-typed tuple.
        _catalog_valid = (
            catalog_result is not None
            and isinstance(catalog_result, tuple)
            and len(catalog_result) == 6
            and isinstance(catalog_result[0], str)
            and isinstance(catalog_result[1], str)
            and isinstance(catalog_result[2], list)
            and isinstance(catalog_result[4], int)
            and isinstance(catalog_result[5], str)
        )
        catalog_entry_id: uuid.UUID | None = None
        catalog_timeout_s: int | None = None
        # Effective tier pinned from initial resolution for same-tier failover.
        # None in explicit pool-free direct-adapter mode (no catalog tier).
        _failover_effective_tier: str | None = None
        if _catalog_valid:
            assert catalog_result is not None  # narrowing for type checker
            (
                resolved_runtime_type,
                model,
                catalog_extra_args,
                catalog_entry_id,
                catalog_timeout_s,
                _failover_effective_tier,
            ) = catalog_result
            resolution_source = "catalog"
        else:
            _resolution = _resolution_receipts[-1] if _resolution_receipts else None
            _base_resolution_receipt = (
                bound_resolution_receipt(_resolution.describe())
                if _resolution is not None
                else None
            )
            if _resolution is not None and _resolution.candidates:
                resolution_error = _no_selection_error(_resolution)
                logger.error(
                    "Model resolution refused invocation for butler=%s complexity=%s: %s",
                    self._config.name,
                    complexity,
                    resolution_error,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=f"ModelResolutionError: {resolution_error}",
                    model=None,
                    resolution_receipt=_base_resolution_receipt,
                )

            if self._pool is not None:
                code = (
                    "catalog_unavailable"
                    if _catalog_resolution_error is not None
                    else "no_eligible_catalog_entries"
                )
                resolution_error = ModelResolutionError(code)
                logger.error(
                    "Model resolution refused invocation for butler=%s complexity=%s: %s",
                    self._config.name,
                    complexity,
                    resolution_error,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=f"ModelResolutionError: {resolution_error}",
                    model=None,
                    resolution_receipt=_base_resolution_receipt,
                )

            direct_runtime_fit = evaluate_fit(
                dispatch_intent,
                adapter_capability_baseline(direct_runtime_type),
            )
            if not direct_runtime_fit.eligible:
                resolution_error = ModelResolutionError(
                    f"direct_runtime_unfit: {_fit_summary(dispatch_intent, direct_runtime_fit)}"
                )
                logger.error(
                    "Model resolution refused pool-free direct invocation for "
                    "butler=%s complexity=%s: %s",
                    self._config.name,
                    complexity,
                    resolution_error,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=f"ModelResolutionError: {resolution_error}",
                    model=None,
                    resolution_receipt=_base_resolution_receipt,
                )

            resolved_runtime_type = direct_runtime_type
            model = direct_runtime_model
            catalog_extra_args = []
            catalog_timeout_s = None
            resolution_source = "direct_runtime"
        if _catalog_valid:
            _base_resolution_receipt = (
                _resolution_receipts[-1].describe() if _resolution_receipts else None
            )

        # ---------------------------------------------------------------------------
        # Ceiling gate fold (bu-ep4ks.13 follow-up / bu-k9te9): kick off the monthly
        # spend-ceiling fetch CONCURRENTLY with the permission check and quota gate
        # below, instead of sequentially after they finish (the old position). The
        # ceiling is a GLOBAL, model-independent budget (see check_monthly_ceiling's
        # docstring), so which candidate ultimately gets dispatched never changes
        # whether/when this fetch is safe to start -- only WHEN its two-round-trip
        # result (public.spend_ceiling row + priced MTD ledger usage) becomes
        # available changes. The DENY decision itself stays exactly where it was
        # (evaluated after the quota gate settles, against the final resolved
        # catalog_entry_id) -- this task is only awaited there, not consulted early.
        # Gated on catalog_entry_id is not None to match the existing ceiling gate's
        # own gating (direct_runtime never touches the catalog tables), so no new
        # query fires on a path that previously issued none.
        _ceiling_task: asyncio.Task | None = None
        if catalog_entry_id is not None and self._pool is not None:
            _ceiling_task = asyncio.create_task(check_monthly_ceiling(self._pool))

        logger.debug(
            "Model resolution: butler=%s complexity=%s source=%s runtime_type=%s model=%s",
            self._config.name,
            complexity,
            resolution_source,
            resolved_runtime_type,
            model,
        )

        # ---------------------------------------------------------------------------
        # Spend routing rules (public.spend_rules) — model SELECTION override
        #
        # The Settings → Spend page stores ordered routing rules (condition → action,
        # position-sorted) and promises "rules evaluate top-to-bottom and the first
        # match wins". Until now that copy was a lie: rules were stored, reorderable,
        # and fed a decorative saved_7d analytics value, but were NEVER consulted at
        # dispatch. Here we make the promise real — after tier resolution and BEFORE
        # the spawn-time DENY gates (permissions / quota / ceiling). A matching rule
        # re-routes the resolved model to the rule's target (action.model), re-resolved
        # to a real dispatchable catalog row so downstream quota / failover / ledger all
        # operate on the rule-selected model. This is a SELECTION step (which model),
        # distinct from the authorization (permissions) and budget (quota/ceiling) DENY
        # gates below. apply_spend_routing_rules fails closed on an unreadable
        # rule set (bu-svqpzo.15). Only runs on a real catalog resolution (direct_runtime has no
        # catalog_entry_id to route from).
        # ---------------------------------------------------------------------------
        # Per-call USD cap surfaced by a matching spend rule's action.max_cost_per_call
        # effect (None when no rule sets a cap). Enforced as a DENY gate below.
        _spend_rule_max_cost_per_call: float | None = None
        # Breaker state of a rule-selected model whose circuit breaker was open
        # at rule-resolution time (bu-14j0m, decision (b)). Non-None means an
        # operator spend rule deliberately routed to a breaker-open model; we
        # honor the rule and record the fact on the dispatch-attempt trail
        # (below, once effective_request_id is minted) rather than excluding it.
        _spend_rule_breaker_open = None
        # Did a spend rule actually change the resolved catalog entry? Tracked so the
        # quota-gate fold below knows its quota_ok guarantee (computed for the
        # PRE-rule candidate) no longer applies once the model changes underneath it,
        # and must fall back to the sequential quota loop for the rule-selected model
        # -- exactly the pre-fold behavior, since the old code always quota-checked
        # whatever apply_spend_routing_rules produced.
        _pre_rule_catalog_entry_id = catalog_entry_id
        _receipt_selection_reason: str | None = None
        _routing_result: SpendRoutingResult | None = None
        _spend_rules_refusal: str | None = None
        if catalog_entry_id is not None and self._pool is not None:
            try:
                _routing_result = await apply_spend_routing_rules(
                    self._pool,
                    self._config.name,
                    _failover_effective_tier or complexity,
                    (
                        resolved_runtime_type,
                        model,
                        catalog_extra_args,
                        catalog_entry_id,
                        catalog_timeout_s,
                    ),
                    trigger_source=(
                        purpose_lane
                        if purpose_lane == PURPOSE_LANE_PRIVATE_CONTENT
                        else trigger_source
                    ),
                )
                (
                    resolved_runtime_type,
                    model,
                    catalog_extra_args,
                    catalog_entry_id,
                    catalog_timeout_s,
                ) = _routing_result.resolved
                _spend_rule_max_cost_per_call = _routing_result.max_cost_per_call
                _spend_rule_breaker_open = _routing_result.breaker_open
            except Exception as exc:
                # Fail closed (bu-svqpzo.15, .22): a matched rule may carry an owner-set per-call
                # cap, so an unreadable rule set or any evaluation error refuses the dispatch
                # below instead of keeping the tier-resolved model and dropping the cap.
                _spend_rules_refusal = (
                    str(exc)
                    if isinstance(exc, SpendRulesUnavailable)
                    else SPEND_RULES_UNAVAILABLE_REASON
                )
                logger.warning(
                    "Spend routing-rule evaluation failed for butler=%s; refusing: %s",
                    self._config.name,
                    _spend_rules_refusal,
                    exc_info=not isinstance(exc, SpendRulesUnavailable),
                )
        _spend_rule_fired = catalog_entry_id != _pre_rule_catalog_entry_id
        if _spend_rule_fired:
            _receipt_selection_reason = "spend_rule_override"

        # Every post-resolution override remains subordinate to the original
        # dispatch intent. Spend policy may change the winner,
        # but they cannot turn a hard-fit exclusion into an invocable selection.
        final_fit_eligible = (
            None
            if catalog_entry_id is None or _failover_effective_tier is None
            else _receipt_candidate_fit_eligible(
                _base_resolution_receipt,
                catalog_entry_id=catalog_entry_id,
                effective_tier=_failover_effective_tier,
            )
        )
        if final_fit_eligible is False:
            required = (
                ",".join(sorted(str(feature) for feature in dispatch_intent.required_features))
                or "none"
            )
            selection_reason = _receipt_selection_reason or "post_resolution_selection"
            resolution_error = ModelResolutionError(
                (
                    "post_resolution_selection_unfit: "
                    f"selection_reason={selection_reason}; required_features={required}"
                )[:_MAX_MODEL_RESOLUTION_ERROR_CHARS]
            )
            logger.error(
                "Post-resolution model selection refused invocation for "
                "butler=%s complexity=%s selection_reason=%s: %s",
                self._config.name,
                complexity,
                selection_reason,
                resolution_error,
            )
            return await self._dashboard_preflight_failure(
                dashboard_turn_id=dashboard_turn_id,
                error=f"ModelResolutionError: {resolution_error}",
                model=model,
                resolution_receipt=_base_resolution_receipt,
            )

        # Speculative prewarm (bu-ep4ks.13 follow-up / bu-k9te9, slice 4): the runtime_type
        # this dispatch will use is now settled before quota failover, regardless of
        # whether resolution came from the catalog or pool-free direct mode. Fire the
        # warmup speculatively here -- fire-and-forget, off the critical path -- so it
        # overlaps with the permission/quota/ceiling gates and pre-invocation context
        # fetches below instead of only starting right before the actual invoke() call.
        self._fire_speculative_prewarm(
            resolved_runtime_type=resolved_runtime_type, trigger_source=trigger_source
        )

        # ---------------------------------------------------------------------------
        # Same-tier failover: quota-skip loop
        #
        # Before invoking, check quota for the resolved catalog entry.  If exhausted,
        # skip to the next same-tier candidate.  Hard-block only when no candidates
        # remain.  The attempted_ids list grows as we skip quota-exhausted entries.
        # ---------------------------------------------------------------------------

        # Mint effective_request_id here (before the quota-skip loop) so that
        # quota_skip rows share the same logical_session_id as subsequent rows
        # (suppressed / runtime_failure / success) even when request_id is None
        # (scheduler/tick triggers).
        effective_request_id: str = request_id or generate_uuid7_string()
        _current_resolution_receipt = _attempt_resolution_receipt(
            _base_resolution_receipt,
            catalog_entry_id=catalog_entry_id,
            runtime_type=resolved_runtime_type,
            model_id=model,
            effective_tier=_failover_effective_tier,
            attempt_index=0,
            selection_reason=_receipt_selection_reason,
        )
        _next_attempt_index = 0

        if (
            _spend_rules_refusal is not None
            and catalog_entry_id is not None
            and self._pool is not None
        ):
            logger.warning(
                "Spawn blocked for butler=%s: %s", self._config.name, _spend_rules_refusal
            )
            await _write_dispatch_attempt(
                self._pool,
                catalog_entry_id=catalog_entry_id,
                butler=self._config.name,
                outcome="quota_skip",
                attempt_index=_next_attempt_index,
                failure_reason=_spend_rules_refusal,
                tool_call_count=0,
                logical_session_id=effective_request_id,
                purpose_lane=purpose_lane,
                produce_fleet_halt=False,
                resolution_receipt=_current_resolution_receipt,
            )
            return await self._dashboard_preflight_failure(
                dashboard_turn_id=dashboard_turn_id,
                error=_spend_rules_refusal,
                model=model,
            )

        # Breaker-open rule override (bu-14j0m, decision (b)): if an operator
        # spend rule routed to a model whose dispatch-outcome circuit breaker
        # was open at resolution, record ONE informational attempt row so the
        # "why did this session fail" trail shows the breaker was open when the
        # operator rule selected the model. The rule is still honored (the model
        # stays selected); this row is observational only, and its outcome is
        # deliberately not runtime_failure/success so it never trips or resets
        # the breaker. Best-effort — _write_dispatch_attempt never raises.
        if (
            _spend_rule_breaker_open is not None
            and catalog_entry_id is not None
            and self._pool is not None
        ):
            await _write_dispatch_attempt(
                self._pool,
                catalog_entry_id=catalog_entry_id,
                butler=self._config.name,
                outcome=BREAKER_OPEN_RULE_OVERRIDE_OUTCOME,
                attempt_index=0,
                failure_reason=(
                    f"{BREAKER_OPEN_RULE_OVERRIDE_REASON_PREFIX}: model '{model}' had "
                    f"{_spend_rule_breaker_open.consecutive_failures} consecutive runtime "
                    f"failures (last attempt {_spend_rule_breaker_open.last_attempt_at}); "
                    "operator spend rule honored (not excluded), same-tier failover available"
                ),
                tool_call_count=0,
                logical_session_id=effective_request_id,
                purpose_lane=purpose_lane,
                resolution_receipt=_current_resolution_receipt,
            )
            _next_attempt_index += 1
            _current_resolution_receipt = _attempt_resolution_receipt(
                _base_resolution_receipt,
                catalog_entry_id=catalog_entry_id,
                runtime_type=resolved_runtime_type,
                model_id=model,
                effective_tier=_failover_effective_tier,
                attempt_index=_next_attempt_index,
                selection_reason=_receipt_selection_reason,
            )

        _attempted_ids: list[uuid.UUID] = []
        _prepared_runtime: RuntimeAdapter | None = None

        # ---------------------------------------------------------------------------
        # Permissions-matrix enforcement (public.permissions)
        #
        # The Settings → Permissions matrix governs which butler may act. Before this
        # gate the matrix was decorative: cells were persisted + audited but never
        # consulted at runtime. Here we enforce the per-butler ``spawn`` permission at
        # the universal choke point where a butler acts — the spawn. A cell flipped to
        # ``granted=false`` blocks the spawn outright (no model can bring it back; this
        # is an authorization decision, not a budget one). Mirrors the spend-ceiling /
        # token-quota denial path: a ``quota_skip`` dispatch-attempt row (so the denial
        # is observable in provenance) plus a failed SpawnerResult. check_permission
        # fails closed: an unreadable permission store refuses the spawn (bu-svqpzo.3).
        # ---------------------------------------------------------------------------
        if catalog_entry_id is not None and self._pool is not None:
            perm = await check_permission(self._pool, self._config.name, SPAWN_PERMISSION)
            if not perm.allowed:
                perm_msg = denial_message(perm, self._config.name, SPAWN_PERMISSION)
                logger.warning(
                    "Spawn blocked by permissions matrix for butler=%s: %s",
                    self._config.name,
                    perm_msg,
                )
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome="quota_skip",
                    attempt_index=_next_attempt_index,
                    failure_reason=perm_msg,
                    tool_call_count=0,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    resolution_receipt=_current_resolution_receipt,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=perm_msg,
                    model=model,
                )

        # Quota-gate fold fast path (bu-ep4ks.13 follow-up / bu-k9te9): skip this
        # sequential loop entirely when the resolve-CTE fold already proved the
        # top-priority candidate has quota headroom AND no spend rule rerouted the
        # model out from under that guarantee. See resolve_model_with_effective_tier's
        # ``quota_aware`` docstring and the ``_spend_rule_fired`` comment above for the
        # exact equivalence argument -- whenever either condition is false, this loop
        # runs exactly as it did before the fold existed.
        _quota_fast_path_ok = _initial_quota_confirmed and not _spend_rule_fired
        if catalog_entry_id is not None and self._pool is not None and not _quota_fast_path_ok:
            while True:
                quota = await check_token_quota(self._pool, catalog_entry_id)
                if quota.allowed:
                    break
                # Quota exhausted: record and skip to next same-tier candidate.
                windows_exceeded = []
                if quota.limit_24h is not None and quota.usage_24h >= quota.limit_24h:
                    windows_exceeded.append(
                        f"24h (used={quota.usage_24h}, limit={quota.limit_24h})"
                    )
                if quota.limit_30d is not None and quota.usage_30d >= quota.limit_30d:
                    windows_exceeded.append(
                        f"30d (used={quota.usage_30d}, limit={quota.limit_30d})"
                    )
                alias = model or str(catalog_entry_id)
                if quota.unavailable:
                    quota_msg = (
                        f"Token quota unavailable for catalog entry '{alias}': "
                        "the quota state could not be read"
                    )
                else:
                    quota_msg = f"Token quota exhausted for catalog entry '{alias}': " + "; ".join(
                        windows_exceeded
                    )
                logger.warning(
                    "Quota refused for butler=%s catalog_entry_id=%s; "
                    "seeking next same-tier candidate: %s",
                    self._config.name,
                    catalog_entry_id,
                    quota_msg,
                )
                _skipped_attempt_index = _next_attempt_index
                _attempted_ids.append(catalog_entry_id)
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome="quota_skip",
                    attempt_index=_skipped_attempt_index,
                    failure_reason=quota_msg,
                    tool_call_count=0,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    resolution_receipt=_current_resolution_receipt,
                )
                _next_attempt_index += 1

                if _failover_effective_tier is None:
                    # No tier pinned (shouldn't happen in this branch, but be safe)
                    return await self._dashboard_preflight_failure(
                        dashboard_turn_id=dashboard_turn_id,
                        error=quota_msg,
                        model=model,
                    )

                (
                    admitted_candidate,
                    _next_attempt_index,
                ) = await self._next_admissible_failover_candidate(
                    effective_tier=_failover_effective_tier,
                    attempted_ids=_attempted_ids,
                    attempt_index=_next_attempt_index,
                    previous_failure_class="quota_exhausted",
                    base_resolution_receipt=_base_resolution_receipt,
                    selection_reason=_receipt_selection_reason,
                    session_id=None,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                )
                if admitted_candidate is None:
                    # No candidates remain: hard block.
                    self._metrics.record_failover_exhausted(tier=_failover_effective_tier)
                    logger.warning(
                        "All same-tier candidates exhausted after quota skips for "
                        "butler=%s tier=%s",
                        self._config.name,
                        _failover_effective_tier,
                    )
                    # The last skipped entry is also the exhausted entry; no extra
                    # row needed — the quota_skip row already captures it.
                    return await self._dashboard_preflight_failure(
                        dashboard_turn_id=dashboard_turn_id,
                        error=quota_msg,
                        model=model,
                    )

                # Advance to the next candidate.
                self._metrics.record_failover_attempt(
                    from_model=model,
                    to_model=admitted_candidate.model,
                    reason="quota_exhausted",
                )
                resolved_runtime_type = admitted_candidate.runtime_type
                model = admitted_candidate.model
                catalog_extra_args = admitted_candidate.extra_args
                catalog_entry_id = admitted_candidate.catalog_entry_id
                catalog_timeout_s = admitted_candidate.timeout_s
                _prepared_runtime = admitted_candidate.runtime
                _current_resolution_receipt = admitted_candidate.resolution_receipt
                # Loop again to check quota for the new candidate.

        # ---------------------------------------------------------------------------
        # Monthly spend-ceiling enforcement
        #
        # Independent of (and in addition to) the per-catalog-entry token quota above:
        # block the spawn when month-to-date spend has reached the configured monthly
        # USD ceiling.  Unlike the token quota — which is per-model and can be skipped
        # to a same-tier fallback — the ceiling is a global budget, so exceeding it is
        # a hard block regardless of which model resolved (switching models would not
        # bring spend back under budget).  Reuses the quota denial path: a
        # ``quota_skip`` dispatch-attempt row (so the denial is observable in
        # provenance) plus a failed SpawnerResult.  check_monthly_ceiling fails closed: a
        # DB/pricing error returns ``unavailable`` and refuses the dispatch.
        # ---------------------------------------------------------------------------
        if catalog_entry_id is not None and self._pool is not None:
            # Consume the concurrently-prefetched ceiling result (kicked off right
            # after model resolution, above) instead of issuing a fresh sequential
            # fetch here -- same DENY decision, same inputs, just no longer paying
            # this gate's latency serially after the quota gate. Defensive direct-call
            # fallback in case _ceiling_task was somehow never created (should not
            # happen given both are gated on the same condition).
            ceiling = (
                await _ceiling_task
                if _ceiling_task is not None
                else await check_monthly_ceiling(self._pool)
            )
            if not ceiling.allowed:
                # An unreadable ceiling refuses with its own reason and no fleet-halt:
                # the Spend banner keys on the reached-ceiling prefix and must keep
                # meaning a real breach (bu-svqpzo.3).
                ceiling_msg = (
                    CEILING_UNAVAILABLE_REASON
                    if ceiling.unavailable
                    else (
                        f"{CEILING_DENIAL_REASON_PREFIX}: "
                        f"month-to-date ${ceiling.mtd_usd:.2f} >= ceiling "
                        f"${ceiling.ceiling_usd:.2f}"
                    )
                )
                logger.warning(
                    "Spawn blocked by monthly spend ceiling for butler=%s: %s",
                    self._config.name,
                    ceiling_msg,
                )
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome="quota_skip",
                    attempt_index=_next_attempt_index,
                    failure_reason=ceiling_msg,
                    tool_call_count=0,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    produce_fleet_halt=not ceiling.unavailable,
                    resolution_receipt=_current_resolution_receipt,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=ceiling_msg,
                    model=model,
                )

        # ---------------------------------------------------------------------------
        # Per-call cost cap enforcement (spend rule action.max_cost_per_call)
        #
        # A matching spend rule may carry a hard per-dispatch USD cap. Unlike the
        # monthly ceiling (a global running budget) this caps the cost of THIS single
        # call. The call has not run yet, so we enforce on a worst-case pre-spawn
        # estimate: the resolved model's input price times this dispatch's input-token
        # budget (max_token_budget). If that worst-case exceeds the cap, the dispatch is
        # DENIED here — switching models would not help (the cap is attached to the
        # matched rule, which already chose the model), so this is a hard block mirroring
        # the ceiling denial path (a quota_skip provenance row + a failed SpawnerResult).
        #
        # When the call has no input-token budget (max_token_budget is None) the per-call
        # cost is unbounded and cannot be guaranteed under the cap pre-spawn; we cannot
        # honestly enforce, so we log and allow rather than block arbitrarily. Operators
        # who want the cap enforced should pair it with a token budget. Estimation fails
        # open: any pricing/lookup error leaves the dispatch allowed.
        # ---------------------------------------------------------------------------
        if (
            _spend_rule_max_cost_per_call is not None
            and catalog_entry_id is not None
            and self._pool is not None
        ):
            worst_case_usd = _estimate_worst_case_call_cost(model, max_token_budget)
            if worst_case_usd is None:
                logger.info(
                    "Spend-rule per-call cap $%.4f set for butler=%s model=%s but call has no "
                    "input-token budget (or model is unpriced); cap not enforceable pre-spawn, "
                    "allowing dispatch",
                    _spend_rule_max_cost_per_call,
                    self._config.name,
                    model,
                )
            elif worst_case_usd > _spend_rule_max_cost_per_call:
                cap_msg = (
                    "Per-call spend cap exceeded: estimated worst-case "
                    f"${worst_case_usd:.4f} > cap ${_spend_rule_max_cost_per_call:.4f} "
                    f"(model={model}, input_budget={max_token_budget:,} tokens)"
                )
                logger.warning(
                    "Spawn blocked by per-call spend cap for butler=%s: %s",
                    self._config.name,
                    cap_msg,
                )
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome="quota_skip",
                    attempt_index=_next_attempt_index,
                    failure_reason=cap_msg,
                    tool_call_count=0,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    resolution_receipt=_current_resolution_receipt,
                )
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=cap_msg,
                    model=model,
                )

        # Resolve provider config (e.g. Ollama base URL) for the model
        try:
            if _prepared_runtime is not None:
                runtime = _prepared_runtime
            else:
                provider_config = await self._resolve_provider_config(model)

                # Select adapter for the resolved runtime type (lazy instantiation on demand).
                try:
                    runtime = self._get_or_create_adapter(
                        resolved_runtime_type, provider_config
                    ).create_worker()
                except ValueError:
                    resolution_error = ModelResolutionError(
                        f"unregistered_runtime_type: runtime_type={resolved_runtime_type}"
                    )
                    logger.error(
                        "Catalog resolved unregistered runtime_type=%s for butler=%s; "
                        "refusing invocation",
                        resolved_runtime_type,
                        self._config.name,
                    )
                    return await self._dashboard_preflight_failure(
                        dashboard_turn_id=dashboard_turn_id,
                        error=f"ModelResolutionError: {resolution_error}",
                        model=model,
                        resolution_receipt=_base_resolution_receipt,
                    )
        except Exception as exc:
            if dashboard_turn_id is not None:
                return await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=f"Could not prepare the dashboard runtime: {type(exc).__name__}: {exc}",
                    model=model,
                )
            raise

        # Use the catalog-supplied extra args. There is no butler-level args
        # fallback: the model catalog is the sole source of per-session CLI args.
        merged_args = list(catalog_extra_args)

        # Get tracer and start butler.llm_session span with parent context
        tracer = trace.get_tracer("butlers")
        span = tracer.start_span("butler.llm_session", context=parent_context)
        tag_butler_span(span, self._config.name)
        span.set_attribute("prompt_length", len(final_prompt))

        # Attach span to context and publish for cross-task tool_span use
        token = trace.context_api.attach(trace.set_span_in_context(span))
        set_active_session_context(trace.context_api.get_current())
        t0 = time.monotonic()

        try:
            # Extract trace_id from active span
            trace_id: str | None = None
            if span.is_recording():
                trace_id = format(span.get_span_context().trace_id, "032x")

            # Engineering executors (QA) get one core-owned profile: no persona, DB prompt
            # override, memory, situational/timezone preamble or blind-spot disclosure
            # (RFC 0038 D18). A missing profile refuses the launch (fail closed).
            executor_receipt = (
                executor_prompt_receipt() if is_executor_trigger(trigger_source) else None
            )

            # Pre-row stage readings (the session clock starts at row creation).
            pre_row_marks: dict[str, float] = {}

            # An executor neither recalls memory nor stores an episode from its session.
            memory_enabled = executor_receipt is None and _memory_module_enabled(self._config)
            if executor_receipt is not None:
                prompt_receipt = executor_receipt
                system_prompt = prompt_receipt.prompt
                _composed_prompt_digest = compose_prompt_digest(system_prompt, None)
                now_mark = time.monotonic()
                for stage in ("prompt_context_ms", "memory_context_ms", "blind_spot_ms"):
                    pre_row_marks[stage] = now_mark
            else:
                # Read system prompt. The live override (HEAD of
                # public.system_prompt_history, set via the dashboard prompt editor)
                # takes precedence over the on-disk CLAUDE.md seed when present.
                shared_pool = (
                    self._credential_store.shared_pool
                    if self._credential_store is not None
                    else None
                )
                prompt_override = await fetch_system_prompt_override(
                    shared_pool or self._pool, self._config.name
                )
                resolved_system_prompt = read_system_prompt_with_sources(
                    self._config_dir, self._config.name, db_override=prompt_override
                )
                system_prompt = resolved_system_prompt.prompt

                # Fetch situational context preamble (fail-open)
                context_preamble_ctx = await fetch_situational_context_preamble(
                    self._pool, self._config.name
                )
                general_timezone_instruction = await fetch_general_timezone_instruction(
                    self._pool,
                    self._config.name,
                    self._credential_store,
                )

                # Fetch owner routing instructions (switchboard only)
                # Intentional name check: routing instructions are the switchboard's classifier
                # context. No other staffer or domain butler uses this context injection.
                routing_ctx: str | None = None
                if self._config.name == "switchboard":
                    routing_ctx = await fetch_routing_instructions(self._pool, self._config.name)
                pre_row_marks["prompt_context_ms"] = time.monotonic()

                memory_ctx: str | None = None
                # A consolidation session's dedup context is already partition-filtered
                # in its prompt. Recall-based injection would show an owner-partition
                # session facts of every authority, which it could restate as
                # owner-evidenced new facts.
                if memory_enabled and trigger_source != "schedule:consolidation":
                    memory_ctx = await fetch_memory_context(
                        self._pool,
                        self._config.name,
                        final_prompt,
                        token_budget=_memory_context_token_budget(self._config),
                    )
                pre_row_marks["memory_context_ms"] = time.monotonic()

                blind_spot_preamble_enabled = True
                if self._runtime_config_accessor is not None:
                    try:
                        blind_spot_preamble_enabled = (
                            await self._runtime_config_accessor.get()
                        ).blind_spot_preamble_enabled
                    except Exception:
                        logger.warning(
                            "Failed to read blind_spot_preamble_enabled for %s; defaulting to on",
                            self._config.name,
                            exc_info=True,
                        )
                blind_spot_preamble = await fetch_blind_spot_preamble(
                    self._pool,
                    self._config.name,
                    self._config,
                    enabled=blind_spot_preamble_enabled,
                )
                pre_row_marks["blind_spot_ms"] = time.monotonic()

                _composed_prompt_digest = compose_prompt_digest(
                    system_prompt,
                    memory_ctx,
                    general_timezone_instruction=general_timezone_instruction,
                    routing_instructions=routing_ctx,
                    context_preamble=context_preamble_ctx,
                )
                prompt_receipt = compose_effective_system_prompt_receipt(
                    system_prompt,
                    memory_ctx,
                    base_sources=[
                        (source.source, source.status, source.content)
                        for source in resolved_system_prompt.sources
                    ],
                    general_timezone_instruction=general_timezone_instruction,
                    routing_instructions=routing_ctx,
                    context_preamble=context_preamble_ctx,
                    blind_spot_preamble=blind_spot_preamble,
                )
                system_prompt = prompt_receipt.prompt

            # effective_request_id was minted before the quota-skip loop above
            # (non-null for both connector-sourced and internal triggers).
            # Prompt composition intentionally completes before the row is
            # created: every new runtime session is born with an exact receipt,
            # and no adapter can start between composition and persistence.
            if self._pool is not None:
                session_id = await session_create(
                    self._pool,
                    final_prompt,
                    trigger_source,
                    trace_id,
                    model=model,
                    request_id=effective_request_id,
                    ingestion_event_id=ingestion_event_id,
                    complexity=str(complexity),
                    resolution_source=resolution_source,
                    butler_name=self._config.name,
                    effective_system_prompt=prompt_receipt.prompt,
                    prompt_digest=prompt_receipt.digest,
                    prompt_provenance=[entry.as_dict() for entry in prompt_receipt.provenance],
                    purpose_lane=purpose_lane,
                )
                logger.debug(
                    "Session created with model=%s runtime_type=%s complexity=%s source=%s "
                    "session_id=%s",
                    model,
                    resolved_runtime_type,
                    complexity,
                    resolution_source,
                    session_id,
                )
                span.set_attribute("session_id", str(session_id))
                runtime_session_id = str(session_id)
                ensure_runtime_session_capture(runtime_session_id)
                session_timing.begin(runtime_session_id, origin=t0)
                for pre_stage, pre_reading in pre_row_marks.items():
                    session_timing.mark_at(runtime_session_id, pre_stage, pre_reading)
                session_timing.mark(runtime_session_id, "row_created_ms")
                set_runtime_session_routing_context(runtime_session_id, routing_context)
                # Mark the session as real-but-not-yet-invoked so a Stop click
                # in the remaining setup window is recognized honestly.
                self._pending_invoke_sessions.add(runtime_session_id)

                if dashboard_turn_id is not None:
                    dashboard_cancel_settled_event = asyncio.Event()
                    self._dashboard_cancel_settled_events[runtime_session_id] = (
                        dashboard_cancel_settled_event
                    )
                    try:
                        dashboard_request_id = uuid.UUID(str(effective_request_id))
                    except (TypeError, ValueError) as exc:
                        raise DashboardTurnControlError(
                            "Dashboard turn has no valid request id for runtime registration."
                        ) from exc

                    dashboard_phase = (
                        "classification" if self._config.name == "switchboard" else "route"
                    )
                    try:
                        dashboard_gate = await register_session_and_check_cancel(
                            self._pool,
                            message_id=dashboard_turn_id,
                            session_id=session_id,
                            request_id=dashboard_request_id,
                            butler_name=self._config.name,
                            phase=dashboard_phase,
                        )
                    except Exception as exc:
                        raise DashboardTurnControlError(
                            "Could not register this dashboard runtime with its Stop control."
                        ) from exc

                    if dashboard_gate.outcome not in {"active", "cancelled"}:
                        raise DashboardTurnControlError(
                            "Dashboard runtime registration was not authorized: "
                            f"{dashboard_gate.outcome}"
                        )
                    dashboard_turn_session_registered = True
                    if dashboard_gate.outcome == "cancelled":
                        self._owner_cancelled_sessions.add(runtime_session_id)
                        raise asyncio.CancelledError()

            # Build credential env.
            # Caller-supplied env_override replaces the default env entirely (used by
            # the QA dispatcher to pass a sandboxed environment).
            # Historical healing provenance gets a minimal env: PATH and tracing only.
            # No GitHub or butler-specific credential reaches it; QA publication goes
            # only through the restricted QA publisher (REQ-qa-investigation-dispatch-001).
            if env_override is not None:
                env: dict[str, str] = dict(env_override)
            elif trigger_source == "healing":
                env = {}
                host_path = os.environ.get("PATH")
                if host_path:
                    env["PATH"] = host_path
                # Include traceparent for distributed tracing continuity
                env.update(get_traceparent_env())
            else:
                env = await _build_env(self._config, self._credential_store)

            # Sandbox overrides and healing retain workload transport selection;
            # neither can replace it with credential or caller environment data.
            env = _with_workload_egress(env)

            # Owner authentication belongs to the dashboard, including when an
            # explicit caller override or a custom adapter is used.
            env = without_owner_auth(env)

            # Build MCP server config for the adapter.
            # Healing sessions use a minimal env (PATH and tracing only) and no MCP servers.
            # QA sessions use a sandboxed env supplied via env_override by the QA dispatcher
            # (env isolation is the caller's responsibility, not enforced here) and also
            # receive no MCP servers — both to prevent access to live production state and
            # to avoid the Codex adapter's MCP-discovery retry path, which re-runs the full
            # subprocess when zero MCP tool calls are made (QA workflows are bash/git-only).
            if trigger_source in ("healing", "qa"):
                mcp_servers: dict[str, Any] = {}
            else:
                mcp_url = runtime_mcp_url(self._config.port)
                mcp_url = _append_runtime_session_query(
                    mcp_url,
                    runtime_session_id,
                    trigger_source=trigger_source,
                )
                from butlers.core.fact_authority import INVOCATION_HEADER, register_invocation

                fact_invocation_token = await register_invocation(
                    self._config.name,
                    runtime_session_id,
                    source_endpoint=self._config.switchboard_url,
                    routed=trigger_source in {"route", "classification"},
                    routing_context=routing_context,
                    custody_pool=self._pool,
                )
                mcp_servers = {
                    self._config.name: {
                        "url": mcp_url,
                        "headers": {INVOCATION_HEADER: fact_invocation_token},
                    },
                }

            await self._ensure_mcp_endpoints_warmed(mcp_servers)
            if runtime_session_id:
                for server_cfg in mcp_servers.values():
                    surface = self._mcp_tool_surface.get(
                        self._normalize_mcp_warmup_url(server_cfg.get("url", "")) or ""
                    )
                    if surface is not None:
                        session_timing.note_tool_surface(
                            runtime_session_id, tool_count=surface[0], schema_bytes=surface[1]
                        )
                        break

            # ---------------------------------------------------------------------------
            # Provider-native session resume lookup (bu-ep4ks.8 follow-up, bu-bkthr)
            #
            # For conversational turns (trigger_source == "route") on an adapter that
            # supports resuming a prior provider-native session, resolve this
            # conversation's resume handle ONCE, here, using the runtime_type initially
            # resolved for this dispatch. Never re-resolved mid-loop below: a same-tier
            # failover can land on a DIFFERENT runtime_type/adapter, and a resume token
            # is never portable across adapters (RuntimeAdapter.supports_resume). The
            # loop only ever attaches this handle to attempt 1 -- see the
            # resume_session_id gate in the kwargs-building block and the
            # transparent-cold-retry branch in the failure-handling block below.
            # ---------------------------------------------------------------------------
            _resume_session_id: str | None = None
            if (
                conversation_id is not None
                and trigger_source == "route"
                and runtime.supports_resume
                and self._pool is not None
            ):
                try:
                    _provider_session = await conversation_get_provider_session(
                        self._pool, conversation_id, butler_name=self._config.name
                    )
                except Exception:
                    _provider_session = None
                    logger.debug(
                        "Provider resume-session lookup failed for conversation=%s butler=%s",
                        conversation_id,
                        self._config.name,
                        exc_info=True,
                    )
                _resume_session_id = resolve_resume_handle(
                    _provider_session, runtime_type=resolved_runtime_type
                )

            # ---------------------------------------------------------------------------
            # Same-tier failover: runtime-failure retry loop
            #
            # One logical session may attempt multiple same-tier catalog candidates.
            # Loop invariant: (model, catalog_entry_id, runtime, merged_args,
            # catalog_timeout_s) are updated on each failover transition.
            # The session row (session_id) is created ONCE before this loop and
            # represents the final outcome. If a fallback model succeeds, the session
            # row's model field is updated to reflect the model that actually ran.
            # ---------------------------------------------------------------------------
            # Hard cap on attempts as a defensive backstop against unbounded looping.
            _attempt_count = 0

            while True:
                _attempt_count += 1
                _invoked_attempt_recorded = False
                _current_attempt_key = uuid.uuid4()
                _current_served_identity = None
                _current_attempt_index = _next_attempt_index
                _next_attempt_index += 1
                # Per-attempt clock (distinct from the outer `t0`, which spans the
                # whole session including pre-invoke setup and post-invoke guardrail
                # checks). Used to attribute duration_ms to the specific catalog
                # entry this iteration invoked, not the whole failover chain —
                # necessary for per-model evidence (bu-ep4ks.13).
                _attempt_t0 = time.monotonic()

                # Build per-attempt invoke kwargs using current (possibly updated) model.
                invoke_kwargs: dict[str, Any] = {
                    "prompt": final_prompt,
                    "system_prompt": system_prompt,
                    "mcp_servers": mcp_servers,
                    # Each runtime attempt gets its own view of the restricted
                    # session environment. Adapters must not mutate it, but this
                    # preserves the logical-session baseline across failover.
                    "env": dict(env),
                    "max_turns": max_turns,
                    "model": model,
                    "cwd": cwd if cwd is not None else str(self._config_dir),
                }
                if merged_args:
                    invoke_kwargs["runtime_args"] = merged_args
                if timeout_override is not None:
                    timeout_s = timeout_override
                elif catalog_timeout_s is not None:
                    timeout_s = catalog_timeout_s
                else:
                    timeout_s = _DEFAULT_SESSION_TIMEOUT_S
                invoke_kwargs["timeout"] = timeout_s
                # Attach the resolved resume handle to attempt 1 only (bu-bkthr) --
                # every later attempt in this loop is either a same-tier failover
                # (a different candidate, possibly a different runtime_type/adapter
                # that may not even accept this kwarg) or the transparent cold retry
                # below, so resume_session_id must never survive past attempt 1.
                if _attempt_count == 1 and _resume_session_id:
                    invoke_kwargs["resume_session_id"] = _resume_session_id
                merged_runtime_capture = False

                _attempt_exc: BaseException | None = None
                _attempt_tool_calls: list[dict[str, Any]] = []
                _empty_response_usage: dict[str, Any] | None = None
                usage: dict[str, Any] | None = None
                dashboard_invoke_claimed = False
                dashboard_release_event: asyncio.Event | None = None
                dashboard_cancel_acknowledged_event: asyncio.Event | None = None

                try:
                    if dashboard_turn_id is not None:
                        if session_id is None or not dashboard_turn_session_registered:
                            raise DashboardTurnControlError(
                                "Dashboard runtime reached invoke without a registered "
                                "control session."
                            )
                        try:
                            invoke_gate = await claim_invoke(
                                self._pool,
                                message_id=dashboard_turn_id,
                                session_id=session_id,
                            )
                        except Exception as exc:
                            raise DashboardTurnControlError(
                                "Could not claim the dashboard pre-invocation boundary."
                            ) from exc
                        if invoke_gate.outcome == "cancelled":
                            if runtime_session_id is not None:
                                self._owner_cancelled_sessions.add(runtime_session_id)
                                self._pending_invoke_sessions.discard(runtime_session_id)
                            raise asyncio.CancelledError()
                        if invoke_gate.outcome != "active":
                            raise DashboardTurnControlError(
                                f"Dashboard invocation was not authorized: {invoke_gate.outcome}"
                            )
                        dashboard_invoke_claimed = True
                        if runtime_session_id is not None:
                            dashboard_release_event = asyncio.Event()
                            self._dashboard_invoke_released_events[runtime_session_id] = (
                                dashboard_release_event
                            )
                            dashboard_cancel_acknowledged_event = asyncio.Event()
                            self._dashboard_cancel_acknowledged_events[runtime_session_id] = (
                                dashboard_cancel_acknowledged_event
                            )

                    if runtime_session_id and runtime_session_id in self._owner_cancelled_sessions:
                        # Owner clicked Stop while this session was still
                        # pending invocation (cancel_session() found no live
                        # invoke_task and recorded intent via
                        # _pending_invoke_sessions instead). Skip invoking the
                        # runtime entirely and raise the same CancelledError
                        # the mid-flight owner-cancel path produces (case 1
                        # in the except asyncio.CancelledError handler below)
                        # so the caller gets an honest cancelled outcome
                        # instead of a runtime invocation nobody asked for.
                        self._pending_invoke_sessions.discard(runtime_session_id)
                        raise asyncio.CancelledError()
                    runtime_invoked = True
                    if runtime_session_id:
                        session_timing.mark(runtime_session_id, "invoke_start_ms")
                    if qa_job_launch is not None and is_executor_trigger(trigger_source):
                        # bu-ejow5p.11: an isolated QA attempt runs in a per-attempt Job.
                        invoke_coro = runtime.invoke_in_job(
                            prompt=invoke_kwargs["prompt"],
                            system_prompt=invoke_kwargs["system_prompt"],
                            mcp_servers=invoke_kwargs["mcp_servers"],
                            launch=qa_job_launch,
                            model=invoke_kwargs["model"],
                            runtime_args=invoke_kwargs.get("runtime_args"),
                        )
                    else:
                        invoke_coro = runtime.invoke(**invoke_kwargs)
                    invoke_task = asyncio.create_task(invoke_coro)
                    if runtime_session_id:
                        self._invoke_tasks_by_session[runtime_session_id] = invoke_task
                        self._pending_invoke_sessions.discard(runtime_session_id)
                    try:
                        # ``timeout_s`` remains the model/runtime execution
                        # budget forwarded to the adapter.  Some adapters have
                        # a separately bounded credential/setup phase that
                        # must not cause a healthy near-deadline provider
                        # process to be cancelled by this outer safety guard.
                        outer_timeout_s = _runtime_timeout_guard_s(float(timeout_s))
                        outer_timeout_s += validated_session_timeout_overhead_s(runtime)
                        done, _pending = await asyncio.wait(
                            {invoke_task},
                            timeout=outer_timeout_s,
                        )
                        if not done:
                            invoke_task.cancel()
                            try:
                                await asyncio.wait_for(
                                    invoke_task, timeout=_RUNTIME_TIMEOUT_MIN_CLEANUP_GRACE_S
                                )
                            except (TimeoutError, asyncio.CancelledError):
                                pass
                            except Exception:
                                logger.debug(
                                    "Runtime task raised while handling spawner timeout "
                                    "for butler=%s",
                                    self._config.name,
                                    exc_info=True,
                                )
                            raise TimeoutError(
                                f"Session timed out after {timeout_s}s "
                                f"(model={model}, butler={self._config.name})"
                            )
                        result_text, tool_calls, usage = await invoke_task
                    finally:
                        if not invoke_task.done():
                            invoke_task.cancel()
                            try:
                                await invoke_task
                            except (asyncio.CancelledError, Exception):
                                pass
                        # The adapter's finalizer owns the cancellation/error
                        # record. Copy it after that task has finished, before
                        # any persistence await or worker reuse.
                        _current_served_identity = snapshot(runtime)
                        if runtime_session_id:
                            # Last attempt wins: a failover retry moves the end.
                            session_timing.mark(runtime_session_id, "invoke_end_ms", overwrite=True)
                            session_timing.note_adapter(
                                runtime_session_id, runtime.last_process_info
                            )
                        # Only this attempt's own entry -- a same-tier failover
                        # retry may have already overwritten the key with a new
                        # invoke_task by the time this finally runs.
                        if (
                            runtime_session_id
                            and self._invoke_tasks_by_session.get(runtime_session_id) is invoke_task
                        ):
                            del self._invoke_tasks_by_session[runtime_session_id]
                        if (
                            dashboard_invoke_claimed
                            and dashboard_turn_id is not None
                            and session_id is not None
                        ):
                            try:
                                await release_invoke(
                                    self._pool,
                                    message_id=dashboard_turn_id,
                                    session_id=session_id,
                                )
                            except Exception as exc:
                                raise DashboardTurnControlError(
                                    "Could not durably release the dashboard runtime invocation."
                                ) from exc
                            if dashboard_release_event is not None:
                                dashboard_release_event.set()
                except DashboardTurnControlError:
                    raise
                except MCPToolDiscoveryError as exc:
                    usage = exc.usage
                    executed_tool_calls = (
                        consume_runtime_session_tool_calls(runtime_session_id)
                        if runtime_session_id
                        else []
                    )
                    # Always record the consumed buffer so the failure path (below)
                    # can persist these calls instead of re-consuming nothing.
                    preconsumed_runtime_tool_calls = list(executed_tool_calls)
                    merged_tool_calls = _merge_tool_call_records(
                        exc.tool_calls,
                        executed_tool_calls,
                        butler_name=self._config.name,
                    )
                    if not _has_mcp_tool_calls(merged_tool_calls):
                        # No confirmed MCP calls — eligible for failover classification.
                        _attempt_exc = exc
                        _attempt_tool_calls = list(preconsumed_runtime_tool_calls)
                        # Reset preconsumed so the outer except handler doesn't
                        # double-use them if we fall through without a raise.
                        preconsumed_runtime_tool_calls = None
                    else:
                        logger.warning(
                            "Recovered Codex MCP discovery false-negative for "
                            "butler=%s session=%s; runtime capture confirmed %d MCP "
                            "tool call(s)",
                            self._config.name,
                            session_id,
                            sum(1 for c in merged_tool_calls if _is_mcp_tool_call(c)),
                        )
                        result_text, tool_calls, usage = (
                            exc.result_text,
                            merged_tool_calls,
                            exc.usage,
                        )
                        merged_runtime_capture = True
                        proc_info = runtime.last_process_info
                        if proc_info is not None:
                            if exc.last_attempt_process_info:
                                proc_info.update(exc.last_attempt_process_info)
                            proc_info["mcp_connection_failed"] = False
                            proc_info["retry_succeeded"] = True
                            proc_info["result_source"] = "runtime_capture"
                except Exception as attempt_exc:
                    # Capture the failure for classification below.
                    _attempt_exc = attempt_exc
                    reported_usage = getattr(attempt_exc, "usage", None)
                    if isinstance(reported_usage, dict):
                        usage = reported_usage
                    # Preserve adapter-observed terminal tool evidence before daemon merge.
                    reported_tools = getattr(attempt_exc, "tool_calls", [])
                    # Collect tool calls captured before the failure.
                    if preconsumed_runtime_tool_calls is not None:
                        _attempt_tool_calls = list(preconsumed_runtime_tool_calls)
                        preconsumed_runtime_tool_calls = None
                    elif runtime_session_id:
                        _attempt_tool_calls = consume_runtime_session_tool_calls(runtime_session_id)

                    _attempt_tool_calls = _merge_tool_call_records(
                        reported_tools, _attempt_tool_calls, butler_name=self._config.name
                    )

                # An adapter returning normally is not sufficient evidence of a
                # successful session.  Some CLIs can exit zero after reporting
                # token usage but produce neither a final response nor an MCP
                # action.  Merge daemon-side capture before deciding: a tool-only
                # session is valid, while a response with no text and no confirmed
                # MCP call must enter the normal failure/failover path.
                if _attempt_exc is None and (result_text is None or not result_text.strip()):
                    result_text = None
                    executed_tool_calls = (
                        consume_runtime_session_tool_calls(runtime_session_id)
                        if runtime_session_id
                        else []
                    )
                    tool_calls = _merge_tool_call_records(
                        tool_calls,
                        executed_tool_calls,
                        butler_name=self._config.name,
                    )
                    merged_runtime_capture = True
                    if not _has_mcp_tool_calls(tool_calls):
                        if (
                            usage
                            and self._pool is not None
                            and catalog_entry_id is not None
                            and usage.get("input_tokens") is not None
                        ):
                            _empty_response_usage = usage
                        _attempt_exc = RuntimeError(
                            "Runtime returned no response: no result text or MCP tool calls"
                        )
                        _attempt_tool_calls = list(tool_calls)

                # ------------------------------------------------------------------
                # Handle the attempt outcome.
                # ------------------------------------------------------------------
                if _attempt_exc is None:
                    # Invocation succeeded — exit the failover loop.
                    if _attempt_count == 1 and invoke_kwargs.get("resume_session_id"):
                        _resume_outcome = "resumed"
                    break

                # Invocation failed: classify for failover eligibility.
                _failover_decision = classify_failover_eligibility(
                    FailoverContext(
                        exception=_attempt_exc,
                        tool_calls=_attempt_tool_calls,
                        process_info=runtime.last_process_info,
                        executor_env=is_executor_trigger(trigger_source)
                        and env_override is not None,
                        job_isolated=qa_job_launch is not None,
                    )
                )

                # A plan usage limit is account-scoped, not a stale handle: retrying
                # the same exhausted account cold cannot succeed, so it never takes
                # the resume cold-retry branch below and exhausts the account via
                # ordinary failover instead (bu-s11n0s.36).
                _is_usage_limit = _failover_decision.reason.startswith("usage_limit")
                attempted_resume = _attempt_count == 1 and bool(
                    invoke_kwargs.get("resume_session_id")
                )
                if attempted_resume:
                    _resume_outcome = (
                        "resume_failed_retried_cold"
                        if _failover_decision.eligible and not _is_usage_limit
                        else "resume_failed_terminal"
                    )

                if not _failover_decision.eligible:
                    # Failover suppressed — emit metric and re-raise to the outer handler.
                    self._metrics.record_failover_suppressed(reason=_failover_decision.reason)
                    logger.debug(
                        "Failover suppressed for butler=%s: %s",
                        self._config.name,
                        _failover_decision.reason,
                    )
                    # Record suppression provenance (best-effort). A usage limit hit
                    # after tool work is not retried, but the account is still out of
                    # allowance: record it as such (the breaker ignores the outcome)
                    # and exhaust the account so the next session skips it
                    # (bu-s11n0s.34).
                    _suppressed_usage_limit = usage_limit_signal(runtime.last_process_info)
                    if self._pool is not None and catalog_entry_id is not None:
                        if _suppressed_usage_limit is not None:
                            _suppressed_outcome = ALLOWANCE_OUTCOME
                        elif isinstance(_attempt_exc, TerminalResultError):
                            _suppressed_outcome = "runtime_failure"
                        else:
                            _suppressed_outcome = "suppressed"
                        _suppressed_attempt_row_id = await _write_dispatch_attempt(
                            self._pool,
                            catalog_entry_id=catalog_entry_id,
                            butler=self._config.name,
                            outcome=_suppressed_outcome,
                            attempt_index=_current_attempt_index,
                            session_id=session_id,
                            failure_reason=_failover_decision.reason,
                            error_code=type(_attempt_exc).__name__,
                            error_message=str(_attempt_exc),
                            tool_call_count=len(_attempt_tool_calls),
                            logical_session_id=effective_request_id,
                            purpose_lane=purpose_lane,
                            duration_ms=int((time.monotonic() - _attempt_t0) * 1000),
                            usage=_empty_response_usage or usage,
                            usage_purpose=(
                                purpose_lane
                                if purpose_lane == PURPOSE_LANE_PRIVATE_CONTENT
                                else trigger_source
                            ),
                            resume_outcome=_resume_outcome,
                            composed_prompt=_composed_prompt_digest,
                            invoked=True,
                            served_identity=_current_served_identity,
                            attempt_key=_current_attempt_key,
                            resolution_receipt=_current_resolution_receipt,
                        )
                        _invoked_attempt_recorded = True
                        if _suppressed_usage_limit is not None:
                            await mark_allowance_exhausted(
                                self._pool,
                                catalog_entry_id,
                                reset_at=_suppressed_usage_limit.reset_at,
                                attempt_id=_suppressed_attempt_row_id,
                            )
                    # Mark as already classified so the outer except handler does not
                    # double-emit the suppressed metric for this exception.
                    _failover_already_classified = True
                    # Restore tool calls for the outer except block.
                    preconsumed_runtime_tool_calls = _attempt_tool_calls
                    raise _attempt_exc

                # Fallback-to-cold for a failed resume attempt (bu-bkthr): attempt 1
                # used the provider resume handle and failed, but
                # `_failover_decision.eligible` being True already means no
                # side-effecting tool call was confirmed this attempt (the
                # classifier's default-closed contract: any captured MCP tool call
                # makes a failure ineligible). It is therefore safe to retry the
                # SAME candidate cold instead of routing this through ordinary
                # same-tier failover -- the failure may be entirely about the resume
                # handle (expired/rejected/unknown session), not the model's health.
                # Record it under a non-breaker outcome, then evict the handle and
                # loop back without advancing to another candidate: this must never
                # consume a failover slot or count against the model's circuit breaker.
                # A usage limit skips this branch (see _is_usage_limit above).
                if attempted_resume and not _is_usage_limit:
                    logger.info(
                        "Provider resume attempt failed for butler=%s conversation=%s "
                        "runtime_type=%s (%s); evicting handle and retrying cold",
                        self._config.name,
                        conversation_id,
                        resolved_runtime_type,
                        _failover_decision.reason,
                    )
                    if self._pool is not None and conversation_id is not None:
                        try:
                            await conversation_clear_provider_session(
                                self._pool, conversation_id, butler_name=self._config.name
                            )
                        except Exception:
                            logger.debug(
                                "Failed to clear stale provider resume handle for conversation=%s",
                                conversation_id,
                                exc_info=True,
                            )
                    if self._pool is not None and catalog_entry_id is not None:
                        await _write_dispatch_attempt(
                            self._pool,
                            catalog_entry_id=catalog_entry_id,
                            butler=self._config.name,
                            outcome="resume_failure",
                            attempt_index=_current_attempt_index,
                            session_id=session_id,
                            failure_reason=_failover_decision.reason,
                            error_code=type(_attempt_exc).__name__,
                            error_message=str(_attempt_exc),
                            tool_call_count=len(_attempt_tool_calls),
                            logical_session_id=effective_request_id,
                            purpose_lane=purpose_lane,
                            duration_ms=int((time.monotonic() - _attempt_t0) * 1000),
                            usage=_empty_response_usage or usage,
                            usage_purpose=(
                                purpose_lane
                                if purpose_lane == PURPOSE_LANE_PRIVATE_CONTENT
                                else trigger_source
                            ),
                            resume_outcome=_resume_outcome,
                            composed_prompt=_composed_prompt_digest,
                            invoked=True,
                            served_identity=_current_served_identity,
                            attempt_key=_current_attempt_key,
                            resolution_receipt=_current_resolution_receipt,
                        )
                        _invoked_attempt_recorded = True
                    _current_resolution_receipt = _attempt_resolution_receipt(
                        _base_resolution_receipt,
                        catalog_entry_id=catalog_entry_id,
                        runtime_type=resolved_runtime_type,
                        model_id=model,
                        effective_tier=_failover_effective_tier,
                        attempt_index=_next_attempt_index,
                        retry_failure_class=_failover_decision.reason,
                        selection_reason=_receipt_selection_reason,
                    )
                    continue

                # Failover eligible — record runtime_failure provenance for the
                # attempt that just failed before advancing to the next candidate.
                _failed_catalog_entry_id = catalog_entry_id
                _failed_attempt_index = _current_attempt_index
                _failed_attempt_duration_ms = int((time.monotonic() - _attempt_t0) * 1000)
                # A plan usage-limit is account-scoped, not a model fault: it gets its
                # own outcome (the breaker ignores it) and exhausts every entry on the
                # provider account until the reset window (bu-q7vx1q.13).
                _is_executor_env_unfit = _failover_decision.reason.startswith(
                    EXECUTOR_ENV_UNFIT_OUTCOME
                )
                if self._pool is not None and _failed_catalog_entry_id is not None:
                    _failed_attempt_row_id = await _write_dispatch_attempt(
                        self._pool,
                        catalog_entry_id=_failed_catalog_entry_id,
                        butler=self._config.name,
                        outcome=(
                            ALLOWANCE_OUTCOME
                            if _is_usage_limit
                            else EXECUTOR_ENV_UNFIT_OUTCOME
                            if _is_executor_env_unfit
                            else "runtime_failure"
                        ),
                        attempt_index=_failed_attempt_index,
                        session_id=session_id,
                        failure_reason=_failover_decision.reason,
                        error_code=type(_attempt_exc).__name__,
                        error_message=str(_attempt_exc),
                        tool_call_count=len(_attempt_tool_calls),
                        logical_session_id=effective_request_id,
                        purpose_lane=purpose_lane,
                        duration_ms=_failed_attempt_duration_ms,
                        usage=_empty_response_usage or usage,
                        usage_purpose=(
                            purpose_lane
                            if purpose_lane == PURPOSE_LANE_PRIVATE_CONTENT
                            else trigger_source
                        ),
                        resume_outcome=_resume_outcome,
                        composed_prompt=_composed_prompt_digest,
                        invoked=True,
                        served_identity=_current_served_identity,
                        attempt_key=_current_attempt_key,
                        resolution_receipt=_current_resolution_receipt,
                    )
                    _invoked_attempt_recorded = True
                    if _is_usage_limit:
                        await mark_allowance_exhausted(
                            self._pool,
                            _failed_catalog_entry_id,
                            reset_at=_failover_decision.reset_at,
                            attempt_id=_failed_attempt_row_id,
                        )

                # Attempt next same-tier candidate.
                if catalog_entry_id is not None:
                    _attempted_ids.append(catalog_entry_id)

                if (
                    _failover_effective_tier is None
                    or self._pool is None
                    or _next_attempt_index >= _MAX_FAILOVER_ATTEMPTS
                ):
                    # No catalog tier pinned, no pool, or safety cap reached.
                    _terminal_executor_env_unfit = _is_executor_env_unfit
                    preconsumed_runtime_tool_calls = _attempt_tool_calls
                    raise _attempt_exc

                (
                    admitted_candidate,
                    _next_attempt_index,
                ) = await self._next_admissible_failover_candidate(
                    effective_tier=_failover_effective_tier,
                    attempted_ids=_attempted_ids,
                    attempt_index=_next_attempt_index,
                    previous_failure_class=_failover_decision.reason,
                    base_resolution_receipt=_base_resolution_receipt,
                    selection_reason=_receipt_selection_reason,
                    session_id=session_id,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                )

                if admitted_candidate is None:
                    # All same-tier candidates exhausted — terminal failure.
                    self._metrics.record_failover_exhausted(tier=_failover_effective_tier)
                    logger.warning(
                        "All same-tier candidates exhausted for butler=%s tier=%s "
                        "after %d attempt(s)",
                        self._config.name,
                        _failover_effective_tier,
                        _next_attempt_index,
                    )
                    # The runtime_failure row for the last attempt was already written
                    # above. Write an explicit terminal 'exhausted' provenance row so
                    # downstream readers get an unambiguous terminal marker for the
                    # logical session instead of having to infer exhaustion from the
                    # last runtime_failure row plus the absence of a later success row.
                    if self._pool is not None and catalog_entry_id is not None:
                        await _write_dispatch_attempt(
                            self._pool,
                            catalog_entry_id=catalog_entry_id,
                            butler=self._config.name,
                            outcome="exhausted",
                            attempt_index=_next_attempt_index,
                            session_id=session_id,
                            failure_reason=(
                                f"same_tier_failover_exhausted: tier={_failover_effective_tier} "
                                f"after {_next_attempt_index} attempt(s)"
                            ),
                            error_code=type(_attempt_exc).__name__,
                            error_message=str(_attempt_exc),
                            tool_call_count=len(_attempt_tool_calls),
                            logical_session_id=effective_request_id,
                            purpose_lane=purpose_lane,
                            duration_ms=_failed_attempt_duration_ms,
                            resolution_receipt=_attempt_resolution_receipt(
                                _base_resolution_receipt,
                                catalog_entry_id=catalog_entry_id,
                                runtime_type=resolved_runtime_type,
                                model_id=model,
                                effective_tier=_failover_effective_tier,
                                attempt_index=_next_attempt_index,
                                previous_failure_class=_failover_decision.reason,
                                selection_reason=_receipt_selection_reason,
                            ),
                        )
                    _terminal_executor_env_unfit = _is_executor_env_unfit
                    preconsumed_runtime_tool_calls = _attempt_tool_calls
                    raise _attempt_exc

                self._metrics.record_failover_attempt(
                    from_model=model,
                    to_model=admitted_candidate.model,
                    reason=_failover_decision.reason.split(":")[0],
                )
                logger.info(
                    "Same-tier failover for butler=%s: %s → %s (tier=%s, reason=%s)",
                    self._config.name,
                    model,
                    admitted_candidate.model,
                    _failover_effective_tier,
                    _failover_decision.reason,
                )

                # Update candidate variables for the next attempt.
                resolved_runtime_type = admitted_candidate.runtime_type
                model = admitted_candidate.model
                merged_args = list(admitted_candidate.extra_args)
                catalog_entry_id = admitted_candidate.catalog_entry_id
                catalog_timeout_s = admitted_candidate.timeout_s
                _current_resolution_receipt = admitted_candidate.resolution_receipt
                runtime = admitted_candidate.runtime
                # Loop back to try the next candidate.

            # End of failover loop — invocation succeeded.

            if runtime_session_id and not merged_runtime_capture:
                executed_tool_calls = consume_runtime_session_tool_calls(runtime_session_id)
                tool_calls = _merge_tool_call_records(
                    tool_calls,
                    executed_tool_calls,
                    butler_name=self._config.name,
                )

            duration_ms = int((time.monotonic() - t0) * 1000)

            # Extract token counts from usage dict (if provided by adapter).
            # input_tokens is the UNCACHED bucket; cache reads/writes are
            # separate buckets (runtime usage contract, runtimes/base.py).
            input_tokens: int | None = None
            output_tokens: int | None = None
            cached_input_tokens: int | None = None
            cache_creation_tokens: int | None = None
            if usage:
                input_tokens = usage.get("input_tokens")
                output_tokens = usage.get("output_tokens")
                cached_input_tokens = usage.get("cache_read_input_tokens")
                cache_creation_tokens = usage.get("cache_creation_input_tokens")
                # Capture immediately for ledger recording in finally block; ensures
                # the ledger receives token data even if post-invoke processing fails.
                if input_tokens is not None:
                    _ledger_input_tokens = input_tokens
                    _ledger_output_tokens = output_tokens or 0
                    _ledger_cached_input_tokens = cached_input_tokens or 0
                    _ledger_cache_creation_tokens = cache_creation_tokens or 0

            # The provider invocation itself succeeded. Persist its attempt and
            # usage before session bookkeeping or guardrails can fail, so every
            # paid invocation remains linked even when later deterministic work
            # downgrades the logical session outcome.
            if self._pool is not None and catalog_entry_id is not None:
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome="success",
                    attempt_index=_current_attempt_index,
                    session_id=session_id,
                    tool_call_count=len(tool_calls) if tool_calls else 0,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    duration_ms=int((time.monotonic() - _attempt_t0) * 1000),
                    usage=usage,
                    usage_purpose=(
                        purpose_lane
                        if purpose_lane == PURPOSE_LANE_PRIVATE_CONTENT
                        else trigger_source
                    ),
                    resume_outcome=_resume_outcome,
                    composed_prompt=_composed_prompt_digest,
                    invoked=True,
                    served_identity=_current_served_identity,
                    attempt_key=_current_attempt_key,
                    resolution_receipt=_current_resolution_receipt,
                )
                _invoked_attempt_recorded = True
                await clear_allowance_exhaustion(self._pool, catalog_entry_id)

            # ------------------------------------------------------------------
            # Guardrail checks — run after tool-call merge and token extraction.
            # These conditions indicate intentional session termination and must
            # SUPPRESS same-tier failover (the failover classifier recognises the
            # marker strings in the RuntimeError message and returns eligible=False).
            #
            # Raise order: degenerate loop → tool-call budget → token budget.
            # When raised, ``preconsumed_runtime_tool_calls`` is set so the outer
            # except handler records the tool calls that actually ran.
            # ------------------------------------------------------------------
            _guardrail_reason: str | None = (
                _check_degenerate_tool_loop(tool_calls)
                or _check_tool_call_budget(tool_calls, max_tool_calls=max_tool_calls)
                or _check_token_budget(input_tokens, max_token_budget=max_token_budget)
            )
            if _guardrail_reason is not None:
                # Preserve tool calls so the except handler can persist them.
                preconsumed_runtime_tool_calls = list(tool_calls)
                logger.warning(
                    "Guardrail triggered for butler=%s session=%s: %s",
                    self._config.name,
                    session_id,
                    _guardrail_reason,
                )
                raise RuntimeError(_guardrail_reason)

            # Delivery accounting: the runtime ran cleanly, but an interactive
            # routed message whose only notify attempts all failed delivered
            # nothing to the user. Record that session as failed so it is
            # honestly accounted (dashboards, metrics) instead of a silent
            # success. Detected on this normal-completion path — not via a
            # raised exception — so it does NOT trigger failover/self-healing.
            _undelivered_reason = _check_undelivered_interactive_reply(
                tool_calls,
                routing_context=routing_context,
                trigger_source=trigger_source,
                interactive_channels=_INTERACTIVE_ROUTE_CHANNELS,
            )
            if _undelivered_reason is not None:
                logger.warning(
                    "Session %s (butler=%s) ran successfully but delivered no "
                    "interactive reply: %s",
                    session_id,
                    self._config.name,
                    _undelivered_reason,
                )

            spawner_result = SpawnerResult(
                output=result_text,
                success=True,
                tool_calls=tool_calls,
                duration_ms=duration_ms,
                model=model,
                session_id=session_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

            # Log session completion
            if self._pool is not None and session_id is not None:
                await session_complete(
                    self._pool,
                    session_id,
                    output=result_text,
                    tool_calls=tool_calls,
                    duration_ms=duration_ms,
                    success=_undelivered_reason is None,
                    error=_undelivered_reason,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_input_tokens,
                    cache_creation_tokens=cache_creation_tokens,
                    butler_name=self._config.name,
                )

                # When failover occurred, the session row was created with the initial
                # model but the actual invocation succeeded on a fallback model.
                # Update the model field so the persisted row reflects the model that ran.
                if _attempted_ids and model is not None:
                    try:
                        await self._pool.execute(
                            "UPDATE sessions SET model = $2 WHERE id = $1",
                            session_id,
                            model,
                        )
                    except Exception:
                        logger.debug(
                            "Failed to update session model after failover for session %s",
                            session_id,
                            exc_info=True,
                        )

                # Write process-level diagnostics (best-effort, never blocks result)
                proc_info = runtime.last_process_info
                if proc_info is not None:
                    try:
                        await session_process_log_write(
                            self._pool,
                            session_id,
                            pid=proc_info.get("pid"),
                            exit_code=proc_info.get("exit_code"),
                            command=proc_info.get("command"),
                            stderr=proc_info.get("stderr"),
                            runtime_type=proc_info.get("runtime_type"),
                            retry_attempted=proc_info.get("retry_attempted"),
                            retry_succeeded=proc_info.get("retry_succeeded"),
                            result_source=proc_info.get("result_source"),
                            attempt_count=proc_info.get("attempt_count"),
                        )
                    except Exception:
                        logger.debug(
                            "Failed to write process log for session %s",
                            session_id,
                            exc_info=True,
                        )

                # Persist this turn's provider-native session id as the
                # conversation's new resume handle (bu-ep4ks.8 follow-up,
                # bu-bkthr) -- whether or not THIS turn resumed, a successful
                # invocation on a resume-capable adapter always reports a fresh
                # session id (ClaudeCodeAdapter.invoke sets it unconditionally
                # on success), which becomes the handle the *next* turn may
                # resume from. Best-effort: a write failure just means the next
                # turn cold-starts instead of resuming.
                if conversation_id is not None and runtime.supports_resume:
                    _reported_provider_session_id = (
                        proc_info.get("provider_session_id") if proc_info else None
                    )
                    if _reported_provider_session_id:
                        try:
                            await conversation_set_provider_session(
                                self._pool,
                                conversation_id,
                                butler_name=self._config.name,
                                provider_session_id=_reported_provider_session_id,
                                provider_runtime_type=resolved_runtime_type,
                            )
                        except Exception:
                            logger.debug(
                                "Failed to persist provider resume session for conversation=%s",
                                conversation_id,
                                exc_info=True,
                            )

            # Write daemon-side audit log entry
            await write_audit_entry(
                self._audit_pool,
                self._config.name,
                "session",
                {
                    "session_id": str(session_id) if session_id else None,
                    "trigger_source": trigger_source,
                    "prompt": final_prompt[:200],
                    "duration_ms": duration_ms,
                    "tool_calls_count": len(tool_calls),
                    "model": model,
                    "runtime_type": resolved_runtime_type,
                    "complexity": str(complexity),
                    "resolution_source": resolution_source,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "max_token_budget": max_token_budget,
                },
            )

            # Emit egress audit entry for the outbound LLM API call.
            await write_audit_entry(
                self._audit_pool,
                self._config.name,
                "llm_api_call",
                {
                    "provider": _derive_llm_provider(model, resolved_runtime_type),
                    "model": model,
                    "session_id": str(session_id) if session_id else None,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                },
            )

            # Store episode via module-local memory tools (failure doesn't block)
            if (
                memory_enabled
                and spawner_result.success
                and spawner_result.output
                and trigger_source != "schedule:consolidation"
            ):
                # Delivery bookkeeping from this exact scheduled recap is not lived history.
                day_close_delivery_status = False
                if (
                    self._config.name == "chronicler"
                    and trigger_source == "schedule:chronicler_day_close"
                ):
                    from butlers.chronicler.prose_admission import is_delivery_status_scaffold

                    day_close_delivery_status = is_delivery_status_scaffold(spawner_result.output)
                if not day_close_delivery_status:
                    await store_session_episode(
                        self._pool,
                        self._config.name,
                        spawner_result.output,
                        session_id=session_id,
                        routing_context=routing_context,
                    )

            return spawner_result

        except asyncio.CancelledError:
            # Two distinct sources land here and must be told apart:
            #   1. Spawner.cancel_session() cancelled this attempt's own
            #      invoke_task (owner-initiated Stop) -- an intentional
            #      terminal stop, not a runtime failure. Absorb it and record
            #      the honest outcome instead of propagating: the caller of
            #      trigger() (e.g. a routed MCP dispatch awaiting the result
            #      inline) must see a normal SpawnerResult(success=False),
            #      not an unrelated cancellation of its own task.
            #   2. drain()'s shutdown timeout cancelled the *outer* _run task
            #      directly (see _in_flight) -- callers of trigger() (and
            #      tests) rely on that cancellation actually propagating, so
            #      it must keep unwinding rather than being swallowed here.
            #
            # `runtime_session_id in self._owner_cancelled_sessions` alone is
            # NOT a reliable discriminator: cancel_session() adds the id
            # *before* calling invoke_task.cancel() and only discards it once
            # a CancelledError reaches this handler and is classified as case
            # 1, so the id can still be present while a *second*, independent
            # CancelledError from case 2 (drain cancelling the outer task
            # directly, while the owner-cancel is still unwinding through the
            # runtime adapter) is what actually lands here -- misclassifying
            # it as case 1 and swallowing a cancellation that must propagate.
            #
            # asyncio.Task.cancelling() (3.11+) resolves this unambiguously:
            # it counts pending .cancel() calls made directly against *this*
            # task. drain() calls .cancel() on the outer task itself (via
            # _in_flight), so cancelling() > 0 there regardless of what
            # session-id bookkeeping says. Case 1's CancelledError instead
            # arises from `await invoke_task` observing a cancellation that
            # was requested on invoke_task, not on the current task, so
            # cancelling() stays 0 here even while the id is still recorded.
            current_task = asyncio.current_task()
            outer_task_cancelled_directly = (
                current_task is not None and current_task.cancelling() > 0
            )
            is_owner_cancel = bool(runtime_session_id) and (
                runtime_session_id in self._owner_cancelled_sessions
            )
            # A direct cancel of this task (drain/shutdown) wins over a
            # concurrent owner Stop: it is what actually ends the attempt.
            if outer_task_cancelled_directly:
                cancel_outcome, cancel_reason = "suppressed", "drain_cancelled"
            elif is_owner_cancel:
                cancel_outcome, cancel_reason = "owner_cancelled", "owner_cancelled"
            else:
                cancel_outcome, cancel_reason = "suppressed", "runtime_cancelled"
            if (
                runtime_invoked
                and self._pool is not None
                and catalog_entry_id is not None
                and not _invoked_attempt_recorded
            ):
                await _write_dispatch_attempt(
                    self._pool,
                    catalog_entry_id=catalog_entry_id,
                    butler=self._config.name,
                    outcome=cancel_outcome,
                    attempt_index=_current_attempt_index,
                    session_id=session_id,
                    failure_reason=cancel_reason,
                    logical_session_id=effective_request_id,
                    purpose_lane=purpose_lane,
                    invoked=True,
                    usage=usage,
                    served_identity=snapshot(runtime),
                    attempt_key=_current_attempt_key,
                )
            if route_lease_lost is not None and route_lease_lost.is_set():
                if dashboard_turn_id is not None:
                    dashboard_route_lease_lost = True
                logger.warning(
                    "Route-inbox lease lost while local runtime was live; "
                    "preserving dashboard turn for recovery (message=%s, session=%s)",
                    dashboard_turn_id,
                    session_id,
                )
                raise
            if outer_task_cancelled_directly or not is_owner_cancel:
                raise
            if (
                dashboard_invoke_claimed
                and dashboard_turn_id is not None
                and self._pool is not None
                and session_id is not None
            ):
                try:
                    acknowledgement = await acknowledge_cancel(
                        self._pool,
                        message_id=dashboard_turn_id,
                        session_id=session_id,
                    )
                except Exception:
                    logger.exception(
                        "Could not durably acknowledge dashboard owner cancellation "
                        "(message=%s, session=%s)",
                        dashboard_turn_id,
                        session_id,
                    )
                else:
                    if acknowledgement.outcome in {"cancelling", "cancelled"}:
                        dashboard_owner_cancel_acknowledged = True
                        if dashboard_cancel_acknowledged_event is not None:
                            dashboard_cancel_acknowledged_event.set()
                    else:
                        logger.warning(
                            "Dashboard owner cancellation was not acknowledged "
                            "(message=%s, session=%s, outcome=%s)",
                            dashboard_turn_id,
                            session_id,
                            acknowledgement.outcome,
                        )
            self._owner_cancelled_sessions.discard(runtime_session_id)
            duration_ms = int((time.monotonic() - t0) * 1000)
            captured_on_cancel: list[dict[str, Any]] = []
            if preconsumed_runtime_tool_calls is not None:
                captured_on_cancel = list(preconsumed_runtime_tool_calls)
            elif runtime_session_id:
                captured_on_cancel = consume_runtime_session_tool_calls(runtime_session_id)
            logger.info(
                "Session cancelled for butler=%s session_id=%s",
                self._config.name,
                session_id,
            )
            span.set_status(trace.StatusCode.ERROR, SESSION_CANCELLED_ERROR)
            spawner_result = SpawnerResult(
                error=SESSION_CANCELLED_ERROR,
                success=False,
                duration_ms=duration_ms,
                model=model,
                session_id=session_id,
            )
            if self._pool is not None and session_id is not None:
                await session_complete(
                    self._pool,
                    session_id,
                    output=None,
                    tool_calls=captured_on_cancel,
                    duration_ms=duration_ms,
                    success=False,
                    error=SESSION_CANCELLED_ERROR,
                    butler_name=self._config.name,
                )
            return spawner_result

        except DashboardTurnControlError as exc:
            duration_ms = int((time.monotonic() - t0) * 1000)
            error_msg = str(exc)
            logger.error(
                "Dashboard control blocked runtime invocation for butler=%s session=%s: %s",
                self._config.name,
                session_id,
                error_msg,
            )
            span.set_status(trace.StatusCode.ERROR, error_msg)
            spawner_result = SpawnerResult(
                error=error_msg,
                success=False,
                duration_ms=duration_ms,
                model=model,
                session_id=session_id,
            )
            if self._pool is not None and session_id is not None:
                await session_complete(
                    self._pool,
                    session_id,
                    output=None,
                    tool_calls=[],
                    duration_ms=duration_ms,
                    success=False,
                    error=error_msg,
                    butler_name=self._config.name,
                )
            return spawner_result

        except Exception as exc:
            # Collect any tool calls captured before the failure (best-effort).
            # consume rather than discard so we preserve what ran before the error.
            # If the MCP-discovery recovery path already consumed the buffer to
            # decide whether to recover, reuse those — re-consuming here would
            # see an empty buffer and silently drop the tool-call history.
            captured_on_failure: list[dict[str, Any]] = []
            if preconsumed_runtime_tool_calls is not None:
                captured_on_failure = list(preconsumed_runtime_tool_calls)
            elif runtime_session_id:
                captured_on_failure = consume_runtime_session_tool_calls(runtime_session_id)
            duration_ms = int((time.monotonic() - t0) * 1000)
            error_msg = (
                f"{EXECUTOR_ENV_UNFIT_OUTCOME}: {type(exc).__name__}: {exc}"
                if _terminal_executor_env_unfit
                else f"{type(exc).__name__}: {exc}"
            )

            # Guardrail exceptions raised from the post-invocation success path
            # (degenerate_tool_loop, tool_call_budget_exceeded, token_budget_exceeded)
            # bypass the failover loop and arrive here unclassified. Classify them
            # so the suppressed metric is emitted and the outcome is observable.
            # Skip when the failover loop already classified and emitted for this exc.
            if not _failover_already_classified:
                _outer_failover_decision = classify_failover_eligibility(
                    FailoverContext(
                        exception=exc,
                        tool_calls=captured_on_failure,
                        process_info=runtime.last_process_info if runtime_invoked else None,
                    )
                )
                if not _outer_failover_decision.eligible:
                    self._metrics.record_failover_suppressed(reason=_outer_failover_decision.reason)
                    logger.debug(
                        "Failover suppressed for butler=%s (outer except): %s",
                        self._config.name,
                        _outer_failover_decision.reason,
                    )

            logger.error(
                "Runtime invocation failed: %s",
                error_msg,
                exc_info=True,
                extra={
                    "butler_name": self._config.name,
                    "trigger_source": trigger_source,
                    "model": model,
                    "timeout_s": timeout_s if "timeout_s" in locals() else None,
                },
            )

            # Record exception on span
            span.set_status(trace.StatusCode.ERROR, str(exc))
            span.record_exception(exc)

            spawner_result = SpawnerResult(
                error=error_msg,
                success=False,
                duration_ms=duration_ms,
                model=model,
                session_id=session_id,
            )

            # Log failed session — persist any captured tool calls so operators
            # can see what ran before the failure rather than always writing [].
            if self._pool is not None and session_id is not None:
                await session_complete(
                    self._pool,
                    session_id,
                    output=None,
                    tool_calls=captured_on_failure,
                    duration_ms=duration_ms,
                    success=False,
                    error=error_msg,
                    butler_name=self._config.name,
                )

            # Record dispatch failure in public.dispatch_failures (best-effort).
            # Gated only on pool and catalog_entry_id — session_id is nullable so
            # early-stage failures (e.g. session_create raising) are still tracked.
            # Pool-free direct-runtime dispatches have no catalog entry and are not tracked.
            if self._pool is not None and catalog_entry_id is not None:
                try:
                    _error_code = type(exc).__name__
                    _error_message = error_msg[:4096] if error_msg else None
                    await self._pool.execute(
                        """
                        INSERT INTO public.dispatch_failures
                            (catalog_entry_id, error_code, error_message, butler, session_id)
                        VALUES ($1, $2, $3, $4, $5)
                        """,
                        catalog_entry_id,
                        _error_code,
                        _error_message,
                        self._config.name,
                        session_id,
                    )
                except Exception:
                    logger.debug(
                        "Failed to record dispatch failure for catalog_entry_id=%s session=%s",
                        catalog_entry_id,
                        session_id,
                        exc_info=True,
                    )

            if self._pool is not None and session_id is not None:
                # Write process-level diagnostics (best-effort)
                proc_info = runtime.last_process_info
                if proc_info is not None:
                    try:
                        await session_process_log_write(
                            self._pool,
                            session_id,
                            pid=proc_info.get("pid"),
                            exit_code=proc_info.get("exit_code"),
                            command=proc_info.get("command"),
                            stderr=proc_info.get("stderr"),
                            runtime_type=proc_info.get("runtime_type"),
                            retry_attempted=proc_info.get("retry_attempted"),
                            retry_succeeded=proc_info.get("retry_succeeded"),
                            result_source=proc_info.get("result_source"),
                            attempt_count=proc_info.get("attempt_count"),
                        )
                    except Exception:
                        logger.debug(
                            "Failed to write process log for session %s",
                            session_id,
                            exc_info=True,
                        )

            # Runtime failures can leave provider/client context dirty.
            # Best-effort reset keeps subsequent sessions isolated.
            if runtime_invoked:
                try:
                    await runtime.reset()
                except Exception:
                    logger.warning(
                        "Runtime reset failed after invocation error for butler %s",
                        self._config.name,
                        exc_info=True,
                    )

            # Write daemon-side audit log entry (error)
            await write_audit_entry(
                self._audit_pool,
                self._config.name,
                "session",
                {
                    "session_id": str(session_id) if session_id else None,
                    "trigger_source": trigger_source,
                    "prompt": final_prompt[:200],
                    "duration_ms": duration_ms,
                    "model": model,
                    "runtime_type": resolved_runtime_type,
                    "complexity": str(complexity),
                    "resolution_source": resolution_source,
                },
                result="error",
                error=error_msg,
            )

            # Emit egress audit entry for the attempted LLM API call (error path).
            await write_audit_entry(
                self._audit_pool,
                self._config.name,
                "llm_api_call",
                {
                    "provider": _derive_llm_provider(model, resolved_runtime_type),
                    "model": model,
                    "session_id": str(session_id) if session_id else None,
                },
                result="error",
                error=error_msg,
            )

            return spawner_result

        finally:
            from butlers.core.fact_authority import settle_invocation

            settle_invocation(fact_invocation_token)
            # A normal runtime return can race the heartbeat task by one event
            # loop turn. If the lease became unprovable before this durable
            # finalizer runs, prefer the conservative recovery disposition over
            # a concrete route terminal write from a displaced worker.
            if route_lease_lost is not None and route_lease_lost.is_set():
                dashboard_route_lease_lost = dashboard_turn_id is not None
            if runtime_session_id:
                clear_runtime_session_routing_context(runtime_session_id)
                # Defensive: normally discarded once the invoke_task is
                # registered or the pre-invocation cancel check consumes it,
                # but any other exit path (e.g. an exception raised during
                # the pre-invocation context-fetch window) must not leak this
                # entry for the lifetime of the daemon process.
                self._pending_invoke_sessions.discard(runtime_session_id)
                self._dashboard_invoke_released_events.pop(runtime_session_id, None)
                self._dashboard_cancel_acknowledged_events.pop(runtime_session_id, None)
            if (
                dashboard_turn_session_registered
                and dashboard_turn_id is not None
                and self._pool is not None
                and session_id is not None
            ):
                if dashboard_route_lease_lost:
                    logger.warning(
                        "Skipped dashboard terminal completion after route-inbox lease loss "
                        "(message=%s, session=%s)",
                        dashboard_turn_id,
                        session_id,
                    )
                else:
                    try:
                        completion = await complete_session(
                            self._pool,
                            message_id=dashboard_turn_id,
                            session_id=session_id,
                            success=bool(spawner_result and spawner_result.success),
                        )
                        if completion.outcome == "cancelled" or (
                            dashboard_owner_cancel_acknowledged
                            and completion.outcome not in {"missing", "conflict"}
                        ):
                            if dashboard_cancel_settled_event is not None:
                                dashboard_cancel_settled_event.set()
                    except Exception:
                        logger.exception(
                            "Could not complete durable dashboard turn session "
                            "(message=%s, session=%s)",
                            dashboard_turn_id,
                            session_id,
                        )
            elif (
                dashboard_turn_id is not None
                and self._pool is not None
                and spawner_result is not None
                and not spawner_result.success
            ):
                # session_create()/registration can fail before the control
                # session exists. Persist that failed dispatch before a later
                # Stop has any chance to label it a successful cancellation.
                await self._dashboard_preflight_failure(
                    dashboard_turn_id=dashboard_turn_id,
                    error=spawner_result.error or "Dashboard runtime failed before registration.",
                    model=spawner_result.model,
                )
            if runtime_session_id:
                self._dashboard_cancel_settled_events.pop(runtime_session_id, None)
            # Record session duration metric using wall-clock time from t0
            self._metrics.record_session_duration(int((time.monotonic() - t0) * 1000))
            # Record token usage when available (success path only; model always set)
            if spawner_result is not None and spawner_result.input_tokens is not None:
                self._metrics.record_token_usage(
                    input_tokens=spawner_result.input_tokens,
                    output_tokens=spawner_result.output_tokens or 0,
                    model=spawner_result.model or "unknown",
                    butler=self._config.name,
                )
            # Emit per-call cost event onto the multiplexed fleet event bus via
            # Postgres LISTEN/NOTIFY (RFC 0022, bu-01r64.1). Uses the same
            # token counts as the DB ledger (best-effort early capture). Lazy
            # import keeps optional pricing policy off the no-usage path.
            if _ledger_input_tokens is not None:
                _spend_event: dict[str, Any] | None = None
                try:
                    from butlers.core.pricing import estimate_session_cost, load_pricing

                    # Cache pricing config at module level so pricing.toml is not
                    # read from disk on every session close (hot path).
                    global _cached_pricing
                    if _cached_pricing is None:
                        _cached_pricing = load_pricing()
                    _pricing = _cached_pricing
                    _cost_usd = estimate_session_cost(
                        _pricing,
                        model or "unknown",
                        _ledger_input_tokens,
                        _ledger_output_tokens or 0,
                        cached_input_tokens=_ledger_cached_input_tokens,
                        cache_creation_tokens=_ledger_cache_creation_tokens,
                    )
                    _spend_event = {
                        "kind": "call",
                        "ts": time.time(),
                        "butler": self._config.name,
                        "model": model or "unknown",
                        "tokens_in": _ledger_input_tokens,
                        "tokens_out": _ledger_output_tokens or 0,
                        "tokens_cached": _ledger_cached_input_tokens,
                        "tokens_cache_write": _ledger_cache_creation_tokens,
                        "cost_usd": _cost_usd,
                        "session_id": str(session_id) if session_id else "",
                        "extra": {},
                    }
                except Exception:
                    logger.debug(
                        "spend event cost estimation failed for session=%s butler=%s (non-fatal)",
                        session_id,
                        self._config.name,
                        exc_info=True,
                    )

                if _spend_event is not None and self._pool is not None:
                    try:
                        from butlers.fleet_events import publish_fleet_event

                        await publish_fleet_event(self._pool, "spend", _spend_event)
                    except Exception:
                        logger.debug(
                            "publish_fleet_event('spend') failed for session=%s butler=%s "
                            "(non-fatal)",
                            session_id,
                            self._config.name,
                            exc_info=True,
                        )
            # Clear session context before ending span so tool handlers
            # arriving after this point don't attach to a finished span.
            clear_active_session_context()
            # End span and detach context
            span.end()
            trace.context_api.detach(token)
