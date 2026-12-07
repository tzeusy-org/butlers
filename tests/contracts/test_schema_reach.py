# Repository-wide foreign-butler SQL ratchet (bu-ys9hdx.5).
# The retained D17 guards below are the stricter Chronicler-router case.
"""Contract: no cross-schema SQL references in chronicler handlers (RFC D17).

Per design.md §D17, every SQL string literal in ``roster/chronicler/api/router.py``
must reference only relations that resolve into the ``chronicler`` schema.

Rules enforced by this test:
  - ``chronicler.<name>``  → OK if ``<name>`` is in the known relation list; FAIL otherwise.
  - bare ``<name>``        → OK if ``<name>`` is in the known relation list; FAIL otherwise.
  - ``<other_schema>.<name>`` → FAIL unconditionally (cross-schema read).

This test supersedes the partial per-handler guardrails added in earlier PRs
(#1138, #1141, #1144, #1145, #1147, #1148, #1150, #1152) and provides a single
authoritative check for the entire handler module.

Backfill audit result (run 2026-04-25 against main):
  All 11 SQL strings extracted from router.py resolved to known chronicler
  relations. Zero violations found. Clean.

Promoted from tests/chronicler/test_aggregation_no_cross_schema.py [bu-m564i].
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from butlers.testing.source_guard import outermost_matches

pytestmark = pytest.mark.contract

# ---------------------------------------------------------------------------
# Target file
# ---------------------------------------------------------------------------

_ROUTER_PATH = Path(__file__).resolve().parents[2] / "roster" / "chronicler" / "api" / "router.py"

# ---------------------------------------------------------------------------
# Known chronicler-schema relations
#
# Derived from scanning all migration files in roster/chronicler/migrations/:
#   001_chronicler_tables.py  → tables + views
#   004_tier2_cache.py        → tier2_cache table
#   025_day_close_cache_tuple_locks.py → tuple lock registry
#
# Core butler tables (present in every butler schema via the core module):
#   scheduled_tasks
# ---------------------------------------------------------------------------

_CHRONICLER_RELATIONS: frozenset[str] = frozenset(
    {
        # ── Tables (001_chronicler_tables.py) ─────────────────────────────
        "source_adapter_state",
        "projection_checkpoints",
        "point_events",
        "episodes",
        "episode_event_links",
        "overrides",
        "idempotency_keys",
        # ── Tables (014_episode_entities.py) ──────────────────────────────
        "episode_entities",
        # ── Views (001_chronicler_tables.py) ──────────────────────────────
        "v_latest_overrides",
        "v_episodes_corrected",
        "v_point_events_corrected",
        # ── Tables (004_tier2_cache.py) ───────────────────────────────────
        "tier2_cache",
        # ── Tables (025_day_close_cache_tuple_locks.py) ───────────────────
        "day_close_cache_locks",
        # ── Core butler tables (every butler schema) ──────────────────────
        "scheduled_tasks",
        # ── Per-butler tables accessed via fan-out (not via chronicler pool) ─
        # GET /api/chronicler/ops/sessions uses db.fan_out_with_status() to query
        # each butler's sessions table through its own schema-scoped pool.  This
        # does NOT violate D17 — the fan-out never runs SQL through the chronicler
        # pool; it runs through each butler's own connection pool.
        "sessions",
        # GET /api/chronicler/who-you-were-with uses
        # db.fan_out_with_status(butler_names=["relationship"]) to resolve
        # entity_id -> canonical_name through the relationship butler's OWN
        # pool (bare 'entities' resolves via that pool's search_path to
        # public.entities). Same fan_out carve-out as 'sessions' above — never
        # runs through the chronicler pool.
        "entities",
    }
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# SQL verb heuristic: strings that begin with a DML/DDL keyword are SQL.
# This excludes docstrings, log messages, and prose strings that happen to
# contain words like FROM or JOIN.
_SQL_START_RE = re.compile(
    r"^\s*(?:SELECT|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|WITH)\b",
    re.IGNORECASE,
)

# Capture the relation name following FROM or JOIN.
_FROM_JOIN_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_.]*)",
    re.IGNORECASE,
)

# SQL keywords that can appear immediately after FROM or JOIN but are never
# relation names.  For example: "CROSS JOIN LATERAL <expr>" or "JOIN ONLY <table>".
_SQL_NON_RELATION_KEYWORDS = frozenset(
    {
        "lateral",
        "only",
        "inner",
        "outer",
        "left",
        "right",
        "full",
        "cross",
        "natural",
        "select",
        "values",
        "with",
    }
)


def _extract_sql_string_literals(source: str) -> list[str]:
    """Return all string constants from *source* that start with a SQL verb keyword."""
    tree = ast.parse(source)
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SQL_START_RE.match(node.value):
                literals.append(node.value)
    return literals


def _categorize_relation(raw_token: str) -> tuple[str, str | None]:
    """Categorize a raw FROM/JOIN token into (verdict, detail).

    Returns:
        (``"ok"``, None)       – known chronicler relation
        (``"fail"``, detail)   – cross-schema read or unknown bare name
    """
    token = raw_token.strip().lower()
    if not token:
        return ("ok", None)

    # Skip SQL keywords that are not relation names (e.g. LATERAL in
    # "CROSS JOIN LATERAL <function>(...)").
    if token in _SQL_NON_RELATION_KEYWORDS:
        return ("ok", None)

    if "." in token:
        schema, _, bare = token.partition(".")
        if schema == "chronicler":
            # chronicler.<name> — check the bare name is known
            if bare in _CHRONICLER_RELATIONS:
                return ("ok", None)
            return ("fail", f"schema-qualified chronicler reference to unknown relation: {token!r}")
        # Any other schema — unconditional cross-schema fail
        return ("fail", f"cross-schema reference: {token!r}")

    # Bare name — must appear in the chronicler relation list
    if token in _CHRONICLER_RELATIONS:
        return ("ok", None)
    return ("fail", f"unknown bare relation (not in chronicler schema list): {token!r}")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_cross_schema_sql_in_router() -> None:
    """All SQL in router.py must reference only known chronicler-schema relations.

    Validates:
    1. Every FROM/JOIN token in every SQL string literal is either:
       - a bare name present in ``_CHRONICLER_RELATIONS``, or
       - ``chronicler.<name>`` where ``<name>`` is in ``_CHRONICLER_RELATIONS``.
    2. Any other schema-qualified reference (e.g. ``public.contacts``,
       ``connectors.steam_play_history``) causes the test to fail.
    3. Bare names not in ``_CHRONICLER_RELATIONS`` also fail, because the
       test cannot infer ``search_path`` resolution at parse time.
    """
    assert _ROUTER_PATH.exists(), f"router.py not found at {_ROUTER_PATH}"
    source = _ROUTER_PATH.read_text()
    sql_literals = _extract_sql_string_literals(source)

    violations: list[str] = []
    for sql in sql_literals:
        for match in _FROM_JOIN_RE.finditer(sql):
            raw_token = match.group(1)
            verdict, detail = _categorize_relation(raw_token)
            if verdict == "fail":
                # Include a short SQL snippet for context
                snippet = sql.strip()[:120].replace("\n", " ")
                violations.append(f"{detail} [sql: {snippet!r}]")

    assert not violations, (
        f"router.py contains {len(violations)} SQL reference(s) that violate the "
        f"no-cross-schema-read invariant (D17):\n" + "\n".join(f"  {v}" for v in violations)
    )


def test_router_has_extractable_sql_strings() -> None:
    """Sanity check: the extractor must find at least one SQL string in router.py.

    This prevents a false-green result where the router file is empty or the
    SQL heuristic silently matches nothing.
    """
    assert _ROUTER_PATH.exists(), f"router.py not found at {_ROUTER_PATH}"
    source = _ROUTER_PATH.read_text()
    sql_literals = _extract_sql_string_literals(source)
    assert len(sql_literals) >= 1, (
        "Expected to find at least one SQL string literal in router.py; "
        f"found {len(sql_literals)}. The extractor may be broken."
    )


def test_chronicler_relations_list_matches_migrations() -> None:
    """Cross-check: every name in _CHRONICLER_RELATIONS must appear in at least one migration.

    This test detects stale entries in the relations list (e.g. a renamed or
    dropped table whose old name was forgotten in the guardrail).
    """
    migrations_dir = Path(__file__).resolve().parents[2] / "roster" / "chronicler" / "migrations"
    assert migrations_dir.exists(), f"migrations dir not found at {migrations_dir}"

    # Collect all migration source text (skip __init__.py)
    migration_source = ""
    for mig_file in sorted(migrations_dir.glob("*.py")):
        if mig_file.name == "__init__.py":
            continue
        migration_source += mig_file.read_text()

    # Core tables like scheduled_tasks are not created by chronicler migrations —
    # they are part of the core butler schema or accessed via fan_out.
    # 'entities' is public.entities, resolved via fan_out to the relationship
    # butler's own pool (see the _CHRONICLER_RELATIONS comment above) — it will
    # never appear in a chronicler migration file either.
    # Exclude them from this migration-presence check.
    _CORE_BUTLER_TABLES = frozenset({"scheduled_tasks", "sessions", "entities"})

    stale: list[str] = []
    for relation in sorted(_CHRONICLER_RELATIONS - _CORE_BUTLER_TABLES):
        # A relation must appear as a table/view name in at least one migration.
        # We do a simple substring search for the quoted name or bare name.
        if relation not in migration_source:
            stale.append(relation)

    assert not stale, (
        "The following names are in _CHRONICLER_RELATIONS but do not appear in any "
        "chronicler migration file — they may be stale:\n" + "\n".join(f"  {r}" for r in stale)
    )


# Repository-wide ratchet. The three D17 owners above remain its stricter
# Chronicler case: public/unknown bare relations are forbidden there as well.
_ROOT = Path(__file__).resolve().parents[2]
_BUTLER_SCHEMAS = frozenset(p.parent.name for p in (_ROOT / "roster").glob("*/butler.toml"))
_SQL_HEADS = (
    r"SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|WITH|GRANT|REVOKE|TRUNCATE|"
    r"DO|COMMENT|SET|EXPLAIN|COPY|MERGE|PREPARE|DECLARE|CALL|EXECUTE|REFRESH|VALUES|TABLE|BEGIN|START"
)
_SQL_KEYWORD_RE = re.compile(r"\b(?:" + _SQL_HEADS + r")\b", re.IGNORECASE)
_SQL_FRAGMENT_RE = re.compile(
    r"^\s*(?:(?:--[^\n]*(?:\n|$)|/\*.*?\*/)\s*)*"
    r"(?!MERGE\b(?!\s+INTO\b))(?!BEGIN\b(?!\s*(?:(?:WORK|TRANSACTION)\s*)?;))"
    r"(?!START\b(?!\s+TRANSACTION\b))"
    r'(?!TABLE\b(?!\s+(?:ONLY\s+)?[\w."]+\s*(?:$|;|ORDER\b|LIMIT\b|OFFSET\b|FETCH\b|FOR\b)))'
    r"(?:" + _SQL_HEADS + r")\b",
    re.IGNORECASE | re.DOTALL,
)
_SQL_TOKEN_RE = re.compile(r"--|/\*|['\";$]")
_DOLLAR_QUOTE_RE = re.compile(r"\$(?:[^\W\d]\w*)?\$")
_DOLLAR_CODE_BODY_RE = re.compile(
    r"(?:\bDO(?:\s+LANGUAGE\s+\w+)?|"
    r"\bCREATE(?:\s+OR\s+REPLACE)?\s+(?:FUNCTION|PROCEDURE)\b.*\bAS)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_IDENTIFIER = r'"(?:[^"]|"")*"'
_QUALIFIED_RE = re.compile(
    r'(?:(?<![\w.])(?P<quote>"?)(?P<schema>'
    + "|".join(sorted(_BUTLER_SCHEMAS))
    + r")(?P=quote)\s*\.\s*(?P<relation>"
    + _QUOTED_IDENTIFIER
    + r"|[a-zA-Z_][a-zA-Z0-9_]*)|"
    + _QUOTED_IDENTIFIER
    + r")",
    re.IGNORECASE,
)
_DYNAMIC_SLOT = r"(?:\{[^{}]*\}|%\([^)]+\)s|%s)"
_DYNAMIC_RELATION_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE|VIEW|REFERENCES|TRUNCATE)\s+"
    r"(?:(?:ONLY|IF\s+(?:NOT\s+)?EXISTS)\s+)*"
    r'((?:"?\w+"?\s*\.\s*)?"?' + _DYNAMIC_SLOT + r'"?'
    r'(?:\s*\.\s*"?(?:\w+|' + _DYNAMIC_SLOT + r')"?)?)|' + _QUOTED_IDENTIFIER,
    re.IGNORECASE,
)


# One entry per (source file, relation). Remove entries with their source reads;
# additions require an explicitly reviewed architecture/retirement decision.
# Dynamic entries are exact normalized relation slots, not whole-file waivers.
SCHEMA_REACH_ALLOWLIST: dict[tuple[str, str], str] = {
    (
        "src/butlers/jobs/calendar_overcommitment.py",
        "travel.legs",
    ): "sanctioned:REQ-module-calendar-060: read-only, bu-5ii4gj.5 P4b reads confirmed trip legs to project the owner's zone for the off-hours check; fan-out over the travel butler only, no write.",
    (
        "src/butlers/jobs/calendar_overcommitment.py",
        "travel.trips",
    ): "sanctioned:REQ-module-calendar-060: read-only, bu-5ii4gj.5 P4b joins trip status to legs for the confirmed-booking rule; fan-out over the travel butler only, no write.",
    (
        "src/butlers/capability_host/projection.py",
        "<dynamic:{state_view}>",
    ): "dynamic-local: RFC0039 D17 host precondition read of the replicated manifest digest from the mcp_read view butlers.knowledge_read.core.published() derives from the packaged manifest entry for mcp_surface.manifest_state; never a caller-supplied or discovered relation.",
    (
        "src/butlers/capability_host/projection.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D15 canary probe over each mcp_read projection view butlers.knowledge_read.core.published() derives from a packaged manifest table entry; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/chronology.py",
        "<dynamic:{episode_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/chronology.py",
        "<dynamic:{leg_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/chronology.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/entities.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/entities.py",
        "<dynamic:{edge_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/entities.py",
        "<dynamic:{count_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/finance.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/finance.py",
        "<dynamic:{account_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/finance.py",
        "<dynamic:{bill_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/finance.py",
        "<dynamic:{sub_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/health.py",
        "<dynamic:{cond_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/health.py",
        "<dynamic:{fact_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/health.py",
        "<dynamic:{med_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/health.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/records.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/describe.py",
        "<dynamic:{state_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/graph.py",
        "<dynamic:{self.edge_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/graph.py",
        "<dynamic:{self.count_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/search.py",
        "<dynamic:{s.view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/search.py",
        "<dynamic:{source.view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/search.py",
        "<dynamic:{view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/travel.py",
        "<dynamic:{trip_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/travel.py",
        "<dynamic:{leg_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/knowledge_read/travel.py",
        "<dynamic:{document_view}>",
    ): "dynamic-local: RFC0039 D10 pure reader over a mcp_read projection view whose name butlers.knowledge_read.core.published() derives from the packaged manifest entry assigned to this tool; never a caller-supplied or discovered relation.",
    (
        "src/butlers/migrations/public_mcp_owner.py",
        "<dynamic:{qualified(table.source)}>",
    ): "dynamic-local: RFC0039 D3 internal subscriber DDL/read views operate only on a closed decoded canonical manifest source; qualified validates and quotes the approved source namespace and relation, never a discovered export.",
    (
        "src/butlers/migrations/public_mcp_owner.py",
        "<dynamic:{qualified(name)}>",
    ): "dynamic-local: RFC0039 D3 effective subscriber catalog uses only fixed mcp_local/mcp_inbox tables and manifest-derived fixed mcp_read view names; qualified validates both identifiers before SQL generation.",
    (
        "src/butlers/migrations/public_mcp_owner.py",
        "<dynamic:{key_array}>",
    ): "dynamic-review: RFC0039 D3 subscriber primary-key comparison uses IS DISTINCT FROM followed by a rendered SQL text array of closed manifest key identifiers; this exact scanner slot is an array operand, not a relation or foreign read.",
    (
        "src/butlers/migrations/public_mcp.py",
        "relationship.entity_predicate_registry",
    ): "sanctioned: RFC 0039 D2/D4 primary-only validation checks the explicit relationship allowlist against relational-kind source predicates; never adds registry rows to exposure",
    (
        "src/butlers/migrations/public_mcp.py",
        '<dynamic:"{schema}".predicate_registry>',
    ): "dynamic-local: RFC 0039 D4 validator reads the owning memory registry only for a manifest-validated snake-case approved source schema; validates explicit names without expanding exposure",
    (
        "roster/finance/migrations/020_public_projection.py",
        "<dynamic:{quoted}.transactions>",
    ): "dynamic-local: Finance020 derives quoted from current_schema(); overlay DDL/backfill touches only its owning transactions table, including retained flat callers.",
    (
        "roster/finance/migrations/020_public_projection.py",
        "<dynamic:{quoted}.json_fields_public>",
    ): "dynamic-local: Finance020 derives quoted from current_schema(); this is the owning domain scalar materialization, never a foreign-schema selector.",
    (
        "roster/finance/migrations/020_public_projection.py",
        "<dynamic:{quote(schema)}.json_fields_public>",
    ): "dynamic-local: Finance020 downgrade quotes its current_schema() namespace and drops only its own scalar materialization.",
    (
        "roster/finance/migrations/020_public_projection.py",
        "<dynamic:{quote(schema)}.transactions>",
    ): "dynamic-local: Finance020 downgrade removes only overlay columns from its own current_schema() transactions table.",
    (
        "roster/health/migrations/007_public_projection.py",
        "<dynamic:{quote(schema)}.{table}>",
    ): "dynamic-local: Health007 downgrade quotes current_schema() and iterates the closed typed/scalar public-table tuple it owns; no discovered or foreign table.",
    (
        "src/butlers/migrations/__init__.py",
        "<dynamic:{quoted}.alembic_version>",
    ): "dynamic-local: post-memory finalization restricts normalized_schema to None/public/finance/health and quotes that owning namespace; fixed domain revision patterns detect missing installers, not foreign data access.",
    (
        "src/butlers/core/confirm_admission.py",
        "switchboard.effects",
    ): "sanctioned:RFC-0038: Switchboard-owned confirm admission verifies the exact dispatched effect digest and immutable recipient/deadline; no originating-butler schema access (bu-ow5a4)",
    (
        "roster/finance/tests/test_jobs.py",
        "switchboard.butler_registry_control_plane",
    ): "sanctioned:Finance-warning-currentness: privileged independent test observer reads the committed boot successor; production Finance receives no table read grant",
    (
        "roster/switchboard/migrations/052_finance_warning_boot_read.py",
        "<dynamic:{quoted}.butler_registry_control_plane>",
    ): "sanctioned:Finance-warning-currentness: trusted migration-selected schema is quoted and baked into the fixed pure Finance boot reader; no caller relation selector",
    (
        "roster/switchboard/migrations/052_finance_warning_boot_read.py",
        "<dynamic:{quoted}.butler_boot_registrations>",
    ): "sanctioned:Finance-warning-currentness: the same selected-schema pure reader verifies existing committed boot history without creating facts or granting table access",
    (
        "src/butlers/core/finance_warning_control.py",
        "switchboard.butler_registry_control_plane",
    ): "sanctioned:Finance-warning-currentness: fixed Switchboard issuer reads its existing authorized boot facts beside the current catalog snapshot; no Finance table access or new grant",
    (
        "src/butlers/core/queue_claim.py",
        "<dynamic:{queue.table}>",
    ): "dynamic-local: bu-m0vjeb.6 reviewed module-scope ClaimQueue constants for local episodes and public.runtime_attention_outbox; validated identifiers, bound request/row values, existing caller transaction/role and per-adapter authority retained; no new foreign-schema access",
    (
        "roster/chronicler/tests/_inline_ddl.py",
        '<dynamic:"{schema_name}".sessions>',
    ): "sanctioned:RFC-0014: schema-isolation/session projection fixtures with explicit quoted synthetic schemas",
    (
        "roster/chronicler/tests/test_storage_integration.py",
        '<dynamic:"{fake_schema}".sessions>',
    ): "sanctioned:RFC-0014: schema-isolation/session projection fixtures with explicit quoted synthetic schemas",
    (
        "roster/chronicler/tests/test_storage_integration.py",
        '<dynamic:"{schema_a}".sessions>',
    ): "sanctioned:RFC-0014: schema-isolation/session projection fixtures with explicit quoted synthetic schemas",
    (
        "roster/chronicler/tests/test_storage_integration.py",
        '<dynamic:"{schema_b}".sessions>',
    ): "sanctioned:RFC-0014: schema-isolation/session projection fixtures with explicit quoted synthetic schemas",
    (
        "roster/concierge/migrations/001_fleet_views.py",
        "<dynamic:{schema}.sessions>",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "roster/concierge/tests/test_dashboard_read.py",
        "<dynamic:{q.FLEET_SPEND_VIEW}>",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "roster/concierge/tests/test_dashboard_read.py",
        "<dynamic:{schema}.sessions>",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "roster/concierge/tests/test_dashboard_read.py",
        "health.sessions",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "roster/general/migrations/003_ordinary_source_authority.py",
        "<dynamic:{schema}.collection_vocabulary_keys>",
    ): "dynamic-local: quoted current General schema for trigger-owned collection tables; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/general/migrations/003_ordinary_source_authority.py",
        "<dynamic:{schema}.collections>",
    ): "dynamic-local: quoted current General schema for trigger-owned collection tables; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/general/migrations/004_owner_projects.py",
        "<dynamic:{schema}.projects>",
    ): "dynamic-local: quoted current General schema for the owner-project freeze trigger (bu-jv1moa.12); not a foreign-schema exception",
    (
        "roster/messenger/tests/test_delivery_tracking_retirement.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed retired local Messenger table tuple in a test fixture; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/jobs/relationship_jobs.py",
        "switchboard.message_inbox",
    ): "burn-down: existing switchboard.message_inbox coupling; route through owning service or make local schema authority explicit",
    (
        "roster/relationship/migrations/003_consolidate_contacts_to_public.py",
        "<dynamic:relationship.{table}>",
    ): "dynamic-local: Relationship-local table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/migrations/010_drop_legacy_contact_tables.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed local legacy table tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/migrations/030_dedup_contacts_drop_contacts_fks.py",
        "<dynamic:{tbl}>",
    ): "dynamic-local: downgrade restores the closed _SNAPSHOT_TABLES tuple of Relationship-local tables from their local snapshots; inventory justification only, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/migrations/034_fact_evidence_and_coverage.py",
        "<dynamic:{table}>",
    ): "dynamic-local: local evidence/coverage grant table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tests/calendar_projection.py",
        '<dynamic:"{schema}".alembic_version>',
    ): "dynamic-review: frozen baseline relation selector; exact target ownership is unresolved by literal scan and needs inspection, not product cleanup",
    (
        "roster/relationship/tests/calendar_projection.py",
        "health.calendar_sources",
    ): "burn-down: existing health.calendar_sources coupling; route through owning service or make local schema authority explicit",
    (
        "roster/relationship/tests/calendar_projection.py",
        "switchboard.message_inbox",
    ): "burn-down: existing switchboard.message_inbox coupling; route through owning service or make local schema authority explicit",
    (
        "roster/relationship/tests/test_contacts_merge_no_stranded_triples.py",
        "<dynamic:{table}>",
    ): "dynamic-local: public account table fixtures; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tests/test_dedup_contacts_drop_fks_migration.py",
        "<dynamic:{tbl}>",
    ): "dynamic-local: local migration table fixtures; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tests/test_interaction_sync_automated.py",
        "switchboard.message_inbox",
    ): "burn-down: test fixture seeds switchboard.message_inbox directly; route through owning service or make local schema authority explicit",
    (
        "roster/relationship/tests/test_jobs.py",
        "<dynamic:{schema}.calendar_events>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "roster/relationship/tests/test_jobs.py",
        "health.calendar_events",
    ): "burn-down: existing health.calendar_events coupling; route through owning service or make local schema authority explicit",
    (
        "roster/relationship/tests/test_relationship_assert_fact.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed local/public effect table fixture tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tests/test_relationship_assert_fact.py",
        "<dynamic:{t}>",
    ): "dynamic-local: closed local/public effect table fixture tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tests/test_whatsapp_reconciliation.py",
        "chronicler.episode_entities",
    ): "burn-down: companion cross-schema reconciliation fixtures; retire only with executing merge-invariant survivors",
    (
        "roster/relationship/tests/test_whatsapp_reconciliation.py",
        "chronicler.episodes",
    ): "burn-down: companion cross-schema reconciliation fixtures; retire only with executing merge-invariant survivors",
    (
        "roster/relationship/tests/test_whatsapp_reconciliation.py",
        "chronicler.point_events",
    ): "burn-down: companion cross-schema reconciliation fixtures; retire only with executing merge-invariant survivors",
    (
        "roster/relationship/tests/test_whatsapp_reconciliation.py",
        "chronicler.source_adapter_state",
    ): "burn-down: companion cross-schema reconciliation fixtures; retire only with executing merge-invariant survivors",
    (
        "roster/relationship/tools/contacts.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed contact child table tuple; local ownership not statically visible in SQL; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/relationship/tools/whatsapp_reconciliation.py",
        "<dynamic:{qualified}>",
    ): "dynamic-review: catalog-discovered reconciliation relation, quoted at execution; frozen unresolved slot needs ownership inspection, not presumed foreign-read replacement",
    (
        "roster/relationship/tools/whatsapp_reconciliation.py",
        "<dynamic:{relation}>",
    ): "dynamic-review: catalog-discovered reconciliation relation, quoted at execution; frozen unresolved slot needs ownership inspection, not presumed foreign-read replacement",
    (
        "roster/switchboard/migrations/037_qa_receiver_state_view.py",
        "<dynamic:{quoted_schema}.butler_registry>",
    ): "sanctioned:QA-projection: migration-owned receiver/control-plane read surface; schema quoted at runtime",
    (
        "roster/switchboard/migrations/037_qa_receiver_state_view.py",
        "<dynamic:{quoted_schema}.butler_registry_control_plane>",
    ): "sanctioned:QA-projection: migration-owned receiver/control-plane read surface; schema quoted at runtime",
    (
        "roster/switchboard/migrations/038_qa_local_schedule_policy.py",
        "<dynamic:{quoted_schema}.butler_registry_control_plane>",
    ): "sanctioned:QA-projection: migration-owned receiver/control-plane read surface; schema quoted at runtime",
    (
        "roster/switchboard/migrations/053_butler_local_schedule_policy.py",
        "<dynamic:{quoted_schema}.butler_registry_control_plane>",
    ): "sanctioned:butler-local-policy: migration-owned role-derived read of the caller's own control-plane row (generalises sw_038); schema quoted at runtime",
    (
        "roster/switchboard/migrations/047_goal_ledger.py",
        "<dynamic:switchboard.{table}>",
    ): "dynamic-local: owning migration's loop over its fixed ledger table tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/switchboard/migrations/047_goal_ledger.py",
        "<dynamic:{qualified}>",
    ): "dynamic-local: owning migration's loop over its fixed ledger table tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/switchboard/migrations/057_invocation_labels.py",
        "<dynamic:switchboard.{table}>",
    ): "dynamic-local: owning migration's loop over its fixed labelled ledger table tuple (bu-dhloi1.6); not a foreign-schema exception",
    (
        "roster/switchboard/migrations/063_goal_waiting.py",
        "<dynamic:{qualified}>",
    ): "dynamic-local: owning migration's loop over its fixed waiting-record table tuple (bu-dhloi1.7); not a foreign-schema exception",
    (
        "roster/switchboard/migrations/059_owner_policy.py",
        "<dynamic:{qualified}>",
    ): "dynamic-local: owning migration's loop over its fixed owner-policy table tuple (bu-dhloi1.10); not a foreign-schema exception",
    (
        "roster/switchboard/migrations/072_decision_sets.py",
        "<dynamic:{qualified}>",
    ): "dynamic-local: owning migration's loop over its fixed decision-set table tuple (bu-4c7nvp.1.3); not a foreign-schema exception",
    (
        "roster/switchboard/migrations/073_owner_decisions.py",
        "<dynamic:{qualified}>",
    ): "dynamic-local: owning migration's loop over its fixed owner-decision table tuple (bu-4c7nvp.1.3); not a foreign-schema exception",
    (
        "roster/switchboard/tests/test_identity_injection.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "roster/switchboard/tests/test_identity_mint_concurrency_integration.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "roster/switchboard/tests/test_switchboard_no_fact_writes.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "roster/travel/migrations/002_metadata_backfill.py",
        "<dynamic:travel.{table}>",
    ): "dynamic-local: Travel-local closed metadata table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/travel/tests/test_bookings.py",
        "<dynamic:{table}>",
    ): "dynamic-local: Travel table fixtures; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/travel/tests/test_migration_travel_002.py",
        "<dynamic:travel.{table}>",
    ): "dynamic-local: Travel-local migration table fixture tuple; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "roster/travel/tools/bookings.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed booking table_map; Travel ownership hidden behind table selector; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/api/approval_review.py",
        "<dynamic:{table}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/external_proposal_review.py",
        "relationship.external_fact_proposals",
    ): "sanctioned: RFC 0039 D13 step 4 and REQ-dashboard-approvals-904; the owner's typed approvals review reads the note, evidence URL, payload and state of the one proposal backing a pending action (keyed by proposal_id and pending_action_id) for inert display and the approve-time binding check; read-only, the Relationship importer stays the only writer",
    (
        "src/butlers/api/read_models/activity.py",
        "<dynamic:{episodes_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/read_models/search.py",
        "relationship.entity_facts",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/approvals.py",
        "switchboard.dead_letter_queue",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/contacts.py",
        "relationship.entity_facts",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/data_ops.py",
        "<dynamic:{table}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/data_ops.py",
        "<dynamic:{rel}>",
    ): "dynamic-review: closed memory-relation export template; per-butler pool, never a shared schema",
    (
        "src/butlers/api/routers/data_ops.py",
        "<dynamic:{source}>",
    ): "dynamic-review: closed memory-relation export source expanded per butler on its own pool",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.budgets",
    ): "sanctioned: RFC 0038 D19 and bu-0rbswe; the owner-authenticated goal-ledger read API projects the ledger content-free through the switchboard pool; read-only, the runner and broker stay the only writers",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.effects",
    ): "sanctioned: RFC 0038 D19 and bu-0rbswe; the owner-authenticated goal-ledger read API projects the ledger content-free through the switchboard pool; read-only, the runner and broker stay the only writers",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.goal_region_reads",
    ): "sanctioned: RFC 0038 D19 and bu-85bqeq.5; content-free Switchboard-owned effect participation projection for bounded owner-authenticated region reads",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.goal_outcomes",
    ): "sanctioned: RFC 0038 D19 and bu-0rbswe; the owner-authenticated goal-ledger read API projects the ledger content-free through the switchboard pool; read-only, the runner and broker stay the only writers",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.goals",
    ): "sanctioned: RFC 0038 D19 and bu-0rbswe; the owner-authenticated goal-ledger read API projects the ledger content-free through the switchboard pool; read-only, the runner and broker stay the only writers",
    (
        "src/butlers/api/routers/goals.py",
        "switchboard.invocations",
    ): "sanctioned: RFC 0038 D19 and bu-0rbswe; the owner-authenticated goal-ledger read API projects the ledger content-free through the switchboard pool; read-only, the runner and broker stay the only writers",
    (
        "src/butlers/api/routers/identity.py",
        "relationship.entity_facts",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{episodes_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{facts_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/modules/memory/tools/entities.py",
        "<dynamic:{relation}>",
    ): "dynamic-local: bu-y66o00.16 forget/delete retraction runs on each butler's own pool, against its own facts table named by _memory_relation or the default search-path facts; never another schema's relation",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{rules_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{tombstones_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/preferences.py",
        "<dynamic:{facts_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/priority_contacts.py",
        "relationship.entity_facts",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/secrets_v2.py",
        "<dynamic:{found_relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/secrets_v2.py",
        "<dynamic:{relation}>",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/spotify.py",
        "switchboard.connector_registry",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/api/routers/whatsapp.py",
        "switchboard.connector_registry",
    ): "pending-bu-lsxqb0.2: on-demand schema-selected dashboard/calendar source read; no exception adopted here",
    (
        "src/butlers/bootstrap_prerequisite.py",
        '<dynamic:"{admin}".bootstrap_configuration>',
    ): "dynamic-review: frozen baseline relation selector; exact target ownership is unresolved by literal scan and needs inspection, not product cleanup",
    (
        "src/butlers/chronicler/adapters/base.py",
        "<dynamic:{table}>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface; keyset_page builds the page query over the adapter's own fixed source table",
    (
        "src/butlers/chronicler/adapters/calendar.py",
        "<dynamic:{quoted}.calendar_event_entities>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/calendar.py",
        "<dynamic:{quoted}.calendar_event_instances>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/calendar.py",
        "<dynamic:{quoted}.calendar_events>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/calendar.py",
        "<dynamic:{quoted}.calendar_sources>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/comms.py",
        "relationship.entity_facts",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/google_health.py",
        "health.facts",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/meals.py",
        "health.meals",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/reading.py",
        "health.facts",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/sessions.py",
        "<dynamic:{quoted}.sessions>",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/sessions.py",
        "relationship.entity_facts",
    ): "sanctioned:RFC-0014: declared read-only source-adapter surface (calendar/session slots enumerate configured schemas)",
    (
        "src/butlers/chronicler/adapters/calendar_revisions.py",
        "chronicler.daily_repair_control",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay control read for the owner timezone; schema and relation are constants, not caller-selected",
    (
        "src/butlers/modules/calendar/organizer_decisions.py",
        "switchboard.connector_registry",
    ): "sanctioned:REQ-module-calendar-042: owner-only dashboard verb run on the Switchboard pool; reads the registered calendar endpoints to scope the rules",
    (
        "src/butlers/modules/calendar/organizer_decisions.py",
        "switchboard.ingestion_rules",
    ): "sanctioned:REQ-module-calendar-042: owner-only dashboard verb run on the Switchboard pool; writes calendar-scoped Vouch and Block rules, never a global rule",
    (
        "src/butlers/chronicler/adapters/situation.py",
        "chronicler.daily_repair_control",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay control for daily repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/adapters/situation.py",
        "chronicler.daily_repair_days",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay days for daily repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/anchors.py",
        "relationship.address_geocodes",
    ): "sanctioned:REQ-butler-chronicler-015: read-only owner anchor geocodes Relationship publishes to butler_chronicler_rw (REQ-butler-relationship-006)",
    (
        "src/butlers/chronicler/anchors.py",
        "relationship.entity_facts",
    ): "sanctioned:REQ-butler-chronicler-015: read-only owner works-at / has-address / residence facts for anchor places",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_archive",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned repair archive; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_control",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay control for daily repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_days",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay days for daily repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_rollup_flags",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned rollup flags reconciled by historical repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_rollups",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned daily rollups reconciled by historical repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.v_episodes_corrected",
    ): "sanctioned:Chronicler_030: fixed-schema corrected episode view used by historical repair; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/flags.py",
        "chronicler.day_source_availability",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): append-only frozen per-day source availability written once after a day closes and read by flag evaluation; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/flags.py",
        "chronicler.daily_repair_days",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): marks a repaired day's historical flag status frozen once its availability is recorded; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/flags.py",
        "chronicler.daily_rollup_flags",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): one-shot correction drops a retired source from past feeder_dark flags; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/flags.py",
        "chronicler.retired_flag_corrections",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): append-only trace of each retired-source correction to a past feeder_dark flag; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/flags.py",
        "chronicler.source_adapter_state",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): reads the declared retired sources for the one-shot flag correction; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.day_source_availability",
    ): "sanctioned:chronicler_042 (bu-uhbhzq.2): a rebuilt day keeps historical_flags_status frozen when its availability snapshot exists; schema and relation are constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/jobs.py",
        "chronicler.daily_repair_control",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned replay control gates rollup work; schema and relation are constants, not caller-selected",
    (
        "src/butlers/chronicler/jobs.py",
        "chronicler.daily_repair_days",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned repair days gate rollup work; schema and relation are constants, not caller-selected",
    (
        "src/butlers/connectors/cursor_store.py",
        "switchboard.connector_registry",
    ): "burn-down: existing switchboard.connector_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/connectors/gmail.py",
        "switchboard.attachment_refs",
    ): "burn-down: existing switchboard.attachment_refs coupling (was unqualified, so unseen); the connector alone holds Gmail credentials, so it serves attachment_materialize requests from this row",
    (
        "src/butlers/connectors/known_contact_snapshot.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling (lifted out of gmail_policy.py, bu-q7vx1q.42); route through owning service or make local schema authority explicit",
    (
        "src/butlers/connectors/google_drive.py",
        "switchboard.connector_registry",
    ): "burn-down: existing switchboard.connector_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/connectors/owntracks.py",
        "switchboard.connector_registry",
    ): "burn-down: existing switchboard.connector_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/connectors/telegram_bot.py",
        "switchboard.media_refs",
    ): "burn-down: existing switchboard.media_refs coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/control.py",
        "switchboard.butler_secrets",
    ): "sanctioned:RFC-0038: KEY_ABSENT_STAGE startup refuses when Switchboard's own secret store holds GOAL private-key metadata (secret_key names only, never values); public.butler_secrets is checked beside it",
    (
        "src/butlers/core/condition_ledger.py",
        "<dynamic:{table}>",
    ): "dynamic-local: validated public condition-ledger relation selector; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/jobs/external_deadman.py",
        "switchboard.butler_registry",
    ): "sanctioned:REQ-infrastructure-reliability-002: Dashboard-owned deterministic deadman reads its existing Switchboard pool's registry names/TTLs to require complete fleet coverage; no other domain or write authority",
    (
        "src/butlers/jobs/external_deadman.py",
        "switchboard.butler_registry_control_plane",
    ): "sanctioned:REQ-infrastructure-reliability-002: same Dashboard controller reads receiver boot/policy/readiness facts through its existing Switchboard pool; missing facts refuse, no new role/grant or domain reach",
    (
        "src/butlers/core/control_plane_identity.py",
        "switchboard.butler_registry",
    ): "burn-down: existing switchboard.butler_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/control_plane_identity.py",
        "switchboard.butler_registry_control_plane",
    ): "burn-down: existing switchboard.butler_registry_control_plane coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/corrections.py",
        "<dynamic:{corrections_table}>",
    ): "dynamic-local: schema-qualified session/state/memory correction selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/corrections.py",
        "<dynamic:{memory_table}>",
    ): "dynamic-local: schema-qualified session/state/memory correction selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/corrections.py",
        "<dynamic:{sessions_table}>",
    ): "dynamic-local: schema-qualified session/state/memory correction selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/corrections.py",
        "<dynamic:{state_table}>",
    ): "dynamic-local: schema-qualified session/state/memory correction selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/corrections.py",
        "<dynamic:{table}>",
    ): "dynamic-local: schema-qualified session/state/memory correction selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/deployments.py",
        '<dynamic:"{schema}".alembic_version>',
    ): "dynamic-review: frozen baseline relation selector; exact target ownership is unresolved by literal scan and needs inspection, not product cleanup",
    (
        "src/butlers/core/entity_graph_edges.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/fact_authority.py",
        "switchboard.message_inbox",
    ): "burn-down: existing switchboard.message_inbox coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/fleet_conditions.py",
        "switchboard.butler_registry_control_plane",
    ): "burn-down: existing switchboard.butler_registry_control_plane coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/spend_pools.py",
        "switchboard.budget_pools",
    ): "sanctioned:RFC-0038 D10: the monthly spend pools reserved in the admission transaction and charged in the goal budget's transaction on the Switchboard runtime role (sw_084, bu-jv1moa.1)",
    (
        "src/butlers/core/spend_pools.py",
        "switchboard.pool_reservations",
    ): "sanctioned:RFC-0038 D10: the monthly spend pools reserved in the admission transaction and charged in the goal budget's transaction on the Switchboard runtime role (sw_084, bu-jv1moa.1)",
    (
        "src/butlers/core/spend_pools.py",
        "switchboard.charge_goal_reservation",
    ): "sanctioned:RFC-0038 D10: the monthly spend pools reserved in the admission transaction and charged in the goal budget's transaction on the Switchboard runtime role (sw_084, bu-jv1moa.1)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.admission_attempt_bindings",
    ): "sanctioned:RFC-0038: D1/D17 Switchboard-owned immutable admission retry identity; same ledger transaction and runtime role as canonical decisions (bu-lb99gq)",
    (
        "src/butlers/goal_runner/owner_recovery.py",
        "switchboard.goals",
    ): "sanctioned:RFC-0038 S6: the owner-retry evidence reader reads the failed goal's exposure label (bu-dhloi1.14 4b)",
    (
        "src/butlers/goal_runner/owner_failure.py",
        "switchboard.goal_inbox_releases",
    ): "sanctioned:RFC-0038 S2.2/S6: content-blind count of owner replies a goal released unread (sw_070), read to state it on the owner cause line (bu-dhloi1.323)",
    (
        "src/butlers/core/break_through.py",
        "switchboard.break_through_hits",
    ): "sanctioned:bu-s11n0s.8 S1: the ingest sensor's content-blind (clause, request) hit record (sw_080), written on the Switchboard runtime pool that ingest already holds",
    (
        "src/butlers/core/break_through_decay.py",
        "switchboard.break_through_hits",
    ): "sanctioned:bu-s11n0s.8 S4: the decay sweep reads the content-blind hit record (clause ids and times) on the Switchboard pool it runs on, to age a clause",
    (
        "src/butlers/goal_runner/owner_recovery.py",
        "switchboard.pending_asks",
    ): "sanctioned:RFC-0038 S6: Run/Drop decisions over the Switchboard-owned pending_asks (bu-dhloi1.14 4b)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.pending_asks",
    ): "sanctioned:RFC-0038 S6: Switchboard-owned pending_asks; the admission refusal remembers an owner ask in the refusing ledger transaction's role (bu-dhloi1.14)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.admission_decisions",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.budgets",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.effects",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.goal_inbox",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.goals",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    (
        "src/butlers/core/goal_ledger.py",
        "switchboard.invocations",
    ): "sanctioned:RFC-0038: Switchboard-owned goal ledger; D1/D17 control-plane record with qualified SQL allocated to core/goal_ledger.py (bu-fkoexp)",
    **{
        ("src/butlers/capability_broker/ledger.py", f"switchboard.{table}"): (
            "sanctioned:RFC-0038: D7/D11 broker per-call transaction over the Switchboard-owned "
            "goal ledger; qualified SQL allocated to capability_broker/ledger.py (bu-cadcr1)"
        )
        for table in ("budgets", "effects", "goals", "invocations")
    },
    **{
        ("src/butlers/capability_broker/invites.py", f"switchboard.{relation}"): (
            "sanctioned:bu-5ii4gj.8.1 S1: the broker records a goal's calendar invite attendees "
            "(keyed digests by position, no address) and their closed-enum echoes in the "
            "Switchboard-owned goal ledger (sw_088); qualified SQL allocated to "
            "capability_broker/invites.py"
        )
        for relation in ("effect_attendees", "effect_echoes", "effects")
    },
    (
        "src/butlers/capability_broker/ledger.py",
        "switchboard.broker_refusals",
    ): (
        "sanctioned:RFC-0038: D7 durable broker refusal records in the Switchboard-owned "
        "ledger (sw_056); qualified SQL allocated to capability_broker/ledger.py (bu-m1u7zy.12)"
    ),
    **{
        ("src/butlers/capability_broker/ledger.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: S1 label joins at the runner's reads over the "
            "Switchboard-owned goal ledger (sw_057); qualified SQL allocated to "
            "capability_broker/ledger.py (bu-dhloi1.6)"
        )
        for relation in ("goal_inbox", "goal_label_exposed", "goal_label_union")
    },
    **{
        ("src/butlers/capability_broker/boundaries.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: M7 typed boundaries (handles, extraction cache, child "
            "results; sw_058) over the Switchboard-owned goal ledger; qualified SQL allocated "
            "to capability_broker/boundaries.py (bu-4c7nvp.1.2)"
        )
        for relation in (
            "effects",
            "extraction_cache",
            "goal_child_results",
            "goal_handles",
            "invocations",
        )
    },
    **{
        ("src/butlers/core/goal_waiting.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: S2/S2.2 waiting records (sw_063) over the Switchboard-owned "
            "goal ledger; qualified SQL allocated to core/goal_waiting.py (bu-dhloi1.7)"
        )
        for relation in (
            "budgets",
            "goal_plans",
            "goals",
            "invocations",
            "owner_threads",
            "wait_envelopes",
            "wait_generations",
            "wake_intents",
        )
    },
    **{
        ("src/butlers/core/goal_wake.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: S2.1/S2.2 wake admission (sw_063) over the Switchboard-owned "
            "goal ledger; qualified SQL allocated to core/goal_wake.py (bu-dhloi1.7)"
        )
        for relation in (
            "admission_attempt_bindings",
            "admission_decisions",
            "goal_epochs",
            "goal_inbox",
            "goals",
            "invocations",
            "wait_envelopes",
            "wait_generations",
            "wake_intents",
        )
    },
    **{
        ("src/butlers/goal_runner/ledger.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D9-D11/D14 goal runner over the Switchboard-owned goal "
            "ledger (sw_062 outcomes and invocation accounting); qualified SQL allocated to "
            "goal_runner/ledger.py (bu-u5s4w8)"
        )
        for relation in (
            "broker_refusals",
            "budgets",
            "effects",
            "goal_child_results",
            "goal_inbox",
            "goal_inbox_releases",
            "goal_outcomes",
            "goal_plans",
            "goals",
            "invocations",
            "wait_envelopes",
            "wait_generations",
            "wake_intents",
        )
    },
    **{
        ("src/butlers/goal_runner/ledger.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: S1/S2.2 a wake lead starts with its epoch's label (sw_063) "
            "over the Switchboard-owned goal ledger; qualified SQL allocated to "
            "goal_runner/ledger.py (bu-dhloi1.305)"
        )
        for relation in ("goal_epochs", "goal_label_start")
    },
    **{
        ("src/butlers/core/decision_sets.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D13/M7 decision sets (sw_072) over the Switchboard-owned goal "
            "ledger; qualified SQL allocated to core/decision_sets.py (bu-4c7nvp.1.3)"
        )
        for relation in (
            "budgets",
            "decision_set_items",
            "decision_set_versions",
            "decision_sets",
            "effects",
            "goals",
            "invocations",
        )
    },
    **{
        ("src/butlers/goal_runner/ledger.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D11/D13 evidence-based completion (sw_075) reads owner "
            "decision receipts and records the settled goal's evidence over the "
            "Switchboard-owned goal ledger; qualified SQL allocated to goal_runner/ledger.py "
            "(bu-4c7nvp.1.3)"
        )
        for relation in ("goal_outcome_evidence", "owner_decision_items")
    },
    **{
        ("src/butlers/goal_runner/ledger.py", f"switchboard.{relation}"): (
            "sanctioned:bu-5ii4gj.8.1 S2: a wait on the goal's own invite reads the attendees "
            "recorded for its committed effects and their closed-enum echoes (sw_088) over the "
            "Switchboard-owned goal ledger; qualified SQL allocated to goal_runner/ledger.py"
        )
        for relation in ("effect_attendees", "effect_echoes")
    },
    ("src/butlers/perception/mode_overlay.py", "switchboard.owner_mode_overlay"): (
        "sanctioned:RFC-0038: S3.1 owner mode edits (sw_076, bu-u33sb7) live in the "
        "Switchboard-owned overlay beside owner policy, written in the same transaction as "
        "the mode_loosen dashboard step-up; qualified SQL allocated to "
        "perception/mode_overlay.py (bu-dhloi1.21)"
    ),
    ("src/butlers/capability_broker/ledger.py", "switchboard.wait_envelopes"): (
        "sanctioned:RFC-0038: D7/S2.1 the lead's goal.inbox read names the effect a timer wait "
        "rode on when the owner rejected it (rejected_effect_id, an id only), from the "
        "Switchboard-owned wait envelope (sw_063); qualified SQL allocated to "
        "capability_broker/ledger.py (bu-dhloi1.305)"
    ),
    ("src/butlers/perception/mode_entries.py", "switchboard.owner_mode_entries"): (
        "sanctioned:RFC-0038: S3.1 owner mode entries and exits (sw_077, bu-u33sb7) live in "
        "the Switchboard-owned entries beside the mode overlay, written in the same "
        "transaction as the mode_loosen dashboard step-up; qualified SQL allocated to "
        "perception/mode_entries.py (bu-dhloi1.21)"
    ),
    ("src/butlers/perception/mode_projection.py", "switchboard.owner_mode_entries"): (
        "sanctioned:RFC-0038: S3.1 the owner.mode projection reads only the owner's mode "
        "entries (sw_077) as perception_context_writer and writes them through "
        "perception_write; qualified SQL allocated to perception/mode_projection.py "
        "(bu-dhloi1.21)"
    ),
    **{
        ("src/butlers/core/decision_sets.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D13/S2.2 a decision-set wait reads its version's owner "
            "decision receipt (sw_073) over the Switchboard-owned goal ledger; qualified SQL "
            "allocated to core/decision_sets.py (bu-4c7nvp.1.3)"
        )
        for relation in ("owner_decision_items", "owner_decisions")
    },
    **{
        ("src/butlers/capability_broker/owner_decisions.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D11-D13/M7 owner decision receipts and the decision-set "
            "resolver (sw_073) over the Switchboard-owned goal ledger, including the timer wait "
            "an approved or rejected effect carries (wait_envelopes, wake_intents; "
            "bu-dhloi1.305); qualified SQL allocated to capability_broker/owner_decisions.py "
            "(bu-4c7nvp.1.3)"
        )
        for relation in (
            "decision_set_versions",
            "effects",
            "goal_epochs",
            "goals",
            "owner_decision_items",
            "owner_decisions",
            "wait_envelopes",
            "wake_intents",
        )
    },
    **{
        ("src/butlers/goal_runner/owner_failure.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: S6 owner failure cause line (sw_068) over the Switchboard-owned "
            "goal ledger; qualified SQL allocated to goal_runner/owner_failure.py (bu-dhloi1.14)"
        )
        for relation in ("broker_refusals", "effects", "goals", "pending_asks")
    },
    **{
        ("src/butlers/goal_runner/decision_set_cards.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: M7 decision-set card sweep over the Switchboard-owned set "
            "versions and owner decision receipts, on the Switchboard pool (bu-jv1moa.75)"
        )
        for relation in ("decision_set_versions", "owner_decisions")
    },
    **{
        ("src/butlers/capability_broker/m7_report.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: M7 gate report, content-blind counts over the owner-only "
            "S1 measurements view and sw_058 stores (bu-4c7nvp.1.2)"
        )
        for relation in (
            "admission_decisions",
            "extraction_cache",
            "goal_child_results",
            "goal_handles",
            "invocation_exposure_measurements",
            "source_containments",
        )
    },
    **{
        ("src/butlers/core/source_containment.py", f"switchboard.{relation}"): (
            "sanctioned:RFC-0038: D13 Contain over the Switchboard-owned admission ledger "
            "(sw_058); qualified SQL allocated to core/source_containment.py (bu-4c7nvp.1.2)"
        )
        for relation in ("admission_decisions", "goals", "source_containments")
    },
    (
        "src/butlers/capability_broker/ledger.py",
        "switchboard.owner_policy_holds",
    ): (
        "sanctioned:RFC-0038: S1 owner-law hold receipts in the Switchboard-owned ledger "
        "(sw_059); qualified SQL allocated to capability_broker/ledger.py (bu-dhloi1.10)"
    ),
    **{
        ("src/butlers/core/owner_policy.py", f"switchboard.{table}"): (
            "sanctioned:RFC-0038: S1 owner tighten-only policy in the Switchboard-owned "
            "ledger (sw_059); qualified SQL allocated to core/owner_policy.py (bu-dhloi1.10)"
        )
        for table in (
            "owner_policy_holds",
            "owner_policy_receipts",
            "owner_policy_state",
            "owner_policy_terms",
        )
    },
    (
        "src/butlers/core/ingestion_events.py",
        "switchboard.connector_registry",
    ): "burn-down: existing switchboard.connector_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/core/runtime_config.py",
        "<dynamic:{self._schema}.runtime_config>",
    ): "dynamic-local: configured runtime schema; source ownership is dynamic; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/core/runtime_config.py",
        "switchboard.runtime_config",
    ): "sanctioned:RFC-0038: goal admission reads only Switchboard's explicit goal_admission_config snapshot (D10, bu-fkoexp)",
    (
        "src/butlers/daemon.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/entity_facts_channels.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/identity.py",
        "relationship.entity_facts",
    ): "retire:bu-ys9hdx.4: identity/channel resolution source and its fixture authority",
    (
        "src/butlers/ingestion_policy.py",
        "switchboard.ingestion_rules",
    ): "burn-down: existing switchboard.ingestion_rules coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/atmosphere_consumers.py",
        "travel.trips",
    ): "burn-down: existing travel.trips coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/briefing.py",
        "education.mind_map_nodes",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "education.mind_maps",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "education.quiz_responses",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "general.v_briefing_contributions",
    ): "sanctioned:RFC-0010: migration-tracked daily briefing contribution view",
    (
        "src/butlers/jobs/briefing.py",
        "travel.accommodations",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "travel.documents",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "travel.legs",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/briefing.py",
        "travel.trips",
    ): "burn-down: direct education/travel tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "education.mind_map_nodes",
    ): "burn-down: direct education overlay tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "education.mind_maps",
    ): "burn-down: direct education overlay tables; RFC-0010 sanctions contribution views, not these raw reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "travel.accommodations",
    ): "burn-down: direct travel overlay tables; RFC-0020 sanctions the contribution view, not these direct reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "travel.documents",
    ): "burn-down: direct travel overlay tables; RFC-0020 sanctions the contribution view, not these direct reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "travel.legs",
    ): "burn-down: direct travel overlay tables; RFC-0020 sanctions the contribution view, not these direct reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "travel.reservations",
    ): "burn-down: direct travel overlay tables; RFC-0020 sanctions the contribution view, not these direct reads",
    (
        "src/butlers/jobs/calendar_overlay.py",
        "travel.trips",
    ): "burn-down: direct travel overlay tables; RFC-0020 sanctions the contribution view, not these direct reads",
    (
        "src/butlers/jobs/calendar_prep.py",
        "switchboard.message_inbox",
    ): "burn-down: existing switchboard.message_inbox coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/context_producers.py",
        "travel.trips",
    ): "burn-down: existing travel.trips coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/deploy_drift.py",
        '<dynamic:"{schema}".alembic_version>',
    ): "dynamic-review: frozen baseline relation selector; exact target ownership is unresolved by literal scan and needs inspection, not product cleanup",
    (
        "src/butlers/jobs/flight_status.py",
        "travel.legs",
    ): "burn-down: existing travel.legs coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/flight_status.py",
        "travel.trips",
    ): "burn-down: existing travel.trips coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/home.py",
        "home.maintenance_items",
    ): "burn-down: existing home.maintenance_items coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/meeting_debrief.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/jobs/retention.py",
        '<dynamic:connectors."{name}">',
    ): "dynamic-local: validated schema-specific session_process_logs selector; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/jobs/retention.py",
        "<dynamic:{table}>",
    ): "dynamic-local: validated schema-specific session_process_logs selector; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/jobs/spend.py",
        "<dynamic:{schema}.sessions>",
    ): "burn-down: dynamic fleet session schema enumeration; not the RFC-0030 Concierge view",
    (
        "src/butlers/migrations/projection.py",
        "<dynamic:{table}>",
    ): "dynamic-local: RFC 0039 D2 replica-identity helper; the calling chain names its own table and identifiers are validated; no foreign-schema access",
    (
        "src/butlers/modules/approvals/email_guard.py",
        "relationship.entity_facts",
    ): "retire:bu-ys9hdx.4: identity/channel resolution source and its fixture authority",
    (
        "src/butlers/modules/approvals/migrations/003_fingerprint_v2.py",
        "<dynamic:{table_name}>",
    ): "dynamic-local: local approvals table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/contacts/email_identity_matching.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/modules/dashboard_read/queries.py",
        "concierge.v_fleet_sessions",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "src/butlers/modules/dashboard_read/queries.py",
        "concierge.v_fleet_spend",
    ): "sanctioned:RFC-0030: fleet session/spend views and exact source/grant fixtures",
    (
        "src/butlers/modules/memory/tools/entities.py",
        "relationship.contact_entity_map",
    ): "sanctioned:owner-decision-bu-dhloi1.124: a memory entity delete severs the deleted entity's contact bridge row in its own transaction, as forget does; one fixed DELETE, no other Relationship access",
    (
        "src/butlers/modules/memory/ann_observability.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed local memory tier tables; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/authority_demotion.py",
        "<dynamic:{_q(schema, )}>",
    ): "dynamic-local: closed local memory table helpers; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/authority_demotion.py",
        "<dynamic:{_q(schema, table)}>",
    ): "dynamic-local: closed local memory table helpers; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/authority_demotion.py",
        "<dynamic:{events}>",
    ): "dynamic-local: closed local memory table helpers; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/authority_demotion.py",
        "<dynamic:{links}>",
    ): "dynamic-local: closed local memory table helpers; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/knowledge_gaps.py",
        "relationship.entity_facts",
    ): "burn-down: Relationship-only branch of shared memory code; preserve local fact/coverage behavior when exposing ownership",
    (
        "src/butlers/modules/memory/knowledge_gaps.py",
        "relationship.entity_predicate_registry",
    ): "burn-down: Relationship-only branch of shared memory code; preserve local fact/coverage behavior when exposing ownership",
    (
        "src/butlers/modules/memory/knowledge_gaps.py",
        "relationship.fact_coverage",
    ): "burn-down: Relationship-only branch of shared memory code; preserve local fact/coverage behavior when exposing ownership",
    (
        "src/butlers/modules/memory/migrations/004_embedding_model_version.py",
        "<dynamic:{table}>",
    ): "dynamic-local: local memory tier table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/migrations/013_content_authority.py",
        "<dynamic:{table}>",
    ): "dynamic-local: local memory tier table loop; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/reembedding.py",
        "<dynamic:{relation}>",
    ): "dynamic-local: validated memory-tier/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/reembedding.py",
        "<dynamic:{table}>",
    ): "dynamic-local: validated memory-tier/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.episode_tombstones",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "verifies mem010 tombstones after isolated test_retention_* batches; dev inventory "
        "is READ ONLY, no new grant or ambient cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.episodes",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "inventories Switchboard episodes READ ONLY in dev; bounded deletion is isolated "
        "to test_retention_*, never live deletion or ambient cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.memory_events",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "reads attributable same-run evidence in dev READ ONLY and writes atomic batch "
        "progress only in isolated test_retention_*; no new grant or cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.memory_policies",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "reads only Switchboard retention/archive policy for content-blind classification; "
        "dev READ ONLY and isolated-only writer confer no policy-write or cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.scheduled_tasks",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "reads existing Switchboard schedule names to classify provenance; dev READ ONLY "
        "and isolated-only writer do not execute/change schedules or grant cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/retention_drain.py",
        "switchboard.sessions",
    ): (
        "sanctioned:REQ-memory-retention-policy-012: fixed butler_switchboard_rw operator "
        "reads Switchboard source-session identity and hashed trigger provenance; dev READ ONLY "
        "and isolated-only writer confer no session-write or ambient cross-butler authority"
    ),
    (
        "src/butlers/modules/memory/search.py",
        "<dynamic:{table}>",
    ): "dynamic-local: closed local memory table/type maps; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{episodes_relation}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{facts_relation}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{links_relation}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{rules_relation}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        '<dynamic:{events_qualifier}">',
    ): (
        "sanctioned:bu-r3fmja.7 F2 and REQ-module-memory-021: the shared rule endorsement "
        "writer uses an identifier-validated optional schema with the fixed memory_events "
        "table. Dashboard derives the source from configured Memory butlers. PostgreSQL "
        "ACLs govern access."
    ),
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{events_table}>",
    ): "sanctioned:bu-r3fmja.7 F2: the dynamic relation name is constrained to fixed memory_events; optional schema is caller input (Dashboard derives it from the selected butler configuration), and identifier validation is injection safety only, not authorization. PostgreSQL ACLs remain the access gate; this inventory entry grants no privilege",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{table}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/storage.py",
        "<dynamic:{tombstones_relation}>",
    ): "dynamic-local: memory relation helpers/source-schema selectors; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/modules/memory/tools/entities.py",
        "chronicler.episode_entities",
    ): "burn-down: existing chronicler.episode_entities coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/modules/memory/tools/writing.py",
        "relationship.entity_predicate_registry",
    ): "burn-down: existing relationship.entity_predicate_registry coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/owner_bootstrap.py",
        "relationship.entity_facts",
    ): "burn-down: existing relationship.entity_facts coupling; route through owning service or make local schema authority explicit",
    (
        "src/butlers/testing/migration.py",
        "<dynamic:{_quote_ident(schema)}.alembic_version>",
    ): "dynamic-local: validated target schema migration-version table; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/testing/migration.py",
        '<dynamic:"{target_schema}"."{table}">',
    ): "dynamic-local: test-only migrated-table clone validates source schema, target schema and table identifiers before cloning a fixed migration-owned table shape",
    (
        "src/butlers/testing/recall_bench.py",
        "<dynamic:{table}>",
    ): "dynamic-local: benchmark-selected memory table; baseline ownership justification, not a foreign-schema exception or cleanup authorization",
    (
        "src/butlers/api/routers/data_ops.py",
        "<dynamic:{relation}>",
    ): "dynamic-local: configured owning memory facts relation; visibility branch is restricted to chronicler_mem by local_fact_visibility_condition and uses fixed facts table; database ACLs remain authority, this inventory grants no privilege",
    (
        "src/butlers/api/routers/memory.py",
        "<dynamic:{from_clause}>",
    ): "dynamic-local: current _fact_select_query and _count_memory_table callers use validated owning-schema episodes, facts or rules relations; facts alone adds the fixed facts alias and visibility filter; database ACLs remain authority, this inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_fact_dispositions",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned fact dispositions used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_retention_spans",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned bounded retention cursor spans used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.daily_repair_source_redactions",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned retention source redactions used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.enqueue_daily_repair",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned bounded daily repair enqueue function used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.episodes",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned canonical source episode retention discovery used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/history_repair.py",
        "chronicler.redact_retention_facts",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned retention fact redaction function used by historical repair; schema and relation/function are code constants, not caller-selected; inventory grants no privilege",
    (
        "src/butlers/chronicler/rollups.py",
        "chronicler.daily_repair_source_redactions",
    ): "sanctioned:Chronicler_030: fixed-schema migration-owned retention redaction barrier for rollup source reads; schema and relation are code constants, not caller-selected; inventory grants no privilege",
}


def _sql_nodes(source: str) -> list[tuple[int, str]]:
    """Extract SQL literals/fragments without executing source or guessing dataflow.

    Adjacent literals are folded by Python's AST. F-string expressions become
    explicit slots; format() braces retain their spelling. Entirely runtime SQL
    and relation names obtained through arbitrary Python dataflow are outside a
    literal scan's authority (they are not silently certified as local).
    """
    if not _SQL_KEYWORD_RE.search(source):
        return []
    tree = ast.parse(source)
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and target.id.isupper()
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            constants[target.id] = value.value
    if constants:
        stores = dict.fromkeys(constants, 0)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                names = [node.id]
            elif isinstance(node, ast.arg):
                names = [node.arg]
            elif isinstance(node, ast.alias):
                names = [node.asname or node.name.split(".")[0]]
            elif isinstance(
                node,
                (
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                    ast.ExceptHandler,
                    ast.MatchAs,
                    ast.MatchStar,
                ),
            ):
                names = [node.name]
            elif isinstance(node, ast.MatchMapping):
                names = [node.rest]
            else:
                names = []
            for name in names:
                if name in stores:
                    stores[name] += 1
        constants = {name: value for name, value in constants.items() if stores[name] == 1}

    def render(part: ast.AST) -> str:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            return part.value
        if isinstance(part, ast.BinOp) and isinstance(part.op, ast.Add):
            return render(part.left) + render(part.right)
        if isinstance(part, ast.Name) and part.id in constants:
            return constants[part.id]
        return "{" + ast.unparse(part) + "}"

    def extract(node: ast.AST) -> tuple[tuple[int, str], ...] | None:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return ()
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str) and _is_sql_fragment(node.value):
                return ((node.lineno, node.value),)
            return ()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            first = node.left
            while isinstance(first, ast.BinOp) and isinstance(first.op, ast.Add):
                first = first.left
            if (
                isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and _is_sql_fragment(first.value)
            ):
                return ((node.lineno, render(node)),)
        if isinstance(node, ast.JoinedStr):
            sql = "".join(
                part.value
                if isinstance(part, ast.Constant)
                else constants.get(ast.unparse(part.value), "{" + ast.unparse(part.value) + "}")
                for part in node.values
            )
            return ((node.lineno, sql),) if _is_sql_fragment(sql) else ()
        return None

    return list(outermost_matches(tree, extract))


def _mask_sql_noncode(sql: str) -> str:
    """Blank data/comments without losing quoted tokens or executable bodies.

    Comments are whitespace, including nested block comments. Quoted identifiers
    remain intact for relation matching; single/E strings and dollar data do not.
    Every replacement preserves length/newlines for original source diagnostics.
    """
    code = list(sql)
    position = statement_start = 0

    def blank(start: int, end: int) -> None:
        code[start:end] = ["\n" if char == "\n" else " " for char in sql[start:end]]

    while token := _SQL_TOKEN_RE.search(sql, position):
        position = start = token.start()
        if sql.startswith("--", start):
            end = sql.find("\n", start)
            position = len(sql) if end == -1 else end
            blank(start, position)
        elif sql.startswith("/*", start):
            position += 2
            depth = 1
            while position < len(sql) and depth:
                if sql.startswith("/*", position):
                    depth += 1
                    position += 2
                elif sql.startswith("*/", position):
                    depth -= 1
                    position += 2
                else:
                    position += 1
            blank(start, position)
        elif sql[start] in ("'", '"'):
            quote = sql[start]
            escaped = (
                quote == "'"
                and start > 0
                and sql[start - 1] in "eE"
                and (start == 1 or not (sql[start - 2].isalnum() or sql[start - 2] in "_$"))
            )
            position += 1
            while position < len(sql):
                if escaped and sql[position] == "\\":
                    position = min(position + 2, len(sql))
                elif sql[position] == quote:
                    position += 1
                    if position < len(sql) and sql[position] == quote:
                        position += 1
                    else:
                        break
                else:
                    position += 1
            if quote == "'":
                blank(start, position)
        elif (delimiter := _DOLLAR_QUOTE_RE.match(sql, start)) and (
            start == 0 or not (sql[start - 1].isalnum() or sql[start - 1] in "_$")
        ):
            end = sql.find(delimiter.group(), delimiter.end())
            position = len(sql) if end == -1 else end + len(delimiter.group())
            prefix = "".join(code[statement_start:start])
            if end != -1 and _DOLLAR_CODE_BODY_RE.search(prefix):
                # Context uses already-blanked comments, so AS/DO whitespace
                # cannot turn executable function/procedure/DO bodies into data.
                body = _mask_sql_noncode(sql[delimiter.end() : end])
                blank(start, delimiter.end())
                code[delimiter.end() : end] = body
                blank(end, position)
            else:
                blank(start, position)
        else:
            if sql[start] == ";":
                statement_start = start + 1
            position += 1
    return "".join(code)


def _is_sql_fragment(sql: str) -> bool:
    """Recognize supported commands after real, non-data statement boundaries."""
    if not _SQL_KEYWORD_RE.search(sql):
        return False
    code = _mask_sql_noncode(sql)
    return any(_SQL_FRAGMENT_RE.match(statement) for statement in code.split(";"))


def schema_reach_inventory(root: Path = _ROOT) -> dict[tuple[str, str], list[int]]:
    """Return foreign literal references and unresolved relation slots with lines."""
    found: dict[tuple[str, str], list[int]] = {}
    for directory in ("src", "roster"):
        for path in sorted((root / directory).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            owner = path.relative_to(root).parts[1] if directory == "roster" else None
            for line, sql in _sql_nodes(path.read_text()):
                # SQL data strings and comments are not relations. Preserve line
                # offsets while masking them (including source_ref/email values).
                sql = _mask_sql_noncode(sql)
                for match in _QUALIFIED_RE.finditer(sql):
                    schema = match.group("schema")
                    if schema is None:  # Consume a whole standalone quoted identifier.
                        continue
                    schema = schema.lower()
                    relation = match.group("relation").strip('"').replace('""', '"').lower()
                    if schema != owner:
                        key = (relative, f"{schema}.{relation}")
                        found.setdefault(key, []).append(line + sql[: match.start()].count("\n"))
                for match in _DYNAMIC_RELATION_RE.finditer(sql):
                    if sql.lstrip().upper().startswith("REVOKE"):
                        continue
                    if match.group(1) is None:  # Quoted alias, not a relation slot.
                        continue
                    slot = re.sub(r"\s+", " ", match.group(1)).strip()
                    key = (relative, f"<dynamic:{slot}>")
                    found.setdefault(key, []).append(line + sql[: match.start()].count("\n"))
    return found


@pytest.fixture(scope="module")
def schema_reach() -> dict[tuple[str, str], list[int]]:
    """One source snapshot shared by both ratchet assertions."""
    return schema_reach_inventory()


def test_foreign_schema_sql_is_allowlisted(
    schema_reach: dict[tuple[str, str], list[int]], tmp_path: Path
) -> None:
    """One SQL-literal fence for every source and roster owning surface."""
    inventory = schema_reach
    violations = [
        f"{path}:{line}: {relation}"
        for (path, relation), lines in sorted(inventory.items())
        if (path, relation) not in SCHEMA_REACH_ALLOWLIST
        for line in sorted(set(lines))
    ]
    assert not violations, "Unallowlisted foreign/dynamic SQL relations:\n" + "\n".join(violations)
    assert all(
        reason.startswith(
            (
                "sanctioned:",
                "retire:bu-ys9hdx.4:",
                "pending-bu-lsxqb0.2:",
                "burn-down:",
                "dynamic-local:",
                "dynamic-review:",
            )
        )
        for reason in SCHEMA_REACH_ALLOWLIST.values()
    ), "Every allowance needs a governing foreign-relation or explicit dynamic-slot reason"
    assert not any(
        path == "roster/chronicler/api/router.py" for path, _ in SCHEMA_REACH_ALLOWLIST
    ), "The Chronicler router has no foreign-schema or dynamic allowance (D17)"

    # Exercise the scanner with complete statements, including data that looks
    # like a comment. These controls share this source gate's existing owner.
    probe = tmp_path / "src" / "probe.py"
    probe.parent.mkdir()
    foreign = "health.review_unallowlisted"
    statements = {
        "select": f"SELECT * FROM {foreign}",
        "explain": f"EXPLAIN SELECT * FROM {foreign}",
        "explain_options": 'EXPLAIN (ANALYZE false, FORMAT JSON) SELECT * FROM "health"."review_unallowlisted"',
        "copy": f"COPY {foreign} TO STDOUT",
        "copy_select": f"COPY (SELECT * FROM {foreign}) TO STDOUT",
        "merge": f"MERGE INTO {foreign} USING public.x ON false WHEN MATCHED THEN DELETE",
        "lock_then_select": f"LOCK TABLE public.entities IN ACCESS SHARE MODE; SELECT * FROM {foreign}",
        "transaction": f"BEGIN; SELECT * FROM {foreign}; COMMIT",
        "transaction_work": f"BEGIN WORK; SELECT * FROM {foreign}; COMMIT",
        "transaction_comment": f"START TRANSACTION; -- actual comment\nSELECT * FROM {foreign}; COMMIT",
        "prepare": f"PREPARE probe AS SELECT * FROM {foreign}",
        "declare": f"DECLARE probe CURSOR FOR SELECT * FROM {foreign}",
        "table": f"TABLE {foreign}",
        "table_comment": f"TABLE {foreign} -- a real comment",
        "refresh": f"REFRESH MATERIALIZED VIEW {foreign}",
        "call": f"CALL {foreign}()",
        "dollar_comment_data": f"SELECT $$--$$ AS marker FROM {foreign}",
        "tagged_comment_data": f"SELECT $tag$--$tag$ AS marker FROM {foreign}",
        "tagged_block_data": f"SELECT $tag$/* '$tag$ AS marker FROM {foreign}",
        "do_body": f"DO $body$ BEGIN PERFORM * FROM {foreign}; END $body$",
        "function_body": f"CREATE FUNCTION probe() RETURNS integer AS $body$ SELECT count(*) FROM {foreign} $body$ LANGUAGE sql",
    }
    references = {}
    for name, sql in statements.items():
        probe.write_text("query = " + repr(sql))
        references[name] = set(schema_reach_inventory(tmp_path))
    assert references == {name: {("src/probe.py", foreign)} for name in statements}, (
        "Complete SQL statements and executable bodies must retain their foreign reference"
    )

    data_only = {
        "dollar_data": f"SELECT $${foreign}$$ AS marker FROM public.entities",
        "tagged_data": f"SELECT $tag$-- {foreign}$tag$ AS marker FROM public.entities",
        "case_sensitive_tag": f"SELECT $Tag$-- $tag$ {foreign}$Tag$ FROM public.entities",
        "single_quote": f"SELECT '-- {foreign}' FROM public.entities",
        "line_comment": f"SELECT 1 -- FROM {foreign}\nFROM public.entities",
        "block_comment": f"SELECT /* FROM {foreign} */ 1 FROM public.entities",
        "table_prose": "Skipping %s credential lookup; table %s is missing",
        "merge_prose": "Merge duplicate entity source into {target['canonical_name']}",
        "quoted_statement_data": f"message = 'marker; SELECT * FROM {foreign}'",
        "comment_statement_data": f"message -- marker; SELECT * FROM {foreign}",
        "dollar_statement_data": f"SELECT $$; SELECT * FROM {foreign}$$ FROM public.entities",
        "bare_local": "EXPLAIN SELECT * FROM local_relation",
    }
    nonreferences = {}
    for name, sql in data_only.items():
        probe.write_text("query = " + repr(sql))
        nonreferences[name] = schema_reach_inventory(tmp_path)
    assert nonreferences == {name: {} for name in data_only}, (
        "Data strings, comments and bare local relations must not become foreign references"
    )

    # Comments are whitespace around executable dollar bodies; quoted tokens
    # own their comment-like characters rather than swallowing later SQL.
    lexical_statements = {
        "quoted_identifier": f'SELECT 1 AS "--marker" FROM {foreign}',
        "quoted_relation": 'SELECT * FROM health."review--unallowlisted"',
        "escaped_quote": r"SELECT E'\'--' AS marker FROM " + foreign,
        "nested_comment": f"SELECT /* outer /* inner */ still comment */ 1 FROM {foreign}",
    }
    for kind, declaration, body, language in (
        (
            "function",
            "CREATE FUNCTION probe() RETURNS int AS",
            f"SELECT count(*) FROM {foreign}",
            "LANGUAGE sql",
        ),
        (
            "procedure",
            "CREATE PROCEDURE probe() AS",
            f"BEGIN PERFORM * FROM {foreign}; END;",
            "LANGUAGE plpgsql",
        ),
        ("do", "DO", f"BEGIN PERFORM * FROM {foreign}; END;", ""),
        ("do_language", "DO LANGUAGE plpgsql", f"BEGIN PERFORM * FROM {foreign}; END;", ""),
    ):
        for comment_kind, comment in (
            ("block", "/* context */"),
            ("line", "-- context\n"),
            ("nested", "/* outer /* inner */ still context */"),
        ):
            lexical_statements[f"{kind}_{comment_kind}"] = (
                f"{declaration} {comment} $body$ {body} $body$ {language}"
            )
    lexical_references = {}
    for name, sql in lexical_statements.items():
        probe.write_text("query = " + repr(sql))
        lexical_references[name] = set(schema_reach_inventory(tmp_path))
    assert lexical_references == {
        name: {
            (
                "src/probe.py",
                "health.review--unallowlisted" if name == "quoted_relation" else foreign,
            )
        }
        for name in lexical_statements
    }, "Quoted tokens and comments cannot erase executable relation references"

    lexical_data = {
        "quoted_identifier": f'SELECT 1 AS "--{foreign}" FROM public.entities',
        "escaped_quote": r"SELECT E'\'--" + foreign + "' AS marker FROM public.entities",
        "nested_comment": f"SELECT /* outer /* inner */ FROM {foreign} */ 1 FROM public.entities",
        "body_nested_data": f"DO $$ BEGIN RAISE NOTICE '--{foreign}'; END; $$",
        "function_nested_data": f"CREATE FUNCTION probe() RETURNS text AS /* context */ $$ SELECT '{foreign}' $$ LANGUAGE sql",
        "dollar_context_text": f"SELECT $$DO /* AS */ {foreign}$$ FROM public.entities",
        "local_quoted_relation": f'SELECT * FROM public."--{foreign}"',
        "quoted_semicolon": f'SELECT 1 AS "marker; FROM {foreign}" FROM public.entities',
        "doubled_identifier_quote": f'SELECT 1 AS "marker""--{foreign}" FROM public.entities',
        "escaped_backslash": r"SELECT E'\\' AS marker -- " + foreign,
    }
    lexical_nonreferences = {}
    for name, sql in lexical_data.items():
        probe.write_text("query = " + repr(sql))
        lexical_nonreferences[name] = schema_reach_inventory(tmp_path)
    assert lexical_nonreferences == {name: {} for name in lexical_data}, (
        "True comments, quoted identifier content and escaped/dollar data are not relation references"
    )
    probe.write_text("query = " + repr("SELECT E'\\'--' AS marker\nFROM " + foreign))
    assert schema_reach_inventory(tmp_path) == {("src/probe.py", foreign): [2]}, (
        "Masking must retain original source line offsets"
    )


def test_schema_reach_allowlist_has_no_stale_entries(
    schema_reach: dict[tuple[str, str], list[int]],
) -> None:
    """Deleted reads must shrink the allowlist in the same change."""
    stale = SCHEMA_REACH_ALLOWLIST.keys() - schema_reach.keys()
    assert not stale, "Stale schema-reach allowances:\n" + "\n".join(
        f"{path}: {relation}" for path, relation in sorted(stale)
    )
