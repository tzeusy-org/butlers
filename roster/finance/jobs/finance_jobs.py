"""Scheduled job handlers for the Finance butler.

Each job handler:
- Takes db_pool: asyncpg.Pool as first parameter
- Returns a dict with a summary of work done
- Uses async with db_pool.acquire() as conn for queries
- Uses the finance schema prefix (finance.bills, finance.subscriptions, finance.transactions)
- Is a no-op (returns early with zeros) when no matching data exists
"""

from __future__ import annotations

import calendar
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import asyncpg
import httpx

from butlers.core import vendor_doors
from butlers.core.insight_premise import owner_condition_premise, probe_premise
from butlers.core.owner_conditions import Observation as OwnerObservation
from butlers.core.owner_conditions import compute_fingerprint as owner_condition_fingerprint
from butlers.core.owner_conditions import reconcile_snapshot as reconcile_owner_condition
from butlers.credential_store import CredentialStore
from butlers.jobs.finance_spend_baselines import (
    refresh_category_baselines,
    retire_spending_baseline_facts,
)
from butlers.tools.finance.alerts import detect_price_changes, register_obligations
from butlers.tools.finance.anomaly_detection import anomaly_scan
from butlers.tools.finance.budgets import _period_anchor, budget_status, resolve_budget_zone
from butlers.tools.finance.cancellation_door import defanged_domain, registrable_domain
from butlers.tools.finance.claim_reconciliation import reconcile_cost_claims
from butlers.tools.finance.expected_signals import signal_source_from_metadata
from butlers.tools.finance.memorial_claims import list_memorial_open_claims
from butlers.tools.finance.overview import subscription_audit
from butlers.tools.finance.pattern_recognition import predict_bills
from butlers.tools.finance.reconciliation import canonical_payee_key, reconcile_bills
from butlers.tools.finance.spending import spending_summary
from butlers.tools.finance.transactions import _record_transaction
from butlers.tools.switchboard.insight.broker import propose_insight_candidate

# Default zone for the helpers below, used by the scan sections that have not
# been moved onto the owner's calendar yet (see bu-4zd9h follow-up).
UTC_ZONE = ZoneInfo("UTC")

logger = logging.getLogger(__name__)


async def run_cost_claim_reconciliation_sweep(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Run the deterministic cost-claim sweep without an LLM session."""
    async with _finance_scoped_connection(db_pool) as conn:
        result = await reconcile_cost_claims(_SingleConnectionPool(conn))
    # bu-q7vx1q.45: a concurrent sweep that lost the lock leaves this step to the winner.
    if result.get("acquired"):
        result["memorial_claims"] = await _ask_about_memorial_claims(db_pool)
    return result


_OWNER_CONDITION_MEMORIAL_CLAIM_SOURCE = "finance:memorial-claim"
_MEMORIAL_CLAIM_PRIORITY = 40
_MEMORIAL_CLAIM_EXPIRES = timedelta(days=14)


def _memorial_claim_message(name: str, direction: str) -> str:
    """Fixed copy: names the person and the direction, never an amount or description."""
    owes = f"{name} owes you" if direction == "inbound" else f"you owe {name}"
    return (
        f"You marked {name} as remembered, and an open loan is still recorded ({owes}). "
        "Retract it or keep it?"
    )


async def _ask_about_memorial_claims(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Ask the owner once per open loan claim against a memorial counterparty.

    One owner condition per claim; the question is proposed only on the ``opened``
    transition, so a re-run, an owner who keeps the claim and a cooldown expiry never
    re-ask. The claim itself is never touched. A posture/claim read failure is unknown:
    nothing is reconciled (so no existing condition resolves on a guess) or proposed.
    """
    try:
        claims = await list_memorial_open_claims(db_pool)
    except Exception:
        logger.warning("Finance memorial-claim question: claim read failed", exc_info=True)
        return {"status": "degraded", "opened": 0}

    by_fingerprint: dict[str, dict[str, Any]] = {}
    observations: list[OwnerObservation] = []
    for claim in claims:
        fingerprint = owner_condition_fingerprint(
            _OWNER_CONDITION_MEMORIAL_CLAIM_SOURCE,
            1,
            # An amend, rename or partial repayment supersedes the row under a new id; the
            # (asserted_by, claim_key) pair is the claim's stable identity, so the owner is
            # not asked again.
            {"asserted_by": claim["asserted_by"], "claim_key": claim["claim_key"]},
        )
        by_fingerprint[fingerprint] = claim
        observations.append(
            OwnerObservation(
                fingerprint=fingerprint,
                summary="Open loan claim against a person marked memorial",
                metadata={"claim_id": str(claim["id"])},
            )
        )
    try:
        transitions = await reconcile_owner_condition(
            db_pool,
            source=_OWNER_CONDITION_MEMORIAL_CLAIM_SOURCE,
            observations=observations,
            snapshot_complete=True,
            initial_grace_seconds=_OWNER_CONDITION_GRACE_S,
        )
    except Exception:
        logger.warning("Finance memorial-claim question: reconcile failed", exc_info=True)
        return {"status": "degraded", "opened": 0}

    opened = 0
    now = datetime.now(UTC)
    for transition in transitions:
        claim = by_fingerprint.get(transition.fingerprint)
        if transition.transition != "opened" or claim is None:
            continue
        await _propose(
            db_pool,
            priority=_MEMORIAL_CLAIM_PRIORITY,
            category="memorial-claim",
            dedup_key=f"finance:memorial-claim:{transition.condition_id}",
            message=_memorial_claim_message(claim["counterparty_name"], claim["direction"]),
            expires_at=now + _MEMORIAL_CLAIM_EXPIRES,
            premise=owner_condition_premise(
                _OWNER_CONDITION_MEMORIAL_CLAIM_SOURCE, transition.fingerprint
            ),
        )
        opened += 1
    return {"status": "ok", "opened": opened}


class _SingleConnectionPool:
    """Pool-shaped adapter preserving the finance search path for a whole sweep."""

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self._conn


@asynccontextmanager
async def _finance_scoped_connection(db_pool: asyncpg.Pool):
    """Acquire a connection with ``search_path`` forced to ``finance, public``.

    The finance tool-layer functions this module calls (``detect_price_changes``,
    ``anomaly_scan``, ``budget_status``, ``subscription_audit``, ``reconcile_bills``,
    ``predict_bills``) use bare, unqualified table names — they assume an ambient
    ``finance`` schema, which the daemon's per-butler pool already sets in
    production. Generic test pools do not set this, so this helper makes the
    calls schema-safe in both contexts without touching the shared tool code.
    """
    async with db_pool.acquire() as conn:
        await conn.execute("SET search_path TO finance, public")
        yield conn


# ---------------------------------------------------------------------------
# SimpleFIN Bridge v2
# ---------------------------------------------------------------------------

_SIMPLEFIN_ACCESS_URL_KEY = "SIMPLEFIN_ACCESS_URL"
_SIMPLEFIN_ADVISORY_LOCK_NAME = "finance:simplefin-sync"
_SIMPLEFIN_INITIAL_LOOKBACK = timedelta(days=90)
_SIMPLEFIN_RETRY_OVERLAP = timedelta(days=5)
_SIMPLEFIN_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_SIMPLEFIN_FINANCE_AMOUNT_QUANTUM = Decimal("0.01")
_SIMPLEFIN_FINANCE_AMOUNT_MAX = Decimal("999999999999.99")


def _simplefin_accounts_request(access_url: str) -> tuple[str, httpx.BasicAuth] | None:
    """Build a userinfo-free v2 endpoint and separate decoded Basic credentials."""
    try:
        parsed = urlsplit(access_url.strip())
        username = parsed.username
        password = parsed.password
        # Access URLs carry HTTP Basic credentials.  Refusing a bare public URL
        # makes an accidental, non-credential endpoint fail closed before HTTP.
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or not username
            or not password
            or parsed.query
            or parsed.fragment
        ):
            return None
        # Accessing ``port`` validates malformed port text without retaining it.
        port = parsed.port
    except ValueError:
        return None

    hostname = parsed.hostname
    if hostname is None:  # Defensive: the validation above already rejects this.
        return None
    # ``urlsplit().hostname`` removes IPv6 brackets, so put them back only when
    # reconstructing the authority without userinfo.
    host = f"[{hostname}]" if ":" in hostname else hostname
    authority = f"{host}:{port}" if port is not None else host
    path = parsed.path.rstrip("/")
    endpoint_path = f"{path}/accounts" if path else "/accounts"
    endpoint = urlunsplit(("https", authority, endpoint_path, "", ""))
    return endpoint, httpx.BasicAuth(unquote(username), unquote(password))


def _simplefin_metadata(value: Any) -> dict[str, Any] | None:
    """Normalize a JSONB account metadata value without exposing its contents."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


async def _resolve_simplefin_binding(
    conn: asyncpg.Connection,
) -> tuple[dict[str, Any] | None, str]:
    """Return exactly one existing local provider binding, otherwise a safe reason."""
    rows = await conn.fetch(
        """
        SELECT id, metadata, last_synced_at
        FROM accounts
        WHERE metadata -> 'provider' ->> 'name' = 'simplefin'
        """
    )
    if not rows:
        return None, "account_binding_missing"
    if len(rows) != 1:
        return None, "account_binding_ambiguous"

    row = rows[0]
    metadata = _simplefin_metadata(row["metadata"])
    provider = metadata.get("provider") if metadata is not None else None
    if not isinstance(provider, dict):
        return None, "account_binding_invalid"

    conn_id = provider.get("conn_id")
    remote_account_id = provider.get("account_id")
    if (
        not isinstance(conn_id, str)
        or not conn_id
        or not isinstance(remote_account_id, str)
        or not remote_account_id
    ):
        return None, "account_binding_invalid"

    return {
        "local_account_id": str(row["id"]),
        "conn_id": conn_id,
        "account_id": remote_account_id,
        "last_synced_at": row["last_synced_at"],
    }, ""


def _as_utc(value: datetime) -> datetime:
    """Normalize scheduler/test timestamps without relying on machine local time."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _fits_finance_transaction_amount(amount: Decimal) -> bool:
    """Mirror the Finance ``NUMERIC(14,2)`` range before ledger writes begin."""
    try:
        stored_amount = amount.quantize(
            _SIMPLEFIN_FINANCE_AMOUNT_QUANTUM,
            rounding=ROUND_HALF_UP,
        )
    except InvalidOperation:
        return False
    return -_SIMPLEFIN_FINANCE_AMOUNT_MAX <= stored_amount <= _SIMPLEFIN_FINANCE_AMOUNT_MAX


def _is_valid_simplefin_server_url(value: object) -> bool:
    """Return whether a protocol-advertised SimpleFIN root is a safe HTTPS URL."""
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme.lower() == "https"
        and parsed.hostname
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and (port is None or 0 < port <= 65535)
    )


