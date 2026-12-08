"""Durable PostgreSQL storage helpers for QA per-failure-class autonomy tables (bu-ejow5p.15).

Operates on ``public.qa_autonomy_classes``, ``public.qa_autonomy_suggestions``, and
``public.qa_autonomy_events`` created in ``core_399``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from butlers.core.qa.autonomy.models import AutonomyRung, FailureClassKey


def _parse_jsonb(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    return None


@dataclass(frozen=True, slots=True)
class AutonomyClassRecord:
    """Durable state for one QA failure class (``public.qa_autonomy_classes``)."""

    class_key: str
    source_type: str
    exception_type: str
    call_site_package: str
    current_rung: AutonomyRung
    max_rung: AutonomyRung
    version: int
    execution_failure_streak: int
    breaker_open: bool
    breaker_opened_at: datetime | None
    breaker_cause: str | None
    minted_rule_id: uuid.UUID | None
    minted_rule_version: int | None
    step_up_receipt: dict[str, Any] | None
    evidence_digest: str | None
    last_demoted_at: datetime | None
    last_demotion_cause: str | None
    last_revert_sha: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> AutonomyClassRecord:
        return cls(
            class_key=str(row["class_key"]),
            source_type=str(row["source_type"]),
            exception_type=str(row["exception_type"]),
            call_site_package=str(row["call_site_package"]),
            current_rung=AutonomyRung(int(row["current_rung"])),
            max_rung=AutonomyRung(int(row["max_rung"])),
            version=int(row["version"]),
            execution_failure_streak=int(row["execution_failure_streak"]),
            breaker_open=bool(row["breaker_open"]),
            breaker_opened_at=row.get("breaker_opened_at"),
            breaker_cause=row.get("breaker_cause"),
            minted_rule_id=row.get("minted_rule_id"),
            minted_rule_version=(
                int(row["minted_rule_version"])
                if row.get("minted_rule_version") is not None
                else None
            ),
            step_up_receipt=_parse_jsonb(row.get("step_up_receipt")),
            evidence_digest=row.get("evidence_digest"),
            last_demoted_at=row.get("last_demoted_at"),
            last_demotion_cause=row.get("last_demotion_cause"),
            last_revert_sha=row.get("last_revert_sha"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True, slots=True)
class AutonomySuggestionRecord:
    """Durable promotion suggestion (``public.qa_autonomy_suggestions``)."""

    id: uuid.UUID
    class_key: str
    from_rung: AutonomyRung
    to_rung: AutonomyRung
    status: str
    target_version: int
    evidence_digest: str
    step_up_nonce_hash: str | None
    decision_outcome: dict[str, Any] | None
    created_at: datetime
    resolved_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> AutonomySuggestionRecord:
        return cls(
            id=row["id"],
            class_key=str(row["class_key"]),
            from_rung=AutonomyRung(int(row["from_rung"])),
            to_rung=AutonomyRung(int(row["to_rung"])),
            status=str(row["status"]),
            target_version=int(row["target_version"]),
            evidence_digest=str(row["evidence_digest"]),
            step_up_nonce_hash=row.get("step_up_nonce_hash"),
            decision_outcome=_parse_jsonb(row.get("decision_outcome")),
            created_at=row["created_at"],
            resolved_at=row.get("resolved_at"),
        )


@dataclass(frozen=True, slots=True)
class AutonomyEventRecord:
    """Immutable trust-ladder event row (``public.qa_autonomy_events``)."""

    id: uuid.UUID
    class_key: str
    event_type: str
    idempotency_key: str
    attempt_id: uuid.UUID | None
    pr_number: int | None
    squash_sha: str | None
    deployment_id: uuid.UUID | None
    revert_sha: str | None
    blast_radius: str | None
    metadata: dict[str, Any]
    occurred_at: datetime
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> AutonomyEventRecord:
        return cls(
            id=row["id"],
            class_key=str(row["class_key"]),
            event_type=str(row["event_type"]),
            idempotency_key=str(row["idempotency_key"]),
            attempt_id=row.get("attempt_id"),
            pr_number=int(row["pr_number"]) if row.get("pr_number") is not None else None,
            squash_sha=row.get("squash_sha"),
            deployment_id=row.get("deployment_id"),
            revert_sha=row.get("revert_sha"),
            blast_radius=row.get("blast_radius"),
            metadata=_parse_jsonb(row.get("metadata")) or {},
            occurred_at=row["occurred_at"],
            created_at=row["created_at"],
        )


@asynccontextmanager
async def acquire_tx(conn_or_pool: Any) -> AsyncIterator[Any]:
    """Yield an asyncpg connection inside an active transaction or savepoint."""
    if hasattr(conn_or_pool, "acquire"):
        async with conn_or_pool.acquire() as conn:
            async with conn.transaction():
                yield conn
    else:
        async with conn_or_pool.transaction():
            yield conn_or_pool


_CLASS_COLUMNS = """
    class_key, source_type, exception_type, call_site_package,
    current_rung, max_rung, version, execution_failure_streak,
    breaker_open, breaker_opened_at, breaker_cause,
    minted_rule_id, minted_rule_version, step_up_receipt, evidence_digest,
    last_demoted_at, last_demotion_cause, last_revert_sha,
    created_at, updated_at
