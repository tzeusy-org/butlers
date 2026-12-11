"""Schema-scoped database handles for in-process domain plugins.

Every domain plugin can keep its domain-owned tables in its own PostgreSQL
schema (e.g. ``finance.transactions``, ``health.medications``,
``travel.trips``) while running inside ONE Super-Butler process.
:class:`PluginDatabaseManager` provides each plugin with a lightweight
:class:`~butlers.db.Database` handle scoped to ``<plugin_schema>, public``
(reusing the parent butler's :class:`~butlers.db.Database` whenever the
plugin has no separate schema or matches the parent schema).
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg

from butlers.db import Database

logger = logging.getLogger(__name__)


class PluginDatabaseManager:
    """Manages schema-scoped :class:`~butlers.db.Database` handles for loaded plugins."""

    def __init__(
        self,
        parent_db: Database | Any,
        *,
        min_pool_size: int = 1,
        max_pool_size: int = 3,
    ) -> None:
        self._parent_db = parent_db
        self._min_pool_size = min_pool_size
        self._max_pool_size = max_pool_size
        self._dbs: dict[str, Database] = {}

    @property
    def schemas(self) -> list[str]:
        return sorted(self._dbs.keys())

    def db_for(self, schema: str | None) -> Any:
        """Return the :class:`~butlers.db.Database` handle for *schema*.

        Returns the parent butler's DB directly when *schema* is ``None`` or
        equals the parent DB's schema.
        """
        parent_schema = getattr(self._parent_db, "schema", None)
        if not schema or schema == parent_schema:
            return self._parent_db
        if schema in self._dbs:
            return self._dbs[schema]
        return self._create_handle(schema)

    def pool_for(self, schema: str | None) -> asyncpg.Pool | Any:
        """Return the active asyncpg pool for *schema* (or the parent pool)."""
        handle = self.db_for(schema)
        return handle.pool

    def _create_handle(self, schema: str) -> Database:
        parent = self._parent_db
        db = Database(
            db_name=getattr(parent, "db_name", "butlers"),
            host=getattr(parent, "host", "localhost"),
            port=getattr(parent, "port", 5432),
            user=getattr(parent, "user", "postgres"),
            password=getattr(parent, "password", "postgres"),
            ssl=getattr(parent, "ssl", None),
            min_pool_size=self._min_pool_size,
            max_pool_size=self._max_pool_size,
            schema=schema,
            role=None,
        )
        self._dbs[schema] = db
        return db

    async def connect_schemas(self, schemas: set[str] | list[str]) -> None:
        """Connect schema-scoped pools for all unique non-parent plugin schemas."""
        parent_schema = getattr(self._parent_db, "schema", None)
        for schema in sorted(set(schemas)):
            if not schema or schema == parent_schema:
                continue
            db = self._dbs.get(schema) or self._create_handle(schema)
            if getattr(db, "_pool", None) is None:
                await db.connect()
                logger.info("Connected plugin DB pool for schema %r", schema)

    async def close_all(self) -> None:
        """Close all plugin-owned DB pools (never closes the parent DB)."""
        for schema, db in list(self._dbs.items()):
            try:
                await db.close()
            except Exception:
                logger.warning("Error closing plugin DB pool for schema %r", schema, exc_info=True)
        self._dbs.clear()
