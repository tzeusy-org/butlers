"""Transactional persistence helpers for ``public.qa_handoffs`` (bu-ejow5p.10)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Final

import asyncpg

from butlers.core.qa.handoff_packet import HandoffState

type AsyncSession = asyncpg.Pool | asyncpg.Connection
HandoffRow = dict[str, Any]

ADMIT_LOCK_SQL: Final[str] = (
    "SELECT pg_advisory_xact_lock(hashtextextended('butlers:qa_handoffs:admit', 0))"
)
HANDOFF_COLUMNS: Final[str] = (
    "id, incident_key, source_butler, exception_type, call_site, "
    "fingerprints, source_types, severity_min, occurrence_total, patrols_seen, "
    "first_seen, last_seen, state, generation, regression_of, "
    "dossier_case_id, healing_attempt_id, dismissed_until, offered_at, "
    "fix_commit_sha, merged_seen_at, deployment_id, deployed_sha, deployed_at, "
    "verified_at, closure_cause, created_at, updated_at"
)


@asynccontextmanager
async def session_tx(session: AsyncSession) -> AsyncIterator[Any]:
    """Run inside a transaction on either an ``asyncpg.Pool`` or an ``asyncpg.Connection``."""
    if isinstance(session, asyncpg.Connection):
        async with session.transaction():
            yield session
        return
    async with session.acquire() as conn:
        async with conn.transaction():
            yield conn


async def is_incident_dismissed(conn: Any, incident_key: str, fingerprint: str) -> bool:
    """Return True if *incident_key* or *fingerprint* has an active dismissal."""
    dismissed_handoff = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM public.qa_handoffs
            WHERE incident_key = $1 AND state = 'dismissed'
              AND (dismissed_until IS NULL OR dismissed_until > now())
        )
        """,
        incident_key,
    )
    if dismissed_handoff:
        return True
    dismissed_fp = await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM public.qa_dismissals "
        "WHERE fingerprint = $1 AND dismissed_until > now())",
        fingerprint,
    )
    return bool(dismissed_fp)


async def lookup_recurrence(
    conn: Any, source_butler: str, exception_type: str, call_site: str
) -> tuple[int, int]:
    """Count distinct qualifying patrols and total occurrences for an incident triple."""
    row = await conn.fetchrow(
        """
        SELECT COUNT(DISTINCT f.patrol_id)::int AS patrols_seen,
               COALESCE(SUM(f.occurrence_count), 0)::int AS occurrence_total
        FROM public.qa_findings f
        JOIN public.qa_patrols p ON p.id = f.patrol_id
        WHERE f.source_butler = $1 AND f.exception_type = $2 AND f.call_site = $3
          AND p.status IN ('clean', 'findings_dispatched', 'suppressed', 'halted', 'running')
        """,
        source_butler,
        exception_type,
        call_site,
    )
    if row is None:
        return 0, 0
    return int(row["patrols_seen"] or 0), int(row["occurrence_total"] or 0)