"""

_SUGGESTION_COLUMNS = """
    id, class_key, from_rung, to_rung, status, target_version,
    evidence_digest, step_up_nonce_hash, decision_outcome, created_at, resolved_at
"""

_EVENT_COLUMNS = """
    id, class_key, event_type, idempotency_key, attempt_id, pr_number,
    squash_sha, deployment_id, revert_sha, blast_radius, metadata,
    occurred_at, created_at
"""


async def ensure_autonomy_class(
    conn_or_pool: Any,
    key: FailureClassKey,
    *,
    initial_rung: AutonomyRung = AutonomyRung.L1,
) -> AutonomyClassRecord:
    """Idempotently create or fetch the durable class row for *key*."""
    max_rung = AutonomyRung.L2 if key.is_unknown_exception else key.max_allowed_rung
    clamped_initial = min(initial_rung, max_rung)
    await conn_or_pool.execute(
        """
        INSERT INTO public.qa_autonomy_classes (
            class_key, source_type, exception_type, call_site_package,
            current_rung, max_rung
        )
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (class_key) DO NOTHING
        """,
        key.canonical_key,
        key.source_type,
        key.exception_type,
        key.call_site_package,
        int(clamped_initial),
        int(max_rung),
    )
    row = await conn_or_pool.fetchrow(
        f"SELECT {_CLASS_COLUMNS} FROM public.qa_autonomy_classes WHERE class_key = $1",
        key.canonical_key,
    )
    if row is None:
        raise RuntimeError(f"failed to load ensured autonomy class {key.canonical_key!r}")
    return AutonomyClassRecord.from_row(row)


async def get_autonomy_class(conn_or_pool: Any, class_key: str) -> AutonomyClassRecord | None:
    row = await conn_or_pool.fetchrow(
        f"SELECT {_CLASS_COLUMNS} FROM public.qa_autonomy_classes WHERE class_key = $1",
        class_key,
    )
    return AutonomyClassRecord.from_row(row) if row is not None else None


async def list_autonomy_classes(conn_or_pool: Any) -> list[AutonomyClassRecord]:
    rows = await conn_or_pool.fetch(
        f"SELECT {_CLASS_COLUMNS} FROM public.qa_autonomy_classes ORDER BY class_key ASC"
    )
    return [AutonomyClassRecord.from_row(row) for row in rows]


async def append_autonomy_event(
    conn_or_pool: Any,
    *,
    class_key: str,
    event_type: str,
    idempotency_key: str,
    attempt_id: uuid.UUID | None = None,
    pr_number: int | None = None,
    squash_sha: str | None = None,
    deployment_id: uuid.UUID | None = None,
    revert_sha: str | None = None,
    blast_radius: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> tuple[AutonomyEventRecord, bool]:
    """Append an immutable event idempotently; returns ``(record, inserted)``."""
    ts = occurred_at or datetime.now(UTC)
    meta_json = json.dumps(dict(metadata or {}), sort_keys=True)
    inserted_row = await conn_or_pool.fetchrow(
        f"""
        INSERT INTO public.qa_autonomy_events (
            class_key, event_type, idempotency_key, attempt_id, pr_number,
            squash_sha, deployment_id, revert_sha, blast_radius, metadata, occurred_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::text::jsonb, $11)
        ON CONFLICT (class_key, event_type, idempotency_key) DO NOTHING
        RETURNING {_EVENT_COLUMNS}
        """,
        class_key,
        event_type,
        idempotency_key,
        attempt_id,
        pr_number,
        squash_sha,
        deployment_id,
        revert_sha,
        blast_radius,
        meta_json,
        ts,
    )
    if inserted_row is not None:
        return AutonomyEventRecord.from_row(inserted_row), True
    existing = await conn_or_pool.fetchrow(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM public.qa_autonomy_events
        WHERE class_key = $1 AND event_type = $2 AND idempotency_key = $3
        """,
        class_key,
        event_type,
        idempotency_key,
    )
    if existing is None:
        raise RuntimeError(
            f"autonomy event disappeared after conflict: {class_key}/{event_type}/{idempotency_key}"
        )
    return AutonomyEventRecord.from_row(existing), False