def _parse_simplefin_account_set(
    payload: Any,
    binding: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None, int, str | None]:
    """Validate a complete one-account v2 response before any ledger write."""
    if not isinstance(payload, dict):
        return None, None, 0, "invalid_response"

    errlist = payload.get("errlist")
    if not isinstance(errlist, list) or any(not isinstance(item, dict) for item in errlist):
        return None, None, 0, "invalid_response"
    if errlist:
        return None, None, 0, "upstream_incomplete"

    connections = payload.get("connections")
    if not isinstance(connections, list) or any(not isinstance(item, dict) for item in connections):
        return None, None, 0, "invalid_response"
    for connection in connections:
        if (
            not isinstance(connection.get("conn_id"), str)
            or not connection["conn_id"]
            or not isinstance(connection.get("name"), str)
            or not connection["name"].strip()
            or not isinstance(connection.get("org_id"), str)
            or not connection["org_id"]
            or not _is_valid_simplefin_server_url(connection.get("sfin_url"))
        ):
            return None, None, 0, "invalid_response"

    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
        return None, None, 0, "invalid_response"

    remote_account = accounts[0]
    conn_id = remote_account.get("conn_id")
    remote_account_id = remote_account.get("id")
    account_name = remote_account.get("name")
    if (
        not isinstance(conn_id, str)
        or not conn_id
        or not isinstance(remote_account_id, str)
        or not remote_account_id
        or not isinstance(account_name, str)
        or not account_name.strip()
    ):
        return None, None, 0, "invalid_response"
    if binding is not None and (
        conn_id != binding["conn_id"] or remote_account_id != binding["account_id"]
    ):
        return None, None, 0, "invalid_response"

    matching_connections = [item for item in connections if item.get("conn_id") == conn_id]
    if len(matching_connections) != 1:
        return None, None, 0, "invalid_response"
    connection_name = matching_connections[0].get("name")
    if not isinstance(connection_name, str) or not connection_name.strip():
        return None, None, 0, "invalid_response"

    currency = remote_account.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return None, None, 0, "invalid_response"
    raw_balance = remote_account.get("balance")
    balance_date = remote_account.get("balance-date")
    if (
        not isinstance(raw_balance, str)
        or not raw_balance
        or isinstance(balance_date, bool)
        or not isinstance(balance_date, (int, float))
    ):
        return None, None, 0, "invalid_response"
    try:
        balance = Decimal(raw_balance)
        datetime.fromtimestamp(float(balance_date), tz=UTC)
    except (InvalidOperation, OverflowError, OSError, ValueError):
        return None, None, 0, "invalid_response"
    if not balance.is_finite():
        return None, None, 0, "invalid_response"

    raw_transactions = remote_account.get("transactions", [])
    if raw_transactions is None:
        raw_transactions = []
    if not isinstance(raw_transactions, list):
        return None, None, 0, "invalid_response"

    settled: list[dict[str, Any]] = []
    skipped_pending = 0
    for raw_transaction in raw_transactions:
        if not isinstance(raw_transaction, dict):
            return None, None, 0, "invalid_response"

        # Pending and unposted rows deliberately stay out of the v1 ledger.
        if raw_transaction.get("pending") is True or raw_transaction.get("posted") is None:
            skipped_pending += 1
            continue
        if raw_transaction.get("pending", False) is not False:
            return None, None, 0, "invalid_response"

        external_id = raw_transaction.get("id")
        merchant = raw_transaction.get("description")
        posted = raw_transaction.get("posted")
        raw_amount = raw_transaction.get("amount")
        if (
            not isinstance(external_id, str)
            or not external_id
            or not isinstance(merchant, str)
            or not merchant.strip()
            or isinstance(posted, bool)
            or not isinstance(posted, (int, float))
            or isinstance(raw_amount, bool)
            or raw_amount is None
        ):
            return None, None, 0, "invalid_response"

        try:
            posted_at = datetime.fromtimestamp(float(posted), tz=UTC)
            amount = Decimal(str(raw_amount))
        except (InvalidOperation, OverflowError, OSError, ValueError):
            return None, None, 0, "invalid_response"
        if not amount.is_finite() or not _fits_finance_transaction_amount(amount):
            return None, None, 0, "invalid_response"

        settled.append(
            {
                "external_id": external_id,
                "merchant": merchant.strip(),
                "posted_at": posted_at,
                "amount": amount,
                "currency": currency,
            }
        )

    return (
        {
            "conn_id": conn_id,
            "account_id": remote_account_id,
            "account_name": account_name.strip(),
            "institution": connection_name.strip(),
            "currency": currency,
        },
        settled,
        skipped_pending,
        None,
    )


async def _create_simplefin_account(
    conn: asyncpg.Connection,
    remote: dict[str, Any],
) -> dict[str, Any]:
    """Create the one exact provider-bound Finance account after validation."""
    metadata = {
        "provider": {
            "name": "simplefin",
            "conn_id": remote["conn_id"],
            "account_id": remote["account_id"],
        }
    }
    row = await conn.fetchrow(
        """
        INSERT INTO accounts (institution, type, name, currency, metadata)
        VALUES ($1, 'other', $2, $3, $4::jsonb)
        RETURNING id, last_synced_at
        """,
        remote["institution"],
        remote["account_name"],
        remote["currency"],
        metadata,
    )
    if row is None:
        raise RuntimeError("SimpleFIN account creation returned no row")
    return {
        "local_account_id": str(row["id"]),
        "conn_id": remote["conn_id"],
        "account_id": remote["account_id"],
        "last_synced_at": row["last_synced_at"],
    }