async def evaluate_caps(
    conn: Any,
    source_butler: str,
    *,
    max_open: int,
    max_new_per_day: int,
    max_per_butler: int,
) -> str | None:
    """Return the first exceeded flood-control cap name, or ``None`` when slots are open."""
    counts = await conn.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (
                WHERE state IN ('offered', 'merged_seen', 'deployed')
            )::int AS open_count,
            COUNT(*) FILTER (
                WHERE state IN ('offered', 'merged_seen', 'deployed', 'verified', 'regressed')
                  AND offered_at >= now() - interval '24 hours'
            )::int AS new_today_count,
            COUNT(*) FILTER (
                WHERE source_butler = $1
                  AND state IN ('offered', 'merged_seen', 'deployed')
            )::int AS butler_open_count
        FROM public.qa_handoffs
        """,
        source_butler,
    )
    open_count = int(counts["open_count"] or 0) if counts is not None else 0
    new_today_count = int(counts["new_today_count"] or 0) if counts is not None else 0
    butler_open_count = int(counts["butler_open_count"] or 0) if counts is not None else 0

    if open_count >= max_open:
        return "max_open"
    if new_today_count >= max_new_per_day:
        return "max_new_per_day"
    if butler_open_count >= max_per_butler:
        return "max_per_butler"
    return None


async def merge_into_locked_handoff(
    conn: Any,
    handoff_id: uuid.UUID,
    *,
    fingerprint: str,
    source_type: str,
    severity: int,
    occurrence_delta: int,
    patrols_seen: int,
    first_seen: datetime,
    last_seen: datetime,
    dossier_case_id: uuid.UUID | None,
    healing_attempt_id: uuid.UUID | None,
) -> HandoffRow:
    """Update an already-locked open handoff row with a newly observed finding."""
    row = await conn.fetchrow(
        f"""
        UPDATE public.qa_handoffs
        SET fingerprints = CASE
                WHEN $2::text = ANY(fingerprints) THEN fingerprints
                ELSE array_append(fingerprints, $2::text)
            END,
            source_types = CASE
                WHEN $3::text = ANY(source_types) THEN source_types
                ELSE array_append(source_types, $3::text)
            END,
            severity_min = LEAST(severity_min, $4),
            occurrence_total = occurrence_total + $5,
            patrols_seen = GREATEST(patrols_seen, $6),
            first_seen = LEAST(first_seen, $7),
            last_seen = GREATEST(last_seen, $8),
            dossier_case_id = COALESCE(dossier_case_id, $9),
            healing_attempt_id = COALESCE(healing_attempt_id, $10),
            updated_at = now()
        WHERE id = $1 AND state IN ('pending', 'offered', 'merged_seen', 'deployed')
        RETURNING {HANDOFF_COLUMNS}
        """,
        handoff_id,
        fingerprint,
        source_type,
        severity,
        occurrence_delta,
        patrols_seen,
        first_seen,
        last_seen,
        dossier_case_id,
        healing_attempt_id,
    )
    return dict(row)


async def dismiss_handoff(
    session: AsyncSession,
    handoff_id: uuid.UUID,
    *,
    dismissed_until: datetime | None = None,
) -> HandoffRow | None:
    """Move a handoff to ``dismissed`` until *dismissed_until* (serialized with admission)."""
    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)
        row = await conn.fetchrow(
            f"""
            UPDATE public.qa_handoffs
            SET state = 'dismissed', dismissed_until = $2, updated_at = now()
            WHERE id = $1 AND state <> 'dismissed'
            RETURNING {HANDOFF_COLUMNS}
            """,
            handoff_id,
            dismissed_until,
        )
        return dict(row) if row is not None else None


async def count_pending_handoffs(session: AsyncSession) -> int:
    """Return the count of durable handoffs waiting in state ``pending`` beyond caps."""
    count = await session.fetchval(
        "SELECT COUNT(*)::int FROM public.qa_handoffs WHERE state = 'pending'"
    )
    return int(count or 0)


async def list_handoffs(
    session: AsyncSession,
    *,
    limit: int = 50,
    after: tuple[datetime, uuid.UUID] | None = None,
    state: HandoffState | None = None,
    source_butler: str | None = None,
) -> tuple[list[HandoffRow], int]:
    """Return ``(rows_up_to_limit_plus_1, pending_beyond_cap)`` newest-updated first."""
    conditions: list[str] = []
    params: list[Any] = []
    if state is not None:
        params.append(state)
        conditions.append(f"state = ${len(params)}")
    if source_butler is not None:
        params.append(source_butler)
        conditions.append(f"source_butler = ${len(params)}")
    if after is not None:
        cursor_ts, cursor_id = after
        params.extend((cursor_ts, cursor_id))
        conditions.append(f"(updated_at, id) < (${len(params) - 1}, ${len(params)})")

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(limit + 1)
    rows = await session.fetch(
        f"""
        SELECT {HANDOFF_COLUMNS}
        FROM public.qa_handoffs
        {where_clause}
        ORDER BY updated_at DESC, id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    pending_count = await count_pending_handoffs(session)
    return [dict(r) for r in rows], pending_count


async def fetch_open_handoffs(session: AsyncSession) -> list[HandoffRow]:
    """Fetch handoffs eligible for loop-closure transitions in creation order."""
    rows = await session.fetch(
        f"""
        SELECT {HANDOFF_COLUMNS}
        FROM public.qa_handoffs
        WHERE state IN ('offered', 'merged_seen', 'deployed')
        ORDER BY created_at ASC, id ASC
        """
    )
    return [dict(r) for r in rows]


async def fetch_existing_handoff_ids(
    session: AsyncSession, candidates: set[uuid.UUID]
) -> set[uuid.UUID]:
    """Return the subset of *candidates* that exist in ``public.qa_handoffs``."""
    if not candidates:
        return set()
    rows = await session.fetch(
        "SELECT id FROM public.qa_handoffs WHERE id = ANY($1::uuid[])",
        list(candidates),
    )
    return {r["id"] for r in rows}


async def set_handoff_closure_cause(
    session: AsyncSession,
    handoff_id: uuid.UUID,
    expected_state: str,
    expected_generation: int,
    cause: str,
) -> None:
    """Record a closure diagnostic cause on a handoff row under CAS."""
    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)
        await conn.execute(
            """
            UPDATE public.qa_handoffs
            SET closure_cause = $4, updated_at = now()
            WHERE id = $1
              AND state = $2
              AND generation = $3
              AND closure_cause IS DISTINCT FROM $4
            """,
            handoff_id,
            expected_state,
            expected_generation,
            cause,
        )


async def clear_transient_closure_cause(
    session: AsyncSession,
    handoff_id: uuid.UUID,
    expected_state: str,
    expected_generation: int,
    transient_causes: tuple[str, ...],
) -> None:
    """Clear a previously recorded transient closure cause once the blocker resolves."""
    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)
        await conn.execute(
            """
            UPDATE public.qa_handoffs
            SET closure_cause = NULL, updated_at = now()
            WHERE id = $1
              AND state = $2
              AND generation = $3
              AND closure_cause = ANY($4::text[])
            """,
            handoff_id,
            expected_state,
            expected_generation,
            list(transient_causes),
        )
