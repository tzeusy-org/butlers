"""Unit tests for DatabaseManager single shared asyncpg pool consolidation."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from butlers.api.db import DatabaseManager, _SchemaScopedPool

pytestmark = pytest.mark.unit


class _FakeConn:
    def __init__(self, pid: int = 1001) -> None:
        self.pid = pid
        self.executed: list[str] = []
        self.fetched: list[str] = []

    def get_server_pid(self) -> int:
        return self.pid

    async def execute(self, sql: str, *args, **kwargs) -> str:
        self.executed.append(sql)
        return "OK"

    async def fetch(self, sql: str, *args, **kwargs) -> list[dict]:
        self.fetched.append(sql)
        return [{"ok": True}]

    async def fetchrow(self, sql: str, *args, **kwargs) -> dict:
        self.fetched.append(sql)
        return {"ok": True}

    async def fetchval(self, sql: str, *args, **kwargs) -> int:
        self.fetched.append(sql)
        return 1


class _FakeBasePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.close = AsyncMock()
        self._closing = False

    def is_closing(self) -> bool:
        return self._closing

    @asynccontextmanager
    async def acquire(self, *, timeout: float | None = None):  # noqa: ASYNC109
        del timeout
        yield self.conn


async def test_one_db_schemas_share_one_physical_pool_and_set_search_path_every_checkout() -> None:
    conn = _FakeConn(pid=4242)
    base_pool = _FakeBasePool(conn)

    with patch("butlers.api.db.asyncpg.create_pool", new_callable=AsyncMock) as mock_create:
        mock_create.return_value = base_pool
        mgr = DatabaseManager(host="localhost", port=5432, user="pg", password="secret")

        await mgr.add_butler("jarvis", db_name="butlers", db_schema="switchboard")
        await mgr.add_butler("finance", db_name="butlers", db_schema="finance")
        await mgr.add_butler("health", db_name="butlers", db_schema="health")
        await mgr.set_credential_shared_pool("butlers", db_schema="public")

        # Exactly ONE physical asyncpg pool created for all 4 schema handles.
        assert mock_create.await_count == 1
        assert isinstance(mgr.pool("jarvis"), _SchemaScopedPool)
        assert isinstance(mgr.pool("finance"), _SchemaScopedPool)
        assert isinstance(mgr.credential_shared_pool(), _SchemaScopedPool)

        # Every checkout sets search_path because asyncpg.Pool.release() executes
        # RESET ALL when returning connections to the physical pool.
        await mgr.pool("finance").fetch("SELECT 1")
        await mgr.pool("finance").fetchrow("SELECT 2")
        await mgr.pool("health").fetchval("SELECT 3")
        async with mgr.pool("health").acquire() as acquired:
            assert acquired is conn

        assert conn.executed == [
            'SET search_path TO "finance", "public"',
            'SET search_path TO "finance", "public"',
            'SET search_path TO "health", "public"',
            'SET search_path TO "health", "public"',
        ]

        # Closing one logical schema handle raises InterfaceError for that handle
        # without disrupting sibling schema handles on the shared physical pool.
        await mgr.pool("finance").close()
        assert mgr.pool("finance").is_closing() is True
        assert mgr.pool("health").is_closing() is False
        with pytest.raises(asyncpg.InterfaceError, match="pool is closed"):
            await mgr.pool("finance").fetch("SELECT 1")
        assert await mgr.pool("health").fetchval("SELECT 4") == 1
        base_pool.close.assert_not_awaited()

        # DatabaseManager.close() closes the single physical pool exactly once.
        await mgr.close()
        base_pool.close.assert_awaited_once()