async def run_simplefin_sync(
    db_pool: asyncpg.Pool,
    *,
    credential_store: Any | None = None,
    http_client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Synchronize one SimpleFIN account through Finance's ledger seam.

    A first fully validated one-account response creates the exact local
    provider binding; subsequent responses must match it. This deterministic
    job intentionally has no connector, LLM, notification, or Switchboard
    dependency. It returns a small fixed status vocabulary so secret-bearing
    URLs and upstream response details cannot escape operators.
    """
    resolver = credential_store or CredentialStore(db_pool)
    try:
        access_url = await resolver.resolve(_SIMPLEFIN_ACCESS_URL_KEY, env_fallback=False)
    except asyncpg.PostgresError:
        return {"status": "degraded", "reason": "credential_unavailable"}

    if access_url is None or access_url == "":
        return {"status": "not_configured", "reason": "access_url_missing"}
    if not isinstance(access_url, str) or not (
        accounts_request := _simplefin_accounts_request(access_url)
    ):
        return {"status": "not_configured", "reason": "access_url_invalid"}
    accounts_url, accounts_auth = accounts_request

    effective_now = _as_utc(now or datetime.now(UTC))
    try:
        async with db_pool.acquire() as lock_conn:
            locked = await lock_conn.fetchval(
                "SELECT pg_try_advisory_lock(hashtext($1))",
                _SIMPLEFIN_ADVISORY_LOCK_NAME,
            )
            if not locked:
                return {"status": "skipped", "reason": "already_running"}

            try:
                binding, binding_reason = await _resolve_simplefin_binding(lock_conn)
                account_created = False
                if binding is None and binding_reason != "account_binding_missing":
                    return {"status": "not_configured", "reason": binding_reason}

                last_synced_at = binding["last_synced_at"] if binding is not None else None
                if last_synced_at is None:
                    start_at = effective_now - _SIMPLEFIN_INITIAL_LOOKBACK
                elif isinstance(last_synced_at, datetime):
                    start_at = _as_utc(last_synced_at) - _SIMPLEFIN_RETRY_OVERLAP
                else:
                    return {"status": "degraded", "reason": "account_freshness_invalid"}

                owns_client = http_client is None
                client = http_client or httpx.AsyncClient(timeout=_SIMPLEFIN_TIMEOUT)
                try:
                    response = await client.get(
                        accounts_url,
                        auth=accounts_auth,
                        params={
                            "version": "2",
                            "start-date": str(int(start_at.timestamp())),
                            "end-date": str(int(effective_now.timestamp())),
                        },
                    )
                except httpx.TimeoutException:
                    return {"status": "degraded", "reason": "upstream_unavailable"}
                except httpx.HTTPError:
                    return {"status": "degraded", "reason": "upstream_unavailable"}
                finally:
                    if owns_client:
                        await client.aclose()

                if response.status_code == 403:
                    return {"status": "degraded", "reason": "upstream_auth_failed"}
                if not 200 <= response.status_code < 300:
                    return {"status": "degraded", "reason": "upstream_unavailable"}

                try:
                    payload = response.json()
                except ValueError:
                    return {"status": "degraded", "reason": "invalid_response"}

                remote, settled, skipped_pending, parse_reason = _parse_simplefin_account_set(
                    payload,
                    binding,
                )
                if remote is None or settled is None:
                    return {"status": "degraded", "reason": parse_reason or "invalid_response"}

                recorded = 0
                provenance = {
                    "provider": {
                        "name": "simplefin",
                        "conn_id": remote["conn_id"],
                        "account_id": remote["account_id"],
                    }
                }
                try:
                    if binding is None:
                        binding = await _create_simplefin_account(lock_conn, remote)
                        account_created = True
                    for transaction in settled:
                        result = await _record_transaction(
                            db_pool,
                            posted_at=transaction["posted_at"],
                            merchant=transaction["merchant"],
                            amount=transaction["amount"],
                            currency=transaction["currency"],
                            category="uncategorized",
                            account_id=binding["local_account_id"],
                            metadata=provenance,
                            external_id=transaction["external_id"],
                            source="aggregator",
                            connection=lock_conn,
                            include_insert_status=True,
                        )
                        if result.get("_inserted") is True:
                            recorded += 1
                    await lock_conn.execute(
                        "UPDATE accounts SET last_synced_at = $2 WHERE id = $1::uuid",
                        binding["local_account_id"],
                        effective_now,
                    )
                except (asyncpg.PostgresError, RuntimeError, ValueError, TypeError):
                    return {"status": "degraded", "reason": "recording_failed"}

                result = {
                    "status": "ok",
                    "recorded": recorded,
                    "skipped_pending": skipped_pending,
                }
                if account_created:
                    result["account_created"] = True
                return result
            finally:
                try:
                    await lock_conn.execute(
                        "SELECT pg_advisory_unlock(hashtext($1))",
                        _SIMPLEFIN_ADVISORY_LOCK_NAME,
                    )
                except asyncpg.PostgresError:
                    # Connection release still clears the session lock.  Do not
                    # turn an otherwise sanitized result into a raw database error.
                    pass
    except asyncpg.PostgresError:
        return {"status": "degraded", "reason": "lock_unavailable"}


# ---------------------------------------------------------------------------
# Insight scan constants
# ---------------------------------------------------------------------------

_INSIGHT_BUTLER = "finance"

# bu-ep4ks.6: owner_conditions sources for the two categories this job also
# reconciles into the standing owner-condition ledger (see
# _reconcile_owner_conditions below) so "is this still true and still
# unactioned" has a durable, escalating answer alongside the existing
# cooldown-gated insight-candidate delivery. One hour of grace before the
# first escalation (L0->L1), matching infra_conditions' producer convention
# of a short-but-nonzero grace rather than escalating on the very first scan.
_OWNER_CONDITION_BILL_OVERDUE_SOURCE = "finance:bill-overdue"
_OWNER_CONDITION_SPENDING_ANOMALY_SOURCE = "finance:spending-anomaly"
# bu-5rjeup (REQ-owner-condition-ledger-010): third ledger source, one condition
# per (category, period, period_start) budget window at/over its warn threshold.
_OWNER_CONDITION_BUDGET_THRESHOLD_SOURCE = "finance:budget-threshold"
_OWNER_CONDITION_GRACE_S = 3600.0

# Spending anomaly thresholds (percentage above 3-month rolling average)
_ANOMALY_THRESHOLD_LOW = Decimal("0.30")  # >30%  — generate insight
_ANOMALY_THRESHOLD_MID = Decimal("0.50")  # >50%  — medium priority
_ANOMALY_THRESHOLD_HIGH = Decimal("1.00")  # >100% — high priority

# Priority assignments per spec
_SPENDING_ANOMALY_PRIORITY_HIGH = 80  # >100% above average
_SPENDING_ANOMALY_PRIORITY_MID = 65  # 50–100% above average
_SPENDING_ANOMALY_PRIORITY_LOW = 50  # 30–50% above average

_BILL_PRIORITY_CRITICAL = 92  # due within 1 day
_BILL_PRIORITY_SOON = 75  # due within 3 days

_BUDGET_PRIORITY_EXCEEDED = 70  # ≥90% utilisation
_BUDGET_PRIORITY_WARNING = 50  # 80–90% utilisation

_SUBSCRIPTION_PRIORITY_CRITICAL = 75  # renewal within 3 days
_SUBSCRIPTION_PRIORITY_SOON = 55  # renewal within 14 days

# Subscription price-change thresholds (bu-rvz2o: absorbs subscription-renewal-alerts'
# detect_price_changes() call). detect_price_changes() only returns changes > 5%.
_PRICE_CHANGE_PRIORITY_HIGH = 75  # >=20% change
_PRICE_CHANGE_PRIORITY_MID = 60  # 10-20% change
_PRICE_CHANGE_PRIORITY_LOW = 45  # 5-10% change (detect_price_changes' own floor)
_PRICE_CHANGE_THRESHOLD_HIGH = Decimal("20")
_PRICE_CHANGE_THRESHOLD_MID = Decimal("10")

# bu-rvz2o: absorbs the daily anomaly-digest direct-notify task. anomaly_scan()
# severities are "high"/"medium"/"low" — map onto the insight priority scale.
_ANOMALY_SEVERITY_PRIORITY: dict[str, int] = {"high": 75, "medium": 55, "low": 35}
_MAX_ANOMALY_CANDIDATES_PER_RUN = 10

# bu-rvz2o: absorbs upcoming-bills-check's reconciliation sweep.
_BILL_RECONCILED_PRIORITY = 35  # informational — already happened
_BILL_RECONCILE_CANDIDATE_PRIORITY = 55  # actionable — owner confirmation needed
_BILL_PREDICTED_PRIORITY = 30  # advisory — untracked recurring pattern

# bu-rvz2o: absorbs monthly-spending-summary + subscription-audit-monthly.
_MONTHLY_DIGEST_PRIORITY = 55

# bu-7hogl: restore the month-over-month "notable changes" trend content the old
# monthly-spending-summary task produced (via spending_trends(comparison=
# "month_over_month")). A category is "notable" when its spend swings by more than
# this percentage vs. the month before the digest's covered month, or when it
# newly appears / disappears. Capped for message legibility; overflow is disclosed.
_MONTHLY_TREND_SWING_PCT = Decimal("20")
_MONTHLY_TREND_MAX_NOTABLE = 5


# ---------------------------------------------------------------------------
# Insight scan helpers
# ---------------------------------------------------------------------------


def _owner_midnight(day: date, zone: ZoneInfo) -> datetime:
    """Return the instant at which *day* begins on the owner's calendar.

    Every window this scan derives is a range of owner-local days, so its
    endpoints are owner-local midnights. Building them as ``tzinfo=UTC`` instead
    shifted each window by the owner's offset, which is invisible on a UTC host
    and off by up to a day everywhere else (bu-4zd9h).
    """
    return datetime.combine(day, time.min, tzinfo=zone)


def _end_of_month(ref: date, zone: ZoneInfo = UTC_ZONE) -> datetime:
    """Return the instant the calendar month containing *ref* ends in *zone*."""
    if ref.month == 12:
        next_month_start = date(ref.year + 1, 1, 1)
    else:
        next_month_start = date(ref.year, ref.month + 1, 1)
    # End-of-month = start of next month, at that day's opening instant.
    return _owner_midnight(next_month_start, zone)


def _end_of_period_dt(period_end: date, zone: ZoneInfo = UTC_ZONE) -> datetime:
    """Return the instant the day after *period_end* begins (the exclusive end).

    Used as the ``expires_at`` for a budget-threshold candidate: it is always
    strictly after any moment on ``period_end`` (which the broker requires), and
    the candidate naturally expires once its budget period is over — as the
    owner's calendar reckons it, which is the calendar the period was measured on.
    """
    return _owner_midnight(period_end + timedelta(days=1), zone)


def _budget_period_scope_token(period: str, period_start: date) -> str:
    """Return the dedup time-scope token for a budget's current period window.

    This is the time-scope portion of the fourth segment of a
    ``budget-threshold`` dedup key (the caller appends ``-{status}`` to fold in
    severity). It resets exactly at each period's boundary so a threshold
    crossing dedupes within its window and re-fires in the next one:

    - ``daily``     -> ``YYYY-MM-DD``        (e.g. ``2026-07-06``)
    - ``weekly``    -> ISO week, ``YYYY-Www`` (e.g. ``2026-W28``)
    - ``monthly``   -> ``YYYY-MM``            (e.g. ``2026-07``) — unchanged, so
      already-shipped monthly budgets keep their dedup identity
    - ``quarterly`` -> ``YYYY-Qn``            (e.g. ``2026-Q3``)
    - ``yearly``    -> ``YYYY``               (e.g. ``2026``)

    The five formats are mutually unambiguous, so budgets of different periods
    for the same category never share a dedup key (e.g. a monthly and a yearly
    ``dining`` budget both crossing threshold in the same year stay distinct).

    ``period_start`` comes from ``budget_status()``, which aligns it on the
    owner's calendar, so the token stays consistent with the window the spending
    was aggregated over.
    """
    if period == "daily":
        return period_start.isoformat()
    if period == "weekly":
        iso = period_start.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if period == "monthly":
        return period_start.strftime("%Y-%m")
    if period == "quarterly":
        quarter = (period_start.month - 1) // 3 + 1
        return f"{period_start.year}-Q{quarter}"
    if period == "yearly":
        return str(period_start.year)
    raise ValueError(f"Unsupported budget period: {period!r}")


async def _publish_budget_pressure_event(
    db_pool: asyncpg.Pool,
    *,
    category: str,
    period: str,
    status: str,
    spent: Decimal,
    budget_amount: Decimal,
    currency: str,
    utilisation_pct: float,
    period_start: date,
    period_end: date,
    dedup_key: str,
    zone: ZoneInfo,
) -> None:
    """Best-effort, at-most-once-per-window publish of ``finance.budget_pressure``.

    A derived, TTL'd advisory (bu-317s5 slice 3, folding the "derived-advisory
    read layer" ecosystem idea into the domain-event bus rather than a second
    parallel vocabulary/table) -- other butlers may subscribe to react before
    proposing discretionary spend against a category under pressure. Isolated
    from the owner-facing candidate above so a domain-event-bus hiccup can
    never break that delivery path (mirrors ``context_producers.
    _publish_trip_active_event``'s isolation of the context-bus write from
    the domain-event publish).
    """
    from butlers.core.tool_call_capture import get_current_switchboard_client
    from butlers.core_tools._domain_events import publish_domain_event_once

    valid_until = _end_of_period_dt(period_end, zone)
    try:
        await publish_domain_event_once(
            db_pool,
            get_current_switchboard_client(),
            event_type="finance.budget_pressure",
            source_butler="finance",
            dedup_namespace=f"finance.budget_pressure:{category}",
            dedup_key=dedup_key,
            payload={
                "category": category,
                "period": period,
                "status": status,
                "spent": str(spent),
                "budget_amount": str(budget_amount),
                "currency": currency,
                "utilization_pct": utilisation_pct,
                "period_start": period_start.isoformat(),
                "period_end": period_end.isoformat(),
                "valid_until": valid_until.isoformat(),
            },
        )
    except Exception:
        logger.warning(
            "Finance insight scan: failed to publish finance.budget_pressure for category=%s",
            category,
            exc_info=True,
        )


async def _propose(
    pool: asyncpg.Pool,
    *,
    priority: int,
    category: str,
    dedup_key: str,
    message: str,
    expires_at: datetime,
    cooldown_days: int | None = None,
    metadata: dict[str, Any] | None = None,
    premise: dict[str, Any] | None = None,
) -> str:
    """Propose one insight candidate; return the status string."""
    return (
        await propose_insight_candidate(
            pool,
            origin_butler=_INSIGHT_BUTLER,
            priority=priority,
            category=category,
            dedup_key=dedup_key,
            message=message,
            expires_at=expires_at,
            cooldown_days=cooldown_days,
            metadata=metadata,
            premise=premise,
        )
    )["status"]


async def _reconcile_owner_conditions(
    db_pool: asyncpg.Pool, *, source: str, observations: list[OwnerObservation]
) -> None:
    """Best-effort reconcile this scan's full observation set into the owner
    condition ledger (bu-ep4ks.6).

    This is a STATE side effect, not the delivery path — insight-candidate
    submission (``_propose``/``_submit``) is unchanged by this call and is
    the sole owner-facing delivery mechanism. ``observations`` must be this
    run's complete, authoritative enumeration for ``source`` (every category/
    bill this scan currently considers, not a partial slice), since this
    always reconciles with ``snapshot_complete=True`` -- an owner condition
    absent from ``observations`` is resolved. A reconciliation failure must
    never break the insight scan it is running alongside, so this logs and
    swallows rather than raising (mirrors
    ``butlers.core.attention_ledger.record_attention_event``'s degraded-
    honesty contract for a secondary observability write).
    """
    try:
        await reconcile_owner_condition(
            db_pool,
            source=source,
            observations=observations,
            snapshot_complete=True,
            initial_grace_seconds=_OWNER_CONDITION_GRACE_S,
        )
    except Exception:
        logger.warning(
            "Finance insight scan: owner_conditions reconciliation failed for source=%s",
            source,
            exc_info=True,
        )


def _budget_threshold_observations(items: list[dict[str, Any]]) -> list[OwnerObservation]:
    """Build the complete ``finance:budget-threshold`` observation set.

    Only ``warning``/``exceeded`` items qualify, so each budget's own
    owner-configured warn/alert thresholds (applied by ``budget_status``) stay
    the only thresholds. Identity is the budget window; the status is evidence,
    so warning -> exceeded within a window confirms the same episode. Text and
    metadata carry only what the budget insight already shows the owner.
    """
    observations: list[OwnerObservation] = []
    for item in items:
        status = item["status"]
        if status not in ("warning", "exceeded"):
            continue
        category = item["category"]
        period = item["period"]
        period_start = item["period_start"]
        spent = Decimal(item["spent"])
        budget_amount = Decimal(item["budget_amount"])
        utilisation_pct = item["utilization_pct"]
        observations.append(
            OwnerObservation(
                fingerprint=owner_condition_fingerprint(
                    _OWNER_CONDITION_BUDGET_THRESHOLD_SOURCE,
                    1,
                    {"category": category, "period": period, "period_start": period_start},
                ),
                summary=(
                    f"Budget {status}: '{category}' is at {utilisation_pct:.0f}% of the "
                    f"{period} budget (${spent:.2f} of ${budget_amount:.2f})"
                ),
                metadata={
                    "category": category,
                    "period": period,
                    "period_start": period_start,
                    "status": status,
                    "utilisation_pct": str(utilisation_pct),
                    "spent": str(spent),
                    "budget": str(budget_amount),
                },
            )
        )
    return observations


async def _register_obligations(db_pool: asyncpg.Pool, *, today: date | None = None) -> None:
    """Best-effort forward obligation ledger write (bu-8cdl1.10 slice 2).

    A STATE side effect alongside the insight-candidate delivery above, not
    instead of it: this registers/updates ``obligation_ledger`` rows (warn-by
    date, unknown-door flag, pre-charge price-change flag) for slice 3's
    future insight payload to read, but does not itself submit an insight
    candidate. Mirrors ``_reconcile_owner_conditions``'s degraded-honesty
    contract -- a ledger-write failure must never break the insight scan it
    runs alongside.
    """
    try:
        async with _finance_scoped_connection(db_pool) as conn:
            await register_obligations(conn, today=today)
    except Exception:
        logger.warning("Finance insight scan: obligation ledger registration failed", exc_info=True)


# ---------------------------------------------------------------------------
# run_insight_scan
# ---------------------------------------------------------------------------


def _link_host(url: str | None) -> str | None:
    """Registrable domain of a subscription's link, matching how a door's host is stored."""
    from urllib.parse import urlsplit

    from butlers.core.registrable_domain import registrable_domain as etld_plus_one

    if not url:
        return None
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    return etld_plus_one(host) if host else None


async def _confirmed_cancel_doors(db_pool: asyncpg.Pool) -> dict[str, list[asyncpg.Record]]:
    """Confirmed slot-free cancel doors by registrable host; a read failure means no door.

    ``public.vendor_doors_current`` carries only confirmed rows of the live owner, so a
    proposal, revoked or rejected door never appears here. Slotted doors are excluded: a
    reference without slots can never resolve one.
    """
    try:
        async with _finance_scoped_connection(db_pool) as conn:
            rows = await conn.fetch(
                "SELECT id, version, host, template FROM public.vendor_doors_current "
                "WHERE kind = 'cancel' AND slot_types = '{}'::jsonb ORDER BY host, id",
                timeout=2.0,
            )
    except Exception:
        logger.warning("Finance insight scan: vendor-door read failed; links stay unverified")
        return {}
    doors: dict[str, list[asyncpg.Record]] = {}
    for row in rows:
        doors.setdefault(row["host"], []).append(row)
    return doors


def _door_for_link(
    doors: dict[str, list[asyncpg.Record]], url: str | None
) -> asyncpg.Record | None:
    """The door whose template is exactly the subscription link's, or None.

    A host alone never decides: one door on a shared registrable domain (google.com) would
    otherwise attach to an unrelated service's subscription.
    """
    from butlers.core.vendor_door_proposer import template_from_url

    template = template_from_url(url)
    if template is None:
        return None
    exact = [d for d in doors.get(_link_host(url) or "", []) if d["template"] == template]
    return exact[0] if len(exact) == 1 else None


async def run_insight_scan(db_pool: asyncpg.Pool, *, now: datetime | None = None) -> dict[str, Any]:
    """Evaluate financial domain data and submit proactive insight candidates.

    Scans four categories in order:
    1. Spending anomalies — categories >30% above 3-month rolling average
    2. Upcoming bills — due within 3 days, not paid
    3. Budget thresholds — spending at/above each budget's warn_threshold, for
       every budget period (daily/weekly/monthly/quarterly/yearly) via budget_status()
    4. Subscription renewals — annual subscriptions renewing within 14 days

    Each candidate is submitted via ``propose_insight_candidate()``.
    If any submission returns ``{"status": "filtered"}``, verbosity is off and
    all remaining candidates are skipped (early exit).

    bu-ep4ks.6: this scan also reconciles two of those categories into the
    durable owner condition ledger (``butlers.core.owner_conditions``) --
    spending anomalies (per category+month) and overdue bills (due_date
    already passed, still unpaid; a signal the old edge-candidate system
    never tracked). This is a STATE side effect alongside, not instead of,
    the insight-candidate delivery above: it gives "is this still true and
    still unactioned" a durable, escalating answer on the dashboard's
    Standing Conditions panel, best-effort and non-fatal to this scan.
    bu-5rjeup adds a third source, budget thresholds (per category, period
    and period start; status is evidence), reconciled after the budget
    section; a raising ``budget_status()`` skips only that section.

    bu-8cdl1.10 slice 2: this scan also registers/updates a forward
    obligation ledger row (``finance.obligation_ledger``) per active
    subscription's next renewal, ahead of the four candidate categories
    above so it always runs regardless of where a verbosity-off/filtered
    early exit lands. Also best-effort and non-fatal.

    Args:
        db_pool: Database connection pool (used for both finance and insight tables).
        now: Optional reference instant anchoring every window this scan
            derives. Defaults to the current time; tests inject a fixed value
            so a period boundary can be examined from either side.

    Returns:
        Dictionary with keys:
        - submitted:     total candidates submitted (accepted + error)
        - accepted:      candidates queued for delivery
        - filtered:      1 if verbosity=off triggered early exit, else 0
        - errors:        candidates that returned status=error
        - early_exit:    True if verbosity-off early exit triggered
    """
    logger.info("Running finance insight scan job")

    # One anchor for the whole scan, on the owner's calendar: the month a
    # candidate names, the week a budget covers and the "due in 3 days" horizon
    # all have to agree with each other and with the owner's actual date.
    zone = await resolve_budget_zone(db_pool)
    today = _period_anchor(zone, now)
    year_month = today.strftime("%Y-%m")

    counts: dict[str, int] = {
        "submitted": 0,
        "accepted": 0,
        "filtered": 0,
        "errors": 0,
    }

    async def _submit(**kwargs: Any) -> bool:
        """Submit one candidate. Returns False if early-exit should trigger."""
        counts["submitted"] += 1
        status = await _propose(db_pool, **kwargs)
        if status == "filtered":
            counts["filtered"] += 1
            return False  # signal early exit
        elif status == "error":
            counts["errors"] += 1
        else:
            counts["accepted"] += 1
        return True  # continue

    # ------------------------------------------------------------------
    # Forward obligation ledger (bu-8cdl1.10 slice 2)
    # ------------------------------------------------------------------
    # Runs first, ahead of every verbosity-off/filtered early exit below, so
    # this STATE side effect is genuinely "alongside, not instead of"
    # candidate delivery rather than silently unreachable whenever an
    # earlier category's submission gets filtered.
    await _register_obligations(db_pool, today=today)

    # ------------------------------------------------------------------
    # 1. Spending anomalies
    # ------------------------------------------------------------------
    month_start = date(today.year, today.month, 1)
    # 3-month rolling window start (go back 3 full calendar months)
    if today.month > 3:
        three_months_ago = date(today.year, today.month - 3, 1)
    else:
        three_months_ago = date(today.year - 1, today.month + 9, 1)

    async with db_pool.acquire() as conn:
        # Current month spending per category
        current_rows = await conn.fetch(
            """
            SELECT category, SUM(ABS(amount)) AS total
            FROM finance.transactions
            WHERE direction = 'debit'
              AND posted_at >= $1
              AND posted_at < $2
            GROUP BY category
            """,
            _owner_midnight(month_start, zone),
            _owner_midnight(today + timedelta(days=1), zone),
        )

        # 3-month rolling average per category (only categories with data in all 3 months)
        rolling_rows = await conn.fetch(
            """
            SELECT
                category,
                COUNT(DISTINCT DATE_TRUNC('month', posted_at AT TIME ZONE $3)) AS month_count,
                SUM(ABS(amount))
                    / COUNT(DISTINCT DATE_TRUNC('month', posted_at AT TIME ZONE $3))
                    AS avg_monthly
            FROM finance.transactions
            WHERE direction = 'debit'
              AND posted_at >= $1
              AND posted_at < $2
            GROUP BY category
            HAVING COUNT(DISTINCT DATE_TRUNC('month', posted_at AT TIME ZONE $3)) >= 3
            """,
            _owner_midnight(three_months_ago, zone),
            _owner_midnight(month_start, zone),
            str(zone),
        )

    rolling_avg: dict[str, Decimal] = {
        row["category"]: Decimal(str(row["avg_monthly"])) for row in rolling_rows
    }

    month_end_dt = _end_of_month(today, zone)

    # bu-ep4ks.6: reconcile the FULL anomalous-category set for this month
    # into the owner condition ledger before submitting any insight
    # candidates below -- a separate, complete pass so "is category X still
    # anomalous" has a durable, escalating answer even though the insight
    # candidate below still uses its own cooldown-gated delivery. Fingerprint
    # is scoped to (category, year_month): a new calendar month is a new
    # identity, so a condition auto-resolves the moment its month's data is
    # no longer observed as anomalous, without needing an explicit month-end
    # close.
    anomaly_observations: list[OwnerObservation] = []
    for row in current_rows:
        category = row["category"]
        if category not in rolling_avg:
            continue
        current_total = Decimal(str(row["total"]))
        avg_total = rolling_avg[category]
        if avg_total <= 0:
            continue
        pct_above = (current_total - avg_total) / avg_total
        if pct_above <= _ANOMALY_THRESHOLD_LOW:
            continue
        anomaly_observations.append(
            OwnerObservation(
                fingerprint=owner_condition_fingerprint(
                    _OWNER_CONDITION_SPENDING_ANOMALY_SOURCE,
                    1,
                    {"category": category, "month": year_month},
                ),
                summary=(
                    f"Spending in '{category}' is {pct_above * 100:.0f}% above the 3-month average"
                ),
                metadata={
                    "category": category,
                    "current": str(current_total),
                    "average": str(avg_total),
                },
            )
        )
    await _reconcile_owner_conditions(
        db_pool,
        source=_OWNER_CONDITION_SPENDING_ANOMALY_SOURCE,
        observations=anomaly_observations,
    )

    for row in current_rows:
        category = row["category"]
        if category not in rolling_avg:
            continue  # fewer than 3 months of history — exclude
        current_total = Decimal(str(row["total"]))
        avg_total = rolling_avg[category]
        if avg_total <= 0:
            continue
        pct_above = (current_total - avg_total) / avg_total
        if pct_above <= _ANOMALY_THRESHOLD_LOW:
            continue

        if pct_above > _ANOMALY_THRESHOLD_HIGH:
            priority = _SPENDING_ANOMALY_PRIORITY_HIGH
        elif pct_above > _ANOMALY_THRESHOLD_MID:
            priority = _SPENDING_ANOMALY_PRIORITY_MID
        else:
            priority = _SPENDING_ANOMALY_PRIORITY_LOW

        pct_label = f"{pct_above * 100:.0f}%"
        message = (
            f"Spending in '{category}' is {pct_label} above the 3-month average "
            f"(current: ${current_total:.2f}, average: ${avg_total:.2f})"
        )
        dedup_key = f"finance:spending-anomaly:{category}:{year_month}"
        keep_going = await _submit(
            priority=priority,
            category="spending-anomaly",
            dedup_key=dedup_key,
            message=message,
            expires_at=month_end_dt,
            metadata={
                "category": category,
                "current": str(current_total),
                "average": str(avg_total),
            },
        )
        if not keep_going:
            logger.info("Finance insight scan: verbosity=off early exit (spending anomalies)")
            return {**counts, "early_exit": True}

    # ------------------------------------------------------------------
    # 2. Upcoming bills (3-day window, not paid)
    # ------------------------------------------------------------------
    bill_window_end = today + timedelta(days=3)

    async with db_pool.acquire() as conn:
        bill_rows = await conn.fetch(
            """
            SELECT id, payee, amount, currency, due_date
            FROM finance.bills
            WHERE status = 'pending'
              AND due_date >= $1
              AND due_date <= $2
            ORDER BY due_date ASC
            """,
            today,
            bill_window_end,
        )

    for row in bill_rows:
        due = row["due_date"]
        days_until = (due - today).days
        bill_id = str(row["id"])
        payee = row["payee"]
        amount = Decimal(str(row["amount"]))
        currency = row["currency"]

        priority = _BILL_PRIORITY_CRITICAL if days_until <= 1 else _BILL_PRIORITY_SOON
        urgency_label = (
            "tomorrow"
            if days_until == 1
            else ("today" if days_until == 0 else f"in {days_until} days")
        )
        message = (
            f"Bill due {urgency_label}: {payee} — {currency} {amount:.2f} due on {due.isoformat()}"
        )
        dedup_key = f"finance:bill-due:{bill_id}:{due.isoformat()}"
        expires_at = _owner_midnight(due + timedelta(days=1), zone)

        keep_going = await _submit(
            priority=priority,
            category="bill-due",
            dedup_key=dedup_key,
            message=message,
            expires_at=expires_at,
            cooldown_days=1,
            metadata={
                "bill_id": bill_id,
                "payee": payee,
                "amount": str(amount),
                "currency": currency,
                # Bills have no established public-entity relation; the stored
                # deadline is the only broker correlation fact this candidate
                # can state without inventing an association.
                "event_date": due.isoformat(),
            },
            # bu-q7vx1q.5: "due <soon>" is only true while the bill is unpaid;
            # the broker re-checks this at send and withdraws the nudge if paid.
            premise=probe_premise("finance", "bill_still_pending", {"bill_id": bill_id}),
        )
        if not keep_going:
            logger.info("Finance insight scan: verbosity=off early exit (upcoming bills)")
            return {**counts, "early_exit": True}

    # ------------------------------------------------------------------
    # bu-ep4ks.6: overdue bills -> owner condition ledger
    # ------------------------------------------------------------------
    # Distinct from "upcoming bills" above (due within 3 days, still delivered
    # via the cooldown-gated insight candidate): this is "due_date already
    # passed and still unpaid", the concrete "overdue bill" example the
    # owner-condition ledger exists for -- a standing concern with no prior
    # durable state, since the old edge-candidate system only ever fired
    # while a bill was upcoming, never tracked it once it went overdue.
    # fingerprint identifies the BILL itself (stable across days overdue), so
    # confirming evidence escalates the same episode rather than reopening a
    # new one each day; the query is a full authoritative sweep of every
    # still-pending overdue bill, so a bill leaving this set (paid,
    # cancelled) resolves its condition on the very next run.
    async with db_pool.acquire() as conn:
        overdue_rows = await conn.fetch(
            """
            SELECT id, payee, amount, currency, due_date
            FROM finance.bills
            WHERE status = 'pending'
              AND due_date < $1
            ORDER BY due_date ASC
            """,
            today,
        )

    overdue_observations = [
        OwnerObservation(
            fingerprint=owner_condition_fingerprint(
                _OWNER_CONDITION_BILL_OVERDUE_SOURCE, 1, {"bill_id": str(row["id"])}
            ),
            summary=(
                f"Bill overdue: {row['payee']} — {row['currency']} "
                f"{Decimal(str(row['amount'])):.2f} was due {row['due_date'].isoformat()}"
            ),
            metadata={
                "bill_id": str(row["id"]),
                "payee": row["payee"],
                "amount": str(row["amount"]),
                "currency": row["currency"],
                "due_date": row["due_date"].isoformat(),
            },
        )
        for row in overdue_rows
    ]
    await _reconcile_owner_conditions(
        db_pool,
        source=_OWNER_CONDITION_BILL_OVERDUE_SOURCE,
        observations=overdue_observations,
    )

    # ------------------------------------------------------------------
    # 3. Budget thresholds (all periods: daily/weekly/monthly/quarterly/yearly)
    # ------------------------------------------------------------------
    # bu-hovqz: drive this section off budget_status(), which aligns each
    # budget's spending window to its OWN calendar period and returns
    # per-budget spent/status/period_start/period_end. This replaces the
    # previous monthly-only SQL, which silently excluded weekly/quarterly/yearly
    # budgets even though the owner can configure them. budget_status already
    # applies each budget's configured warn/alert thresholds (bu-rvz2o) and the
    # transactions.deleted_at guard, so no threshold logic is duplicated here.
    #
    # bu-5rjeup: a raising budget_status() skips this section and its ledger
    # source only (never resolving an active condition) instead of aborting the
    # rest of the scan. It has no degraded return shape, so any returned result,
    # including the empty one when no budget is active, is a complete snapshot.
    budget_items: list[dict[str, Any]] | None
    try:
        async with _finance_scoped_connection(db_pool) as conn:
            budget_result = await budget_status(conn, now=now)
        budget_items = list(budget_result.get("items", []))
    except Exception:
        logger.warning(
            "Finance insight scan: budget_status failed; skipping budget thresholds",
            exc_info=True,
        )
        budget_items = None

    for item in budget_items or []:
        status = item["status"]
        if status == "on_track":
            continue  # below warn_threshold — no candidate

        priority = _BUDGET_PRIORITY_EXCEEDED if status == "exceeded" else _BUDGET_PRIORITY_WARNING

        category = item["category"]
        period = item["period"]
        spent = Decimal(item["spent"])
        budget_amount = Decimal(item["budget_amount"])
        utilisation_pct = item["utilization_pct"]  # float percentage (0-100+)
        period_start = date.fromisoformat(item["period_start"])
        period_end = date.fromisoformat(item["period_end"])

        pct_label = f"{utilisation_pct:.0f}%"
        message = (
            f"Budget alert: '{category}' spending is at {pct_label} of the {period} budget "
            f"(${spent:.2f} of ${budget_amount:.2f})"
        )
        # Period-correct dedup identity: the time-scope token resets exactly at
        # each period's boundary, so the alert dedupes within its window and
        # re-fires in the next one. The severity (status) is folded into the
        # fourth segment so a warning and a later escalation-to-exceeded within
        # the SAME window carry distinct keys — otherwise the warning's cooldown
        # would silence the exceeded alert until the next window (bu-qvs1o).
        # ``status`` is one of "warning" | "exceeded" ("on_track" already
        # continued above), and "{scope}-{status}" stays one colon-free segment
        # so the broker's 4-segment dedup-key regex still matches.
        scope_token = _budget_period_scope_token(period, period_start)
        dedup_key = f"finance:budget-threshold:{category}:{scope_token}-{status}"

        # bu-317s5 slice 3: publish the same crossing as a TTL'd
        # finance.budget_pressure domain event -- a derived cross-butler
        # advisory (distinct from the owner-facing candidate below), valid
        # until this budget period ends. Reuses the exact same dedup_key as
        # the owner notification above so the event publishes at most once
        # per (category, window, severity) crossing, not on every daily scan
        # while the condition holds.
        await _publish_budget_pressure_event(
            db_pool,
            category=category,
            period=period,
            status=status,
            spent=spent,
            budget_amount=budget_amount,
            currency=item["currency"],
            utilisation_pct=utilisation_pct,
            period_start=period_start,
            period_end=period_end,
            dedup_key=dedup_key,
            zone=zone,
        )

        # Cooldown spans the remainder of the current period window, so each
        # (budget, window, severity) crossing fires at most once per window;
        # the next window's fresh dedup key re-fires regardless of this cooldown.
        # With severity in the key, warning fires once AND exceeded fires once
        # per window. (This scales the old monthly-only, priority-default
        # cooldown to each period's cadence.)
        cooldown_days = max(1, (period_end - today).days + 1)

        keep_going = await _submit(
            priority=priority,
            category="budget-threshold",
            dedup_key=dedup_key,
            message=message,
            expires_at=_end_of_period_dt(period_end, zone),
            cooldown_days=cooldown_days,
            metadata={
                "category": category,
                "period": period,
                "spent": str(spent),
                "budget": str(budget_amount),
                "utilisation_pct": str(utilisation_pct),
            },
        )
        if not keep_going:
            logger.info("Finance insight scan: verbosity=off early exit (budget thresholds)")
            return {**counts, "early_exit": True}

    # Reconciled after the candidate loop: an early exit in sections 1-3 skips
    # it for that run, which only delays (never falsely resolves) -- accepted
    # latency (REQ-owner-condition-ledger-010; design D8 in git history).
    if budget_items is not None:
        await _reconcile_owner_conditions(
            db_pool,
            source=_OWNER_CONDITION_BUDGET_THRESHOLD_SOURCE,
            observations=_budget_threshold_observations(budget_items),
        )

    # ------------------------------------------------------------------
    # 4. Subscription renewals (annual only, 14-day window)
    # ------------------------------------------------------------------
    renewal_window_end = today + timedelta(days=14)

    async with db_pool.acquire() as conn:
        sub_rows = await conn.fetch(
            """
            SELECT s.id, s.service, s.amount, s.currency, s.next_renewal,
                   s.field_claims, s.date_epoch, s.renewal_source, s.price_source,
                   selected.warning_date,
                   status, cancellation_url, cancellation_url_source, status_source,
                   notice_period_days, cancel_by, metadata
            FROM finance.subscriptions s
            CROSS JOIN LATERAL (
                SELECT min(day) AS warning_date FROM (
                    SELECT s.next_renewal AS day
                    UNION ALL
                    SELECT (claim->>'value')::date FROM jsonb_array_elements(s.field_claims) claim
                    WHERE claim->>'field' = 'renewal' AND claim->>'resolved' = 'false'
                ) dates WHERE day >= $1 AND day <= $2
            ) selected
            -- An owner-set cancelled/paused status silences the warning; one reported by
            -- an extracted write must not (bu-svqpzo.10), so it warns and asks to confirm.
            WHERE (status = 'active'
                   OR (status IN ('cancelled', 'paused') AND status_source = 'extracted'))
              AND frequency = 'yearly'
              AND selected.warning_date IS NOT NULL
            ORDER BY selected.warning_date ASC
            """,
            today,
            renewal_window_end,
        )

    # bu-8cdl1.10 slice 3: best-effort obligation-ledger lookup so this
    # renewal insight can carry the derived warn_by/unknown_door/price-change
    # flags (slice 2) rather than just the amount. Read separately (instead of
    # joining into the query above) so an unmigrated pool missing
    # finance.obligation_ledger degrades this renewal insight down to the
    # column-derived door status below instead of breaking submission
    # entirely -- mirrors _register_obligations' degraded-honesty contract.
    ledger_by_key: dict[tuple[str, date], asyncpg.Record] = {}
    try:
        async with _finance_scoped_connection(db_pool) as conn:
            ledger_rows = await conn.fetch(
                "SELECT subscription_id, period, warn_by, unknown_door,"
                " price_change_amount, price_change_direction FROM obligation_ledger"
            )
        ledger_by_key = {(str(r["subscription_id"]), r["period"]): r for r in ledger_rows}
    except Exception:
        logger.warning(
            "Finance insight scan: obligation ledger read failed; "
            "renewal insights will fall back to column-derived door status",
            exc_info=True,
        )

    # bu-jv1moa.40 (dark): with the flag on, a link shows only from an owner-confirmed cancel
    # door. Flag off, none of this runs and the column logic below is unchanged.
    confirmed_doors = (
        await _confirmed_cancel_doors(db_pool) if vendor_doors.VENDOR_DOORS_LIVE else {}
    )

    for row in sub_rows:
        renewal_date = row["warning_date"]
        days_until = (renewal_date - today).days
        sub_id = str(row["id"])
        service = row["service"]
        amount = Decimal(str(row["amount"]))
        currency = row["currency"]
        cancellation_url = row["cancellation_url"]
        notice_period_days = row["notice_period_days"]
        cancel_by = row["cancel_by"]
        # A door written by anything but an owner-attested session is never a live link.
        door_verified = cancellation_url is not None and row["cancellation_url_source"] == "owner"
        door = None
        if vendor_doors.VENDOR_DOORS_LIVE:
            door = _door_for_link(confirmed_doors, cancellation_url)
            door_verified = door is not None
        door_domain = None
        if not door_verified:
            domain = registrable_domain(cancellation_url)
            # Defanged: a bare domain would still be auto-linked by chat clients.
            door_domain = defanged_domain(domain) if domain else None
        # Email origin is only known from the last writer's attested signal source.
        from_email = (
            getattr(signal_source_from_metadata(row["metadata"]), "producer", None)
            == "connector:gmail"
        )
        reporter = "An email" if from_email else "An unverified source"

        ledger_row = ledger_by_key.get((sub_id, renewal_date))
        if ledger_row is not None:
            unknown_door = ledger_row["unknown_door"]
            warn_by = ledger_row["warn_by"]
            price_change_amount = ledger_row["price_change_amount"]
            price_change_direction = ledger_row["price_change_direction"]
        else:
            # Ledger row unavailable (unmigrated pool) -- derive the door
            # status directly from the columns slice 1 added to
            # subscriptions rather than silently omitting it.
            unknown_door = (
                cancellation_url is None or notice_period_days is None or cancel_by is None
            )
            warn_by = None
            price_change_amount = None
            price_change_direction = None

        days_remaining_to_act = (cancel_by - today).days if cancel_by else None

        priority = (
            _SUBSCRIPTION_PRIORITY_CRITICAL if days_until <= 3 else _SUBSCRIPTION_PRIORITY_SOON
        )
        urgency_label = (
            "today"
            if days_until == 0
            else ("tomorrow" if days_until == 1 else f"in {days_until} days")
        )
        from butlers.tools.finance.subscriptions import field_claims

        pending = [claim for claim in field_claims(row) if not claim.get("resolved", False)]
        renewal_clause = (
            f"Annual subscription renewing {urgency_label}: {service} — "
            f"{currency} {amount:.2f} on {renewal_date.isoformat()}"
        )
        if row["renewal_source"] != "owner" or renewal_date != row["next_renewal"] or pending:
            renewal_clause += ". Unverified renewal report; confirm the date and price with Butlers"
        price_claims = [claim["value"] for claim in pending if claim["field"] == "price"]
        if price_claims:
            renewal_clause += ". Unverified reported prices: " + "; ".join(
                f"{pair['currency']} {pair['amount']}" for pair in price_claims
            )
        if unknown_door:
            # bu-8cdl1.10: a missing cancellation door is exactly as unusable
            # to the owner as a missing date -- surface an explicit enrichment
            # prompt rather than silently omitting the door status.
            message = (
                f"{renewal_clause}. No cancellation door on file -- add its "
                f"cancellation URL, notice period, and cancel-by date so a "
                f"warning can reach you in time to act."
            )
        else:
            if door is not None:
                # A confirmed door is opened through the typed reference in metadata, never a URL.
                door_text = f"{defanged_domain(door['host'])} (owner-confirmed door)"
            elif door_verified:
                door_text = cancellation_url
            elif door_domain is None:
                door_text = "an unrecognised link (not verified)"
            elif from_email:
                door_text = f"{door_domain} (link from an email, not verified)"
            else:
                door_text = f"{door_domain} (link from an unverified source, not verified)"
            message = (
                f"{renewal_clause}. Cancel by {cancel_by.isoformat()} "
                f"({days_remaining_to_act} day{'s' if days_remaining_to_act != 1 else ''} left) "
                f"at {door_text} to avoid this charge."
            )
        if row["status"] != "active":
            message += (
                f" {reporter} reported this as {row['status']}; "
                f"confirm the subscription status with Butlers."
            )
        if price_change_amount is not None:
            message += (
                f" Unverified reported price {price_change_direction or 'change'} to "
                f"{currency} {price_change_amount} at this renewal; confirm the complete price."
            )
        dedup_key = f"finance:subscription-renewal:{sub_id}:{renewal_date.isoformat()}"
        expires_at = _owner_midnight(renewal_date + timedelta(days=1), zone)

        keep_going = await _submit(
            priority=priority,
            category="subscription-renewal",
            premise=probe_premise(
                "finance",
                "subscription_warning_still_relevant",
                {
                    "subject": sub_id,
                    "selected_date": renewal_date.isoformat(),
                    "epoch": row["date_epoch"],
                },
            ),
            dedup_key=dedup_key,
            message=message,
            expires_at=expires_at,
            metadata={
                "subscription_id": sub_id,
                "service": service,
                "amount": str(amount),
                "currency": currency,
                # As with bills, preserve the source renewal date rather than
                # treating a finance-local ID as a cross-domain entity identity.
                "event_date": renewal_date.isoformat(),
                "date_epoch": row["date_epoch"],
                "unverified_claims": bool(pending),
                # bu-8cdl1.10 slice 3: cancellation-door fields so this
                # insight carries the door + days-remaining-to-act, not just
                # the amount.
                # An unverified door carries no URL, only its display domain.
                "cancellation_url": (
                    cancellation_url
                    if door_verified and not vendor_doors.VENDOR_DOORS_LIVE
                    else None
                ),
                "cancellation_domain": door_domain,
                "door_verified": door_verified,
                "reported_status": row["status"] if row["status"] != "active" else None,
                "notice_period_days": notice_period_days,
                "cancel_by": cancel_by.isoformat() if cancel_by else None,
                "warn_by": warn_by.isoformat() if warn_by else None,
                "unknown_door": unknown_door,
                "days_remaining_to_act": days_remaining_to_act,
                "price_change_amount": (
                    str(price_change_amount) if price_change_amount is not None else None
                ),
                "price_change_direction": price_change_direction,
                **(
                    {
                        "door_reference": (
                            {"door_id": str(door["id"]), "version": door["version"]}
                            if door is not None
                            else None
                        )
                    }
                    if vendor_doors.VENDOR_DOORS_LIVE
                    else {}
                ),
            },
        )
        if not keep_going:
            logger.info("Finance insight scan: verbosity=off early exit (subscription renewals)")
            return {**counts, "early_exit": True}

    # ------------------------------------------------------------------
    # 5. Subscription price changes (bu-rvz2o: absorbs subscription-renewal-alerts'
    #    detect_price_changes() call — the one piece of that weekly digest not
    #    already covered by the renewal check above).
    # ------------------------------------------------------------------
    async with _finance_scoped_connection(db_pool) as conn:
        price_change_result = await detect_price_changes(conn, days_back=60)

    for change in price_change_result.get("changes", []):
        service = change["service"]
        change_pct = change.get("change_pct")
        direction = change.get("direction", "increase")
        currency = change.get("currency", "USD")
        tracked_amount = change.get("tracked_amount")
        recent_charge = change.get("recent_charge")

        if change_pct is None:
            priority = _PRICE_CHANGE_PRIORITY_LOW
            pct_label = "a new charge amount"
        else:
            abs_pct = Decimal(str(abs(change_pct)))
            if abs_pct >= _PRICE_CHANGE_THRESHOLD_HIGH:
                priority = _PRICE_CHANGE_PRIORITY_HIGH
            elif abs_pct >= _PRICE_CHANGE_THRESHOLD_MID:
                priority = _PRICE_CHANGE_PRIORITY_MID
            else:
                priority = _PRICE_CHANGE_PRIORITY_LOW
            pct_label = f"{abs_pct:.0f}% {direction}"

        message = (
            f"Subscription price change detected: {service} — {pct_label} "
            f"(was {currency} {tracked_amount}, now {currency} {recent_charge})"
        )
        service_slug = re.sub(r"[^a-z0-9]+", "-", service.lower()).strip("-") or "unknown"
        dedup_key = f"finance:subscription-price-change:{service_slug}:{year_month}"

        keep_going = await _submit(
            priority=priority,
            category="subscription-price-change",
            dedup_key=dedup_key,
            message=message,
            expires_at=month_end_dt,
            cooldown_days=30,
            metadata={
                "service": service,
                "tracked_amount": tracked_amount,
                "recent_charge": recent_charge,
                "change_pct": change_pct,
                "currency": currency,
            },
        )
        if not keep_going:
            logger.info("Finance insight scan: verbosity=off early exit (price changes)")
            return {**counts, "early_exit": True}

    logger.info(
        "Finance insight scan complete: submitted=%d accepted=%d filtered=%d errors=%d",
        counts["submitted"],
        counts["accepted"],
        counts["filtered"],
        counts["errors"],
    )
    return {**counts, "early_exit": False}


# ---------------------------------------------------------------------------
# run_bill_reconciliation_sweep (bu-rvz2o: absorbs upcoming-bills-check)
# ---------------------------------------------------------------------------


# bu-swkpoo.6: grace before a past-due pending bill is aged out by the weekly sweep.
_STALE_BILL_GRACE_DAYS = 7
_STALE_PLACEHOLDER_CLOSED_REASON = "stale_zero_placeholder"


async def _age_out_stale_bills(conn: Any, today: date) -> dict[str, int]:
    """Close stale $0 placeholders and mark stale real bills overdue (idempotent).

    Runs after ``reconcile_bills`` so a payment that settles a bill wins first.
    ``bills.status`` has no ``closed`` value (CHECK pending|paid|overdue), so a
    past-due ``$0`` placeholder is closed as ``paid`` with ``paid_at`` left NULL
    and ``metadata.closed_reason`` set: nothing was owed, so nothing was paid, and
    the NULL ``paid_at`` plus reason keeps that distinguishable from a real
    settlement. A non-autopay, non-predicted bill with ``amount > 0`` becomes
    ``overdue``. Autopay bills stay ``pending`` (reconciliation settles them) and
    a ``$0`` bill is never ``overdue`` (CHECK).
    """
    cutoff = today - timedelta(days=_STALE_BILL_GRACE_DAYS)
    closed = await conn.fetch(
        """
        UPDATE bills
           SET status = 'paid',
               metadata = metadata || jsonb_build_object(
                   'closed_reason', $2::text, 'closed_on', $3::text),
               updated_at = now()
         WHERE status = 'pending' AND amount = 0 AND due_date < $1
        RETURNING id
        """,
        cutoff,
        _STALE_PLACEHOLDER_CLOSED_REASON,
        today.isoformat(),
    )
    overdue = await conn.fetch(
        """
        UPDATE bills
           SET status = 'overdue', updated_at = now()
         WHERE status = 'pending' AND amount > 0 AND NOT autopay AND NOT predicted
           AND due_date < $1
        RETURNING id
        """,
        cutoff,
    )
    return {"placeholders_closed": len(closed), "marked_overdue": len(overdue)}


_RECURRING_MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12}
_RECURRING_FREQUENCIES = ("weekly", "monthly", "quarterly", "yearly")
# Upper bound of one period, used to decide "same period" for the equivalent-payee guard.
_PERIOD_SPAN_DAYS = {"weekly": 7, "monthly": 31, "quarterly": 92, "yearly": 366}


def _advance_due_date(base: date, anchor_day: int, frequency: str, periods: int) -> date:
    """Return ``base`` advanced by ``periods`` of ``frequency``, clamped to month end.

    ``anchor_day`` is the intended day-of-month (kept across clamped periods so a
    31st bill returns to the 31st after a short month). Weekly ignores it.
    """
    if frequency == "weekly":
        return base + timedelta(days=7 * periods)
    months = base.year * 12 + (base.month - 1) + _RECURRING_MONTHS[frequency] * periods
    year, month = divmod(months, 12)
    month += 1
    return date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))


async def _roll_recurring_bills(conn: Any, today: date) -> dict[str, int]:
    """Ensure each recurring bill series has a ``pending`` bill for its next period.

    bu-swkpoo.8. Runs after ``reconcile_bills`` and ``_age_out_stale_bills`` so
    settlement and aging win first. A series is (canonical payee, currency,
    frequency) over non-predicted weekly/monthly/quarterly/yearly bills, where the
    canonical payee (``canonical_payee_key``, bu-swkpoo.15) folds ``payee_key``
    variants such as a trailing domain or "cc" vs "credit card" into one payee. Only the series'
    latest bill is a roll source, which makes the roll idempotent: the inserted
    row becomes the latest and is not rollable until it settles or ages out.
    A source rolls when it is ``paid`` or ``overdue``, or is an autopay bill still
    ``pending`` past the stale grace (autopay never becomes ``overdue``). ``$0``
    placeholders never roll. The new due date is the first period boundary on or
    after ``today`` (an early-paid bill gets its next period; a long-stale series
    skips to the current one instead of back-filling dead rows). ``one_time`` and
    ``custom`` have no deterministic period and are untouched.
    """
    cutoff = today - timedelta(days=_STALE_BILL_GRACE_DAYS)
    rows = await conn.fetch(
        """
        SELECT id, payee, payee_key, COALESCE(payee_key, payee) AS key, amount, currency, due_date,
               frequency, status, autopay, payment_method, account_id, metadata, created_at
          FROM bills
         WHERE NOT predicted
        """
    )
    latest: dict[tuple[str, str, str], Any] = {}
    by_payee: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        ckey = canonical_payee_key(row["key"])
        by_payee.setdefault((ckey, row["currency"]), []).append(row)
        if row["frequency"] not in _RECURRING_FREQUENCIES:
            continue
        sk = (ckey, row["currency"], row["frequency"])
        best = latest.get(sk)
        if best is None or (row["due_date"], row["created_at"]) > (
            best["due_date"],
            best["created_at"],
        ):
            latest[sk] = row
    sources = [
        (sk, row)
        for sk, row in latest.items()
        if row["amount"] > 0
        and (
            row["status"] in ("paid", "overdue")
            or (row["status"] == "pending" and row["autopay"] and row["due_date"] < cutoff)
        )
    ]
    sources.sort(key=lambda item: (item[1]["due_date"], item[1]["created_at"]))
    rolled = 0
    for (ckey, currency, _), src in sources:
        meta = src["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        anchor = int((meta or {}).get("recurrence_anchor_day") or src["due_date"].day)
        periods = 1
        due = _advance_due_date(src["due_date"], anchor, src["frequency"], periods)
        while due < today:
            periods += 1
            due = _advance_due_date(src["due_date"], anchor, src["frequency"], periods)
        # An equivalent payee already has a later bill (any frequency, any status)
        # within one period of the target: never add a second obligation.
        span = timedelta(days=_PERIOD_SPAN_DAYS[src["frequency"]])
        if any(
            other["id"] != src["id"]
            and other["due_date"] > src["due_date"]
            and due - span <= other["due_date"] <= due + span
            for other in by_payee[(ckey, currency)]
        ):
            continue
        await conn.execute(
            """
            INSERT INTO bills (payee, payee_key, amount, currency, due_date, frequency,
                               status, payment_method, account_id, autopay, predicted, metadata)
            VALUES ($1, $2, $3, $4, $5, $6, 'pending', $7, $8, $9, false, $10::jsonb)
            """,
            src["payee"],
            src["payee_key"] or canonical_payee_key(src["payee"]),
            src["amount"],
            src["currency"],
            due,
            src["frequency"],
            src["payment_method"],
            src["account_id"],
            src["autopay"],
            # A dict, not json.dumps(): the pool's jsonb codec encodes it, and a
            # pre-dumped str would be stored as a JSON string scalar.
            {"rolled_from": str(src["id"]), "recurrence_anchor_day": anchor},
        )
        rolled += 1
    return {"rolled": rolled}


async def run_bill_reconciliation_sweep(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Run the weekly bill-reconciliation sweep and surface results as insights.

    Replaces the old ``upcoming-bills-check`` prompt-mode cron task. The
    reconciliation itself (``reconcile_bills``) is a deterministic, mutating
    action — it stays a first-class job step, not gated by insight verbosity.
    Its *results* (auto-settled bills, ambiguous matches needing confirmation,
    and untracked recurring patterns from ``predict_bills``) are surfaced as
    insight candidates instead of an LLM-composed digest, so they flow through
    the same budget/dedup/quiet-hours machinery as everything else.

    The routine "bill due soon" digest that used to live in this same prompt
    is intentionally NOT reproduced here — ``run_insight_scan`` already emits
    a ``bill-due`` candidate per overdue/upcoming bill on its own (now-daily)
    cadence, so repeating it here would just double-notify.

    Returns
    -------
    dict
        ``{auto_settled_count, confirm_candidates_count, predicted_count,
        submitted, accepted, filtered, errors}``
    """
    logger.info("Running finance bill reconciliation sweep job")

    today = datetime.now(UTC).date()
    counts: dict[str, int] = {"submitted": 0, "accepted": 0, "filtered": 0, "errors": 0}

    async def _submit(**kwargs: Any) -> bool:
        counts["submitted"] += 1
        status = await _propose(db_pool, **kwargs)
        if status == "filtered":
            counts["filtered"] += 1
            return False
        elif status == "error":
            counts["errors"] += 1
        else:
            counts["accepted"] += 1
        return True

    async with _finance_scoped_connection(db_pool) as conn:
        reconcile_result = await reconcile_bills(conn, lookback_days=90)
    auto_settled = reconcile_result.get("auto_settled", [])
    confirm_candidates = reconcile_result.get("candidates", [])

    # bu-swkpoo.6: age out past-due pending bills only after reconciliation ran.
    async with _finance_scoped_connection(db_pool) as conn:
        aged = await _age_out_stale_bills(conn, today)
    logger.info("Finance bill sweep aged out stale bills: %s", aged)

    # bu-swkpoo.8: roll settled/passed recurring bills to their next period.
    async with _finance_scoped_connection(db_pool) as conn:
        rolled = await _roll_recurring_bills(conn, today)
    logger.info("Finance bill sweep rolled recurring bills: %s", rolled)

    async with _finance_scoped_connection(db_pool) as conn:
        predict_result = await predict_bills(conn, days_ahead=30)
    untracked_predictions = [
        p for p in predict_result.get("predictions", []) if not p.get("is_tracked", False)
    ]

    if auto_settled:
        payees = ", ".join(sorted({item["payee"] for item in auto_settled}))
        message = f"Auto-settled {len(auto_settled)} bill(s) from matched transactions: {payees}"
        keep_going = await _submit(
            priority=_BILL_RECONCILED_PRIORITY,
            category="bill-reconciled",
            dedup_key=f"finance:bill-reconciled:{today.isoformat()}",
            message=message,
            expires_at=datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=3),
            cooldown_days=1,
            metadata={"count": len(auto_settled), "bill_ids": [i["bill_id"] for i in auto_settled]},
        )
        if not keep_going:
            return {
                "auto_settled_count": len(auto_settled),
                "confirm_candidates_count": len(confirm_candidates),
                "predicted_count": len(untracked_predictions),
                **counts,
            }

    if confirm_candidates:
        payees = ", ".join(sorted({item["payee"] for item in confirm_candidates}))
        message = (
            f"{len(confirm_candidates)} bill(s) have ambiguous transaction matches "
            f"needing confirmation: {payees}"
        )
        keep_going = await _submit(
            priority=_BILL_RECONCILE_CANDIDATE_PRIORITY,
            category="bill-reconcile-candidate",
            dedup_key=f"finance:bill-reconcile-candidate:{today.isoformat()}",
            message=message,
            expires_at=datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=7),
            cooldown_days=1,
            metadata={
                "count": len(confirm_candidates),
                "bill_ids": [i["bill_id"] for i in confirm_candidates],
            },
        )
        if not keep_going:
            return {
                "auto_settled_count": len(auto_settled),
                "confirm_candidates_count": len(confirm_candidates),
                "predicted_count": len(untracked_predictions),
                **counts,
            }

    if untracked_predictions:
        payees = ", ".join(sorted({item["payee"] for item in untracked_predictions}))
        message = (
            f"{len(untracked_predictions)} untracked recurring payment pattern(s) detected: "
            f"{payees}"
        )
        await _submit(
            priority=_BILL_PREDICTED_PRIORITY,
            category="bill-predicted",
            dedup_key=f"finance:bill-predicted:{today.isoformat()}",
            message=message,
            expires_at=datetime(today.year, today.month, today.day, tzinfo=UTC)
            + timedelta(days=30),
            cooldown_days=7,
            metadata={"count": len(untracked_predictions)},
        )

    logger.info(
        "Finance bill reconciliation sweep complete: auto_settled=%d candidates=%d "
        "predicted=%d submitted=%d accepted=%d",
        len(auto_settled),
        len(confirm_candidates),
        len(untracked_predictions),
        counts["submitted"],
        counts["accepted"],
    )
    return {
        "auto_settled_count": len(auto_settled),
        "confirm_candidates_count": len(confirm_candidates),
        "predicted_count": len(untracked_predictions),
        **counts,
    }


