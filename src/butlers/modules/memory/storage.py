"""Core memory storage operations for the Memory Butler.

Provides async functions for storing episodes, facts, and rules in the
memory database.  All functions accept an asyncpg connection pool and
use the EmbeddingEngine for semantic vector generation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from typing import TYPE_CHECKING, Any

from butlers.modules.memory.embedding import EmbeddingEngine, embed_async
from butlers.modules.memory.search_vector import preprocess_text, tsvector_sql

if TYPE_CHECKING:
    from asyncpg import Connection, Pool
    from asyncpg.pool import PoolConnectionProxy

from butlers.core import entity_graph_edges
from butlers.core.chronicler_visibility import local_fact_visibility_condition
from butlers.core.goal_lineage import (
    carried_source,
    is_exposed_lineage,
    refuse_owner_authority_under_exposure,
    taint_stamp,
)
from butlers.core.tool_call_capture import (
    get_current_runtime_butler_name,
    get_current_runtime_session_id,
    get_current_runtime_trigger_source,
)
from butlers.modules.memory import knowledge_gaps
from butlers.modules.memory.content_authority import (
    ContentAuthority,
    is_fact_held,
    is_owner_class,
    resolve_content_authority,
    successor_authority,
    validate_authority,
    with_custody_provenance,
)

logger = logging.getLogger(__name__)


class EntityUnavailableError(ValueError):
    """Raised when a fact write names an entity that is gone, deleted or merged away."""


def _refuse_dead_entities(rows: Any, wanted: set[Any]) -> None:
    """Refuse when a locked entity row is missing, soft-deleted or merge-tombstoned."""
    seen: dict[Any, Any] = {r["id"]: r["metadata"] for r in rows}
    for eid in sorted(wanted, key=str):
        if eid not in seen:
            raise EntityUnavailableError(f"entity {eid!r} no longer exists")
        meta = seen[eid]
        if isinstance(meta, str):
            meta = json.loads(meta)
        meta = meta or {}
        if meta.get("deleted_at") or meta.get("tombstone") in (True, "true"):
            raise EntityUnavailableError(f"entity {eid!r} was deleted")
        if meta.get("merged_into"):
            raise EntityUnavailableError(
                f"entity {eid!r} was merged into {meta['merged_into']!r}; write to the survivor"
            )


class StaleSupersessionTargetError(ValueError):
    """Raised when an optimistic supersession target is no longer current."""


class OwnerAuthoredSupersessionError(ValueError):
    """Raised when a non-owner-authored fact would supersede an owner-authored one."""


async def stale_fact_error(
    pool: Pool, label: str, fact_id: Any, *, predicate: str, scope: str
) -> ValueError:
    """The error for an id a copying tool's read refused, naming the current row if any.

    A session holding an old id, such as one embedded in a schedule prompt, can retry against
    the id named here. A row of another predicate or scope stays not found.
    """
    row = await pool.fetchrow(
        "SELECT subject, tenant_id, validity FROM facts"
        " WHERE id = $1 AND predicate = $2 AND scope = $3",
        fact_id,
        predicate,
        scope,
    )
    if row is None:
        return ValueError(f"{label} {fact_id} not found")
    current = await pool.fetchval(
        "SELECT id FROM facts WHERE subject = $1 AND predicate = $2 AND scope = $3"
        " AND tenant_id = $4 AND validity IN ('active', 'fading')"
        " ORDER BY created_at DESC LIMIT 1",
        row["subject"],
        predicate,
        scope,
        row["tenant_id"],
    )
    if current is None:
        return ValueError(f"{label} {fact_id} is {row['validity']}, with no current version")
    return ValueError(f"{label} {fact_id} is no longer current; the current id is {current}")


def subject_keyed_guard(row: Mapping[str, Any]) -> dict[str, Any]:
    """``store_fact`` arguments for an edit of ``row`` stored under its subject alone.

    Such a store looks for the current row by subject with no ``entity_id`` and no ``valid_at``.
    A live legacy row with either set is never that row, so naming it would refuse every edit.
    Its first edit writes a successor beside it, and any later store would replace that
    successor with text built from the legacy row, so it is refused once a current row exists.
    """
    if row["entity_id"] is None and row["valid_at"] is None:
        return {"expected_supersedes_id": row["id"]}
    return {"refuse_if_current": True}


# ---------------------------------------------------------------------------
# Discovery-catalog write-time sensitivity exclusion (defense-in-depth)
# ---------------------------------------------------------------------------
#
# Confidential/PII facts and rules must never be written to the shared,
# cross-butler-readable public.memory_catalog table at all -- on top of
# search.py's existing read-time authorization ceiling (which already
# defaults to sensitivity='normal'-only and only relaxes for callers that
# explicitly authorize higher levels via max_sensitivity), write-time
# exclusion means an under-authorized reader can never even race a purge.
#
# Keep the write policy's vocabulary local; the parity test below pins it to
# search.py's read ceiling. Deterministic API readers use their own lightweight
# channel/attribution modules rather than importing semantic storage/search.
# `tests/modules/memory/test_catalog_write_time_sensitivity.py` pins parity.
_CATALOG_SENSITIVITY_LEVELS: tuple[str, ...] = ("normal", "pii", "confidential")
_DEFAULT_CATALOG_SENSITIVITY = "normal"

# Levels strictly above the default read ceiling: never written to the
# catalog at all, regardless of who is doing the writing.
CATALOG_WRITE_EXCLUDED_SENSITIVITIES: frozenset[str] = frozenset(
    _CATALOG_SENSITIVITY_LEVELS[
        _CATALOG_SENSITIVITY_LEVELS.index(_DEFAULT_CATALOG_SENSITIVITY) + 1 :
    ]
)


def _is_catalog_write_excluded(sensitivity: str | None) -> bool:
    """Return True if *sensitivity* must be excluded from public.memory_catalog writes.

    NULL/absent is treated as ``'normal'`` (never excluded), mirroring the
    ``COALESCE(sensitivity, 'normal')`` semantics the read-time ceiling
    already applies in ``search.py``.
    """
    return (sensitivity or _DEFAULT_CATALOG_SENSITIVITY) in CATALOG_WRITE_EXCLUDED_SENSITIVITIES


# Default episode time-to-live.
_DEFAULT_EPISODE_TTL_DAYS = 7
_RUNTIME_PROVENANCE_PLACEHOLDER = "[runtime session provenance placeholder]"
# The placeholder is a constant, so its vector is per model, not per write.
_placeholder_embeddings: dict[str, list[float]] = {}


async def _provenance_placeholder_embedding(embedding_engine: EmbeddingEngine) -> list[float]:
    key = embedding_engine.model_name
    cached = _placeholder_embeddings.get(key)
    if cached is None:
        cached = await embed_async(embedding_engine, _RUNTIME_PROVENANCE_PLACEHOLDER)
        _placeholder_embeddings[key] = cached
    return list(cached)


# ---------------------------------------------------------------------------
# Permanence -> decay-rate mapping (from butler.toml)
# ---------------------------------------------------------------------------
_PERMANENCE_DECAY: dict[str, float] = {
    "permanent": 0.0,
    "stable": 0.002,
    "standard": 0.008,
    "volatile": 0.03,
    "ephemeral": 0.1,
}


def validate_permanence(permanence: str) -> float:
    """Validate a permanence level and return its decay rate.

    Args:
        permanence: One of 'permanent', 'stable', 'standard', 'volatile', 'ephemeral'.

    Returns:
        The corresponding decay rate float.

    Raises:
        ValueError: If *permanence* is not a recognised level.
    """
    try:
        return _PERMANENCE_DECAY[permanence]
    except KeyError:
        valid = sorted(_PERMANENCE_DECAY)
        raise ValueError(f"Invalid permanence: {permanence!r}. Must be one of {valid}") from None


# ---------------------------------------------------------------------------
# Constants for memory types and link relations
# ---------------------------------------------------------------------------
_VALID_RELATIONS = frozenset(
    {
        "derived_from",
        "supports",
        "contradicts",
        "supersedes",
        "related_to",
    }
)
_VALID_MEMORY_TYPES = frozenset({"episode", "fact", "rule"})

# Map memory types to their table names
_TYPE_TABLE: dict[str, str] = {
    "episode": "episodes",
    "fact": "facts",
    "rule": "rules",
}
_SQL_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MEMORY_RELATION_TABLES = frozenset((*_TYPE_TABLE.values(), "memory_events"))


# ---------------------------------------------------------------------------
# Consolidation-only narrative-edge boundary
# ---------------------------------------------------------------------------
#
# New consolidation output has a deliberately narrower edge vocabulary than
# the generic memory writer. The owner-approved v1 list stays local to the
# memory storage boundary: it is not a relationship-registry lookup and does
# not change ordinary ``store_fact`` admission.
_CONSOLIDATION_NARRATIVE_EDGE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "planned_dinner_with",
        "wake_coordination",
        "social_exchange_with",
    }
)


def classify_consolidation_narrative_edge(predicate: object) -> str | None:
    """Classify an exact owner-approved consolidation edge, or return ``None``.

    This intentionally performs no database or relationship-registry read. A
    newly introduced narrative edge needs an explicit owner-approved change
    before it can carry ``object_entity_id`` during consolidation. Non-string
    values remain unclassified so the storage boundary rejects them before any
    persistence work begins.
    """
    if not isinstance(predicate, str):
        return None
    if predicate in _CONSOLIDATION_NARRATIVE_EDGE_ALLOWLIST:
        return predicate
    return None


def _validate_consolidation_narrative_edge(
    predicate: str,
    classification: str | None,
) -> None:
    """Reject an unclassified or disallowed consolidation edge before persistence."""
    if classification is None:
        raise ValueError(
            "Consolidation edge classification is unavailable; refusing to persist "
            f"object_entity_id for predicate {predicate!r}"
        )
    if classification != predicate or classification not in _CONSOLIDATION_NARRATIVE_EDGE_ALLOWLIST:
        raise ValueError(
            f"Consolidation edge predicate {predicate!r} is not owner-approved for "
            "object_entity_id persistence"
        )


def _memory_schema_qualifier(memory_schema: str | None) -> str:
    if memory_schema is None:
        return ""
    if not _SQL_IDENTIFIER_PATTERN.fullmatch(memory_schema):
        raise ValueError(f"Unsafe memory schema identifier: {memory_schema!r}")
    return f'"{memory_schema}".'


def _qualified_memory_relation(table: str, memory_schema: str | None = None) -> str:
    """Return a fixed memory relation, optionally pinned to its owning schema."""
    if table not in _MEMORY_RELATION_TABLES:
        raise ValueError(f"Unsupported memory relation: {table!r}")
    qualifier = _memory_schema_qualifier(memory_schema)
    return f'{qualifier}"{table}"' if qualifier else table


def _memory_relation(memory_type: str, memory_schema: str | None = None) -> str:
    """Return a canonical memory relation, optionally pinned to its owner schema.

    Normal daemon and MCP callers rely on their pool's search path and retain
    that unqualified behavior by omitting ``memory_schema``. Dashboard callers
    that fan out across schema-scoped pools pass the explicit owner schema so a
    dropped local table cannot resolve to a same-named ``public`` relation.
    """
    return _qualified_memory_relation(_TYPE_TABLE[memory_type], memory_schema)


# ---------------------------------------------------------------------------
# Fuzzy predicate matching helpers
# ---------------------------------------------------------------------------

_FUZZY_EDIT_DISTANCE_THRESHOLD = 2
_FUZZY_PREFIX_LENGTH_THRESHOLD = 5


def _levenshtein_distance(a: str, b: str) -> int:
    """Compute the Levenshtein edit distance between two strings.

    Uses a space-efficient two-row DP approach.  Suitable for short predicate
    names (typically ≤ 40 chars).

    Args:
        a: First string.
        b: Second string.

    Returns:
        Minimum number of single-character edits (insertions, deletions,
        substitutions) required to transform *a* into *b*.

    Examples:
        >>> _levenshtein_distance("parent_of", "parnet_of")
        2
        >>> _levenshtein_distance("parent_of", "parent_of")
        0
    """
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    # Optimise: if lengths differ by more than threshold, early exit.
    # The edit distance can't be smaller than the absolute length difference.
    if abs(len(a) - len(b)) > _FUZZY_EDIT_DISTANCE_THRESHOLD:
        return _FUZZY_EDIT_DISTANCE_THRESHOLD + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(
                prev[j] + 1,  # deletion
                curr[j - 1] + 1,  # insertion
                prev[j - 1] + (0 if ca == cb else 1),  # substitution
            )
        prev = curr
    return prev[len(b)]


async def _fuzzy_match_predicates(
    conn,
    predicate: str,
) -> list[dict]:
    """Find registered predicates similar to *predicate* via Levenshtein and prefix overlap.

    Fetches all predicate names (and optional descriptions) from
    ``predicate_registry``, then filters to those that satisfy at least one of:

    - Edit distance ≤ ``_FUZZY_EDIT_DISTANCE_THRESHOLD`` (2)
    - Shared prefix of ≥ ``_FUZZY_PREFIX_LENGTH_THRESHOLD`` (5) characters

    The input predicate itself is excluded from results (exact match means it
    IS registered — the caller should not call this in that case).

    Args:
        conn: asyncpg connection (inside an open transaction).
        predicate: Normalised predicate string that was NOT found in the registry.

    Returns:
        List of ``{"predicate": str, "description": str | None}`` dicts,
        ordered by edit distance ascending (closest matches first).
        Empty list when no close matches exist.
    """
    rows = await conn.fetch("SELECT name, description FROM predicate_registry ORDER BY name")
    if not rows:
        return []

    results: list[tuple[int, str, str | None]] = []
    for row in rows:
        name: str = row["name"]
        description: str | None = row["description"]
        dist = _levenshtein_distance(predicate, name)
        if dist <= _FUZZY_EDIT_DISTANCE_THRESHOLD:
            results.append((dist, name, description))
            continue
        # Prefix overlap check — only if both strings are long enough.
        min_len = min(len(predicate), len(name))
        if min_len >= _FUZZY_PREFIX_LENGTH_THRESHOLD:
            for prefix_len in range(_FUZZY_PREFIX_LENGTH_THRESHOLD, min_len + 1):
                if predicate[:prefix_len] == name[:prefix_len]:
                    # Rank prefix matches slightly lower than near-exact edits.
                    results.append((_FUZZY_EDIT_DISTANCE_THRESHOLD + 1, name, description))
                    break

    # Deduplicate (a predicate can't match twice, but guard just in case).
    seen: set[str] = set()
    deduped: list[tuple[int, str, str | None]] = []
    for item in results:
        if item[1] not in seen:
            seen.add(item[1])
            deduped.append(item)

    deduped.sort(key=lambda t: t[0])
    return [{"predicate": name, "description": desc} for _, name, desc in deduped]


# ---------------------------------------------------------------------------
# Temporal fact idempotency
# ---------------------------------------------------------------------------


def _generate_temporal_idempotency_key(
    entity_id: uuid.UUID | None,
    object_entity_id: uuid.UUID | None,
    scope: str,
    predicate: str,
    valid_at: datetime,
    source_episode_id: uuid.UUID | None,
) -> str:
    """Generate a deterministic idempotency key for a temporal fact.

    Computes a SHA-256 hash (truncated to 32 hex chars) of the canonical
    tuple ``(entity_id, object_entity_id, scope, predicate, valid_at,
    source_episode_id)``.  This prevents duplicate temporal fact writes
    even when the same observation is submitted multiple times.

    Args:
        entity_id: Subject entity UUID or None.
        object_entity_id: Object entity UUID or None (for edge-facts).
        scope: Fact scope string.
        predicate: Fact predicate string.
        valid_at: Temporal timestamp (must not be None for temporal facts).
        source_episode_id: Source episode UUID or None.

    Returns:
        A 32-character lowercase hex string.
    """
    parts = "|".join(
        [
            str(entity_id) if entity_id is not None else "",
            str(object_entity_id) if object_entity_id is not None else "",
            scope,
            predicate,
            valid_at.isoformat(),
            str(source_episode_id) if source_episode_id is not None else "",
        ]
    )
    return hashlib.sha256(parts.encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Shared discovery catalog helpers
# ---------------------------------------------------------------------------


async def _upsert_catalog(
    pool: Pool,
    *,
    source_schema: str,
    source_table: str,
    source_id: uuid.UUID,
    source_butler: str | None,
    tenant_id: str,
    entity_id: uuid.UUID | None,
    summary: str,
    embedding: list[float],
    search_text: str,
    memory_type: str,
    # Spec-required enrichment columns (all nullable / optional).
    title: str | None = None,
    predicate: str | None = None,
    scope: str | None = None,
    valid_at: datetime | None = None,
    confidence: float | None = None,
    importance: float | None = None,
    retention_class: str | None = None,
    sensitivity: str | None = None,
    object_entity_id: uuid.UUID | None = None,
    content_authority: str | None = None,
) -> None:
    """Upsert a row into public.memory_catalog (best-effort, fire-and-forget).

    On any error the exception is caught and logged as a warning so that
    catalog write failure NEVER blocks the canonical memory write.

    The enrichment columns (title, predicate, scope, valid_at, confidence,
    importance, retention_class, sensitivity, object_entity_id) map directly
    to the spec-required columns added in core_024.  They are all nullable so
    the call remains backward-compatible before that migration is applied.

    ``content_authority`` copies the source row's authority class (core_299,
    REQ-module-memory-013) so cross-butler readers can attribute non-owner
    content; an upsert overwrites it, so a re-stamped source re-syncs here.

    Write-time sensitivity exclusion (defense-in-depth): confidential/pii
    rows are never written to the catalog at all -- see
    ``CATALOG_WRITE_EXCLUDED_SENSITIVITIES`` above. This is a silent no-op,
    matching the best-effort/non-blocking contract of this write-behind path.
    """
    if _is_catalog_write_excluded(sensitivity):
        logger.debug(
            "memory_catalog: write-behind skipped for %s.%s/%s (sensitivity=%r excluded)",
            source_schema,
            source_table,
            source_id,
            sensitivity,
        )
        return
    sql = f"""
        INSERT INTO public.memory_catalog (
            source_schema, source_table, source_id,
            source_butler, tenant_id, entity_id,
            summary, embedding, search_vector, memory_type,
            title, predicate, scope, valid_at,
            confidence, importance, retention_class, sensitivity,
            object_entity_id, content_authority,
            updated_at
        )
        VALUES (
            $1, $2, $3,
            $4, $5, $6,
            $7, $8, {tsvector_sql("$9")}, $10,
            $11, $12, $13, $14,
            $15, $16, $17, $18,
            $19, $20,
            now()
        )
        ON CONFLICT (source_schema, source_table, source_id)
        DO UPDATE SET
            summary          = EXCLUDED.summary,
            embedding        = EXCLUDED.embedding,
            search_vector    = EXCLUDED.search_vector,
            entity_id        = EXCLUDED.entity_id,
            tenant_id        = EXCLUDED.tenant_id,
            title            = EXCLUDED.title,
            predicate        = EXCLUDED.predicate,
            scope            = EXCLUDED.scope,
            valid_at         = EXCLUDED.valid_at,
            confidence       = EXCLUDED.confidence,
            importance       = EXCLUDED.importance,
            retention_class  = EXCLUDED.retention_class,
            sensitivity      = EXCLUDED.sensitivity,
            object_entity_id = EXCLUDED.object_entity_id,
            content_authority = EXCLUDED.content_authority,
            updated_at       = now()
    """
    # When the caller is already persisting a canonical artifact in an outer
    # transaction, a catalog SQL error must roll back only this best-effort
    # write.  Without the savepoint, catching the error at the caller leaves
    # the outer transaction aborted and can incorrectly roll back the artifact
    # plus its durable provenance links.
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                sql,
                source_schema,
                source_table,
                source_id,
                source_butler,
                tenant_id,
                entity_id,
                summary,
                str(embedding),
                search_text,
                memory_type,
                title,
                predicate,
                scope,
                valid_at,
                confidence,
                importance,
                retention_class,
                sensitivity,
                object_entity_id,
                content_authority,
            )


async def _mark_catalog_stale(
    pool_or_conn: Pool | Connection,
    *,
    source_schema: str,
    source_table: str,
    source_ids: list[uuid.UUID],
    invalid_at: datetime,
) -> None:
    """Mark ``public.memory_catalog`` rows stale so they stop surfacing in search.

    Used when canonical memories are superseded, forgotten, expired, or purged:
    the catalog is a discovery index, so stale summaries must not keep
    appearing in cross-butler search results.  Sets ``confidence = 0`` and
    records ``invalid_at`` (the search queries exclude rows with ``invalid_at``
    set).

    Updates all matching rows in a single statement via ``ANY`` to avoid an
    N+1 query pattern.  IDs without a catalog row (e.g. catalog write-behind
    was disabled, or the row predates it) are a no-op, and an empty
    ``source_ids`` short-circuits before touching the DB.

    Accepts either a ``Pool`` or an active ``Connection`` — both expose the
    same ``.execute()`` signature.  Callers that need this cascade to commit
    atomically with the state change that triggered it (forget, decay-sweep
    expiry, purge) MUST pass the same ``Connection`` already inside their
    transaction; callers doing best-effort, eventually-consistent write-behind
    (e.g. ``store_fact``'s supersession cascade) may pass the bare ``Pool``
    and let this run on its own connection outside the caller's transaction.
    """
    if not source_ids:
        return
    await pool_or_conn.execute(
        """
        SELECT public.invalidate_memory_projection($1,$2,$3::uuid[],$4,FALSE,FALSE)
        """,
        source_schema,
        source_table,
        source_ids,
        invalid_at,
    )


async def _cascade_catalog_disownment(
    conn: Connection,
    source_table: str,
    source_ids: list[uuid.UUID],
    *,
    invalid_at: datetime | None = None,
    source_schema: str | None = None,
) -> None:
    """Mark ``public.memory_catalog`` rows stale, atomically, for disowned memories.

    Used by ``forget_memory``, ``run_decay_sweep`` (expiry transitions), and
    ``purge_superseded_facts`` — paths where a memory is being permanently
    disowned and the catalog MUST NOT keep serving it, even across a crash.
    Callers MUST invoke this with a ``Connection`` already inside the same
    transaction as the state change that disowns the memory (unlike
    ``store_fact``'s best-effort supersession cascade, this intentionally does
    NOT swallow exceptions — a catalog-write failure here rolls back the whole
    transaction so the canonical disownment and the catalog never diverge).

    Explicit ``source_schema`` must match the schema used by the canonical
    mutation. Dashboard callers may target private memory relations while using
    a domain-schema pool. Only legacy unqualified callers resolve
    ``current_schema()`` on this same connection; never resolve it inside a
    function with a pinned search path. If no matching projection exists, the
    invalidation primitive is a no-op for that projection.
    """
    if source_schema is not None:
        if not _SQL_IDENTIFIER_PATTERN.fullmatch(source_schema):
            raise ValueError(f"Unsafe memory schema identifier: {source_schema!r}")
    if not source_ids:
        return
    if source_schema is None:
        source_schema = await conn.fetchval("SELECT current_schema()")
    await conn.execute(
        "SELECT public.invalidate_memory_projection($1,$2,$3::uuid[],$4,TRUE,FALSE)",
        source_schema,
        source_table,
        source_ids,
        invalid_at or datetime.now(UTC),
    )


async def cascade_fact_retraction(
    conn: Connection,
    fact_ids: list[uuid.UUID],
    *,
    invalid_at: datetime | None = None,
    source_schema: str | None = None,
) -> None:
    """Public entry point for the catalog/graph-edge cascade on retracted facts.

    For callers outside this module that must retract ``facts`` rows via raw
    SQL on a connection/transaction they already hold (bu-9ltqm) -- e.g. a
    bulk retraction that doesn't compose with ``forget_memory``'s own
    per-memory transaction management, or a call site that needs its own
    idempotency guard on the retracting ``UPDATE`` -- rather than going
    through ``forget_memory`` one fact at a time. MUST be called on the same
    connection/transaction as the retracting UPDATE, or the catalog/graph
    state can diverge from the canonical retraction on a crash.
    """
    await _cascade_catalog_disownment(
        conn, "facts", fact_ids, invalid_at=invalid_at, source_schema=source_schema
    )


async def _backfill_facts_to_catalog(
    pool: Pool,
    *,
    source_schema: str,
    limit: int,
) -> int:
    """Upsert up to *limit* not-yet-cataloged active facts into public.memory_catalog.

    Reuses each fact row's already-computed ``embedding`` column directly
    (server-side, via ``INSERT ... SELECT``) rather than recomputing it with
    an ``EmbeddingEngine`` — the original write already generated the vector,
    and this keeps the backfill job free of any embedding-engine dependency.

    Write-time sensitivity exclusion applies here too: confidential/pii facts
    are never backfilled into the catalog (``CATALOG_WRITE_EXCLUDED_SENSITIVITIES``),
    matching the live write-behind guard in ``_upsert_catalog`` -- otherwise this
    job would keep re-introducing rows the write-time guard and the one-off
    purge migration both exist to keep out.
    """
    search_text_expr = "(c.subject || ' ' || c.predicate || ' ' || c.content)"
    sql = f"""
        WITH candidates AS (
            SELECT f.id, f.subject, f.predicate, f.content, f.embedding,
                   f.entity_id, f.object_entity_id, f.scope, f.valid_at,
                   f.confidence, f.importance, f.retention_class, f.sensitivity,
                   f.source_butler, f.tenant_id, f.content_authority
            FROM facts f
            WHERE f.validity IN ('active', 'fading')
              AND NOT (COALESCE(f.sensitivity, 'normal') = ANY($3))
              AND NOT EXISTS (
                  SELECT 1 FROM public.memory_catalog mc
                  WHERE mc.source_schema = $1
                    AND mc.source_table = 'facts'
                    AND mc.source_id = f.id
              )
            ORDER BY f.created_at
            LIMIT $2
        ),
        inserted AS (
            INSERT INTO public.memory_catalog (
                source_schema, source_table, source_id, source_butler, tenant_id,
                entity_id, summary, embedding, search_vector, memory_type,
                title, predicate, scope, valid_at, confidence, importance,
                retention_class, sensitivity, object_entity_id, content_authority,
                updated_at
            )
            SELECT
                $1, 'facts', c.id, c.source_butler, c.tenant_id,
                c.entity_id,
                c.subject || ' ' || c.predicate || ': ' || c.content,
                c.embedding,
                {tsvector_sql(search_text_expr)},
                'fact',
                c.subject || ' ' || c.predicate,
                c.predicate, c.scope, c.valid_at, c.confidence, c.importance,
                c.retention_class, c.sensitivity, c.object_entity_id, c.content_authority,
                now()
            FROM candidates c
            ON CONFLICT (source_schema, source_table, source_id) DO NOTHING
            RETURNING 1
        )
        SELECT COUNT(*) FROM inserted
    """
    count = await pool.fetchval(
        sql, source_schema, limit, list(CATALOG_WRITE_EXCLUDED_SENSITIVITIES)
    )
    return int(count or 0)


async def _backfill_rules_to_catalog(
    pool: Pool,
    *,
    source_schema: str,
    limit: int,
) -> int:
    """Upsert up to *limit* not-yet-cataloged, non-forgotten rules into the catalog.

    Excludes rules soft-deleted via ``memory_forget`` (``metadata.forgotten =
    true``) — those should not surface as discoverable cross-butler knowledge.

    Write-time sensitivity exclusion applies here too, matching
    ``_backfill_facts_to_catalog`` and the live write-behind guard in
    ``_upsert_catalog`` -- see ``CATALOG_WRITE_EXCLUDED_SENSITIVITIES``.
    """
    sql = f"""
        WITH candidates AS (
            SELECT r.id, r.content, r.embedding, r.scope, r.confidence,
                   r.retention_class, r.sensitivity, r.tenant_id, r.source_butler,
                   r.content_authority
            FROM rules r
            WHERE COALESCE(r.metadata ->> 'forgotten', 'false') <> 'true'
              AND (r.content_authority IN ('owner', 'owner_device') OR r.endorsed_at IS NOT NULL)
              AND NOT (COALESCE(r.sensitivity, 'normal') = ANY($3))
              AND NOT EXISTS (
                  SELECT 1 FROM public.memory_catalog mc
                  WHERE mc.source_schema = $1
                    AND mc.source_table = 'rules'
                    AND mc.source_id = r.id
              )
            ORDER BY r.created_at
            LIMIT $2
        ),
        inserted AS (
            INSERT INTO public.memory_catalog (
                source_schema, source_table, source_id, source_butler, tenant_id,
                entity_id, summary, embedding, search_vector, memory_type,
                title, scope, confidence, retention_class, sensitivity, content_authority,
                updated_at
            )
            SELECT
                $1, 'rules', c.id, c.source_butler, c.tenant_id,
                NULL,
                c.content,
                c.embedding,
                {tsvector_sql("c.content")},
                'rule',
                LEFT(c.content, 100), c.scope, c.confidence,
                c.retention_class, c.sensitivity, c.content_authority, now()
            FROM candidates c
            ON CONFLICT (source_schema, source_table, source_id) DO NOTHING
            RETURNING 1
        )
        SELECT COUNT(*) FROM inserted
    """
    count = await pool.fetchval(
        sql, source_schema, limit, list(CATALOG_WRITE_EXCLUDED_SENSITIVITIES)
    )
    return int(count or 0)


async def _reconcile_facts_catalog_disownment(
    pool: Pool,
    *,
    source_schema: str,
    limit: int,
) -> int:
    """Mark stale up to *limit* catalog rows whose source fact is gone/terminal.

    Reverse of ``_backfill_facts_to_catalog``: the backfill only ever
    inserts, and the live write path (``_cascade_catalog_disownment``, see
    ``forget_memory``/``run_decay_sweep``/``purge_superseded_facts``) marks a
    catalog row stale atomically at disownment time — but that cascade only
    covers writes made *through* those functions. This closes the gap for
    rows cataloged before the cascade existed, or disowned by any path that
    predates/bypasses it: a catalog row is "drifted" when its source fact is
    either hard-deleted (``purge_superseded_facts``) or has moved to a
    terminal ``validity`` (anything other than ``'active'``/``'fading'`` —
    i.e. ``retracted``, ``superseded``, ``expired``).

    Idempotent and safe to re-run: already-stale rows (``invalid_at IS NOT
    NULL``) are excluded from the candidate set, so a re-run only picks up
    newly-drifted rows. Never deletes — mirrors ``_mark_catalog_stale``'s
    stale-not-delete contract (butler roles hold no ``DELETE`` grant on
    ``public.memory_catalog``, core_009).

    Bounded via ``limit`` (single statement, no long-held locks), matching
    the backfill's batching contract.
    """
    sql = """
        WITH candidates AS (
            SELECT mc.source_id
            FROM public.memory_catalog mc
            LEFT JOIN facts f ON f.id = mc.source_id
            WHERE mc.source_schema = $1
              AND mc.source_table = 'facts'
              AND mc.invalid_at IS NULL
              AND (f.id IS NULL OR f.validity NOT IN ('active', 'fading'))
            LIMIT $2
        )
        UPDATE public.memory_catalog mc
        SET confidence = 0,
            invalid_at = now(),
            updated_at = now()
        FROM candidates c
        WHERE mc.source_schema = $1
          AND mc.source_table = 'facts'
          AND mc.source_id = c.source_id
        RETURNING 1
    """
    rows = await pool.fetch(sql, source_schema, limit)
    return len(rows)


async def _reconcile_rules_catalog_disownment(
    pool: Pool,
    *,
    source_schema: str,
    limit: int,
) -> int:
    """Mark stale up to *limit* catalog rows whose source rule is gone/forgotten.

    Reverse of ``_backfill_rules_to_catalog`` — see
    ``_reconcile_facts_catalog_disownment`` for the full rationale. A rule
    catalog row is "drifted" when the rule is hard-deleted or its
    ``metadata->>'forgotten'`` flag is ``true`` (rules have no ``validity``
    column; ``forgotten`` is the sole soft-delete signal, matching
    ``forget_memory``/``run_decay_sweep``). Idempotent, never deletes.
    """
    sql = """
        WITH candidates AS (
            SELECT mc.source_id
            FROM public.memory_catalog mc
            LEFT JOIN rules r ON r.id = mc.source_id
            WHERE mc.source_schema = $1
              AND mc.source_table = 'rules'
              AND mc.invalid_at IS NULL
              AND (
                  r.id IS NULL
                  OR COALESCE(r.metadata ->> 'forgotten', 'false') = 'true'
                  OR (COALESCE(r.content_authority, '') NOT IN ('owner', 'owner_device')
                      AND r.endorsed_at IS NULL)
              )
            LIMIT $2
        )
        UPDATE public.memory_catalog mc
        SET confidence = 0,
            invalid_at = now(),
            updated_at = now()
        FROM candidates c
        WHERE mc.source_schema = $1
          AND mc.source_table = 'rules'
          AND mc.source_id = c.source_id
        RETURNING 1
    """
    rows = await pool.fetch(sql, source_schema, limit)
    return len(rows)


# Literal per-table statements (no dynamic relation names; tests/contracts/test_schema_reach.py).
_SYNC_CATALOG_AUTHORITY_SQL_FACTS = """
    WITH candidates AS (
        SELECT mc.source_id, s.content_authority
        FROM public.memory_catalog mc
        JOIN facts s ON s.id = mc.source_id
        WHERE mc.source_schema = $1
          AND mc.source_table = 'facts'
          AND mc.content_authority IS DISTINCT FROM s.content_authority
        LIMIT $2
    )
    UPDATE public.memory_catalog mc
    SET content_authority = c.content_authority,
        updated_at = now()
    FROM candidates c
    WHERE mc.source_schema = $1
      AND mc.source_table = 'facts'
      AND mc.source_id = c.source_id
    RETURNING 1
"""

_SYNC_CATALOG_AUTHORITY_SQL_RULES = """
    WITH candidates AS (
        SELECT mc.source_id, s.content_authority
        FROM public.memory_catalog mc
        JOIN rules s ON s.id = mc.source_id
        WHERE mc.source_schema = $1
          AND mc.source_table = 'rules'
          AND mc.content_authority IS DISTINCT FROM s.content_authority
        LIMIT $2
    )
    UPDATE public.memory_catalog mc
    SET content_authority = c.content_authority,
        updated_at = now()
    FROM candidates c
    WHERE mc.source_schema = $1
      AND mc.source_table = 'rules'
      AND mc.source_id = c.source_id
    RETURNING 1
"""

_SYNC_CATALOG_AUTHORITY_SQL = {
    "facts": _SYNC_CATALOG_AUTHORITY_SQL_FACTS,
    "rules": _SYNC_CATALOG_AUTHORITY_SQL_RULES,
}


async def _sync_catalog_authority(
    pool: Pool,
    *,
    source_schema: str,
    source_table: str,
    limit: int,
) -> int:
    """Copy the source row's ``content_authority`` onto up to *limit* drifted catalog rows.

    Rows cataloged before core_299 start NULL even when their source fact or
    rule is stamped; this brings them in line (REQ-module-memory-013).  Only
    rows whose authority differs are touched (``IS DISTINCT FROM``), so a
    legacy NULL source stays NULL and a re-run is a no-op.  Stale rows are
    synced too: the column describes provenance, not liveness.
    """
    sql = _SYNC_CATALOG_AUTHORITY_SQL.get(source_table)
    if sql is None:
        raise ValueError(f"unsupported catalog source table: {source_table!r}")
    rows = await pool.fetch(sql, source_schema, limit)
    return len(rows)


async def run_memory_catalog_backfill(
    pool: Pool,
    *,
    source_schema: str,
    batch_size: int = 200,
) -> dict[str, Any]:
    """Idempotently backfill + reverse-reconcile this butler's public.memory_catalog rows.

    ``enable_shared_catalog`` defaulted to ``False`` for most of the catalog's
    life (see docs/redesigns/2026-07-04-jarvis-pursuit.md #15), so facts and
    rules written before the flip have no catalog row. This drains that
    backlog in bounded batches — safe to call repeatedly (e.g. from a
    recurring scheduled job): rows already present in the catalog are skipped
    via ``NOT EXISTS`` against the ``UNIQUE(source_schema, source_table,
    source_id)`` key, so each call only picks up the still-missing tail.

    Also runs reverse reconciliation in the same call (see
    ``_reconcile_facts_catalog_disownment`` / ``_reconcile_rules_catalog_disownment``):
    catalog rows whose source fact/rule has since gone away, been forgotten,
    or reached a terminal state are marked stale — a defense-in-depth sweep
    for drift that predates or bypasses the atomic disownment cascade
    (``_cascade_catalog_disownment``).

    Finally copies each source row's ``content_authority`` onto catalog rows
    whose copy has drifted (``_sync_catalog_authority``), so rows cataloged
    before the column existed gain their authority without guessing.

    Deliberately does NOT open one giant transaction across the full backlog —
    each phase's batch is a single bounded statement, so a run never holds
    locks across thousands of rows.

    Args:
        pool: asyncpg connection pool scoped (via search_path) to the owning
            butler's schema — ``facts``/``rules`` are queried unqualified.
        source_schema: The owning butler's schema name, used as the
            catalog's ``source_schema`` provenance column. Must match the
            value the live write-behind path uses for this butler (see
            ``MemoryModule.register_tools``'s ``effective_catalog_source_schema``).
        batch_size: Max rows to backfill/reconcile per table per call
            (default 200).

    Returns:
        Dict with ``facts_backfilled``, ``rules_backfilled``,
        ``facts_reconciled``, ``rules_reconciled``, ``authority_synced``, and
        ``source_schema``.
    """
    facts_backfilled = await _backfill_facts_to_catalog(
        pool, source_schema=source_schema, limit=batch_size
    )
    rules_backfilled = await _backfill_rules_to_catalog(
        pool, source_schema=source_schema, limit=batch_size
    )
    facts_reconciled = await _reconcile_facts_catalog_disownment(
        pool, source_schema=source_schema, limit=batch_size
    )
    rules_reconciled = await _reconcile_rules_catalog_disownment(
        pool, source_schema=source_schema, limit=batch_size
    )
    authority_synced = 0
    for source_table in ("facts", "rules"):
        authority_synced += await _sync_catalog_authority(
            pool, source_schema=source_schema, source_table=source_table, limit=batch_size
        )
    return {
        "source_schema": source_schema,
        "facts_backfilled": facts_backfilled,
        "rules_backfilled": rules_backfilled,
        "facts_reconciled": facts_reconciled,
        "rules_reconciled": rules_reconciled,
        "authority_synced": authority_synced,
    }


async def get_catalog_drift_counts(
    pool: Pool,
    *,
    source_schema: str,
    memory_schema: str | None = None,
) -> dict[str, int]:
    """Return catalog health counts for one butler's ``source_schema`` rows.

    Powers the ``/api/memory/stats`` catalog-drift gauge (bu-5ud8p.4). Unlike
    ``_reconcile_facts_catalog_disownment``/``_reconcile_rules_catalog_disownment``,
    this is read-only and unbounded (a full count, not a bounded reconciliation
    batch) so the gauge reports true current health rather than a
    per-batch-window sample.

    Returns:
        Dict with:
        - ``live``: catalog rows still serving (``invalid_at IS NULL``).
        - ``stale``: catalog rows already marked stale (``invalid_at IS NOT
          NULL``) — disowned via the atomic cascade, a backfill/reconcile
          pass, or a prior sweep.
        - ``drifted``: live rows (``invalid_at IS NULL``) whose source
          fact/rule is gone, forgotten, or terminal — i.e. exactly what the
          next reverse-reconciliation pass would mark stale. Non-zero means
          the catalog is currently serving disowned memories; it should
          trend toward zero as the backfill job's reconciliation phase runs.

    This endpoint fans out across every butler pool (``GET
    /api/memory/stats``), so a single combined query (via ``FILTER``) keeps
    the round-trip count per pool at one instead of four.

    ``memory_schema`` is supplied by dashboard callers with schema-scoped
    pools so the canonical local fact/rule tables cannot fall through to
    same-named public relations after lifecycle loss.
    """
    facts_relation = _memory_relation("fact", memory_schema)
    rules_relation = _memory_relation("rule", memory_schema)
    row = await pool.fetchrow(
        f"""
        SELECT
            count(*) FILTER (WHERE mc.invalid_at IS NULL) AS live,
            count(*) FILTER (WHERE mc.invalid_at IS NOT NULL) AS stale,
            count(*) FILTER (
                WHERE mc.source_table = 'facts'
                  AND mc.invalid_at IS NULL
                  AND (f.id IS NULL OR f.validity NOT IN ('active', 'fading'))
            ) AS facts_drifted,
            count(*) FILTER (
                WHERE mc.source_table = 'rules'
                  AND mc.invalid_at IS NULL
                  AND (
                      r.id IS NULL
                      OR COALESCE(r.metadata ->> 'forgotten', 'false') = 'true'
                      OR (COALESCE(r.content_authority, '') NOT IN ('owner', 'owner_device')
                          AND r.endorsed_at IS NULL)
                  )
            ) AS rules_drifted
        FROM public.memory_catalog mc
        LEFT JOIN {facts_relation} f ON mc.source_table = 'facts' AND f.id = mc.source_id
        LEFT JOIN {rules_relation} r ON mc.source_table = 'rules' AND r.id = mc.source_id
        WHERE mc.source_schema = $1
        """,
        source_schema,
    )
    if not row:
        return {"live": 0, "stale": 0, "drifted": 0}
    return {
        "live": int(row["live"] or 0),
        "stale": int(row["stale"] or 0),
        "drifted": int(row["facts_drifted"] or 0) + int(row["rules_drifted"] or 0),
    }


# ---------------------------------------------------------------------------
# Public API — Storage
# ---------------------------------------------------------------------------


async def _lookup_episode_ttl_days(pool: Pool, retention_class: str) -> int:
    """Look up the TTL (in days) for an episode's retention_class from memory_policies.

    Falls back to ``_DEFAULT_EPISODE_TTL_DAYS`` if the table does not yet exist
    (e.g. before migration mem_019 is applied) or the class is not found.

    Args:
        pool: asyncpg connection pool.
        retention_class: The retention class to look up (e.g. 'transient').

    Returns:
        Number of days until the episode expires.
    """
    try:
        ttl = await pool.fetchval(
            "SELECT ttl_days FROM memory_policies WHERE retention_class = $1",
            retention_class,
        )
        if ttl is not None and isinstance(ttl, int) and ttl > 0:
            return ttl
    except Exception:
        pass  # table may not exist yet; fall through to default
    return _DEFAULT_EPISODE_TTL_DAYS


async def _stamp_authority(
    pool: Any,
    content_authority: str | None,
    authority_entity_id: uuid.UUID | None,
    routing_context: dict[str, Any] | None = None,
) -> ContentAuthority:
    """Return the authority to stamp on a write.

    An explicit ``content_authority`` is honoured only for server-internal
    callers that derived it themselves (consolidation); MCP-facing tools never
    expose the argument.  Otherwise it is derived from the routing context.
    Under an exposed goal lineage an explicit owner-class authority is refused
    (RFC 0038 D6).
    """
    if content_authority is not None:
        refuse_owner_authority_under_exposure(content_authority)
        authority = ContentAuthority(validate_authority(content_authority), authority_entity_id)
    else:
        authority = await resolve_content_authority(pool, routing_context)
    source = carried_source()
    if source is None:
        return authority
    return successor_authority(authority, source.content_authority, source.authority_entity_id)


async def store_episode(
    pool: Pool,
    content: str,
    butler: str,
    embedding_engine: EmbeddingEngine,
    *,
    session_id: uuid.UUID | None = None,
    importance: float = 5.0,
    metadata: dict | None = None,
    tenant_id: str = "shared",
    request_id: str | None = None,
    retention_class: str = "transient",
    sensitivity: str = "normal",
    content_authority: str | None = None,
    authority_entity_id: uuid.UUID | None = None,
    routing_context: dict[str, Any] | None = None,
) -> uuid.UUID:
    """Store a raw episode from a butler runtime session.

    Generates both a semantic embedding and a full-text search vector for the
    content, then inserts a row into the ``episodes`` table.  The episode TTL
    is derived from the ``memory_policies`` table via the ``retention_class``
    (falls back to ``_DEFAULT_EPISODE_TTL_DAYS`` when the policy row is absent).

    Args:
        pool: asyncpg connection pool for the memory database.
        content: Raw episode text content.
        butler: Name of the source butler.
        embedding_engine: EmbeddingEngine instance for generating vectors.
        session_id: Optional UUID of the source runtime session.
        importance: Importance rating (default 5.0).
        metadata: Optional JSONB metadata dict.
        tenant_id: Tenant scope for multi-tenant isolation (default 'shared').
        request_id: Optional request trace ID for correlation.
        retention_class: Retention policy class (default 'transient').
        sensitivity: Data sensitivity classification (default 'normal').
        content_authority: Explicit server-derived authority; when omitted it is
            derived from ``routing_context`` (or the current runtime session's).
        authority_entity_id: Sender entity paired with an explicit authority.
        routing_context: Routing context of the originating session, for callers
            running outside that session's task (the Spawner's episode hook).

    Returns:
        The UUID of the newly created episode row.
    """
    authority = await _stamp_authority(
        pool, content_authority, authority_entity_id, routing_context
    )
    embedding = await embed_async(embedding_engine, content)
    search_text = preprocess_text(content)
    ttl_days = await _lookup_episode_ttl_days(pool, retention_class)
    expires_at = datetime.now(UTC) + timedelta(days=ttl_days)
    meta = metadata or {}
    async with pool.acquire() as conn:
        existing_episode_id = None
        if session_id is not None:
            existing_episode_id = await _find_existing_session_episode_id(
                conn,
                butler=butler,
                session_id=session_id,
                tenant_id=tenant_id,
            )

        if existing_episode_id is not None:
            await _update_episode_record(
                conn,
                episode_id=existing_episode_id,
                content=content,
                embedding=embedding,
                search_text=search_text,
                importance=importance,
                expires_at=expires_at,
                meta_json=meta,
                request_id=request_id,
                retention_class=retention_class,
                sensitivity=sensitivity,
                embedding_model_version=embedding_engine.model_name,
                authority=authority,
            )
            return existing_episode_id

        episode_id = uuid.uuid4()
        await _insert_episode_record(
            conn,
            episode_id=episode_id,
            butler=butler,
            session_id=session_id,
            content=content,
            embedding=embedding,
            search_text=search_text,
            importance=importance,
            expires_at=expires_at,
            meta_json=meta,
            tenant_id=tenant_id,
            request_id=request_id,
            retention_class=retention_class,
            sensitivity=sensitivity,
            embedding_model_version=embedding_engine.model_name,
            authority=authority,
        )
        return episode_id


async def _find_existing_session_episode_id(
    conn,
    *,
    butler: str,
    session_id: uuid.UUID,
    tenant_id: str,
) -> uuid.UUID | None:
    """Return the canonical episode row for a runtime session when one exists."""
    row = await conn.fetchrow(
        "SELECT id FROM episodes"
        " WHERE butler = $1 AND session_id = $2 AND tenant_id = $3"
        " ORDER BY created_at DESC LIMIT 1",
        butler,
        session_id,
        tenant_id,
    )
    if row is None:
        return None
    return row["id"]


async def _insert_episode_record(
    conn,
    *,
    episode_id: uuid.UUID,
    butler: str,
    session_id: uuid.UUID | None,
    content: str,
    embedding: list[float],
    search_text: str,
    importance: float,
    expires_at: datetime,
    meta_json: Any,
    tenant_id: str,
    request_id: str | None,
    retention_class: str,
    sensitivity: str,
    embedding_model_version: str = "unknown",
    authority: ContentAuthority | None = None,
) -> None:
    sql = f"""
        INSERT INTO episodes (id, butler, session_id, content, embedding, search_vector,
                              importance, expires_at, metadata, tenant_id, request_id,
                              retention_class, sensitivity, embedding_model_version,
                              content_authority, authority_entity_id,
                              taint_goal_id, taint_invocation_id)
        VALUES ($1, $2, $3, $4, $5, {tsvector_sql("$6")}, $7, $8, $9, $10, $11, $12, $13, $14,
                $15, $16, $17, $18)
    """
    await conn.execute(
        sql,
        episode_id,
        butler,
        session_id,
        content,
        str(embedding),
        search_text,
        importance,
        expires_at,
        with_custody_provenance(meta_json, authority),
        tenant_id,
        request_id,
        retention_class,
        sensitivity,
        embedding_model_version,
        authority.authority if authority else None,
        authority.entity_id if authority else None,
        *taint_stamp(),
    )


async def _update_episode_record(
    conn,
    *,
    episode_id: uuid.UUID,
    content: str,
    embedding: list[float],
    search_text: str,
    importance: float,
    expires_at: datetime,
    meta_json: Any,
    request_id: str | None,
    retention_class: str,
    sensitivity: str,
    embedding_model_version: str = "unknown",
    authority: ContentAuthority | None = None,
) -> None:
    sql = f"""
        UPDATE episodes
        SET content = $2,
            embedding = $3,
            search_vector = {tsvector_sql("$4")},
            importance = $5,
            expires_at = $6,
            metadata = $7,
            request_id = COALESCE($8, request_id),
            retention_class = $9,
            sensitivity = $10,
            embedding_model_version = $11,
            content_authority = $12,
            authority_entity_id = $13,
            taint_goal_id = COALESCE($14, taint_goal_id),
            taint_invocation_id = COALESCE($15, taint_invocation_id)
        WHERE id = $1
    """
    await conn.execute(
        sql,
        episode_id,
        content,
        str(embedding),
        search_text,
        importance,
        expires_at,
        with_custody_provenance(meta_json, authority),
        request_id,
        retention_class,
        sensitivity,
        embedding_model_version,
        authority.authority if authority else None,
        authority.entity_id if authority else None,
        *taint_stamp(),
    )


async def _resolve_write_provenance_with_conn(
    conn,
    embedding_engine: EmbeddingEngine,
    *,
    source_butler: str | None,
    source_episode_id: uuid.UUID | None,
    tenant_id: str,
    request_id: str | None,
    now: datetime | None = None,
) -> tuple[str | None, uuid.UUID | None]:
    """Infer butler/session provenance for runtime-backed writes."""
    effective_source_butler = source_butler or get_current_runtime_butler_name()
    effective_source_episode_id = source_episode_id

    if effective_source_episode_id is not None:
        return effective_source_butler, effective_source_episode_id

    runtime_session_id = get_current_runtime_session_id()
    if not effective_source_butler or not runtime_session_id:
        return effective_source_butler, None

    try:
        session_uuid = uuid.UUID(runtime_session_id)
    except (TypeError, ValueError):
        return effective_source_butler, None

    existing_episode_id = await _find_existing_session_episode_id(
        conn,
        butler=effective_source_butler,
        session_id=session_uuid,
        tenant_id=tenant_id,
    )
    if existing_episode_id is not None:
        return effective_source_butler, existing_episode_id

    if get_current_runtime_trigger_source() == "schedule:consolidation":
        return effective_source_butler, None

    placeholder_authority = await resolve_content_authority(conn)
    placeholder_now = now or datetime.now(UTC)
    ttl_days = _DEFAULT_EPISODE_TTL_DAYS
    expires_at = placeholder_now + timedelta(days=ttl_days)
    placeholder_embedding = await _provenance_placeholder_embedding(embedding_engine)
    placeholder_search_text = preprocess_text(_RUNTIME_PROVENANCE_PLACEHOLDER)
    episode_id = uuid.uuid4()
    await _insert_episode_record(
        conn,
        episode_id=episode_id,
        butler=effective_source_butler,
        session_id=session_uuid,
        content=_RUNTIME_PROVENANCE_PLACEHOLDER,
        embedding=placeholder_embedding,
        search_text=placeholder_search_text,
        importance=0.0,
        expires_at=expires_at,
        meta_json={"provenance_placeholder": True},
        tenant_id=tenant_id,
        request_id=request_id,
        retention_class="transient",
        sensitivity="normal",
        embedding_model_version=embedding_engine.model_name,
        authority=placeholder_authority,
    )
    return effective_source_butler, episode_id


async def resolve_write_provenance(
    pool: Pool,
    embedding_engine: EmbeddingEngine,
    *,
    source_butler: str | None = None,
    source_episode_id: uuid.UUID | None = None,
    tenant_id: str = "shared",
    request_id: str | None = None,
) -> tuple[str | None, uuid.UUID | None]:
    """Resolve write provenance using current runtime context when available."""
    async with pool.acquire() as conn:
        return await _resolve_write_provenance_with_conn(
            conn,
            embedding_engine,
            source_butler=source_butler,
            source_episode_id=source_episode_id,
            tenant_id=tenant_id,
            request_id=request_id,
        )


async def _insert_fact_record(
    conn,
    *,
    fact_id: uuid.UUID,
    subject: str,
    predicate: str,
    content: str,
    embedding: list[float],
    search_text: str,
    importance: float,
    decay_rate: float,
    permanence: str,
    source_butler: str | None,
    source_episode_id: uuid.UUID | None,
    supersedes_id: uuid.UUID | None,
    scope: str,
    now: datetime,
    tags_json: Any,
    meta_json: Any,
    entity_id: uuid.UUID | None,
    object_entity_id: uuid.UUID | None,
    fact_valid_at: datetime | None,
    tenant_id: str,
    request_id: str | None,
    idempotency_key: str | None,
    retention_class: str,
    sensitivity: str,
    embedding_model_version: str = "unknown",
    authority: ContentAuthority | None = None,
    confidence: float = 1.0,
    validity: str = "active",
) -> None:
    """Insert a single fact row into the ``facts`` table.

    Extracted from :func:`store_fact` to eliminate the near-duplicate INSERT
    block required for inverse / symmetric edge facts.  All parameters map
    directly to ``facts`` columns; the caller is responsible for computing the
    correct values (including any entity swaps for inverse facts).

    Args:
        conn: asyncpg connection inside an open transaction.
        fact_id: UUID for the new fact row.
        subject: Human-readable subject label.
        predicate: Predicate string.
        content: Human-readable content / object label.
        embedding: Pre-computed semantic embedding vector.
        search_text: Pre-processed full-text search string.
        importance: Importance score.
        decay_rate: Memory decay rate derived from *permanence*.
        permanence: Permanence level string (e.g. ``'standard'``).
        source_butler: Name of the originating butler, or ``None``.
        source_episode_id: Source episode UUID, or ``None``.
        supersedes_id: UUID of the fact being superseded, or ``None``.
        scope: Fact scope string (e.g. ``'global'``).
        now: Timestamp used for ``created_at``, ``last_confirmed_at``, and
            ``observed_at``.
        tags_json: Tags list (passed directly to asyncpg JSONB codec).
        meta_json: Metadata dict (passed directly to asyncpg JSONB codec).
        entity_id: Subject entity UUID, or ``None``.
        object_entity_id: Object entity UUID (edge-facts only), or ``None``.
        fact_valid_at: Temporal validity timestamp, or ``None`` for property facts.
        tenant_id: Tenant scope string.
        request_id: Optional request trace ID.
        idempotency_key: Deduplication key for temporal facts, or ``None``.
        retention_class: Retention policy class string.
        sensitivity: Data sensitivity classification string.
        embedding_model_version: Model name used to produce the embedding vector.
        authority: Server-derived content authority to stamp, or ``None`` (legacy).
        confidence: Base confidence in ``[0, 1]`` (default 1.0).
        validity: Initial validity, ``'active'`` or ``'candidate'`` (held, not asserted).
    """
    sql = f"""
        INSERT INTO facts (
            id, subject, predicate, content, embedding, search_vector,
            importance, confidence, decay_rate, permanence, source_butler,
            source_episode_id, supersedes_id, validity, scope,
            created_at, last_confirmed_at, tags, metadata, entity_id,
            object_entity_id, valid_at, tenant_id, request_id,
            idempotency_key, observed_at, retention_class, sensitivity,
            embedding_model_version, content_authority, authority_entity_id,
            taint_goal_id, taint_invocation_id
        )
        VALUES (
            $1, $2, $3, $4, $5, {tsvector_sql("$6")},
            $7, $8, $9, $10, $11,
            $12, $13, $32, $14,
            $15, $15, $16, $17, $18,
            $19, $20, $21, $22,
            $23, $24, $25, $26,
            $27, $28, $29,
            $30, $31
        )
    """
    await conn.execute(
        sql,
        fact_id,
        subject,
        predicate,
        content,
        str(embedding),
        search_text,
        importance,
        confidence,
        decay_rate,
        permanence,
        source_butler,
        source_episode_id,
        supersedes_id,
        scope,
        now,
        tags_json,
        with_custody_provenance(meta_json, authority),
        entity_id,
        object_entity_id,
        fact_valid_at,
        tenant_id,
        request_id,
        idempotency_key,
        now,  # observed_at = insertion time
        retention_class,
        sensitivity,
        embedding_model_version,
        authority.authority if authority else None,
        authority.entity_id if authority else None,
        *taint_stamp(),
        validity,
    )


async def store_fact(
    pool: Pool,
    subject: str,
    predicate: str,
    content: str,
    embedding_engine: EmbeddingEngine,
    *,
    importance: float = 5.0,
    confidence: float = 1.0,
    permanence: str = "standard",
    scope: str = "global",
    tags: list[str] | None = None,
    source_butler: str | None = None,
    source_episode_id: uuid.UUID | None = None,
    metadata: dict | None = None,
    entity_id: uuid.UUID | None = None,
    object_entity_id: uuid.UUID | None = None,
    valid_at: datetime | None = None,
    tenant_id: str = "shared",
    request_id: str | None = None,
    idempotency_key: str | None = None,
    expected_supersedes_id: uuid.UUID | None = None,
    refuse_if_current: bool = False,
    retention_class: str = "operational",
    sensitivity: str = "normal",
    enable_shared_catalog: bool = False,
    source_schema: str | None = None,
    enforce_consolidation_edge_allowlist: bool = False,
    consolidation_edge_classification: str | None = None,
    content_authority: str | None = None,
    authority_entity_id: uuid.UUID | None = None,
    transaction_guard: Callable[[Any], Awaitable[None]] | None = None,
    validity: str = "active",
) -> dict:
    """Store a distilled fact with optional supersession.

    If ``entity_id`` is provided the fact is anchored to a resolved entity.
    Uniqueness and supersession use ``(entity_id, scope, predicate)``; the
    ``subject`` field is still stored as a human-readable label.

    If ``object_entity_id`` is also provided, the fact represents a directed
    edge from ``entity_id`` (subject) to ``object_entity_id`` (object).
    Uniqueness and supersession use
    ``(entity_id, object_entity_id, scope, predicate)``.

    If ``entity_id`` is omitted (backward compatible), uniqueness and
    supersession use ``(subject, predicate)`` as before.

    If an active fact matching the key already exists **and both the new and
    old facts are property facts** (``valid_at IS NULL``), the old fact is
    superseded:

    1. Set the old fact's ``validity`` to ``'superseded'``.
    2. Link the new fact to the old one via ``supersedes_id``.
    3. Create a ``memory_links`` row with ``relation='supersedes'``.

    Temporal facts (``valid_at IS NOT NULL``) never supersede each other or
    property facts.  A new temporal fact always coexists as an additional
    active row.  Similarly, a new property fact (``valid_at IS NULL``) will
    supersede only another property fact with the same key — it leaves any
    existing temporal facts untouched.

    Args:
        entity_id: Optional UUID of an existing entity row.  When provided
            the entity must exist; a ``ValueError`` is raised otherwise.
        object_entity_id: Optional UUID of a target entity for edge-facts.
            When provided the entity must exist; a ``ValueError`` is raised
            otherwise.  ``entity_id`` must also be set.
        valid_at: Optional wall-clock time the fact was true.  Defaults to
            ``None`` (property fact).  Pass an explicit datetime to create a
            temporal fact; multiple temporal facts with different ``valid_at``
            values coexist as active facts without superseding each other.
        tenant_id: Tenant scope for multi-tenant isolation (default 'shared').
            Supersession checks are scoped to the same tenant_id.
        request_id: Optional request trace ID for correlation.
        idempotency_key: Optional dedup key for temporal facts.  When omitted
            and ``valid_at`` is set, a key is auto-generated as a SHA-256 hash
            (32 hex chars) of ``(entity_id, object_entity_id, scope, predicate,
            valid_at, source_episode_id)``.  A write with the same
            ``(tenant_id, idempotency_key)`` is a no-op; the existing fact's ID
            is returned instead.  Property facts (``valid_at IS NULL``) always
            have ``idempotency_key = NULL`` and use supersession instead.
        expected_supersedes_id: Optional optimistic-concurrency guard for a
            property-fact update.  When set, the current fact matching the
            supersession identity key must have this exact ID.  The check and
            supersession happen in the same transaction; otherwise a
            ``StaleSupersessionTargetError`` (a ``ValueError`` subclass) is
            raised and no fact is written.
        refuse_if_current: Raise ``StaleSupersessionTargetError`` and write nothing if a
            current fact matches the supersession identity key. For an edit of a named row
            that the key cannot find; the default keeps ordinary supersession.
        retention_class: Retention policy class for the fact (default
            'operational').  Controls lifecycle management behaviour.
        sensitivity: Data sensitivity classification (default 'normal').
            Use 'pii' for personally-identifiable information, etc.
        enable_shared_catalog: When True, write a summary row to
            ``public.memory_catalog`` after the canonical fact is stored.
            Catalog write failure is logged as a warning and does NOT block
            the canonical write.  Defaults to False.
        source_schema: The butler schema name used as ``source_schema`` in the
            catalog row (e.g. ``'health'``).  Required when
            ``enable_shared_catalog=True``; ignored otherwise.
        enforce_consolidation_edge_allowlist: Restrict an edge emitted by the
            consolidation executor to the owner-approved local narrative
            allowlist. Generic callers retain the default ``False`` behavior.
        consolidation_edge_classification: The executor's local classification
            for a consolidation edge. A missing or mismatched classification
            is rejected before any storage work begins.
        transaction_guard: Optional same-connection admission check. It runs
            as the first action inside the canonical fact transaction, before
            provenance or fact writes. Any error propagates and rolls back that
            transaction. Expensive embedding work finishes before this check.
        confidence: Base confidence in ``[0, 1]`` for the fact (and any inverse
            edge it creates). Defaults to 1.0; deterministic writers with an
            evidence-derived confidence pass it here so decay starts from it.
        validity: Initial validity, ``'active'`` (default) or ``'candidate'``. A candidate is
            held, not asserted: every reader that selects ``validity = 'active'`` (series,
            projections, recall) skips it, and its idempotency key still dedupes redelivery.

    Returns:
        A dict with:
        - ``"id"``: UUID of the newly created (or pre-existing, idempotent) fact.
        - ``"supersedes_id"``: UUID of the superseded fact, or ``None``.
        - ``"suggestions"``: list of ``{"predicate": str, "description": str | None}``
          dicts of registered predicates similar to the novel predicate, or absent
          when the predicate was found in the registry or no close matches exist.
    """
    if enforce_consolidation_edge_allowlist and object_entity_id is not None:
        _validate_consolidation_narrative_edge(predicate, consolidation_edge_classification)
    if not 0.0 <= confidence <= 1.0:
        raise ValueError(f"confidence must be within [0, 1], got {confidence!r}")
    if validity not in ("active", "candidate"):
        raise ValueError(f"validity must be 'active' or 'candidate', got {validity!r}")

    authority = await _stamp_authority(pool, content_authority, authority_entity_id)
    fact_id = uuid.uuid4()
    searchable = f"{subject} {predicate} {content}"
    embedding = await embed_async(embedding_engine, searchable)
    search_text = preprocess_text(searchable)
    decay_rate = validate_permanence(permanence)
    now = datetime.now(UTC)
    # valid_at IS NULL means property fact; valid_at IS NOT NULL means temporal fact.
    # Preserve NULL when omitted — do NOT default to now().
    fact_valid_at = valid_at  # None → property fact, datetime → temporal fact
    tags_json = tags or []
    meta_json = metadata or {}

    # Lifecycle warning populated inside the transaction block when the predicate
    # is deprecated; included in the return dict after the block exits.
    _deprecation_warning: str | None = None

    # IDs of facts superseded by this write (forward + inverse edge facts).
    # Collected inside the transaction and used after commit to cascade the
    # supersession to public.memory_catalog (mark those entries stale).
    superseded_ids: list[uuid.UUID] = []

    async with pool.acquire() as conn:
        async with conn.transaction():
            if transaction_guard is not None:
                await transaction_guard(conn)
            source_butler, source_episode_id = await _resolve_write_provenance_with_conn(
                conn,
                embedding_engine,
                source_butler=source_butler,
                source_episode_id=source_episode_id,
                tenant_id=tenant_id,
                request_id=request_id,
                now=now,
            )

            # Determine idempotency_key for temporal facts after provenance is
            # finalized, since source_episode_id participates in the tuple.
            # Property facts (valid_at IS NULL) must NOT get an idempotency key —
            # they use the existing supersession mechanism instead.
            effective_idempotency_key: str | None = None
            if fact_valid_at is not None:
                if idempotency_key is not None:
                    effective_idempotency_key = idempotency_key
                else:
                    effective_idempotency_key = _generate_temporal_idempotency_key(
                        entity_id,
                        object_entity_id,
                        scope,
                        predicate,
                        fact_valid_at,
                        source_episode_id,
                    )

            # Validate entity_id when provided.
            # D7: fetch entity_type in the same query as the existence check — no extra round-trip.
            _subject_entity_type: str | None = None
            if entity_id is not None:
                _entity_row = await conn.fetchrow(
                    "SELECT id, entity_type FROM public.entities WHERE id = $1",
                    entity_id,
                )
                if _entity_row is None:
                    raise ValueError(f"entity_id {entity_id!r} does not exist in entities table")
                _subject_entity_type = _entity_row["entity_type"]

            # Validate object_entity_id when provided.
            # D7: fetch entity_type in the same query as the existence check.
            _object_entity_type: str | None = None
            if object_entity_id is not None:
                if entity_id is None:
                    raise ValueError(
                        "object_entity_id requires entity_id to be set (edge-facts "
                        "need both subject and object entities)"
                    )
                if entity_id == object_entity_id:
                    raise ValueError(
                        "Self-referencing edges are not allowed: "
                        "entity_id and object_entity_id must differ"
                    )
                _obj_entity_row = await conn.fetchrow(
                    "SELECT id, entity_type FROM public.entities WHERE id = $1",
                    object_entity_id,
                )
                if _obj_entity_row is None:
                    raise ValueError(
                        f"object_entity_id {object_entity_id!r} does not exist in entities table"
                    )
                _object_entity_type = _obj_entity_row["entity_type"]

            # Alias resolution: before registry enforcement, check whether the
            # predicate name matches an alias for a canonical predicate.  If it
            # does, silently rewrite predicate to the canonical name so that all
            # subsequent logic (enforcement, supersession, auto-registration,
            # usage tracking) operates on the canonical predicate.
            # Best-effort: if the aliases column does not exist yet (pre-mem_025
            # environment) the query will raise; we catch and skip resolution.
            _resolved_from: str | None = None
            try:
                # Savepoint protects the outer transaction: if the aliases column
                # does not exist yet (pre-mem_025), the query fails but the
                # savepoint rolls back cleanly, keeping the transaction usable.
                async with conn.transaction():
                    _alias_row = await conn.fetchrow(
                        "SELECT name FROM predicate_registry WHERE $1 = ANY(aliases)",
                        predicate,
                    )
                    if _alias_row is not None:
                        _resolved_from = predicate
                        predicate = _alias_row["name"]
            except Exception:
                # Pre-migration environment — aliases column absent. Skip.
                logger.debug(
                    "Alias resolution skipped (pre-mem_025 environment or unexpected error).",
                    exc_info=True,
                )

            # Registry enforcement: look up predicate flags and enforce constraints.
            # D1: single cached query inside the existing transaction, PK lookup on
            # a small table (~100 rows), overhead negligible vs. embedding computation.
            # Also fetch lifecycle columns (status, superseded_by) added in mem_023.
            # COALESCE(status, 'active') guards against NULL in case a row predates
            # the migration (status column exists but row was inserted before DEFAULT
            # took effect, which is not possible given NOT NULL DEFAULT, but kept as
            # a defensive measure). Test mocks without status use .get() below.
            # D7: also fetch expected_subject_type and expected_object_type for soft
            # type validation (warnings, not errors).
            _registry_row = await conn.fetchrow(
                "SELECT is_edge, is_temporal,"
                " COALESCE(status, 'active') AS status,"
                " superseded_by,"
                " expected_subject_type, expected_object_type,"
                " inverse_of, is_symmetric"
                " FROM predicate_registry WHERE name = $1",
                predicate,
            )
            _predicate_is_novel = _registry_row is None
            _type_warnings: list[str] = []
            if _registry_row is not None:
                if _registry_row["is_edge"] and object_entity_id is None:
                    raise ValueError(
                        f"Predicate {predicate!r} is registered as an edge predicate "
                        f"(is_edge=true) and requires object_entity_id to be set. "
                        f"Call memory_entity_resolve(identifier=<target_name>) to resolve "
                        f"the target entity, then retry with object_entity_id."
                    )
                if _registry_row["is_temporal"] and valid_at is None:
                    raise ValueError(
                        f"Predicate {predicate!r} is registered as a temporal predicate "
                        f"(is_temporal=true) and requires valid_at to be set. "
                        f"Omitting valid_at would cause supersession to destroy previous "
                        f"records for this predicate. Provide an ISO-8601 valid_at "
                        f"timestamp for when this fact was true."
                    )
                # Lifecycle: build deprecation warning for deprecated predicates.
                # The write still succeeds — warning is attached to the response.
                # Use .get() for backward-compatibility with mocked test fixtures that
                # only include is_edge/is_temporal; the COALESCE in SQL handles real DBs.
                _predicate_status = _registry_row.get("status", "active") or "active"
                if _predicate_status == "deprecated":
                    _superseded_by = _registry_row.get("superseded_by")
                    if _superseded_by:
                        _deprecation_warning = (
                            f"Predicate {predicate!r} is deprecated. "
                            f"Use {_superseded_by!r} instead."
                        )
                    else:
                        _deprecation_warning = (
                            f"Predicate {predicate!r} is deprecated and has no "
                            f"direct replacement. Consider using a domain-specific "
                            f"predicate from the registry."
                        )

                # D7: Soft domain/range type validation.
                # NULL expected types skip validation; mismatches produce warnings, not errors.
                _exp_subject_type = _registry_row["expected_subject_type"]
                _exp_object_type = _registry_row["expected_object_type"]

                if (
                    _exp_subject_type is not None
                    and _subject_entity_type is not None
                    and _subject_entity_type != _exp_subject_type
                ):
                    _type_warnings.append(
                        f"Subject type mismatch for predicate {predicate!r}: "
                        f"expected '{_exp_subject_type}' but subject entity has "
                        f"entity_type='{_subject_entity_type}'. "
                        f"The fact has been stored; this is a soft warning."
                    )

                if (
                    _exp_object_type is not None
                    and _object_entity_type is not None
                    and _object_entity_type != _exp_object_type
                ):
                    _type_warnings.append(
                        f"Object type mismatch for predicate {predicate!r}: "
                        f"expected '{_exp_object_type}' but object entity has "
                        f"entity_type='{_object_entity_type}'. "
                        f"The fact has been stored; this is a soft warning."
                    )

            # D3: Fuzzy matching — for novel predicates (not found in registry),
            # compute suggestions inside the same transaction to reuse the connection.
            _fuzzy_suggestions: list[dict] = []
            if _predicate_is_novel:
                _fuzzy_suggestions = await _fuzzy_match_predicates(conn, predicate)
                if scope == "lifestyle":
                    suggested = ", ".join(str(item["predicate"]) for item in _fuzzy_suggestions)
                    hint = f" Closest registered predicates: {suggested}." if suggested else ""
                    raise ValueError(
                        f"Lifestyle predicate {predicate!r} is not registered.{hint} "
                        "Use the Lifestyle memory taxonomy instead of creating a new predicate."
                    )

            # Guard: reject facts that embed entity UUIDs in content without
            # using object_entity_id.  This catches the common mistake of
            # encoding a relationship target as freeform text instead of a
            # proper edge-fact link.
            if object_entity_id is None and re.search(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                content,
                re.IGNORECASE,
            ):
                embedded_uuid = re.search(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    content,
                    re.IGNORECASE,
                ).group()  # type: ignore[union-attr]
                raise ValueError(
                    f"content contains an embedded UUID ({embedded_uuid}) but "
                    f"object_entity_id is not set. If this fact describes a "
                    f"relationship between entities, pass the target entity's UUID "
                    f"as object_entity_id instead of embedding it in content. "
                    f"Call memory_entity_resolve(identifier=<name>) to resolve "
                    f"the target entity first."
                )

            # Idempotency check for temporal facts.
            # If a fact with the same (tenant_id, idempotency_key) already exists,
            # return its ID as a no-op.  Property facts skip this path entirely.
            if effective_idempotency_key is not None:
                existing_idem_id = await conn.fetchval(
                    "SELECT id FROM facts WHERE tenant_id = $1 AND idempotency_key = $2",
                    tenant_id,
                    effective_idempotency_key,
                )
                if existing_idem_id is not None:
                    # Return early with a dict — same shape as the non-idempotent path.
                    # Novel-predicate suggestions are omitted for idempotent hits (the
                    # fact already exists; no new guidance is needed).
                    return {"id": existing_idem_id, "supersedes_id": None}

            # The inverse fact's embedding is computed before any lock below: an encode can
            # queue behind others on the engine lock, and it must not do so while holding
            # FOR KEY SHARE on entities, gap reservations or superseded-row locks.
            _inverse_predicate: str | None = None
            _inv_searchable = ""
            _inv_embedding: list[float] | None = None
            if _registry_row is not None and entity_id is not None and object_entity_id is not None:
                if _registry_row.get("is_symmetric"):
                    _inverse_predicate = predicate
                else:
                    _inverse_predicate = _registry_row.get("inverse_of") or None
                if _inverse_predicate is not None:
                    # The inverse swaps labels: the object label is its subject.
                    _inv_searchable = f"{content} {_inverse_predicate} {subject}"
                    _inv_embedding = await embed_async(embedding_engine, _inv_searchable)

            # Lock order: entities before facts, as merge, rebind, forget and delete take
            # them. A supersede that took its fact first would then wait on the entity for
            # the insert's foreign key, in a cycle with any of them. FOR KEY SHARE is that
            # foreign key's own lock, so writers never wait on each other here. A temporal
            # fact takes no fact-row lock, but its insert still waits on the entity for that
            # key, so it takes the lock first too and is judged by the same refusal.
            if entity_id is not None:
                _locked = await conn.fetch(
                    "SELECT id, metadata FROM public.entities WHERE id = ANY($1::uuid[]) "
                    "ORDER BY id FOR KEY SHARE",
                    sorted({entity_id, object_entity_id} - {None}, key=str),
                )
                # The validation above ran before this lock, so a delete or merge that
                # held the row meanwhile has committed by now. Judge the locked rows.
                _refuse_dead_entities(_locked, {entity_id, object_entity_id} - {None})

            # Mirrored writes reserve both closure pairs before taking fact-row
            # locks. Reciprocal writers must share one lock order, not first lock
            # their respective forward pair and then wait on each other's inverse.
            _gap_closure_allowed = True
            if (
                _inverse_predicate is not None
                and entity_id is not None
                and object_entity_id is not None
            ):
                _gap_closure_allowed = await knowledge_gaps.reserve_gap_pairs(
                    conn, [(entity_id, predicate), (object_entity_id, _inverse_predicate)]
                )

            # Supersession applies only to property facts (valid_at IS NULL).
            # Temporal facts (valid_at IS NOT NULL) always coexist as independent
            # active rows regardless of predicate_registry.is_temporal.
            skip_supersession = fact_valid_at is not None

            # RFC 0031 (bu-8cdl1.8 Slice 2): resolved lazily, once, only when
            # this call actually touches an edge-fact (entity_id AND
            # object_entity_id both set) -- the overwhelming majority of
            # store_fact() calls are non-edge property/temporal facts and
            # must not pay for an extra round-trip.
            _graph_schema: str | None = None

            async def _resolve_graph_schema() -> str:
                nonlocal _graph_schema
                if _graph_schema is None:
                    _graph_schema = await conn.fetchval("SELECT current_schema()")
                return _graph_schema

            supersedes_id = None
            if skip_supersession and (expected_supersedes_id is not None or refuse_if_current):
                raise ValueError(
                    "expected_supersedes_id or refuse_if_current cannot be used for a temporal fact"
                )
            if not skip_supersession:
                if _inverse_predicate is not None:
                    # Lock the current mirrored rows in one stable order before either
                    # supersession. A retraction that got there first must be observed
                    # as retracted, rather than overwritten using a stale snapshot.
                    await conn.fetch(
                        "SELECT id FROM facts WHERE tenant_id = $1 AND scope = $2 "
                        "AND valid_at IS NULL AND validity IN ('active', 'fading') AND "
                        "((entity_id = $3 AND object_entity_id = $4 AND predicate = $5) "
                        "OR (entity_id = $4 AND object_entity_id = $3 AND predicate = $6)) "
                        "ORDER BY id FOR UPDATE",
                        tenant_id,
                        scope,
                        entity_id,
                        object_entity_id,
                        predicate,
                        _inverse_predicate,
                    )
                # Check for an existing *property* active fact using the appropriate key.
                # Only consider rows with valid_at IS NULL (property facts).
                # Supersession is always scoped to the same tenant_id.
                # 'fading' facts are still the live/current value for a predicate
                # (low confidence, not yet retired) — they must be found here so a
                # fresh write supersedes them instead of leaving an orphaned fading
                # row alongside a brand-new active one for the same predicate.
                if object_entity_id is not None:
                    # Edge-fact: keyed on (tenant_id, entity_id, object_entity_id, scope, predicate)
                    existing = await conn.fetchrow(
                        "SELECT id, content_authority FROM facts "
                        "WHERE tenant_id = $1 AND entity_id = $2 AND object_entity_id = $3 "
                        "AND scope = $4 AND predicate = $5 "
                        "AND validity IN ('active', 'fading') AND valid_at IS NULL"
                        + (" FOR UPDATE" if expected_supersedes_id is not None else ""),
                        tenant_id,
                        entity_id,
                        object_entity_id,
                        scope,
                        predicate,
                    )
                elif entity_id is not None:
                    # Property-fact: keyed on (tenant_id, entity_id, scope, predicate)
                    existing = await conn.fetchrow(
                        "SELECT id, content_authority FROM facts "
                        "WHERE tenant_id = $1 AND entity_id = $2 AND object_entity_id IS NULL "
                        "AND scope = $3 AND predicate = $4 "
                        "AND validity IN ('active', 'fading') AND valid_at IS NULL"
                        + (" FOR UPDATE" if expected_supersedes_id is not None else ""),
                        tenant_id,
                        entity_id,
                        scope,
                        predicate,
                    )
                else:
                    existing = await conn.fetchrow(
                        "SELECT id, content_authority FROM facts "
                        "WHERE tenant_id = $1 AND entity_id IS NULL "
                        "AND subject = $2 AND predicate = $3 "
                        "AND validity IN ('active', 'fading') AND valid_at IS NULL"
                        + (" FOR UPDATE" if expected_supersedes_id is not None else ""),
                        tenant_id,
                        subject,
                        predicate,
                    )

                current_id = existing["id"] if existing else None
                if expected_supersedes_id is not None and current_id != expected_supersedes_id:
                    current = f"; the current row is {current_id}" if current_id else ""
                    raise StaleSupersessionTargetError(
                        f"expected supersession target {expected_supersedes_id!r} "
                        f"is no longer current{current}"
                    )
                if refuse_if_current and current_id is not None:
                    raise StaleSupersessionTargetError(
                        f"this fact is no longer current; the current row is {current_id}"
                    )

                if existing:
                    if is_owner_class(existing["content_authority"]) and authority.authority in (
                        "third_party",
                        "mixed",
                    ):
                        raise OwnerAuthoredSupersessionError(
                            "A non-owner-authored fact cannot supersede an owner-authored fact; "
                            "store it under a distinct predicate or entity as an attributed report."
                        )
                    old_id = existing["id"]
                    supersedes_id = old_id
                    superseded_ids.append(old_id)
                    # Mark old fact as superseded and set invalid_at to record when
                    # it was known to be no longer true (i.e. when the new fact arrives).
                    await conn.execute(
                        "UPDATE facts SET validity = 'superseded', invalid_at = $2, dropped_at "
                        "= CASE WHEN validity IN ('superseded', 'expired') THEN dropped_at "
                        "ELSE $2 END WHERE id = $1",
                        old_id,
                        now,
                    )
                    if object_entity_id is not None:
                        # The superseded row is no longer current -- its
                        # projected edge must go with it in the same
                        # transaction (RFC 0031 write-behind contract), or a
                        # supersession would leave two live edges for the
                        # same conceptual relationship.
                        await entity_graph_edges.delete_entity_graph_edge(
                            conn,
                            source_schema=await _resolve_graph_schema(),
                            source_table="facts",
                            source_id=old_id,
                        )

            # Insert new fact — include idempotency_key and observed_at columns
            # added by migration mem_016.  Falls back gracefully on older schemas
            # because the columns have safe defaults (NULL and now()).
            await _insert_fact_record(
                conn,
                fact_id=fact_id,
                subject=subject,
                predicate=predicate,
                content=content,
                embedding=embedding,
                search_text=search_text,
                importance=importance,
                decay_rate=decay_rate,
                permanence=permanence,
                source_butler=source_butler,
                source_episode_id=source_episode_id,
                supersedes_id=supersedes_id,
                scope=scope,
                now=now,
                tags_json=tags_json,
                meta_json=meta_json,
                entity_id=entity_id,
                object_entity_id=object_entity_id,
                fact_valid_at=fact_valid_at,
                tenant_id=tenant_id,
                request_id=request_id,
                idempotency_key=effective_idempotency_key,
                retention_class=retention_class,
                sensitivity=sensitivity,
                embedding_model_version=embedding_engine.model_name,
                authority=authority,
                confidence=confidence,
                validity=validity,
            )

            # An owner question this fact answers moves to `answerable` in this same
            # transaction (bu-q7vx1q.9), so a rolled-back write never answers a gap.
            if _gap_closure_allowed:
                await knowledge_gaps.close_matching_gaps(
                    conn,
                    entity_id=entity_id,
                    predicate=predicate,
                    ref=f"fact:{fact_id}",
                    value=content,
                    authority=authority,
                )

            if entity_id is not None and object_entity_id is not None:
                # RFC 0031 (bu-8cdl1.8 Slice 2): project the entity-to-entity
                # edge in the same transaction as the canonical fact write --
                # a projection failure here fails this whole write, so the
                # graph can never silently diverge from `facts`.
                await entity_graph_edges.project_or_withhold_entity_graph_edge(
                    conn,
                    source_schema=await _resolve_graph_schema(),
                    source_table="facts",
                    source_id=fact_id,
                    subject_entity_id=entity_id,
                    predicate=predicate,
                    object_entity_id=object_entity_id,
                    sensitivity=sensitivity,
                )

            # Create supersedes link if applicable
            if supersedes_id:
                await conn.execute(
                    "INSERT INTO memory_links "
                    "(source_type, source_id, target_type, target_id, relation) "
                    "VALUES ('fact', $1, 'fact', $2, 'supersedes')",
                    fact_id,
                    supersedes_id,
                )

            # Auto-create inverse / mirrored facts for edge predicates.
            # Applies when:
            #   (a) The predicate is an edge fact (entity_id + object_entity_id both set).
            #   (b) The registry row signals inverse_of or is_symmetric.
            # The mirrored fact swaps (entity_id ↔ object_entity_id) and swaps
            # subject/content labels.  It is stored inside the same transaction.
            # Requires mem_025 migration to be applied (inverse_of and is_symmetric
            # columns must exist on predicate_registry).
            if _registry_row is not None and entity_id is not None and object_entity_id is not None:
                if _inverse_predicate is not None:
                    # Compute the inverse fact's idempotency key when applicable.
                    _inv_idem_key: str | None = None
                    if fact_valid_at is not None:
                        _inv_idem_key = _generate_temporal_idempotency_key(
                            object_entity_id,
                            entity_id,
                            scope,
                            _inverse_predicate,
                            fact_valid_at,
                            source_episode_id,
                        )
                        # Skip if inverse already exists (idempotent temporal).
                        _inv_exists = await conn.fetchval(
                            "SELECT id FROM facts WHERE tenant_id = $1 AND idempotency_key = $2",
                            tenant_id,
                            _inv_idem_key,
                        )
                        if _inv_exists is not None:
                            _inverse_predicate = None  # suppress insert below

                    if _inverse_predicate is not None:
                        # For property inverse facts check supersession too.
                        _inv_supersedes_id: uuid.UUID | None = None
                        if fact_valid_at is None:
                            _inv_existing = await conn.fetchrow(
                                "SELECT id FROM facts"
                                " WHERE tenant_id = $1"
                                " AND entity_id = $2 AND object_entity_id = $3"
                                " AND scope = $4 AND predicate = $5"
                                " AND validity IN ('active', 'fading') AND valid_at IS NULL",
                                tenant_id,
                                object_entity_id,
                                entity_id,
                                scope,
                                _inverse_predicate,
                            )
                            if _inv_existing:
                                _inv_old_id = _inv_existing["id"]
                                _inv_supersedes_id = _inv_old_id
                                superseded_ids.append(_inv_old_id)
                                await conn.execute(
                                    "UPDATE facts"
                                    " SET validity = 'superseded', "
                                    "invalid_at = $2, dropped_at = CASE WHEN "
                                    "validity IN ('superseded', "
                                    "'expired') THEN dropped_at ELSE $2 END"
                                    " WHERE id = $1",
                                    _inv_old_id,
                                    now,
                                )
                                await entity_graph_edges.delete_entity_graph_edge(
                                    conn,
                                    source_schema=await _resolve_graph_schema(),
                                    source_table="facts",
                                    source_id=_inv_old_id,
                                )

                        _inv_fact_id = uuid.uuid4()
                        # Inverse subject/content: swap labels.
                        _inv_subject = content  # object entity label used as subject
                        _inv_content = subject  # forward subject becomes content
                        assert _inv_embedding is not None  # computed before the locks
                        _inv_search_text = preprocess_text(_inv_searchable)
                        await _insert_fact_record(
                            conn,
                            fact_id=_inv_fact_id,
                            subject=_inv_subject,
                            predicate=_inverse_predicate,
                            content=_inv_content,
                            embedding=_inv_embedding,
                            search_text=_inv_search_text,
                            importance=importance,
                            decay_rate=decay_rate,
                            permanence=permanence,
                            source_butler=source_butler,
                            source_episode_id=source_episode_id,
                            supersedes_id=_inv_supersedes_id,
                            scope=scope,
                            now=now,
                            tags_json=tags_json,
                            meta_json=meta_json,
                            entity_id=object_entity_id,  # swapped
                            object_entity_id=entity_id,  # swapped
                            fact_valid_at=fact_valid_at,
                            tenant_id=tenant_id,
                            request_id=request_id,
                            idempotency_key=_inv_idem_key,
                            retention_class=retention_class,
                            sensitivity=sensitivity,
                            embedding_model_version=embedding_engine.model_name,
                            authority=authority,
                            confidence=confidence,
                        )
                        # Cite the newly active inverse itself, with its swapped
                        # value and the original server stamp. A temporal skip
                        # never enters this path and cannot heal a stranded gap.
                        if _gap_closure_allowed:
                            await knowledge_gaps.close_matching_gaps(
                                conn,
                                entity_id=object_entity_id,
                                predicate=_inverse_predicate,
                                ref=f"fact:{_inv_fact_id}",
                                value=_inv_content,
                                authority=authority,
                            )
                        # The mirrored fact is itself a canonical edge-fact row
                        # (entity_id/object_entity_id both set by construction
                        # above) -- it gets its own projected edge under its
                        # own source_id, same as the forward fact.
                        await entity_graph_edges.project_or_withhold_entity_graph_edge(
                            conn,
                            source_schema=await _resolve_graph_schema(),
                            source_table="facts",
                            source_id=_inv_fact_id,
                            subject_entity_id=object_entity_id,
                            predicate=_inverse_predicate,
                            object_entity_id=entity_id,
                            sensitivity=sensitivity,
                        )

                        if _inv_supersedes_id:
                            await conn.execute(
                                "INSERT INTO memory_links"
                                " (source_type, source_id, target_type, target_id, relation)"
                                " VALUES ('fact', $1, 'fact', $2, 'supersedes')",
                                _inv_fact_id,
                                _inv_supersedes_id,
                            )

            # D4: Auto-registration of novel predicates.
            # When a predicate is NOT in the registry, insert it with flags
            # inferred from the call parameters.  ON CONFLICT DO NOTHING makes
            # this concurrent-safe: the first writer wins; subsequent writers
            # for the same predicate silently succeed.
            # Novel predicates start with status='proposed' — not yet curated.
            if _registry_row is None:
                _inferred_is_edge = object_entity_id is not None
                _inferred_is_temporal = valid_at is not None

                # Reuse _subject_entity_type already fetched in the entity-validation
                # step above — no additional round-trip needed.
                _inferred_subject_type: str | None = _subject_entity_type

                await conn.execute(
                    """
                    INSERT INTO predicate_registry
                        (name, is_edge, is_temporal, expected_subject_type,
                         description, status)
                    VALUES ($1, $2, $3, $4, NULL, 'proposed')
                    ON CONFLICT (name) DO NOTHING
                    """,
                    predicate,
                    _inferred_is_edge,
                    _inferred_is_temporal,
                    _inferred_subject_type,
                )

            # Usage tracking: increment usage_count and update last_used_at.
            # Best-effort — if the column doesn't exist yet (pre-migration
            # environment) the error is silently swallowed.  Savepoint
            # protects the outer transaction from column-missing errors.
            try:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE predicate_registry
                        SET usage_count = usage_count + 1, last_used_at = now()
                        WHERE name = $1
                        """,
                        predicate,
                    )
            except Exception:
                # usage_count column may not exist yet (pre-mem_023 env).
                # Log at debug so unexpected failures (e.g. SQL bugs) are discoverable.
                logger.debug(
                    "Failed to update predicate usage tracking;"
                    " expected in pre-migration environments.",
                    exc_info=True,
                )

    # -------------------------------------------------------------------------
    # Write-behind to public.memory_catalog (best-effort, non-blocking).
    # The canonical fact is already committed above.  Any failure here is
    # logged as a warning and does NOT raise — catalog is eventually consistent.
    # -------------------------------------------------------------------------
    if enable_shared_catalog and source_schema:
        try:
            await _upsert_catalog(
                pool,
                source_schema=source_schema,
                source_table="facts",
                source_id=fact_id,
                source_butler=source_butler,
                tenant_id=tenant_id,
                entity_id=entity_id,
                summary=f"{subject} {predicate}: {content}",
                embedding=embedding,
                search_text=search_text,
                memory_type="fact",
                # Spec-required enrichment fields from the source fact row.
                # NOTE: retention_class/sensitivity were missing here from the
                # original core_024 wiring (bu-195i, commit 08d38a54f) -- the
                # catalog row's sensitivity was always NULL regardless of the
                # fact's real classification, silently defeating both the
                # read-time ceiling in search.py (everything coalesced to
                # 'normal') and this write-time exclusion guard. Fixed as
                # part of bu-6gsmh.
                title=f"{subject} {predicate}",
                predicate=predicate,
                scope=scope,
                valid_at=valid_at,
                confidence=confidence,
                importance=importance,
                retention_class=retention_class,
                sensitivity=sensitivity,
                object_entity_id=object_entity_id,
                content_authority=authority.authority,
            )
        except Exception:
            logger.warning(
                "memory_catalog: failed to upsert catalog entry for fact %s (schema=%r)",
                fact_id,
                source_schema,
                exc_info=True,
            )

        # Cascade supersession to the catalog: mark the superseded facts' catalog
        # entries stale so cross-butler search stops surfacing the old summaries.
        if superseded_ids:
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await _mark_catalog_stale(
                            conn,
                            source_schema=source_schema,
                            source_table="facts",
                            source_ids=superseded_ids,
                            invalid_at=now,
                        )
            except Exception:
                logger.warning(
                    "memory_catalog: failed to mark superseded facts %s stale (schema=%r)",
                    superseded_ids,
                    source_schema,
                    exc_info=True,
                )

    # Build the return dict.  Include "suggestions" only when there are close
    # matches — omit the key entirely when there are none (per spec: "the
    # response MUST NOT include a 'suggestions' key" for no-match cases).
    # Include "warning" when the predicate is deprecated.
    # D7: Include "warnings" when type mismatches were detected; omit otherwise.
    # Include "resolved_from" when the input predicate was an alias that was
    # transparently rewritten to the canonical predicate name.
    result: dict = {"id": fact_id, "supersedes_id": supersedes_id}
    if _fuzzy_suggestions:
        result["suggestions"] = _fuzzy_suggestions
    if _deprecation_warning:
        result["warning"] = _deprecation_warning
    if _type_warnings:
        result["warnings"] = _type_warnings
    if _resolved_from:
        result["resolved_from"] = _resolved_from
    return result


async def store_rule(
    pool: Pool,
    content: str,
    embedding_engine: EmbeddingEngine,
    *,
    scope: str = "global",
    tags: list[str] | None = None,
    source_butler: str | None = None,
    source_episode_id: uuid.UUID | None = None,
    metadata: dict | None = None,
    tenant_id: str = "shared",
    request_id: str | None = None,
    retention_class: str = "rule",
    sensitivity: str = "normal",
    enable_shared_catalog: bool = False,
    source_schema: str | None = None,
    content_authority: str | None = None,
    authority_entity_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Store a new behavioral rule as a candidate.

    A rule whose server-derived ``content_authority`` is not owner-class is
    *held*: it is stored but invisible to recall, Active Rules and the discovery
    catalog until the owner endorses it (see :func:`endorse_rule`).

    Rules start as candidates with confidence=0.5 and effectiveness_score=0.0.
    They progress through maturity levels (candidate -> established -> proven)
    as they accumulate successful applications.

    Args:
        pool: asyncpg connection pool for the memory database.
        content: The rule description text.
        embedding_engine: EmbeddingEngine for generating semantic vectors.
        scope: Visibility scope ('global' or butler-specific).
        tags: Optional list of string tags.
        source_butler: Name of the butler that proposed this rule.
        source_episode_id: Optional source episode UUID.
        metadata: Optional JSONB metadata dict.
        tenant_id: Tenant scope for multi-tenant isolation (default 'shared').
        request_id: Optional request trace ID for correlation.
        retention_class: Retention policy class for the rule (default 'rule').
            Controls lifecycle management behaviour.
        sensitivity: Data sensitivity classification (default 'normal').
            Use 'pii' for personally-identifiable information, etc.
        enable_shared_catalog: When True, write a summary row to
            ``public.memory_catalog`` after the canonical rule is stored.
            Catalog write failure is logged as a warning and does NOT block
            the canonical write.  Defaults to False.
        source_schema: The butler schema name used as ``source_schema`` in the
            catalog row (e.g. ``'health'``).  Required when
            ``enable_shared_catalog=True``; ignored otherwise.
        content_authority: Explicit server-derived authority (consolidation);
            when omitted it is derived from the current runtime session.
        authority_entity_id: Sender entity paired with an explicit authority.

    Returns:
        The UUID of the newly created rule.
    """
    authority = await _stamp_authority(pool, content_authority, authority_entity_id)
    rule_id = uuid.uuid4()
    embedding = await embed_async(embedding_engine, content)
    search_text = preprocess_text(content)
    now = datetime.now(UTC)
    tags_json = tags or []
    meta_json = metadata or {}

    sql = f"""
        INSERT INTO rules (id, content, embedding, search_vector, scope, maturity,
                           confidence, decay_rate, effectiveness_score,
                           applied_count, success_count, harmful_count,
                           source_episode_id, source_butler, created_at, tags, metadata,
                           tenant_id, request_id, retention_class, sensitivity,
                           embedding_model_version, content_authority, authority_entity_id,
                           taint_goal_id, taint_invocation_id, forgotten_at)
        VALUES ($1, $2, $3, {tsvector_sql("$4")}, $5, 'candidate',
                0.5, 0.01, 0.0,
                0, 0, 0,
                $6, $7, $8, $9, $10, $11, $12, $13, $14,
                $15, $16, $17, $18, $19,
                CASE WHEN ($10::jsonb->>'forgotten')::boolean IS TRUE
                     THEN $8::timestamptz ELSE NULL END)
    """

    await pool.execute(
        sql,
        rule_id,
        content,
        str(embedding),
        search_text,
        scope,
        source_episode_id,
        source_butler,
        now,
        tags_json,
        with_custody_provenance(meta_json, authority),
        tenant_id,
        request_id,
        retention_class,
        sensitivity,
        embedding_engine.model_name,
        authority.authority,
        authority.entity_id,
        *taint_stamp(),
    )

    # -------------------------------------------------------------------------
    # Write-behind to public.memory_catalog (best-effort, non-blocking).
    # A held rule is never cataloged; endorse_rule() writes its entry.
    # -------------------------------------------------------------------------
    if enable_shared_catalog and source_schema and is_owner_class(authority.authority):
        try:
            await _upsert_catalog(
                pool,
                source_schema=source_schema,
                source_table="rules",
                source_id=rule_id,
                source_butler=source_butler,
                tenant_id=tenant_id,
                entity_id=None,
                summary=content,
                embedding=embedding,
                search_text=search_text,
                memory_type="rule",
                # Spec-required enrichment fields from the source rule row.
                # NOTE: retention_class/sensitivity were missing here too
                # (same gap as store_fact's write-behind call, see comment
                # there) -- fixed as part of bu-6gsmh.
                title=content[:100],
                scope=scope,
                retention_class=retention_class,
                sensitivity=sensitivity,
                content_authority=authority.authority,
            )
        except Exception:
            logger.warning(
                "memory_catalog: failed to upsert catalog entry for rule %s (schema=%r)",
                rule_id,
                source_schema,
                exc_info=True,
            )

    return rule_id


# Memory links CRUD
# ---------------------------------------------------------------------------


async def create_link(
    pool: Pool,
    source_type: str,
    source_id: uuid.UUID,
    target_type: str,
    target_id: uuid.UUID,
    relation: str,
) -> None:
    """Create a link between two memory items.

    Args:
        pool: asyncpg connection pool.
        source_type: Type of the source memory ('episode', 'fact', 'rule').
        source_id: UUID of the source memory.
        target_type: Type of the target memory.
        target_id: UUID of the target memory.
        relation: Relationship type (derived_from, supports, contradicts, supersedes, related_to).

    Raises:
        ValueError: If relation or memory types are invalid.
    """
    if relation not in _VALID_RELATIONS:
        raise ValueError(
            f"Invalid relation: {relation!r}. Must be one of {sorted(_VALID_RELATIONS)}"
        )
    if source_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid source_type: {source_type!r}. Must be one of {sorted(_VALID_MEMORY_TYPES)}"
        )
    if target_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid target_type: {target_type!r}. Must be one of {sorted(_VALID_MEMORY_TYPES)}"
        )

    await pool.execute(
        "INSERT INTO memory_links (source_type, source_id, target_type, target_id, relation) "
        "VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (source_type, source_id, target_type, target_id) DO NOTHING",
        source_type,
        source_id,
        target_type,
        target_id,
        relation,
    )


async def get_links(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    direction: str = "both",
    memory_schema: str | None = None,
) -> list[dict]:
    """Get all links for a memory item.

    Args:
        pool: asyncpg connection pool.
        memory_type: Type of the memory ('episode', 'fact', 'rule').
        memory_id: UUID of the memory item.
        direction: 'outgoing' (source), 'incoming' (target), or 'both'.
        memory_schema: Optional owning schema for dashboard fan-out readers.

    Returns:
        List of dicts with keys: source_type, source_id, target_type, target_id,
        relation, created_at.

    Raises:
        ValueError: If memory_type is invalid.
    """
    if memory_type not in _VALID_MEMORY_TYPES:
        raise ValueError(f"Invalid memory_type: {memory_type!r}")

    episodes_relation = _memory_relation("episode", memory_schema)
    tombstones_relation = (
        "episode_tombstones" if memory_schema is None else f'"{memory_schema}"."episode_tombstones"'
    )
    links_relation = (
        "memory_links" if memory_schema is None else f'"{memory_schema}"."memory_links"'
    )
    results: list[dict] = []

    if direction in ("outgoing", "both"):
        rows = await pool.fetch(
            "SELECT ml.source_type, ml.source_id, ml.target_type, ml.target_id, ml.relation, "
            "ml.created_at, "
            "CASE WHEN ml.source_type = 'episode' THEN "
            "  CASE WHEN source_episode.id IS NOT NULL THEN 'available' "
            "       WHEN source_tombstone.episode_id IS NOT NULL THEN 'expired' "
            "       ELSE 'unresolved' END "
            "END AS source_episode_status, "
            "CASE WHEN ml.target_type = 'episode' THEN "
            "  CASE WHEN target_episode.id IS NOT NULL THEN 'available' "
            "       WHEN target_tombstone.episode_id IS NOT NULL THEN 'expired' "
            "       ELSE 'unresolved' END "
            "END AS target_episode_status "
            f"FROM {links_relation} ml "
            f"LEFT JOIN {episodes_relation} source_episode "
            "  ON ml.source_type = 'episode' AND source_episode.id = ml.source_id "
            f"LEFT JOIN {tombstones_relation} source_tombstone "
            "  ON ml.source_type = 'episode' AND source_tombstone.episode_id = ml.source_id "
            f"LEFT JOIN {episodes_relation} target_episode "
            "  ON ml.target_type = 'episode' AND target_episode.id = ml.target_id "
            f"LEFT JOIN {tombstones_relation} target_tombstone "
            "  ON ml.target_type = 'episode' AND target_tombstone.episode_id = ml.target_id "
            "WHERE ml.source_type = $1 AND ml.source_id = $2",
            memory_type,
            memory_id,
        )
        results.extend(dict(r) for r in rows)

    if direction in ("incoming", "both"):
        rows = await pool.fetch(
            "SELECT ml.source_type, ml.source_id, ml.target_type, ml.target_id, ml.relation, "
            "ml.created_at, "
            "CASE WHEN ml.source_type = 'episode' THEN "
            "  CASE WHEN source_episode.id IS NOT NULL THEN 'available' "
            "       WHEN source_tombstone.episode_id IS NOT NULL THEN 'expired' "
            "       ELSE 'unresolved' END "
            "END AS source_episode_status, "
            "CASE WHEN ml.target_type = 'episode' THEN "
            "  CASE WHEN target_episode.id IS NOT NULL THEN 'available' "
            "       WHEN target_tombstone.episode_id IS NOT NULL THEN 'expired' "
            "       ELSE 'unresolved' END "
            "END AS target_episode_status "
            f"FROM {links_relation} ml "
            f"LEFT JOIN {episodes_relation} source_episode "
            "  ON ml.source_type = 'episode' AND source_episode.id = ml.source_id "
            f"LEFT JOIN {tombstones_relation} source_tombstone "
            "  ON ml.source_type = 'episode' AND source_tombstone.episode_id = ml.source_id "
            f"LEFT JOIN {episodes_relation} target_episode "
            "  ON ml.target_type = 'episode' AND target_episode.id = ml.target_id "
            f"LEFT JOIN {tombstones_relation} target_tombstone "
            "  ON ml.target_type = 'episode' AND target_tombstone.episode_id = ml.target_id "
            "WHERE ml.target_type = $1 AND ml.target_id = $2",
            memory_type,
            memory_id,
        )
        results.extend(dict(r) for r in rows)

    return results


# ---------------------------------------------------------------------------
# Memory retrieval with reference bumping
# ---------------------------------------------------------------------------


async def get_memory(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    allowed_sensitivities: tuple[str, ...] | list[str],
    memory_schema: str | None = None,
) -> dict | None:
    """Retrieve one authorized memory by type and UUID, bumping its reference count.

    Atomically increments ``reference_count`` by 1 and sets
    ``last_referenced_at`` to now for a row at an allowed sensitivity. Returns
    the full record as a dict, or ``None`` if the row is absent or not
    authorized for this server-held policy.

    Args:
        pool: asyncpg connection pool.
        memory_type: One of 'episode', 'fact', 'rule'.
        memory_id: The UUID of the memory item.
        allowed_sensitivities: Persisted sensitivity values allowed by the
            server-held read policy.

    Returns:
        A dict of the full record, or None if not found.

    Raises:
        ValueError: If memory_type is invalid.
    """
    if memory_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid memory_type: {memory_type!r}. Must be one of {sorted(_VALID_MEMORY_TYPES)}"
        )

    table = _TYPE_TABLE[memory_type]

    # Filter within the same UPDATE that bumps reference metadata: a denied UUID
    # must not leak its existence or mutate its row before returning None.
    visibility = None
    if memory_type == "fact":
        visibility = await local_fact_visibility_condition(
            pool, memory_schema=memory_schema, alias="facts"
        )
    visibility_filter = f" AND {visibility}" if visibility is not None else ""
    row = await pool.fetchrow(
        f"UPDATE {table} "
        f"SET reference_count = reference_count + 1, last_referenced_at = now() "
        f"WHERE id = $1 "
        f"  AND COALESCE(sensitivity, '{_DEFAULT_CATALOG_SENSITIVITY}') = ANY($2) "
        f"{visibility_filter} "
        f"RETURNING *",
        memory_id,
        list(allowed_sensitivities),
    )

    if row is None:
        return None

    return dict(row)


# ---------------------------------------------------------------------------
# Soft-delete (forget)
# ---------------------------------------------------------------------------


class CorrectionGuardError(Exception):
    """Raised when a correction-driven retraction cannot proceed.

    Attributes:
        reason: Machine-readable reason code — one of:
            ``'already_retracted'``, ``'already_superseded'``, ``'already_forgotten'``.
        message: Human-readable explanation suitable for returning to an LLM caller.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class EpisodeNotDeadLetterError(Exception):
    """Raised when retry_dead_letter_episode is asked to reset a non-dead_letter episode.

    Attributes:
        current_status: The episode's actual ``consolidation_status``.
        message: Human-readable explanation suitable for an API error response.
    """

    def __init__(self, current_status: str) -> None:
        message = (
            "Episode is not in dead_letter state "
            f"(current consolidation_status: {current_status!r}); only a "
            "dead-lettered episode can be retried"
        )
        super().__init__(message)
        self.current_status = current_status
        self.message = message


async def forget_memory(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    correction_id: str | None = None,
    correction_reason: str | None = None,
    memory_schema: str | None = None,
) -> bool:
    """Soft-delete a memory by marking it as forgotten.

    The approach varies by memory type:

    - **facts**: sets ``validity`` to ``'retracted'``.
    - **episodes**: sets ``expires_at`` to ``now()`` (immediate expiry).
    - **rules**: merges ``{"forgotten": true}`` into the ``metadata`` JSONB column.

    The memory remains in the database but is excluded from retrieval.

    When *correction_id* is provided (correction-driven retraction):

    - The memory's ``metadata`` is updated to include ``correction_id`` and
      ``correction_reason`` for audit linkage.
    - A ``memory_events`` row is inserted with event type
      ``'correction_driven_retraction'`` so the correction can be traced.
    - A pre-flight check guards against retracting memories whose validity is
      already ``'retracted'`` or ``'superseded'`` (facts) or whose
      ``metadata.forgotten`` flag is already ``true`` (rules).  If the guard
      fires a :class:`CorrectionGuardError` is raised **before** any write.

    Args:
        pool: asyncpg connection pool for the memory database.
        memory_type: One of ``'episode'``, ``'fact'``, or ``'rule'``.
        memory_id: UUID of the memory row to forget.
        correction_id: Optional UUID string of the correction record that
            triggered this retraction.  When supplied, correction provenance
            is recorded on the memory and in ``memory_events``.
        correction_reason: Optional human-readable description of why the
            memory is being retracted via correction.  Stored in the memory's
            metadata alongside *correction_id*.
        memory_schema: Explicit owning schema for dashboard callers. Normal
            daemon and MCP callers omit it and retain search-path behavior.

    Returns:
        ``True`` if the memory was found and updated, ``False`` if not found.

    Raises:
        ValueError: If *memory_type* is not one of the valid types.
        CorrectionGuardError: If *correction_id* is provided and the memory
            is already retracted, superseded, or forgotten.
    """
    if memory_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid memory_type {memory_type!r}; expected one of {sorted(_VALID_MEMORY_TYPES)}"
        )

    # ------------------------------------------------------------------
    # Pre-flight guard: only relevant when a correction is being applied.
    # ------------------------------------------------------------------
    if correction_id is not None:
        await _check_correction_preconditions(
            pool,
            memory_type,
            memory_id,
            memory_schema=memory_schema,
        )

    # ------------------------------------------------------------------
    # Core retraction (same logic as before, but now wrapped in a
    # transaction when correction provenance needs to be recorded).
    # ------------------------------------------------------------------
    if correction_id is not None:
        result = await _forget_with_correction_provenance(
            pool,
            memory_type,
            memory_id,
            correction_id=correction_id,
            correction_reason=correction_reason,
            memory_schema=memory_schema,
        )
    else:
        result = await _forget_plain(
            pool,
            memory_type,
            memory_id,
            memory_schema=memory_schema,
        )

    return result


async def _check_correction_preconditions(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    memory_schema: str | None = None,
) -> None:
    """Raise CorrectionGuardError if the memory cannot be retracted via correction.

    Checks:
    - Facts: validity must not be 'retracted' or 'superseded'.
    - Rules: metadata.forgotten must not be true.
    - Episodes: no blocking validity check (episodes only expire; re-expiring
      an already-expired episode is a no-op but not actively harmful).

    Raises:
        CorrectionGuardError: If the guard condition is met.
    """
    table = _memory_relation(memory_type, memory_schema)
    if memory_type == "fact":
        row = await pool.fetchrow(
            f"SELECT validity FROM {table} WHERE id = $1",
            memory_id,
        )
        if row is not None:
            validity = row["validity"]
            if validity == "retracted":
                raise CorrectionGuardError(
                    reason="already_retracted",
                    message=(
                        f"Memory {memory_id} (fact) is already retracted and cannot be "
                        "corrected again. To inspect it, use memory_get."
                    ),
                )
            if validity == "superseded":
                raise CorrectionGuardError(
                    reason="already_superseded",
                    message=(
                        f"Memory {memory_id} (fact) has been superseded by a newer version "
                        "and cannot be deleted via correction. Find the active superseding "
                        "fact and correct that one instead."
                    ),
                )
    elif memory_type == "rule":
        row = await pool.fetchrow(
            f"SELECT metadata FROM {table} WHERE id = $1",
            memory_id,
        )
        if row is not None:
            metadata = row["metadata"] or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (json.JSONDecodeError, TypeError):
                    metadata = {}
            if metadata.get("forgotten") is True:
                raise CorrectionGuardError(
                    reason="already_forgotten",
                    message=(
                        f"Memory {memory_id} (rule) is already marked as forgotten and "
                        "cannot be corrected again."
                    ),
                )


async def _forget_plain(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    memory_schema: str | None = None,
) -> bool:
    """Execute the original forget logic without correction provenance.

    The soft-delete and the ``public.memory_catalog`` disownment cascade (for
    facts/rules — episodes are never cataloged, see the memory-discovery-
    catalog spec) run in a single transaction: a crash between the two can
    never leave the catalog serving a memory the canonical store has already
    retracted/forgotten.
    """
    now = datetime.now(UTC)
    table = _memory_relation(memory_type, memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            if memory_type == "fact":
                result = await conn.execute(
                    f"UPDATE {table} SET validity = 'retracted' WHERE id = $1",
                    memory_id,
                )
            elif memory_type == "episode":
                result = await conn.execute(
                    f"UPDATE {table} SET expires_at = now() WHERE id = $1",
                    memory_id,
                )
            else:  # rule
                result = await conn.execute(
                    f"UPDATE {table} SET forgotten_at = CASE "
                    "WHEN (metadata->>'forgotten')::boolean IS TRUE THEN forgotten_at "
                    "ELSE $2 END, metadata = metadata || "
                    "'{\"forgotten\": true}'::jsonb WHERE id = $1",
                    memory_id,
                    now,
                )
            found = result.endswith("1")
            if found and memory_type in ("fact", "rule"):
                await _cascade_catalog_disownment(
                    conn,
                    _TYPE_TABLE[memory_type],
                    [memory_id],
                    source_schema=memory_schema,
                    invalid_at=now,
                )
    return found


async def _stamp_exposed_mutation(conn: Any, table: str, memory_id: uuid.UUID) -> None:
    """Mark a row an exposed call changed; an earlier writer keeps its pointer (D6).

    The two columns are one pointer, so they only ever move together. Keeping the
    first writer keeps the label of the row's content; the mutation itself stores
    only counters and timestamps, never the exposed caller's text.
    """
    goal_id, invocation_id = taint_stamp()
    await conn.execute(
        f"UPDATE {table} SET taint_goal_id = $2, taint_invocation_id = $3 "
        "WHERE id = $1 AND taint_goal_id IS NULL AND taint_invocation_id IS NULL",
        memory_id,
        goal_id,
        invocation_id,
    )


async def _forget_with_correction_provenance(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    correction_id: str,
    correction_reason: str | None,
    memory_schema: str | None = None,
) -> bool:
    """Retract a memory and record correction provenance atomically.

    Performs the soft-delete, updates the memory's metadata with correction
    provenance, and inserts a ``memory_events`` audit row — all in a single
    transaction so the audit trail is always consistent.

    Returns:
        ``True`` if the memory was found and updated, ``False`` if not found.
    """
    provenance_patch: dict = {"correction_id": correction_id}
    if correction_reason is not None:
        provenance_patch["correction_reason"] = correction_reason
    # D6: an exposed caller's text stays out of the row (memory_events keeps it).
    exposed = is_exposed_lineage()
    if exposed:
        provenance_patch = {}

    now = datetime.now(UTC)
    table = _memory_relation(memory_type, memory_schema)
    events_table = _qualified_memory_relation("memory_events", memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            if memory_type == "fact":
                result = await conn.execute(
                    f"UPDATE {table} "
                    "SET validity = 'retracted', "
                    "    metadata = COALESCE(metadata, '{}'::jsonb) || $2 "
                    "WHERE id = $1",
                    memory_id,
                    provenance_patch,
                )
            elif memory_type == "episode":
                result = await conn.execute(
                    f"UPDATE {table} "
                    "SET expires_at = now(), "
                    "    metadata = COALESCE(metadata, '{}'::jsonb) || $2 "
                    "WHERE id = $1",
                    memory_id,
                    provenance_patch,
                )
            else:  # rule
                result = await conn.execute(
                    f"UPDATE {table} "
                    "SET forgotten_at = CASE "
                    "WHEN (metadata->>'forgotten')::boolean IS TRUE THEN forgotten_at "
                    "ELSE $3 END, metadata = COALESCE(metadata, '{}'::jsonb) || $2 "
                    "WHERE id = $1",
                    memory_id,
                    {"forgotten": True, **provenance_patch},
                    now,
                )

            found = result.endswith("1")

            if found:
                if exposed:
                    await _stamp_exposed_mutation(conn, table, memory_id)
                # Insert correction-driven retraction event for audit linkage.
                event_payload = {
                    "memory_id": str(memory_id),
                    "memory_type": memory_type,
                    "correction_id": correction_id,
                }
                if correction_reason is not None:
                    event_payload["correction_reason"] = correction_reason

                await conn.execute(
                    f"""
                    INSERT INTO {events_table}
                        (event_type, actor, memory_type, memory_id, payload)
                    VALUES
                        ('correction_driven_retraction', 'correction_system',
                         $1, $2, $3)
                    """,
                    memory_type,
                    memory_id,
                    event_payload,
                )

                if memory_type in ("fact", "rule"):
                    await _cascade_catalog_disownment(
                        conn,
                        _TYPE_TABLE[memory_type],
                        [memory_id],
                        source_schema=memory_schema,
                        invalid_at=now,
                    )

    return found


# ---------------------------------------------------------------------------
# Confirm (reset confidence decay timer)
# ---------------------------------------------------------------------------


async def confirm_memory(
    pool: Pool,
    memory_type: str,
    memory_id: uuid.UUID,
    *,
    memory_schema: str | None = None,
    allowed_sensitivities: tuple[str, ...] | list[str] | None = None,
    actor: str = "session",
) -> bool:
    """Confirm a fact or rule is still accurate, resetting confidence decay.

    Updates ``last_confirmed_at`` to now. This effectively resets the
    confidence decay timer, restoring effective confidence to its base level.

    Episodes cannot be confirmed (they don't have confidence decay) and
    attempting to do so raises a ValueError.

    Args:
        pool: asyncpg connection pool.
        memory_type: One of 'fact' or 'rule'.
        memory_id: UUID of the memory to confirm.
        memory_schema: Explicit owning schema for dashboard callers. Normal
            daemon and MCP callers omit it and retain search-path behavior.
        allowed_sensitivities: Optional server-held sensitivity set. When
            supplied, the authorization predicate is part of the mutation.
        actor: Who confirmed it, recorded in ``memory_events``: ``"owner"`` for the
            dashboard, ``"session"`` (default) for MCP and internal callers.

    Returns:
        True if the memory was found and updated, False if not found.

    Raises:
        ValueError: If memory_type is 'episode' or invalid.
    """
    if memory_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid memory_type: {memory_type!r}. Must be one of {sorted(_VALID_MEMORY_TYPES)}"
        )
    if memory_type == "episode":
        raise ValueError("Episodes cannot be confirmed — they don't have confidence decay")

    table = _memory_relation(memory_type, memory_schema)
    conditions = ["id = $1"]
    params: list[Any] = [memory_id]
    if memory_type == "fact":
        conditions.append("validity IN ('active', 'fading')")
    else:
        conditions.extend(["(metadata->>'forgotten')::boolean IS NOT TRUE", "retired_at IS NULL"])
    if allowed_sensitivities is not None:
        params.append(list(allowed_sensitivities))
        conditions.append(f"COALESCE(sensitivity, '{_DEFAULT_CATALOG_SENSITIVITY}') = ANY($2)")
    # The audit row is written by the same statement as the update, so a confirmation is
    # never recorded without happening (or the reverse).  ``actor`` separates an owner's
    # dashboard Confirm from a session's memory_confirm call.
    params.extend([actor, memory_type])
    actor_ref, type_ref = f"${len(params) - 1}", f"${len(params)}"
    result = await pool.execute(
        f"WITH confirmed AS ("
        f" UPDATE {table} SET last_confirmed_at = now() WHERE {' AND '.join(conditions)}"
        f" RETURNING id, tenant_id)"
        f" INSERT INTO memory_events (event_type, actor, tenant_id, memory_type, memory_id)"
        f" SELECT 'memory_confirmed', {actor_ref}::text, tenant_id, {type_ref}::text, id"
        f" FROM confirmed",
        *params,
    )
    return result.endswith("1")


# ---------------------------------------------------------------------------
# Retry consolidation (dead_letter -> pending)
# ---------------------------------------------------------------------------


async def retry_dead_letter_episode(
    pool: Pool,
    episode_id: uuid.UUID,
    *,
    memory_schema: str | None = None,
) -> dict | None:
    """Reset a dead-lettered episode so the scheduler reconsolidates it.

    Resetting only the status label would leave the episode's terminal retry
    state poisoned — ``consolidation_attempts`` already at the ceiling, and a
    stale ``dead_letter_reason``/lease still set — so a manual retry must also
    clear those fields.  Once reset, the episode's ``consolidation_status`` of
    ``'pending'`` is unconditionally eligible for
    :func:`butlers.modules.memory.consolidation.run_consolidation`'s claim
    query on the very next scheduled sweep, the same path a freshly-stored
    episode takes — this is a genuine re-enqueue, not a cosmetic relabel.

    Args:
        pool: asyncpg connection pool for the memory database.
        episode_id: UUID of the episode to retry.
        memory_schema: Explicit owning schema for dashboard callers. Normal
            daemon and MCP callers omit it and retain search-path behavior.

    Returns:
        The updated episode row (dict, including the public lifecycle dossier
        columns, never the lease columns) if the reset succeeded, or ``None``
        if no episode with that id exists.

    Raises:
        EpisodeNotDeadLetterError: If the episode exists but its
            ``consolidation_status`` is not ``'dead_letter'``.
    """
    table = _memory_relation("episode", memory_schema)

    # One schema-qualified conditional UPDATE decides the transition, so two
    # concurrent requeues produce exactly one reset and one event; the loser
    # observes the episode's current status in the follow-up read.
    async with pool.acquire() as conn:
        async with conn.transaction():
            updated = await conn.fetchrow(
                f"""
                UPDATE {table}
                SET consolidation_status        = 'pending',
                    consolidation_attempts      = 0,
                    dead_letter_reason          = NULL,
                    last_consolidation_error    = NULL,
                    next_consolidation_retry_at = NULL,
                    leased_until                = NULL,
                    leased_by                   = NULL
                WHERE id = $1 AND consolidation_status = 'dead_letter'
                RETURNING id, butler, session_id, content, importance, reference_count,
                          consolidated, consolidation_status, created_at,
                          last_referenced_at, expires_at, metadata,
                          consolidation_attempts, last_consolidation_error,
                          dead_letter_reason, next_consolidation_retry_at
                """,
                episode_id,
            )
            if updated is None:
                current = await conn.fetchrow(
                    f"SELECT consolidation_status FROM {table} WHERE id = $1",
                    episode_id,
                )
                if current is None:
                    return None
                raise EpisodeNotDeadLetterError(current["consolidation_status"])

            await conn.execute(
                """
                INSERT INTO memory_events
                    (event_type, actor, memory_type, memory_id, payload)
                VALUES
                    ('episode_consolidation_requeued', 'dashboard_api',
                     'episode', $1, $2)
                """,
                episode_id,
                {"outcome": "reset_to_pending"},
            )

    return dict(updated)


# ---------------------------------------------------------------------------
# Retire (stop a rule from firing, without soft-deleting it)
# ---------------------------------------------------------------------------


async def retire_rule(
    pool: Pool,
    rule_id: uuid.UUID,
    *,
    memory_schema: str | None = None,
) -> bool:
    """Retire a rule: it stops firing, but is kept on the books.

    Sets ``retired_at`` to now(). Distinct from ``forget_memory``: forgetting
    a rule means it was wrong (soft-deleted, like a fact's retraction);
    retiring a rule means it may still be correct but the owner has decided
    it no longer needs to be enforced. ``search.semantic_search`` and
    ``search.keyword_search`` both exclude ``retired_at IS NOT NULL`` rows —
    that is the evaluation-path guard that actually stops a retired rule from
    being surfaced into an agent's context.

    Idempotent: retiring an already-retired rule keeps its original
    ``retired_at`` (``COALESCE``) rather than bumping it, so "when was this
    retired" stays accurate across repeat calls.

    The catalog disownment cascade runs in the same transaction as the
    ``retired_at`` write, mirroring ``forget_memory``'s plain path — a
    retired rule must stop being served via the cross-butler
    ``public.memory_catalog`` (Fleet Knowledge) too, not just locally.

    Returns:
        True if the rule was found and updated, False if not found.
    """
    table = _memory_relation("rule", memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            result = await conn.execute(
                f"UPDATE {table} SET retired_at = COALESCE(retired_at, now()) WHERE id = $1",
                rule_id,
            )
            found = result.endswith("1")
            if found:
                await _cascade_catalog_disownment(
                    conn, "rules", [rule_id], source_schema=memory_schema
                )
    return found


class RuleNotEndorsableError(ValueError):
    """Raised when a retired or forgotten rule is presented for endorsement."""


async def endorse_rule(
    pool: Pool,
    rule_id: uuid.UUID,
    *,
    endorsed_by: uuid.UUID | None,
    memory_schema: str | None = None,
) -> dict[str, Any] | None:
    """Owner-endorse a held rule so it may steer sessions.

    One transaction: lock the rule row, refuse a retired/forgotten rule (a later
    correction or retirement wins), stamp ``endorsed_at``/``endorsed_by``, write
    the ``rule_endorsed`` audit event, and upsert the rule's discovery-catalog
    entry (clearing any stale marker).  Idempotent: an already-endorsed rule
    returns its original receipt with ``changed=False`` and writes nothing.
    A rule that already carries owner-class authority is active without
    endorsement and returns the same no-change receipt.

    Returns the receipt dict, or ``None`` when the rule does not exist.

    Raises:
        RuleNotEndorsableError: the rule is retired or forgotten.
    """
    table = _memory_relation("rule", memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"SELECT id, content_authority, endorsed_at, endorsed_by, retired_at,"
                f" COALESCE((metadata->>'forgotten')::boolean, false) AS forgotten,"
                f" tenant_id, sensitivity"
                f" FROM {table} WHERE id = $1 FOR UPDATE",
                rule_id,
            )
            if row is None:
                return None
            if row["endorsed_at"] is not None or is_owner_class(row["content_authority"]):
                return _rule_endorsement_receipt(row)
            if row["retired_at"] is not None or row["forgotten"]:
                raise RuleNotEndorsableError("retired or forgotten rules cannot be endorsed")

            return await _write_rule_endorsement(conn, table, row, endorsed_by, memory_schema)


def _rule_endorsement_receipt(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "rule_id": row["id"],
        "content_authority": row["content_authority"],
        "endorsed_at": row["endorsed_at"],
        "endorsed_by": row["endorsed_by"],
        "changed": False,
    }


async def _write_rule_endorsement(
    conn: Connection | PoolConnectionProxy,
    table: str,
    row: Mapping[str, Any],
    endorsed_by: uuid.UUID | None,
    memory_schema: str | None,
) -> dict[str, Any]:
    """Write effects for a locked, eligible row on the caller's transaction."""
    rule_id = row["id"]
    endorsed_at = await conn.fetchval(
        f"UPDATE {table} SET endorsed_at = now(), endorsed_by = $2"
        f" WHERE id = $1 RETURNING endorsed_at",
        rule_id,
        endorsed_by,
    )
    if endorsed_at is None:
        raise RuleNotEndorsableError("The rule changed during endorsement")
    events_qualifier = _memory_schema_qualifier(memory_schema)
    await conn.execute(
        f"""
        INSERT INTO {events_qualifier}"memory_events"
            (event_type, actor, tenant_id, memory_type, memory_id, payload)
        VALUES ('rule_endorsed', 'owner', $1, 'rule', $2, $3)
        """,
        row["tenant_id"],
        rule_id,
        {
            "endorsed_by": str(endorsed_by) if endorsed_by else None,
            "content_authority": row["content_authority"],
        },
    )

    if await conn.fetchval(
        "SELECT to_regclass('public.memory_catalog')"
    ) is not None and not _is_catalog_write_excluded(row["sensitivity"]):
        source_schema = memory_schema or await conn.fetchval("SELECT current_schema()")
        await conn.execute(
            f"""
            INSERT INTO public.memory_catalog (
                source_schema, source_table, source_id, source_butler, tenant_id,
                entity_id, summary, embedding, search_vector, memory_type,
                title, scope, confidence, retention_class, sensitivity,
                content_authority, updated_at
            )
            SELECT $1::text, 'rules', r.id, r.source_butler, r.tenant_id, NULL, r.content,
                   r.embedding, r.search_vector, 'rule', LEFT(r.content, 100),
                   r.scope, r.confidence, r.retention_class, r.sensitivity,
                   r.content_authority, now()
            FROM {table} r WHERE r.id = $2
            ON CONFLICT (source_schema, source_table, source_id) DO UPDATE SET
                summary = EXCLUDED.summary,
                embedding = EXCLUDED.embedding,
                search_vector = EXCLUDED.search_vector,
                confidence = EXCLUDED.confidence,
                content_authority = EXCLUDED.content_authority,
                invalid_at = NULL,
                updated_at = now()
            """,
            source_schema,
            rule_id,
        )
    return _rule_endorsement_receipt(row) | {
        "endorsed_at": endorsed_at,
        "endorsed_by": endorsed_by,
        "changed": True,
    }


async def _read_legacy_endorsement_selection(
    db: Pool | Connection | PoolConnectionProxy,
    table: str,
    rule_ids: list[uuid.UUID],
    *,
    lock: bool,
) -> list[Mapping[str, Any]]:
    if not 1 <= len(rule_ids) <= 100 or len(set(rule_ids)) != len(rule_ids):
        raise RuleNotEndorsableError("Select 1 to 100 distinct legacy rules")
    rows = await db.fetch(
        f"""SELECT id, content, scope, content_authority, authority_entity_id,
                   endorsed_at, endorsed_by, retired_at, tenant_id, sensitivity,
                   source_butler, source_episode_id, created_at, taint_goal_id,
                   taint_invocation_id, forgotten_at,
                   COALESCE((metadata->>'forgotten')::boolean, false) AS forgotten
            FROM {table} WHERE id = ANY($1::uuid[]) ORDER BY id"""
        + (" FOR UPDATE" if lock else ""),
        rule_ids,
    )
    if len(rows) != len(rule_ids):
        raise RuleNotEndorsableError("Some selected rules are missing")
    if any(
        row["content_authority"] is not None
        or row["retired_at"] is not None
        or row["forgotten"]
        or row["forgotten_at"] is not None
        or row["taint_goal_id"] is not None
        or row["taint_invocation_id"] is not None
        for row in rows
    ):
        raise RuleNotEndorsableError("Select only current legacy rules without authority")
    by_id = {row["id"]: row for row in rows}
    return [by_id[rule_id] for rule_id in rule_ids]


def _legacy_endorsement_preview(
    rows: list[Mapping[str, Any]],
    *,
    source_name: str,
    memory_schema: str | None,
    endorsed_by: uuid.UUID,
) -> dict[str, Any]:
    # Endorsement stamps do not affect the accepted selection. They can change
    # between preview and commit when an overlapping owner request commits first.
    rules = [
        {
            "rule_id": str(row["id"]),
            "content": row["content"],
            "scope": row["scope"],
            "content_authority": row["content_authority"],
            "source_butler": row["source_butler"],
            "source_episode_id": str(row["source_episode_id"])
            if row["source_episode_id"]
            else None,
            "created_at": row["created_at"].isoformat(),
        }
        for row in rows
    ]
    snapshot = json.dumps(
        [
            source_name,
            memory_schema,
            str(endorsed_by),
            rules,
            [
                [row["tenant_id"], row["sensitivity"], str(row["authority_entity_id"])]
                for row in rows
            ],
        ],
        separators=(",", ":"),
        sort_keys=True,
    )
    return {
        "rules": rules,
        "confirmation_digest": hashlib.sha256(snapshot.encode("utf-8")).hexdigest(),
    }


async def preview_legacy_rule_endorsements(
    pool: Pool,
    rule_ids: list[uuid.UUID],
    *,
    endorsed_by: uuid.UUID,
    source_name: str,
    memory_schema: str | None = None,
) -> dict[str, Any]:
    """Capture the exact ordered selection without writing any endorsement."""
    table = _memory_relation("rule", memory_schema)
    rows = await _read_legacy_endorsement_selection(pool, table, rule_ids, lock=False)
    return _legacy_endorsement_preview(
        rows, source_name=source_name, memory_schema=memory_schema, endorsed_by=endorsed_by
    )


async def endorse_legacy_rules(
    pool: Pool,
    rule_ids: list[uuid.UUID],
    *,
    endorsed_by: uuid.UUID,
    confirmation_digest: str,
    source_name: str,
    memory_schema: str | None = None,
) -> list[dict[str, Any]]:
    """Validate the complete owner selection before writing in one transaction."""
    table = _memory_relation("rule", memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await _read_legacy_endorsement_selection(conn, table, rule_ids, lock=True)
            expected = _legacy_endorsement_preview(
                rows, source_name=source_name, memory_schema=memory_schema, endorsed_by=endorsed_by
            )["confirmation_digest"]
            if not compare_digest(expected, confirmation_digest):
                raise RuleNotEndorsableError(
                    "The selection changed. Review the current rules again."
                )
            return [
                _rule_endorsement_receipt(row)
                if row["endorsed_at"] is not None
                else await _write_rule_endorsement(conn, table, row, endorsed_by, memory_schema)
                for row in rows
            ]


class FactNotEndorsableError(ValueError):
    """Raised when a retracted, superseded or expired fact is presented for a vouch."""


async def endorse_fact(
    pool: Pool,
    fact_id: uuid.UUID,
    *,
    endorsed_by: uuid.UUID | None,
    memory_schema: str | None = None,
) -> dict[str, Any] | None:
    """Owner-vouch a held fact (bu-jv1moa.14).

    Mirrors :func:`endorse_rule`.  One transaction: lock the fact row, refuse a fact that
    is no longer live (a later retraction or supersession wins), compare-and-swap
    ``endorsed_at``/``endorsed_by`` into place, write the ``fact_vouched`` audit event, and
    re-assert the fact's discovery-catalog entry.  Vouching is additive: the fact keeps its
    original ``content_authority`` and ``authority_entity_id``, so clearing ``endorsed_at``
    restores the prior state exactly.  Idempotent: an already-vouched fact returns its
    original receipt with ``changed=False`` and writes nothing. Every other live fact outside
    the shared :func:`is_fact_held` predicate is also a no-op, including legacy NULL,
    system and owner-class authority.

    Returns the receipt dict, or ``None`` when the fact does not exist.

    Raises:
        FactNotEndorsableError: the fact is retracted, superseded or expired.
    """
    table = _memory_relation("fact", memory_schema)
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"SELECT id, content_authority, endorsed_at, endorsed_by, validity,"
                f" tenant_id, sensitivity"
                f" FROM {table} WHERE id = $1 FOR UPDATE",
                fact_id,
            )
            if row is None:
                return None
            receipt: dict[str, Any] = {
                "fact_id": fact_id,
                "content_authority": row["content_authority"],
                "endorsed_at": row["endorsed_at"],
                "endorsed_by": row["endorsed_by"],
                "changed": False,
            }
            if row["endorsed_at"] is not None:
                return receipt
            if row["validity"] not in ("active", "fading"):
                raise FactNotEndorsableError(
                    "retracted, superseded or expired facts cannot be vouched for"
                )
            if not is_fact_held(row["content_authority"], row["endorsed_at"], row["validity"]):
                return receipt

            endorsed = await conn.fetchrow(
                f"UPDATE {table} SET endorsed_at = now(), endorsed_by = $2"
                f" WHERE id = $1 AND endorsed_at IS NULL AND validity IN ('active', 'fading')"
                f" RETURNING endorsed_at",
                fact_id,
                endorsed_by,
            )
            if endorsed is None:
                raise FactNotEndorsableError("the fact changed while it was being vouched for")
            receipt.update(endorsed_at=endorsed["endorsed_at"], endorsed_by=endorsed_by)
            receipt["changed"] = True

            await conn.execute(
                """
                INSERT INTO memory_events
                    (event_type, actor, tenant_id, memory_type, memory_id, payload)
                VALUES ('fact_vouched', 'owner', $1, 'fact', $2, $3)
                """,
                row["tenant_id"],
                fact_id,
                {
                    "endorsed_by": str(endorsed_by) if endorsed_by else None,
                    "content_authority": row["content_authority"],
                },
            )

            if await conn.fetchval(
                "SELECT to_regclass('public.memory_catalog')"
            ) is not None and not _is_catalog_write_excluded(row["sensitivity"]):
                source_schema = memory_schema or await conn.fetchval("SELECT current_schema()")
                await conn.execute(
                    f"""
                    INSERT INTO public.memory_catalog (
                        source_schema, source_table, source_id, source_butler, tenant_id,
                        entity_id, summary, embedding, search_vector, memory_type,
                        title, predicate, scope, valid_at, confidence, importance,
                        retention_class, sensitivity, object_entity_id, content_authority,
                        updated_at
                    )
                    SELECT $1::text, 'facts', f.id, f.source_butler, f.tenant_id,
                           f.entity_id,
                           f.subject || ' ' || f.predicate || ': ' || f.content,
                           f.embedding,
                           {tsvector_sql("(f.subject || ' ' || f.predicate || ' ' || f.content)")},
                           'fact', f.subject || ' ' || f.predicate,
                           f.predicate, f.scope, f.valid_at, f.confidence, f.importance,
                           f.retention_class, f.sensitivity, f.object_entity_id,
                           f.content_authority, now()
                    FROM {table} f WHERE f.id = $2
                    ON CONFLICT (source_schema, source_table, source_id) DO UPDATE SET
                        summary = EXCLUDED.summary,
                        embedding = EXCLUDED.embedding,
                        search_vector = EXCLUDED.search_vector,
                        confidence = EXCLUDED.confidence,
                        content_authority = EXCLUDED.content_authority,
                        invalid_at = NULL,
                        updated_at = now()
                    """,
                    source_schema,
                    fact_id,
                )
    return receipt


# ---------------------------------------------------------------------------
# Rule feedback — mark_helpful
# ---------------------------------------------------------------------------


async def mark_helpful(
    pool: Pool,
    rule_id: uuid.UUID,
    *,
    allowed_sensitivities: tuple[str, ...] | list[str] | None = None,
) -> dict | None:
    """Mark a rule as having been applied successfully.

    Atomically increments ``applied_count`` and ``success_count``,
    recalculates ``effectiveness_score``, updates ``last_applied_at``, and
    evaluates whether the rule qualifies for maturity promotion.

    Effectiveness formula::

        effectiveness = success_count / applied_count

    Promotion thresholds:

    - candidate -> established: success_count >= 5 AND effectiveness >= 0.6
    - established -> proven: success_count >= 15 AND effectiveness >= 0.8
      AND age >= 30 days

    Args:
        pool: asyncpg connection pool.
        rule_id: UUID of the rule.
        allowed_sensitivities: Optional server-held sensitivity set. When
            supplied, the authorization predicate is part of the mutation.

    Returns:
        Updated rule as dict, or None if rule not found.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Increment counts and update timestamp in one atomic UPDATE
            conditions = [
                "id = $1",
                "(metadata->>'forgotten')::boolean IS NOT TRUE",
                "retired_at IS NULL",
            ]
            params: list[Any] = [rule_id]
            if allowed_sensitivities is not None:
                params.append(list(allowed_sensitivities))
                conditions.append(
                    f"COALESCE(sensitivity, '{_DEFAULT_CATALOG_SENSITIVITY}') = ANY($2)"
                )
            row = await conn.fetchrow(
                "UPDATE rules "
                "SET applied_count = applied_count + 1, "
                "    success_count = success_count + 1, "
                "    last_applied_at = now() "
                f"WHERE {' AND '.join(conditions)} "
                "RETURNING *",
                *params,
            )
            if row is None:
                return None

            row = dict(row)

            # Recalculate effectiveness
            applied = row["applied_count"]
            success = row["success_count"]
            effectiveness = success / applied if applied > 0 else 0.0

            # Evaluate maturity promotion
            current_maturity = row["maturity"]
            new_maturity = current_maturity

            if current_maturity == "candidate":
                if success >= 5 and effectiveness >= 0.6:
                    new_maturity = "established"
            elif current_maturity == "established":
                age_days = (datetime.now(UTC) - row["created_at"]).days
                if success >= 15 and effectiveness >= 0.8 and age_days >= 30:
                    new_maturity = "proven"

            # Persist effectiveness score and (possibly promoted) maturity
            await conn.execute(
                "UPDATE rules SET effectiveness_score = $1, maturity = $2 WHERE id = $3",
                effectiveness,
                new_maturity,
                rule_id,
            )

            row["effectiveness_score"] = effectiveness
            row["maturity"] = new_maturity

            return row


# Rule feedback — mark_harmful
# ---------------------------------------------------------------------------


async def mark_harmful(
    pool: Pool,
    rule_id: uuid.UUID,
    reason: str | None = None,
    *,
    allowed_sensitivities: tuple[str, ...] | list[str] | None = None,
) -> dict | None:
    """Mark a rule as having caused problems.

    Increments ``harmful_count`` and ``applied_count``, recalculates
    ``effectiveness_score`` using a 4x penalty for harmful marks::

        effectiveness = success / (success + 4 * harmful + 0.01)

    The +0.01 prevents division by zero.

    Evaluates demotion:
    - established -> candidate if effectiveness < 0.6
    - proven -> established if effectiveness < 0.8

    If harmful_count >= 3 and effectiveness < 0.3, sets a flag in metadata
    indicating anti-pattern inversion is needed (will be handled by the
    anti-pattern inversion function).

    Stores the reason (if provided) in metadata.harmful_reasons list.

    Args:
        pool: asyncpg connection pool.
        rule_id: UUID of the rule.
        reason: Optional reason why the rule was harmful.
        allowed_sensitivities: Optional server-held sensitivity set. When
            supplied, the authorization predicate is part of the mutation.

    Returns:
        Updated rule as dict, or None if rule not found.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Increment counts
            conditions = [
                "id = $1",
                "(metadata->>'forgotten')::boolean IS NOT TRUE",
                "retired_at IS NULL",
            ]
            params: list[Any] = [rule_id]
            if allowed_sensitivities is not None:
                params.append(list(allowed_sensitivities))
                conditions.append(
                    f"COALESCE(sensitivity, '{_DEFAULT_CATALOG_SENSITIVITY}') = ANY($2)"
                )
            row = await conn.fetchrow(
                "UPDATE rules "
                "SET applied_count = applied_count + 1, "
                "    harmful_count = harmful_count + 1, "
                "    last_applied_at = now() "
                f"WHERE {' AND '.join(conditions)} "
                "RETURNING *",
                *params,
            )
            if row is None:
                return None

            row = dict(row)

            # Recalculate effectiveness with 4x harmful penalty
            success = row["success_count"]
            harmful = row["harmful_count"]
            effectiveness = success / (success + 4 * harmful + 0.01)

            # Evaluate demotion
            current_maturity = row["maturity"]
            new_maturity = current_maturity

            if current_maturity == "established" and effectiveness < 0.6:
                new_maturity = "candidate"
            elif current_maturity == "proven" and effectiveness < 0.8:
                new_maturity = "established"

            # Update metadata with reason if provided
            metadata = row.get("metadata", {})
            if isinstance(metadata, str):
                metadata = json.loads(metadata)

            # D6: an exposed caller's text never joins a stored rule, whose content
            # the anti-pattern inversion builds from these reasons.
            exposed = is_exposed_lineage()
            if reason and not exposed:
                reasons = metadata.get("harmful_reasons", [])
                reasons.append(reason)
                metadata["harmful_reasons"] = reasons

            # Check for anti-pattern inversion trigger
            if harmful >= 3 and effectiveness < 0.3:
                metadata["needs_inversion"] = True

            # Persist changes
            await conn.execute(
                "UPDATE rules "
                "SET effectiveness_score = $1, maturity = $2, metadata = $3 "
                "WHERE id = $4",
                effectiveness,
                new_maturity,
                metadata,
                rule_id,
            )
            if exposed:
                await _stamp_exposed_mutation(conn, "rules", rule_id)

            row["effectiveness_score"] = effectiveness
            row["maturity"] = new_maturity
            row["metadata"] = metadata

            return row


# ---------------------------------------------------------------------------
# Anti-pattern inversion
# ---------------------------------------------------------------------------


async def invert_to_anti_pattern(
    pool: Pool,
    rule_id: uuid.UUID,
    embedding_engine: EmbeddingEngine,
) -> dict | None:
    """Invert a repeatedly harmful rule into an anti-pattern warning.

    Rewrites the rule content to serve as a warning, re-embeds it,
    and sets maturity to 'anti_pattern'. The original content is
    preserved in metadata.original_content.

    This is triggered when harmful_count >= 3 AND effectiveness < 0.3.

    Args:
        pool: asyncpg connection pool.
        rule_id: UUID of the rule.
        embedding_engine: EmbeddingEngine for re-embedding the new content.

    Returns:
        Updated rule as dict, or None if rule not found or doesn't
        meet anti-pattern criteria.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM rules WHERE id = $1",
                rule_id,
            )
            if row is None:
                return None

            row = dict(row)

            # Check criteria
            if row["harmful_count"] < 3 or row["effectiveness_score"] >= 0.3:
                return None

            # Already an anti-pattern
            if row["maturity"] == "anti_pattern":
                return row

            # Build anti-pattern content
            original_content = row["content"]
            metadata = row.get("metadata", {})
            if isinstance(metadata, str):
                metadata = json.loads(metadata)

            reasons = metadata.get("harmful_reasons", [])
            reasons_text = "; ".join(reasons) if reasons else "repeated failures"

            anti_pattern_content = (
                f"ANTI-PATTERN: Do NOT {original_content}. "
                f"This caused problems because: {reasons_text}"
            )

            # Re-embed the new content
            new_embedding = await embed_async(embedding_engine, anti_pattern_content)
            search_text = preprocess_text(anti_pattern_content)

            # Preserve original content in metadata
            metadata["original_content"] = original_content
            metadata["needs_inversion"] = False

            # Update the rule
            sql = f"""
                UPDATE rules
                SET content = $1,
                    embedding = $2,
                    search_vector = {tsvector_sql("$3")},
                    maturity = 'anti_pattern',
                    metadata = $4
                WHERE id = $5
            """
            await conn.execute(
                sql,
                anti_pattern_content,
                str(new_embedding),
                search_text,
                metadata,
                rule_id,
            )

            row["content"] = anti_pattern_content
            row["embedding"] = new_embedding
            row["maturity"] = "anti_pattern"
            row["metadata"] = metadata

            return row


# ---------------------------------------------------------------------------
# Decay sweep — fading & expiring low-confidence memories
# ---------------------------------------------------------------------------


_LEGACY_FADING_MARKER = "fading"


def _clear_legacy_fading_marker(metadata: dict) -> bool:
    """Drop the sweep's own pre-validity marker; leave every domain key alone.

    Before the ``validity`` column (bu-5ud8p.1) the sweep recorded a fading fact as
    ``metadata.status = 'fading'`` (mem_008 backfilled and cleared those rows). That exact
    value is the only thing it ever wrote, so it is the only thing it may remove: a domain
    status such as a Health condition's ``resolved`` or ``managed`` shares the key and must
    survive (bu-pimdvx). Returns True when the marker was present and removed.
    """
    if metadata.get("status") == _LEGACY_FADING_MARKER:
        del metadata["status"]
        return True
    return False


async def run_decay_sweep(pool: Pool) -> dict:
    """Run a confidence decay sweep across all active (and previously-fading) facts
    and rules (excluding permanent ones with decay_rate=0.0).

    1. Compute effective_confidence = confidence * exp(-decay_rate * days_elapsed)
       where days_elapsed = (now - last_confirmed_at).total_seconds() / 86400
    2. Thresholds are read per-class from memory_policies:
         - fading_threshold  = min_retrieval_confidence
         - expiry_threshold  = min_retrieval_confidence * 0.25
       If the retention_class is not found in memory_policies, fall back to
       the hardcoded defaults (fading=0.2, expiry=0.05) and log a warning.
    3. If effective_confidence < expiry_threshold:
         - For facts with archive_before_delete=true: archive first, then expire.
           If archival fails, skip expiry (fail-closed).
         - Otherwise: set validity='expired' (facts) or metadata.forgotten=true (rules)
    4. If expiry_threshold <= effective_confidence < fading_threshold:
         - Facts: set validity='fading' (the column readers query — see
           src/butlers/api/routers/memory.py and memory_stats). Facts have no
           maturity-style status column, so the column IS the fading signal.
         - Rules: rules have no ``validity`` column (only ``maturity``), so they
           keep the existing metadata.status='fading' convention.
    5. Otherwise (effective_confidence >= fading_threshold): a fact/rule that was
       previously fading recovers — facts move back to validity='active'; rules
       clear metadata.status.

    Because a fading fact's validity is no longer 'active', the source SELECT
    below scans ``validity IN ('active', 'fading')`` so already-fading facts
    keep getting re-evaluated on every run (otherwise they could never recover
    to 'active' or progress to 'expired').

    Every expiry transition (facts -> 'expired', rules -> metadata.forgotten)
    also cascades a ``public.memory_catalog`` disownment (see
    ``_cascade_catalog_disownment``) in the same transaction as the state
    change, so an expired memory can never keep surfacing via cross-butler
    catalog search. Fading transitions do NOT cascade — fading facts remain
    live for retrieval per the memory-retention-policy spec.

    Returns:
        dict with keys: facts_checked, rules_checked, facts_fading, rules_fading,
        facts_expired, rules_expired
    """
    # Hardcoded fallback defaults (used when policy is missing for a class)
    _DEFAULT_FADING_THRESHOLD = 0.2
    _DEFAULT_EXPIRY_THRESHOLD = 0.05

    now = datetime.now(UTC)
    stats = {
        "facts_checked": 0,
        "rules_checked": 0,
        "facts_fading": 0,
        "rules_fading": 0,
        "facts_expired": 0,
        "rules_expired": 0,
    }

    async with pool.acquire() as conn:
        # Load all retention policies upfront to avoid per-row queries
        policy_rows = await conn.fetch(
            "SELECT retention_class, min_retrieval_confidence, archive_before_delete "
            "FROM memory_policies"
        )
        policies: dict[str, dict] = {}
        for row in policy_rows:
            rc = row["retention_class"]
            policies[rc] = {
                "min_conf": row["min_retrieval_confidence"],
                "archive_before_delete": row["archive_before_delete"],
            }

        def _get_thresholds(retention_class: str | None) -> tuple[float, float, bool]:
            """Return (fading_threshold, expiry_threshold, archive_before_delete)."""
            rc = retention_class or ""
            if rc in policies:
                min_conf = policies[rc]["min_conf"]
                return min_conf, min_conf * 0.25, policies[rc]["archive_before_delete"]
            logger.warning(
                "run_decay_sweep: retention_class %r not found in memory_policies; "
                "using hardcoded defaults (fading=%.2f, expiry=%.2f)",
                rc,
                _DEFAULT_FADING_THRESHOLD,
                _DEFAULT_EXPIRY_THRESHOLD,
            )
            return _DEFAULT_FADING_THRESHOLD, _DEFAULT_EXPIRY_THRESHOLD, False

        # ----- Process facts -----
        # validity IN ('active', 'fading') so already-fading facts are
        # re-evaluated each run (able to recover to 'active' or progress to
        # 'expired') instead of getting stuck the moment they first fade.
        facts = await conn.fetch(
            "SELECT id, confidence, decay_rate, last_confirmed_at, created_at, "
            "metadata, retention_class, validity "
            "FROM facts WHERE validity IN ('active', 'fading') AND decay_rate > 0.0"
        )

        for fact in facts:
            stats["facts_checked"] += 1
            anchor = fact["last_confirmed_at"] or fact["created_at"]
            days = (now - anchor).total_seconds() / 86400.0
            eff = fact["confidence"] * math.exp(-fact["decay_rate"] * days)

            metadata = fact["metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata)

            fading_thresh, expiry_thresh, archive_first = _get_thresholds(
                fact.get("retention_class")
            )

            if eff < expiry_thresh:
                _clear_legacy_fading_marker(metadata)
                if archive_first:
                    try:
                        metadata["archived_at"] = now.isoformat()
                        metadata["archived_content"] = True
                        async with conn.transaction():
                            await conn.execute(
                                "UPDATE facts SET validity = "
                                "'expired', metadata = $1, dropped_at = "
                                "CASE WHEN validity IN "
                                "('superseded', 'expired') THEN dropped_at ELSE "
                                "$3 END "
                                "WHERE id = $2",
                                metadata,
                                fact["id"],
                                now,
                            )
                            # Same transaction as the expiry write — a crash here
                            # must never leave the catalog serving an expired fact.
                            await _cascade_catalog_disownment(
                                conn, "facts", [fact["id"]], invalid_at=now
                            )
                    except Exception:
                        logger.error(
                            "run_decay_sweep: archival (or its catalog disownment "
                            "cascade) failed for fact %s; skipping expiry "
                            "(fail-closed for archive_before_delete class)",
                            fact["id"],
                        )
                        continue
                else:
                    try:
                        async with conn.transaction():
                            await conn.execute(
                                "UPDATE facts SET validity = "
                                "'expired', metadata = $1, dropped_at = "
                                "CASE WHEN validity IN "
                                "('superseded', 'expired') THEN dropped_at ELSE "
                                "$3 END "
                                "WHERE id = $2",
                                metadata,
                                fact["id"],
                                now,
                            )
                            await _cascade_catalog_disownment(
                                conn, "facts", [fact["id"]], invalid_at=now
                            )
                    except Exception:
                        logger.error(
                            "run_decay_sweep: expiry (or its catalog disownment "
                            "cascade) failed for fact %s; skipping this fact so "
                            "the rest of the sweep still runs",
                            fact["id"],
                            exc_info=True,
                        )
                        continue
                stats["facts_expired"] += 1
            elif eff < fading_thresh:
                had_stale_status = _clear_legacy_fading_marker(metadata)
                if fact["validity"] != "fading" or had_stale_status:
                    await conn.execute(
                        "UPDATE facts SET validity = 'fading', metadata = $1 WHERE id = $2",
                        metadata,
                        fact["id"],
                    )
                stats["facts_fading"] += 1
            else:
                had_stale_status = _clear_legacy_fading_marker(metadata)
                if fact["validity"] != "active" or had_stale_status:
                    await conn.execute(
                        "UPDATE facts SET validity = 'active', metadata = $1 WHERE id = $2",
                        metadata,
                        fact["id"],
                    )

        # ----- Process rules -----
        rules = await conn.fetch(
            "SELECT id, confidence, decay_rate, last_confirmed_at, created_at, "
            "metadata, retention_class "
            "FROM rules WHERE maturity != 'anti_pattern' AND decay_rate > 0.0 "
            "AND (metadata->>'forgotten')::boolean IS NOT TRUE"
        )

        for rule in rules:
            stats["rules_checked"] += 1
            anchor = rule["last_confirmed_at"] or rule["created_at"]
            days = (now - anchor).total_seconds() / 86400.0
            eff = rule["confidence"] * math.exp(-rule["decay_rate"] * days)

            metadata = rule["metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata)

            fading_thresh, expiry_thresh, _archive_first = _get_thresholds(
                rule.get("retention_class")
            )

            if eff < expiry_thresh:
                metadata["forgotten"] = True
                try:
                    async with conn.transaction():
                        await conn.execute(
                            "UPDATE rules SET forgotten_at = CASE "
                            "WHEN (metadata->>'forgotten')::boolean IS TRUE THEN forgotten_at "
                            "ELSE $3 END, metadata = $1 WHERE id = $2",
                            metadata,
                            rule["id"],
                            now,
                        )
                        # Same transaction as the forgotten-flag write — see the
                        # matching fact-expiry cascade above.
                        await _cascade_catalog_disownment(
                            conn, "rules", [rule["id"]], invalid_at=now
                        )
                except Exception:
                    logger.error(
                        "run_decay_sweep: expiry (or its catalog disownment "
                        "cascade) failed for rule %s; skipping this rule so "
                        "the rest of the sweep still runs",
                        rule["id"],
                        exc_info=True,
                    )
                    continue
                stats["rules_expired"] += 1
            elif eff < fading_thresh:
                metadata["status"] = "fading"
                await conn.execute(
                    "UPDATE rules SET metadata = $1 WHERE id = $2",
                    metadata,
                    rule["id"],
                )
                stats["rules_fading"] += 1
            else:
                if metadata.get("status") == "fading":
                    del metadata["status"]
                    await conn.execute(
                        "UPDATE rules SET metadata = $1 WHERE id = $2",
                        metadata,
                        rule["id"],
                    )

    return stats


async def purge_superseded_facts(pool: Pool, *, older_than_days: int | None) -> dict:
    """Delete superseded facts older than an owner-set horizon; ``None`` deletes nothing.

    A superseded fact is a closed validity interval: it answers "what was true on that day"
    (see ``facts_as_of``), so it is kept unless the owner has set a finite horizon in
    ``public.memory_retention_policies`` (``kind='fact'``, NULL = keep forever; bu-uhbhzq.3).
    Even with a horizon, only a fact whose ``retention_class`` has a per-class policy with
    ``archive_before_delete = false`` and a non-NULL ``ttl_days`` is deleted, so an unknown
    class, ``personal_profile``, ``health_log`` and ``financial_log`` are always kept. The age
    runs from when the fact stopped being true (``dropped_at``, then ``invalid_at``, then
    ``created_at``), not from when it was written.

    Deleting a fact nulls its successor's ``supersedes_id`` (``ON DELETE SET NULL``); that only
    happens under a finite horizon.

    Args:
        pool: asyncpg connection pool.
        older_than_days: The horizon, or ``None`` for no horizon.

    Returns:
        ``{"deleted": n}``, or ``{"deleted": 0, "skipped": "no_horizon"}`` for no horizon.

    [decision] A deleted fact's ``public.memory_catalog`` row is marked stale
    (``confidence = 0``, ``invalid_at`` set) in the same transaction as the ``DELETE``, not
    deleted: butler roles hold no ``DELETE`` grant on it (core_009).
    """
    if older_than_days is None:
        return {"deleted": 0, "skipped": "no_horizon"}
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                deleted_rows = await conn.fetch(
                    "DELETE FROM facts "
                    "WHERE validity = 'superseded' "
                    "AND COALESCE(dropped_at, invalid_at, created_at) "
                    "    < now() - make_interval(days => $1) "
                    "AND retention_class IN ("
                    "    SELECT retention_class FROM memory_policies "
                    "    WHERE archive_before_delete = false AND ttl_days IS NOT NULL) "
                    "RETURNING id",
                    older_than_days,
                )
                deleted_ids = [row["id"] for row in deleted_rows]
                await _cascade_catalog_disownment(conn, "facts", deleted_ids)
            return {"deleted": len(deleted_ids)}
        except Exception:
            logger.error(
                "purge_superseded_facts: superseded purge (or its catalog disownment cascade) "
                "failed; nothing was deleted",
                exc_info=True,
            )
            return {"deleted": 0, "error": "purge_failed"}


async def purge_ha_state_facts(pool: Pool) -> dict:
    """Delete orphaned ``ha_state`` facts regardless of validity.

    These are machine-generated Home Assistant snapshots, not belief history: no code writes
    them any more, so survivors are zombies from when the snapshot loop was disabled, and the
    live state is always available from the HA API. Independent of the superseded purge, so
    neither can stop the other.

    Returns:
        ``{"deleted_ha_state": n}``.
    """
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                ha_deleted_rows = await conn.fetch(
                    "DELETE FROM facts WHERE predicate = 'ha_state' RETURNING id",
                )
                ha_ids = [row["id"] for row in ha_deleted_rows]
                await _cascade_catalog_disownment(conn, "facts", ha_ids)
            return {"deleted_ha_state": len(ha_ids)}
        except Exception:
            logger.error(
                "purge_ha_state_facts: ha_state purge (or its catalog disownment cascade) failed",
                exc_info=True,
            )
            return {"deleted_ha_state": 0, "error": "purge_failed"}


async def facts_as_of(
    pool: Pool,
    *,
    subject: str,
    predicate: str,
    at: datetime,
    entity_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """The facts for ``(subject, predicate)`` whose validity interval contains ``at``.

    A fact is true over ``[COALESCE(valid_at, created_at), COALESCE(invalid_at, dropped_at))``;
    an open end means still current. A superseded fact closes at its ``invalid_at``, or at
    ``dropped_at`` for a writer that set only that (``entity_fact_repoint``). A retracted fact
    is never returned. Storage helper only: default retrieval, search and the catalog still
    leave superseded rows out (bu-uhbhzq.3; the consumer is day replay, bu-uhbhzq.12).
    """
    rows = await pool.fetch(
        "SELECT * FROM facts "
        "WHERE subject = $1 AND predicate = $2 "
        "AND ($3::uuid IS NULL OR entity_id = $3) "
        "AND validity <> 'retracted' "
        "AND COALESCE(valid_at, created_at) <= $4 "
        "AND (COALESCE(invalid_at, dropped_at) IS NULL "
        "     OR COALESCE(invalid_at, dropped_at) > $4) "
        "ORDER BY COALESCE(valid_at, created_at), created_at, id",
        subject,
        predicate,
        entity_id,
        at,
    )
    return [dict(row) for row in rows]