async def list_autonomy_events(
    conn_or_pool: Any,
    class_key: str | None = None,
) -> list[AutonomyEventRecord]:
    if class_key is not None:
        rows = await conn_or_pool.fetch(
            f"""
            SELECT {_EVENT_COLUMNS}
            FROM public.qa_autonomy_events
            WHERE class_key = $1
            ORDER BY occurred_at ASC, id ASC
            """,
            class_key,
        )
    else:
        rows = await conn_or_pool.fetch(
            f"""
            SELECT {_EVENT_COLUMNS}
            FROM public.qa_autonomy_events
            ORDER BY occurred_at ASC, id ASC
            """
        )
    return [AutonomyEventRecord.from_row(row) for row in rows]


async def list_pending_suggestions(
    conn_or_pool: Any,
    class_key: str | None = None,
) -> list[AutonomySuggestionRecord]:
    if class_key is not None:
        rows = await conn_or_pool.fetch(
            f"""
            SELECT {_SUGGESTION_COLUMNS}
            FROM public.qa_autonomy_suggestions
            WHERE class_key = $1 AND status = 'pending'
            ORDER BY created_at DESC
            """,
            class_key,
        )
    else:
        rows = await conn_or_pool.fetch(
            f"""
            SELECT {_SUGGESTION_COLUMNS}
            FROM public.qa_autonomy_suggestions
            WHERE status = 'pending'
            ORDER BY created_at DESC
            """
        )
    return [AutonomySuggestionRecord.from_row(row) for row in rows]


async def count_recent_demoted_classes(
    conn_or_pool: Any,
    *,
    window_days: int = 7,
    now: datetime | None = None,
) -> int:
    """Count distinct classes demoted within the trailing *window_days* window."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=window_days)
    val = await conn_or_pool.fetchval(
        """
        SELECT COUNT(DISTINCT class_key)::int
        FROM public.qa_autonomy_classes
        WHERE last_demoted_at IS NOT NULL
          AND last_demoted_at >= $1
        """,
        cutoff,
    )
    return int(val or 0)


async def find_class_by_squash_sha(conn_or_pool: Any, squash_sha: str) -> str | None:
    """Resolve the failure class owning a merged QA *squash_sha*, if recorded."""
    val = await conn_or_pool.fetchval(
        """
        SELECT class_key
        FROM public.qa_autonomy_events
        WHERE squash_sha = $1
          AND event_type IN ('pr_merged', 'recovery_verified')
        ORDER BY occurred_at DESC, id DESC
        LIMIT 1
        """,
        squash_sha,
    )
    return str(val) if val is not None else None