# ---------------------------------------------------------------------------
# run_anomaly_insight_scan (bu-rvz2o: absorbs anomaly-digest)
# ---------------------------------------------------------------------------


async def run_anomaly_insight_scan(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Run the daily per-transaction anomaly scan and propose insight candidates.

    Replaces the old ``anomaly-digest`` prompt-mode cron task. This is a
    genuinely different signal than ``run_insight_scan``'s category-level
    ``spending-anomaly`` (a monthly-average comparison): ``anomaly_scan()``
    flags individual transactions (amount outliers, first-time merchants,
    category velocity spikes) and must keep its daily cadence to stay useful.

    Each anomaly becomes its own dedupeable, priority-scored insight candidate
    (severity high/medium/low -> priority 75/55/35) instead of an always-fire
    LLM-composed digest. A run is capped at
    ``_MAX_ANOMALY_CANDIDATES_PER_RUN`` candidates (most severe first) so a
    pathological day cannot flood the owner or the insight budget; anything
    beyond the cap is reported in ``truncated`` rather than silently dropped.

    Returns
    -------
    dict
        ``{anomalies_found, submitted, accepted, filtered, errors, truncated,
        status}``
    """
    logger.info("Running finance anomaly insight scan job")

    async with _finance_scoped_connection(db_pool) as conn:
        # Producer of the week-bucket category bands the scan judges against; a rerun with
        # unchanged inputs is a no-op. Also retires the spending_baseline facts once.
        zone = await resolve_budget_zone(conn)
        try:
            await refresh_category_baselines(
                conn,  # pyright: ignore[reportArgumentType]
                now=datetime.now(UTC),
                zone=zone,
            )
        except asyncpg.PostgresError as exc:
            # The merchant checks do not depend on the bands, so they still run.
            logger.warning("Finance category baselines not refreshed (%s)", type(exc).__name__)
        await retire_spending_baseline_facts(conn)  # pyright: ignore[reportArgumentType]
        result = await anomaly_scan(conn, days_back=1, sensitivity="medium")
    status = result.get("status", "ok")

    if status == "insufficient_data":
        logger.info("Finance anomaly insight scan: insufficient baseline data, skipping")
        return {
            "anomalies_found": 0,
            "submitted": 0,
            "accepted": 0,
            "filtered": 0,
            "errors": 0,
            "truncated": 0,
            "status": status,
        }

    today = datetime.now(UTC).date()
    anomalies = result.get("anomalies", [])

    severity_order = {"high": 0, "medium": 1, "low": 2}
    sorted_anomalies = sorted(
        anomalies, key=lambda a: severity_order.get(a.get("severity", "low"), 3)
    )
    truncated = max(0, len(sorted_anomalies) - _MAX_ANOMALY_CANDIDATES_PER_RUN)
    selected = sorted_anomalies[:_MAX_ANOMALY_CANDIDATES_PER_RUN]

    counts: dict[str, int] = {"submitted": 0, "accepted": 0, "filtered": 0, "errors": 0}

    for anomaly in selected:
        severity = anomaly.get("severity", "low")
        priority = _ANOMALY_SEVERITY_PRIORITY.get(severity, 35)
        txn_id = anomaly.get("transaction_id")
        category = anomaly.get("category")
        currency = anomaly.get("currency")
        category_identity = (
            f"category-{category}-{currency}" if currency else f"category-{category}"
        )
        identity = txn_id or (category_identity if category else anomaly.get("type", "n-a"))
        dedup_key = f"finance:anomaly:{identity}:{today.isoformat()}"

        merchant = anomaly.get("merchant")
        explanation = anomaly.get("explanation", "")
        subject = merchant or category or anomaly.get("type", "transaction")
        message = f"Spending anomaly ({severity}): {subject} — {explanation}"

        counts["submitted"] += 1
        status_result = await _propose(
            db_pool,
            priority=priority,
            category="spending-anomaly-transaction",
            dedup_key=dedup_key,
            message=message,
            expires_at=datetime(today.year, today.month, today.day, tzinfo=UTC) + timedelta(days=2),
            cooldown_days=1,
            metadata={
                "anomaly_type": anomaly.get("type"),
                "severity": severity,
                **(
                    {"baseline_evidence": anomaly["baseline_evidence"]}
                    if anomaly.get("baseline_evidence")
                    else {}
                ),
            },
        )
        if status_result == "filtered":
            counts["filtered"] += 1
            logger.info("Finance anomaly insight scan: verbosity=off early exit")
            break
        elif status_result == "error":
            counts["errors"] += 1
        else:
            counts["accepted"] += 1

    logger.info(
        "Finance anomaly insight scan complete: found=%d submitted=%d accepted=%d truncated=%d",
        len(anomalies),
        counts["submitted"],
        counts["accepted"],
        truncated,
    )
    return {
        "anomalies_found": len(anomalies),
        "truncated": truncated,
        "status": status,
        **counts,
    }


# ---------------------------------------------------------------------------
# run_monthly_finance_digest (bu-rvz2o: absorbs monthly-spending-summary +
# subscription-audit-monthly — their "subscription audit" bullets were
# literally duplicated across both prompts, so they are merged into one
# deterministic monthly candidate rather than two competing LLM prompts.)
# ---------------------------------------------------------------------------


async def _month_over_month_trend(
    db_pool: asyncpg.Pool,
    *,
    last_month_start: date,
    last_month_end: date,
) -> dict[str, Any] | None:
    """Compute the month-over-month "notable changes" trend for the digest.

    Compares the digest's covered month (``[last_month_start, last_month_end)``)
    against the calendar month immediately before it, per category. This is the
    deterministic equivalent of the old ``monthly-spending-summary`` task's
    ``spending_trends(comparison="month_over_month", months=2)`` call plus its
    per-category delta pass (bu-7hogl).

    Returns
    -------
    dict | None
        ``{prior_period, direction, total_change_pct, notable, notable_total}``
        where ``notable`` is a capped list of human-readable category-swing
        strings, or ``None`` when there is insufficient prior-month data to
        compute a meaningful comparison (the digest then simply omits the bullet
        rather than blocking).
    """
    prior_month_end = last_month_start
    prior_month_start = (last_month_start - timedelta(days=1)).replace(day=1)

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                currency,
                COALESCE(metadata->>'inferred_category', category) AS category,
                COALESCE(
                    SUM(ABS(amount)) FILTER (WHERE posted_at >= $1 AND posted_at < $2),
                    0
                ) AS prior_total,
                COALESCE(
                    SUM(ABS(amount)) FILTER (WHERE posted_at >= $2 AND posted_at < $3),
                    0
                ) AS last_total
            FROM finance.transactions
            WHERE direction = 'debit'
              AND deleted_at IS NULL
              AND COALESCE(metadata->>'inferred_category', category)
                  NOT IN ('transfer', 'uncategorized')
              AND posted_at >= $1
              AND posted_at < $3
            GROUP BY currency, COALESCE(metadata->>'inferred_category', category)
            """,
            prior_month_start,
            prior_month_end,
            last_month_end,
        )

    if len({str(row["currency"]) for row in rows}) > 1:
        return None

    prior_grand = Decimal("0.00")
    last_grand = Decimal("0.00")
    # (sort_key, label) so we can surface the biggest swings first.
    scored: list[tuple[Decimal, str]] = []
    for row in rows:
        category = row["category"] or "uncategorized"
        prior_total = Decimal(str(row["prior_total"]))
        last_total = Decimal(str(row["last_total"]))
        prior_grand += prior_total
        last_grand += last_total

        if prior_total > 0 and last_total > 0:
            change_pct = (last_total - prior_total) / prior_total * 100
            if abs(change_pct) > _MONTHLY_TREND_SWING_PCT:
                sign = "+" if change_pct >= 0 else ""
                scored.append(
                    (abs(last_total - prior_total), f"{category} {sign}{change_pct:.0f}%")
                )
        elif prior_total == 0 and last_total > 0:
            scored.append((last_total, f"{category} (new)"))
        elif prior_total > 0 and last_total == 0:
            scored.append((prior_total, f"{category} (no spend)"))

    # Insufficient prior-month data -> no meaningful month-over-month comparison.
    if prior_grand <= 0:
        return None

    total_change_pct = (last_grand - prior_grand) / prior_grand * 100
    if total_change_pct > 0:
        direction = "up"
    elif total_change_pct < 0:
        direction = "down"
    else:
        direction = "flat"

    scored.sort(key=lambda item: item[0], reverse=True)
    notable = [label for _, label in scored[:_MONTHLY_TREND_MAX_NOTABLE]]

    return {
        "prior_period": prior_month_start.strftime("%Y-%m"),
        "direction": direction,
        "total_change_pct": total_change_pct,
        "notable": notable,
        "notable_total": len(scored),
    }


