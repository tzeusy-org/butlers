"""Database connection manager for the dashboard API.

Maintains one shared physical asyncpg pool per PostgreSQL database and exposes
lightweight schema-scoped pool handles (``_SchemaScopedPool``) for each butler
or domain plugin so the dashboard API never multiplies connection pools across
schemas in one-DB mode.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import NonCallableMock

import asyncpg

from butlers.db import (
    pool_sizes_from_env,
    register_jsonb_codec,
    schema_search_path,
    should_retry_with_ssl_disable,
)

logger = logging.getLogger(__name__)


def _format_set_search_path(search_path: str) -> str:
    quoted = ", ".join(f'"{part.strip()}"' for part in search_path.split(",") if part.strip())
    return f"SET search_path TO {quoted}"


def _conn_cache_key(conn: Any) -> tuple[int, int | None]:
    raw = getattr(conn, "_con", conn)
    pid: int | None = None
    if not isinstance(conn, NonCallableMock) and hasattr(conn, "get_server_pid"):
        try:
            pid = int(conn.get_server_pid())
        except Exception:
            pid = None
    return (id(raw), pid)


class _SchemaScopedPool:
    """Lightweight asyncpg-compatible handle backed by one shared physical pool.

    Sets PostgreSQL ``search_path`` for the logical schema on connection
    checkout, caching each physical backend's active ``search_path`` to avoid
    redundant round-trips across consecutive queries for the same schema.
    """

    def __init__(
        self,
        base_pool: asyncpg.Pool,
        search_path: str,
        search_path_cache: dict[tuple[int, int | None], str],
    ) -> None:
        self._base_pool = base_pool
        self._search_path = search_path
        self._set_sql = _format_set_search_path(search_path)
        self._search_path_cache = search_path_cache

    async def _ensure_search_path(self, conn: Any) -> tuple[int, int | None]:
        key = _conn_cache_key(conn)
        if self._search_path_cache.get(key) != self._search_path:
            await conn.execute(self._set_sql)
            if len(self._search_path_cache) > 128:
                self._search_path_cache.clear()
            self._search_path_cache[key] = self._search_path
        return key

    @asynccontextmanager
    async def acquire(self, *, timeout: float | None = None):  # noqa: ASYNC109
        acquire_ctx = (
            self._base_pool.acquire()
            if timeout is None
            else self._base_pool.acquire(timeout=timeout)
        )
        async with acquire_ctx as conn:
            key = await self._ensure_search_path(conn)
            try:
                yield conn
            finally:
                # Direct connection holders may run SET search_path or abort a
                # transaction; clear the cached entry so the next checkout
                # re-verifies the schema unconditionally.
                self._search_path_cache.pop(key, None)

    async def fetch(
        self,
        query: str,
        *args: Any,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> list[Any]:
        async with self._base_pool.acquire() as conn:
            key = await self._ensure_search_path(conn)
            try:
                if timeout is None:
                    return await conn.fetch(query, *args)
                return await conn.fetch(query, *args, timeout=timeout)
            except Exception:
                self._search_path_cache.pop(key, None)
                raise

    async def fetchrow(
        self,
        query: str,
        *args: Any,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Any:
        async with self._base_pool.acquire() as conn:
            key = await self._ensure_search_path(conn)
            try:
                if timeout is None:
                    return await conn.fetchrow(query, *args)
                return await conn.fetchrow(query, *args, timeout=timeout)
            except Exception:
                self._search_path_cache.pop(key, None)
                raise

    async def fetchval(
        self,
        query: str,
        *args: Any,
        column: int = 0,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> Any:
        async with self._base_pool.acquire() as conn:
            key = await self._ensure_search_path(conn)
            try:
                if timeout is None:
                    return await conn.fetchval(query, *args, column=column)
                return await conn.fetchval(query, *args, column=column, timeout=timeout)
            except Exception:
                self._search_path_cache.pop(key, None)
                raise

    async def execute(
        self,
        query: str,
        *args: Any,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> str:
        async with self._base_pool.acquire() as conn:
            key = await self._ensure_search_path(conn)
            try:
                if timeout is None:
                    result = await conn.execute(query, *args)
                else:
                    result = await conn.execute(query, *args, timeout=timeout)
            except Exception:
                self._search_path_cache.pop(key, None)
                raise
            if query.lstrip().upper().startswith(("SET ", "RESET ")):
                self._search_path_cache.pop(key, None)
            return result

    async def executemany(
        self,
        command: str,
        args: Any,
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        async with self._base_pool.acquire() as conn:
            key = await self._ensure_search_path(conn)
            try:
                if timeout is None:
                    await conn.executemany(command, args)
                else:
                    await conn.executemany(command, args, timeout=timeout)
            except Exception:
                self._search_path_cache.pop(key, None)
                raise

    async def close(self) -> None:
        # Lifecycle is owned by DatabaseManager.close() so closing one logical
        # handle never tears down the shared physical pool prematurely.
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base_pool, name)


class DatabaseManager:
    """Manages asyncpg connection pools for multiple butler DB contexts.

    Usage::

        mgr = DatabaseManager(host="localhost", port=5432, user="postgres", password="postgres")
        await mgr.add_butler("switchboard", db_name="butlers", db_schema="switchboard")
        await mgr.add_butler("atlas", db_name="butlers", db_schema="general")

        pool = mgr.pool("switchboard")
        results, failed = await mgr.fan_out_with_status("SELECT count(*) FROM sessions")
    """

    def __init__(
        self,
        host: str = "localhost",
        port: int = 5432,
        user: str = "postgres",
        password: str = "postgres",
        ssl: str | None = None,
        min_pool_size: int | None = None,
        max_pool_size: int | None = None,
    ) -> None:
        env_min_pool_size, env_max_pool_size = pool_sizes_from_env(
            "BUTLERS_API_DB_POOL",
            default_min=1,
            default_max=3,
        )
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._ssl = ssl
        self._min_pool_size = env_min_pool_size if min_pool_size is None else min_pool_size
        self._max_pool_size = env_max_pool_size if max_pool_size is None else max_pool_size
        self._pools: dict[str, Any] = {}
        self._shared_db_pools: dict[str, asyncpg.Pool] = {}
        self._shared_db_search_path_caches: dict[str, dict[tuple[int, int | None], str]] = {}
        self._shared_pool: Any | None = None
        self._shared_pool_owned: bool = False
        self._butler_modules: dict[str, frozenset[str]] = {}
        self._configured_butler_modules: dict[str, frozenset[str] | None] = {}
        # The explicit target schema for each butler pool.  Query paths that
        # own per-butler tables must use this rather than falling through to
        # ``public`` via the pool's search_path after local schema loss.
        self._butler_schemas: dict[str, str | None] = {}
        # Optional private memory-schema overrides.  Most butlers keep memory
        # tables in their domain schema, while Chronicler owns memory in
        # ``chronicler_mem`` so its domain ``episodes`` relation stays distinct.
        self._butler_memory_schema_overrides: dict[str, str | None] = {}
        # Relation presence captured when the dashboard pool becomes available.
        # Optional-schema readers use this lifecycle marker to distinguish a
        # deliberately uninstalled table from one that disappears later.
        self._relation_presence_at_start: dict[str, dict[str, bool]] = {}
        # role_enforcement_disabled: True when SET ROLE schema-isolation is NOT
        # active for any butler database managed by this instance.  Starts True
        # (conservative default — enforcement not yet confirmed) and may be
        # updated via set_role_enforcement_disabled() during startup.
        self._role_enforcement_disabled: bool = True

    async def _create_pool(
        self,
        *,
        database: str,
        log_name: str,
        schema: str | None = None,
    ) -> asyncpg.Pool:
        """Create an asyncpg pool with configured retry behavior."""
        pool_kwargs: dict[str, Any] = {
            "host": self._host,
            "port": self._port,
            "user": self._user,
            "password": self._password,
            "database": database,
            "min_size": self._min_pool_size,
            "max_size": self._max_pool_size,
            "init": register_jsonb_codec,
        }
        search_path = schema_search_path(schema)
        if search_path is not None:
            pool_kwargs["server_settings"] = {"search_path": search_path}
        if self._ssl is not None:
            pool_kwargs["ssl"] = self._ssl
        try:
            return await asyncpg.create_pool(**pool_kwargs)
        except Exception as exc:
            if not should_retry_with_ssl_disable(exc, self._ssl):
                raise
            retry_kwargs = dict(pool_kwargs)
            retry_kwargs["ssl"] = "disable"
            logger.info(
                "Retrying DB pool creation with ssl=disable for %s after SSL upgrade loss",
                log_name,
            )
            return await asyncpg.create_pool(**retry_kwargs)

    async def _get_or_create_shared_db_pool(
        self,
        *,
        database: str,
        log_name: str,
    ) -> tuple[asyncpg.Pool, dict[tuple[int, int | None], str]]:
        """Return the single physical asyncpg pool for *database*, creating it once."""
        existing = self._shared_db_pools.get(database)
        if existing is not None:
            return existing, self._shared_db_search_path_caches[database]
        pool = await self._create_pool(database=database, log_name=log_name, schema=None)
        cache: dict[tuple[int, int | None], str] = {}
        self._shared_db_pools[database] = pool
        self._shared_db_search_path_caches[database] = cache
        return pool, cache

    async def add_butler(
        self,
        butler_name: str,
        db_name: str | None = None,
        db_schema: str | None = None,
        modules: frozenset[str] | None = None,
        memory_schema: str | None = None,
    ) -> None:
        """Add a butler database connection handle.

        In one-DB multi-schema mode (``db_schema`` provided), all butlers and
        domain plugins targeting the same ``db_name`` share ONE underlying
        ``asyncpg.Pool`` via :class:`_SchemaScopedPool`.
        """
        self.register_configured_modules(butler_name, modules)
        if butler_name in self._pools:
            logger.warning("Butler %s already has a pool; skipping", butler_name)
            return

        effective_db = db_name or butler_name
        search_path = schema_search_path(db_schema)
        local_schema = search_path.split(",", maxsplit=1)[0] if search_path is not None else None
        memory_search_path = schema_search_path(memory_schema)
        local_memory_schema = (
            memory_search_path.split(",", maxsplit=1)[0] if memory_search_path is not None else None
        )
        if search_path is not None:
            base_pool, cache = await self._get_or_create_shared_db_pool(
                database=effective_db,
                log_name=f"shared db {effective_db}",
            )
            pool: Any = _SchemaScopedPool(base_pool, search_path, cache)
        else:
            pool = await self._create_pool(
                database=effective_db,
                log_name=f"butler {butler_name}",
                schema=None,
            )
        self._pools[butler_name] = pool
        self._butler_schemas[butler_name] = local_schema
        self._butler_memory_schema_overrides[butler_name] = local_memory_schema
        if modules is not None:
            self._butler_modules[butler_name] = modules
        logger.info(
            "Added pool for butler: %s (db=%s, schema=%s, memory_schema=%s)",
            butler_name,
            effective_db,
            db_schema or "<default>",
            local_memory_schema or local_schema or "<legacy>",
        )

    async def set_credential_shared_pool(self, db_name: str, db_schema: str | None = None) -> None:
        """Set the shared credential DB pool, reusing the database's shared pool."""
        if self._shared_pool is not None and self._shared_pool_owned:
            await self._shared_pool.close()
        self._shared_pool = None
        self._shared_pool_owned = False

        search_path = schema_search_path(db_schema)
        if search_path is not None:
            base_pool, cache = await self._get_or_create_shared_db_pool(
                database=db_name,
                log_name=f"shared db {db_name}",
            )
            self._shared_pool = _SchemaScopedPool(base_pool, search_path, cache)
            self._shared_pool_owned = False
        else:
            self._shared_pool = await self._create_pool(
                database=db_name,
                log_name="shared credentials",
                schema=None,
            )
            self._shared_pool_owned = True
        logger.info("Configured shared credential pool (db=%s, schema=%s)", db_name, db_schema)

    def credential_shared_pool(self) -> asyncpg.Pool:
        """Return dedicated shared credential pool or raise KeyError."""
        if self._shared_pool is None:
            raise KeyError("Shared credential pool is not configured")
        return self._shared_pool

    def pool(self, butler_name: str) -> asyncpg.Pool:
        """Get the connection pool for a specific butler.

        Raises KeyError if the butler hasn't been added.
        """
        if butler_name not in self._pools:
            raise KeyError(f"No pool for butler: {butler_name}")
        return self._pools[butler_name]

    def schema_for_butler(self, butler_name: str) -> str | None:
        """Return the explicit schema configured for a butler's pool.

        ``None`` denotes a legacy database without a schema-scoped pool.  The
        caller must then preserve the database's unqualified-table semantics.
        """
        if butler_name not in self._pools:
            raise KeyError(f"No pool for butler: {butler_name}")
        return self._butler_schemas.get(butler_name)

    def memory_schema_for_butler(self, butler_name: str) -> str | None:
        """Return the effective schema that owns a butler's memory relations.

        A configured ``[modules.memory] memory_schema`` override takes
        precedence over the domain pool schema.  Without an override, memory
        remains colocated with the butler's domain schema; only a legacy pool
        with neither schema configured keeps unqualified-table semantics.
        """
        if butler_name not in self._pools:
            raise KeyError(f"No pool for butler: {butler_name}")
        memory_schema = self._butler_memory_schema_overrides.get(butler_name)
        if memory_schema is not None:
            return memory_schema
        return self._butler_schemas.get(butler_name)

    async def snapshot_relation_presence(
        self,
        source_name: str,
        relation_names: tuple[str, ...],
        *,
        pool: asyncpg.Pool | None = None,
    ) -> None:
        """Record whether domain relations exist when API startup completes.

        Domain relations use the source pool's configured schema.  Use
        :meth:`snapshot_memory_relation_presence` for memory-owned relations,
        because those may live in a private schema distinct from the domain.

        ``to_regclass`` respects the pool's schema-scoped ``search_path``.  A
        later ``UndefinedTableError`` is a normal optional-schema absence only
        when this snapshot explicitly recorded the relation as absent.  A
        failed snapshot intentionally leaves the value unknown so callers
        fail closed rather than hiding a potentially dropped table.
        """
        await self._snapshot_relation_presence(
            source_name,
            relation_names,
            source_schema=self._butler_schemas.get(source_name),
            pool=pool,
        )

    async def snapshot_memory_relation_presence(
        self,
        source_name: str,
        relation_names: tuple[str, ...],
        *,
        pool: asyncpg.Pool | None = None,
    ) -> None:
        """Record memory relation presence against its effective owner schema."""
        await self._snapshot_relation_presence(
            source_name,
            relation_names,
            source_schema=self.memory_schema_for_butler(source_name),
            pool=pool,
        )

    async def _snapshot_relation_presence(
        self,
        source_name: str,
        relation_names: tuple[str, ...],
        *,
        source_schema: str | None,
        pool: asyncpg.Pool | None,
    ) -> None:
        """Record relation presence with an explicit source-schema decision.

        ``to_regclass`` respects the pool's schema-scoped ``search_path``.  A
        later ``UndefinedTableError`` is a normal optional-schema absence only
        when this snapshot explicitly recorded the relation as absent.  A
        failed snapshot intentionally leaves the value unknown so callers
        fail closed rather than hiding a potentially dropped table.
        """
        if not relation_names:
            return
        try:
            target_pool = pool if pool is not None else self.pool(source_name)
            if source_schema is None:
                rows = await target_pool.fetch(
                    "SELECT requested.relation_name, "
                    "to_regclass(requested.relation_name) IS NOT NULL AS present "
                    "FROM unnest($1::text[]) AS requested(relation_name)",
                    list(relation_names),
                )
            else:
                rows = await target_pool.fetch(
                    "SELECT requested.relation_name, "
                    "to_regclass(format('%I.%I', $2::text, requested.relation_name)) "
                    "IS NOT NULL AS present "
                    "FROM unnest($1::text[]) AS requested(relation_name)",
                    list(relation_names),
                    source_schema,
                )
        except Exception:
            logger.warning(
                "Failed to snapshot optional relation presence for %s",
                source_name,
                exc_info=True,
            )
            return

        observed = {str(row["relation_name"]): bool(row["present"]) for row in rows}
        self._relation_presence_at_start.setdefault(source_name, {}).update(
            {relation: observed[relation] for relation in relation_names if relation in observed}
        )

    def relation_observed_since_start(self, source_name: str, relation_name: str) -> bool | None:
        """Return the startup-presence marker for a relation, if it was recorded.

        ``True`` means the relation existed when this dashboard process
        started; ``False`` means the schema was deliberately absent then;
        ``None`` is unknown and must not be treated as a graceful absence.
        """
        return self._relation_presence_at_start.get(source_name, {}).get(relation_name)

    @property
    def butler_names(self) -> list[str]:
        """Return list of all registered butler names."""
        return list(self._pools.keys())

    def register_configured_modules(self, butler_name: str, modules: frozenset[str] | None) -> None:
        """Retain intended sources before provisioning/pool creation can fail."""
        self._configured_butler_modules[butler_name] = modules

    @property
    def configured_butler_names(self) -> list[str]:
        """Configured sources, including those without an available pool."""
        return list(self._configured_butler_modules)

    def configured_butlers_with_module(self, module_name: str) -> list[str] | None:
        """Complete configured module census, or None when metadata is unknown.

        Unlike butlers_with_module, this preserves unavailable sources so a
        uniqueness/security admission cannot silently ignore a failed pool.
        """
        if not self._configured_butler_modules or any(
            modules is None for modules in self._configured_butler_modules.values()
        ):
            return None
        return sorted(
            name
            for name, modules in self._configured_butler_modules.items()
            if module_name in modules
        )

    def butlers_with_module(self, module_name: str) -> list[str] | None:
        """Return butler names that have *module_name* enabled, or None if unknown.

        Returns ``None`` when no module metadata has been registered (e.g. in
        tests or legacy deployments), so callers can fall back to querying all
        butlers rather than silently returning an empty list.

        Parameters
        ----------
        module_name:
            The module key to filter by (e.g. ``"calendar"``).

        Returns
        -------
        list[str] | None
            Sorted list of butler names with the module enabled, or ``None`` if
            module metadata is not available.
        """
        if not self._butler_modules:
            return None
        return sorted(name for name, mods in self._butler_modules.items() if module_name in mods)

    @property
    def role_enforcement_disabled(self) -> bool:
        """Return True when SET ROLE schema-isolation is NOT active.

        True when no DB role has been verified for any butler managed by this
        instance.  Starts True (conservative — enforcement not yet confirmed)
        and is updated by ``set_role_enforcement_disabled()`` during startup
        after role-existence verification.

        Intended for the dashboard health surface.
        """
        return self._role_enforcement_disabled

    def set_role_enforcement_disabled(self, disabled: bool) -> None:
        """Set the role-enforcement-disabled flag.

        Called during ``init_db_manager()`` after role verification to record
        whether SET ROLE enforcement is active across the managed databases.
        """
        self._role_enforcement_disabled = disabled

    async def fan_out_with_status(
        self,
        query: str,
        args: tuple[Any, ...] = (),
        butler_names: list[str] | None = None,
        deadline_seconds: float | None = None,
    ) -> tuple[dict[str, list[asyncpg.Record]], list[str]]:
        """Execute a query concurrently across multiple butler databases.

        Every targeted butler gets an entry in the returned ``results`` map
        (empty list on failure); ``failed_butler_names`` names the ones whose
        query raised. This is the *only* fan-out primitive: the failed list is
        returned rather than swallowed so callers must decide whether to
        distinguish "genuinely empty" from "this source errored" (e.g. to
        surface a degraded-source flag in a response envelope) instead of
        silently fabricating an all-clear from a partial result.

        Returns
        -------
        tuple[dict[str, list[asyncpg.Record]], list[str]]
            ``(results, failed_butler_names)``. ``results`` maps every
            targeted butler to its rows (empty list on failure). Every entry
            in ``failed_butler_names`` also has an empty-list entry in
            ``results``; the error is logged either way.

        ``deadline_seconds`` is a per-butler deadline: a schema that has not answered by then is
        marked failed like any other error, so one hung schema cannot hang the fan-out.
        """
        targets = butler_names if butler_names is not None else self.butler_names
        failed: list[str] = []

        async def _query_one(name: str) -> tuple[str, list[asyncpg.Record]]:
            try:
                p = self._pools[name]
                if deadline_seconds is None:
                    rows = await p.fetch(query, *args)
                else:
                    async with asyncio.timeout(deadline_seconds):
                        rows = await p.fetch(query, *args)
                return (name, rows)
            except Exception:
                logger.warning("fan_out query failed for butler %s", name, exc_info=True)
                failed.append(name)
                return (name, [])

        results = await asyncio.gather(*[_query_one(n) for n in targets])
        return dict(results), failed

    async def close(self) -> None:
        """Close all physical connection pools (each unique pool closed once)."""
        closed_ids: set[int] = set()

        async def _close_once(pool_obj: Any, label: str) -> None:
            if pool_obj is None or isinstance(pool_obj, _SchemaScopedPool):
                return
            obj_id = id(pool_obj)
            if obj_id in closed_ids:
                return
            closed_ids.add(obj_id)
            try:
                await pool_obj.close()
                logger.info("Closed %s", label)
            except Exception:
                logger.warning("Error closing %s", label, exc_info=True)

        await _close_once(self._shared_pool, "shared credential pool")
        self._shared_pool = None
        self._shared_pool_owned = False

        for db_name, base_pool in self._shared_db_pools.items():
            await _close_once(base_pool, f"shared database pool: {db_name}")
        self._shared_db_pools.clear()
        self._shared_db_search_path_caches.clear()

        for name, p in self._pools.items():
            await _close_once(p, f"pool for butler: {name}")
        self._pools.clear()
        self._butler_schemas.clear()
        self._butler_memory_schema_overrides.clear()
        self._relation_presence_at_start.clear()