async def run_monthly_finance_digest(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Compose and propose one consolidated monthly finance digest insight.

    Combines the prior calendar month's spending summary (total spend, top 3
    categories) with the current budget status and subscription audit — the
    two pieces of content that ``monthly-spending-summary`` and
    ``subscription-audit-monthly`` both independently generated every month.

    This is proposed as a single, medium-priority, month-scoped insight
    candidate rather than delivered unconditionally: per repo doctrine,
    insights flow through candidates -> broker -> delivery under the owner's
    own verbosity preference, even for periodic "always fire" reports.

    Returns
    -------
    dict
        ``{status, period}`` — the ``propose_insight_candidate`` result status
        and the ``YYYY-MM`` period label this digest covers.
    """
    logger.info("Running finance monthly digest job")

    today = datetime.now(UTC).date()
    first_of_this_month = today.replace(day=1)
    last_month_end = first_of_this_month
    last_month_start = (first_of_this_month - timedelta(days=1)).replace(day=1)
    period_label = last_month_start.strftime("%Y-%m")

    async with _finance_scoped_connection(db_pool) as conn:
        spend_result = await spending_summary(
            conn,
            start_date=last_month_start,
            end_date=last_month_end - timedelta(days=1),
            group_by="category",
        )

    spend_by_currency = spend_result.get("by_currency", [])
    spend_totals = " · ".join(
        f"{bucket['currency']} {Decimal(str(bucket['total_spend'])):.2f}"
        for bucket in spend_by_currency
    )
    spend_summary_text = spend_totals or "no recorded spend"
    category_labels: list[str] = []
    for bucket in spend_by_currency:
        currency = bucket["currency"]
        category_labels.extend(
            f"{group['key']} ({currency} {Decimal(str(group['amount'])):.2f})"
            for group in bucket.get("groups", [])[:3]
        )
    top_categories = ", ".join(category_labels)

    async with _finance_scoped_connection(db_pool) as conn:
        budget_result = await budget_status(conn)
    flagged = [item for item in budget_result.get("items", []) if item.get("status") != "on_track"]
    if flagged:
        budget_summary = "; ".join(
            f"{item['category']} {item['status']} ({item['utilization_pct']:.0f}%)"
            for item in flagged
        )
    else:
        budget_summary = "all categories on track"

    async with _finance_scoped_connection(db_pool) as conn:
        audit_result = await subscription_audit(conn)
    active_count = sum(
        1 for e in audit_result.get("entries", []) if e.get("status") == "tracked_active"
    )
    untracked_count = sum(
        1 for e in audit_result.get("entries", []) if e.get("status") == "detected_untracked"
    )
    subscription_by_currency = audit_result.get("by_currency", [])
    subscription_costs = " · ".join(
        f"{bucket['currency']} {Decimal(str(bucket['total_annual_cost'])):.2f}/yr"
        for bucket in subscription_by_currency
    )
    subscription_cost_text = subscription_costs or "annual cost unavailable"

    # bu-7hogl: restore the month-over-month "notable changes" trend content.
    # Never let a trend computation failure block the digest — degrade to omitting
    # the bullet (the digest is more valuable delivered without it than not at all).
    trend: dict[str, Any] | None = None
    try:
        trend = await _month_over_month_trend(
            db_pool,
            last_month_start=last_month_start,
            last_month_end=last_month_end,
        )
    except Exception:  # noqa: BLE001 — graceful degradation, never block the digest
        logger.warning(
            "Finance monthly digest: month-over-month trend computation failed; "
            "sending digest without the trend bullet",
            exc_info=True,
        )

    if trend is not None:
        trend_segment = (
            f" Month-over-month: total spend {trend['direction']} "
            f"{abs(trend['total_change_pct']):.0f}% vs {trend['prior_period']}"
        )
        if trend["notable"]:
            notable_str = ", ".join(trend["notable"])
            overflow = trend["notable_total"] - len(trend["notable"])
            if overflow > 0:
                notable_str += f" (+{overflow} more)"
            trend_segment += f"; notable changes: {notable_str}"
        trend_segment += "."
    else:
        trend_segment = ""

    message = (
        f"Monthly finance digest for {period_label}: "
        f"total spend {spend_summary_text}"
        + (f", top categories: {top_categories}" if top_categories else "")
        + f". Budget status: {budget_summary}. "
        f"Subscriptions: {active_count} active ({subscription_cost_text})"
        + (f", {untracked_count} untracked pattern(s) detected" if untracked_count else "")
        + "."
        + trend_segment
    )

    result = await propose_insight_candidate(
        db_pool,
        origin_butler=_INSIGHT_BUTLER,
        priority=_MONTHLY_DIGEST_PRIORITY,
        category="monthly-finance-digest",
        dedup_key=f"finance:monthly-digest:{period_label}",
        message=message,
        expires_at=_end_of_month(today),
        cooldown_days=25,
        metadata={
            "period": period_label,
            "total_spend": spend_result.get("total_spend", "0"),
            "spend_by_currency": spend_by_currency,
            "spend_legacy_aggregate_degraded": spend_result.get("legacy_aggregate_degraded", False),
            "budget_flagged_count": len(flagged),
            "subscription_active_count": active_count,
            "subscription_untracked_count": untracked_count,
            "trend_available": trend is not None,
            "trend_direction": trend["direction"] if trend else None,
            "trend_notable_count": trend["notable_total"] if trend else 0,
        },
    )

    logger.info(
        "Finance monthly digest complete: period=%s status=%s", period_label, result["status"]
    )
    return {"status": result["status"], "period": period_label}


# ---------------------------------------------------------------------------
# run_custody_held_window_evidence (bu-s11n0s.1 S5e, REQ-endpoint-custody-holds-009)
# ---------------------------------------------------------------------------

_CUSTODY_CONTRIBUTOR = "finance"
_CUSTODY_INTERIM_KIND = "held_window"
_CUSTODY_FINAL_KIND = "held_window_final"
_CUSTODY_BATCH = 200

# The durable record of a committed hold is the custody engine's own evidence row on the
# episode's fleet case (core_347 writes it in the hold's transaction, with ``contributed_at``
# the hold's commit time). This job reads those rows, so it needs no bus event, no
# post-commit publisher that a crash could skip, and no session: a hold the engine committed
# is visible here whichever door (dashboard, host) issued it.
#
# Two rows per hold, both keyed by the hold id: ``held_window`` is the open window seen while
# the hold is still active, and ``held_window_final`` is appended once the hold is released or
# replaced, covering exactly [held_from, resolution time]. Closed cases are included so a quick
# hold and release still gets its final row. Ordering rotates hourly so a hold that fails for good
# cannot starve the ones behind it under the batch cap.
_CUSTODY_PENDING_HOLDS_SQL = """
SELECT e.case_id::text AS case_id, e.ref AS hold_ref, e.contributed_at AS held_from,
       e.payload->>'target_kind' AS target_kind,
       (e.payload->>'generation')::bigint AS generation,
       r.resolved_at AS resolved_at
FROM public.fleet_case_evidence e
JOIN public.fleet_cases c ON c.id = e.case_id
CROSS JOIN LATERAL (
    SELECT min(x.contributed_at) AS resolved_at FROM public.fleet_case_evidence x
    WHERE x.case_id = e.case_id AND x.contributor = 'endpoint_custody'
      AND x.kind IN ('release', 'replace')
      AND x.ref = e.ref || ':' || (e.payload->>'generation')
) r
WHERE e.contributor = 'endpoint_custody' AND e.kind = 'hold'
  AND c.correlation_key LIKE 'endpoint\\_custody:%'
  AND NOT EXISTS (
        SELECT 1 FROM public.fleet_case_evidence f
        WHERE f.case_id = e.case_id AND f.contributor = 'finance' AND f.ref = e.ref
          AND f.kind = CASE WHEN r.resolved_at IS NULL THEN 'held_window'
                            ELSE 'held_window_final' END)
ORDER BY md5(e.ref || $2::text)
LIMIT $1
"""


async def _held_window_figures(
    conn: Any, *, held_from: datetime, window_end: datetime
) -> dict[str, Any]:
    """Exact ``[held_from, window_end]`` counts and anomaly evidence; no merchant or amount."""
    has_deleted_at = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'transactions' "
        "AND column_name = 'deleted_at')"
    )
    deleted = "AND deleted_at IS NULL" if has_deleted_at else ""
    counts = await conn.fetchrow(
        f"""
        SELECT count(*) AS transactions,
               count(*) FILTER (WHERE direction = 'debit') AS debits,
               count(*) FILTER (WHERE direction = 'credit') AS credits
        FROM transactions
        WHERE posted_at >= $1 AND posted_at <= $2 {deleted}
        """,
        held_from,
        window_end,
    )
    assert counts is not None
    first_seen = await conn.fetchval(
        f"""
        SELECT count(*) FROM (
            SELECT DISTINCT w.merchant FROM transactions w
            WHERE w.posted_at >= $1 AND w.posted_at <= $2 AND w.merchant IS NOT NULL
              {deleted.replace("deleted_at", "w.deleted_at")}
              AND NOT EXISTS (
                  SELECT 1 FROM transactions p
                  WHERE p.merchant = w.merchant AND p.posted_at < $1
                    {deleted.replace("deleted_at", "p.deleted_at")})
        ) merchants
        """,
        held_from,
        window_end,
    )
    days_back = max(1, int((window_end - held_from).total_seconds() // 86400) + 1)
    scan = await anomaly_scan(conn, days_back=days_back, sensitivity="medium", now=window_end)
    if scan.get("status") == "insufficient_data":
        anomalies: dict[str, Any] | str = "unknown"
    else:
        by_type: dict[str, int] = {}
        for item in scan.get("anomalies", []):
            posted = item.get("posted_at")
            if posted is None:
                continue
            stamp = datetime.fromisoformat(posted) if isinstance(posted, str) else posted
            if held_from <= stamp <= window_end:
                by_type[str(item.get("type"))] = by_type.get(str(item.get("type")), 0) + 1
        anomalies = {"total": sum(by_type.values()), "by_type": dict(sorted(by_type.items()))}
    return {
        "transactions": counts["transactions"],
        "debits": counts["debits"],
        "credits": counts["credits"],
        "first_seen_merchants": first_seen,
        "anomalies": anomalies,
    }


async def run_custody_held_window_evidence(
    db_pool: asyncpg.Pool, *, now: datetime | None = None
) -> dict[str, Any]:
    """Contribute Finance's held-window evidence to each active custody episode's case.

    Deterministic (no LLM session), on Finance's own pool. For every hold the custody engine
    committed on an ``endpoint_custody:<episode>`` case (open or since closed) compute once the
    exact ``[held_from, window_end]`` transaction counts, first-seen merchants and anomalies and
    append one idempotent evidence row keyed by the hold id: ``held_window`` (window to this run's
    ``now``) while the hold is active, and ``held_window_final`` (window to the release/replace
    time) once it is resolved. The final row appends beside the interim one; it never rewrites it.
    Each row names the hold's own target kind and generation, so it is attributed to the same
    proven target and episode by construction, never to a globally open case. A replay finds the
    row and does nothing. Insufficient baseline data reports ``anomalies: "unknown"``. No merchant
    names or amounts are written. A failing hold is logged and skipped; the batch order rotates
    hourly so it cannot starve later holds.
    """
    from butlers.core.fleet_cases import contribute_evidence

    observed_at = now if now is not None else datetime.now(UTC)
    holds = await db_pool.fetch(
        _CUSTODY_PENDING_HOLDS_SQL, _CUSTODY_BATCH, observed_at.strftime("%Y%m%d%H")
    )
    result = {"holds": len(holds), "contributed": 0, "errors": 0}
    for hold in holds:
        window_end = min(observed_at, hold["resolved_at"] or observed_at)
        try:
            async with _finance_scoped_connection(db_pool) as conn:
                figures = await _held_window_figures(
                    conn, held_from=hold["held_from"], window_end=window_end
                )
            _row, created = await contribute_evidence(
                db_pool,
                case_id=hold["case_id"],
                contributor=_CUSTODY_CONTRIBUTOR,
                kind=_CUSTODY_FINAL_KIND if hold["resolved_at"] else _CUSTODY_INTERIM_KIND,
                ref=hold["hold_ref"],
                payload={
                    "target_kind": hold["target_kind"],
                    "generation": hold["generation"],
                    "window_start": hold["held_from"].isoformat(),
                    "window_end": window_end.isoformat(),
                    "observed_at": observed_at.isoformat(),
                    **figures,
                },
            )
        except Exception:  # one bad hold must not abort the batch
            logger.warning(
                "Finance held-window evidence failed for one custody hold", exc_info=True
            )
            result["errors"] += 1
            continue
        result["contributed"] += int(created)
    return result
