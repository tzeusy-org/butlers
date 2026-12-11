"""Real-Postgres contract tests for the inert runtime-attention outbox.

REQ-runtime-attention-outbox-001 defines durable, safe episode representation
without migration-time paging or historical backfill.  REQ-database-security-007
requires effective-role (rather than source-only) proof that producers can only
perform validated appends while Switchboard owns delivery transitions.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError

from alembic import command
from butlers.migrations import _build_alembic_config, get_chain_head, run_migrations
from butlers.testing.migration import (
    assert_at_chain_head,
    create_migrated_test_db,
    create_migration_db,
    init_db_sql_for_dbapi,
    migration_bootstrap_db_url,
    migration_db_name,
)

docker_available = shutil.which("docker") is not None
pytestmark = [
    pytest.mark.db,
    pytest.mark.integration,
    pytest.mark.skipif(not docker_available, reason="Docker not available"),
]

_OUTBOX = "public.runtime_attention_outbox"
_MODEL_PRODUCER = "butler_general_rw"
_SWITCHBOARD = "butler_switchboard_rw"
_CONNECTOR = "connector_writer"
_FUNCTION_MODEL_BREAKER = "public.append_runtime_attention_model_breaker(bigint)"
_FUNCTION_FLEET_HALT = "public.append_runtime_attention_fleet_halt()"
_CORE_198_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / "core"
    / "core_198_runtime_attention_outbox.py"
)


# Durable evidence a rollback must refuse to delete, written straight to the
# outbox under bootstrap authority rather than through a producer.
_INSERT_FLEET_HALT_EVIDENCE_SQL = f"""
    INSERT INTO {_OUTBOX} (
        source, fleet_halt_month, lifecycle_state, source_snapshot, payload
    )
    VALUES (
        'fleet_halt',
        date '2026-08-01',
        'pending',
        jsonb_build_object('month', '2026-08', 'denied_count', 1, 'first_denied_at', NULL),
        jsonb_build_object(
            'classification', 'monthly_spend_ceiling',
            'door', '/spend?outcome=quota_skip'
        )
    )
"""


def _quote_ident(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _upgrade_to_core_197(db_url: str) -> None:
    command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_197")


def _upgrade_to_core_head(db_url: str) -> None:
    command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core@head")


def _load_core_198_migration():
    """Load the migration so catalog proof uses its canonical predicate."""
    spec = importlib.util.spec_from_file_location(
        "core_198_runtime_attention_outbox", _CORE_198_MIGRATION
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def _has_finalized_runtime_attention_interface(db_url: str, proof_sql: str) -> bool:
    """Evaluate one caller-specific finalized ACL/catalog predicate."""
    engine = create_engine(db_url)
    try:
        with engine.connect() as conn:
            return bool(conn.execute(text(proof_sql)).scalar_one())
    finally:
        engine.dispose()


def _has_exact_finalized_runtime_attention_interface(db_url: str) -> bool:
    """Evaluate the ordinary migration-role finalized predicate."""
    return _has_finalized_runtime_attention_interface(
        db_url, _load_core_198_migration()._TRUSTED_FINALIZED_INTERFACE_SQL
    )


def _has_bootstrap_finalized_runtime_attention_interface(db_url: str) -> bool:
    """Evaluate the managed-bootstrap finalized predicate."""
    return _has_finalized_runtime_attention_interface(
        db_url, _load_core_198_migration()._TRUSTED_BOOTSTRAP_FINALIZED_INTERFACE_SQL
    )


_CORE_HEAD_UPGRADE_PROCESS = """
import os
import sys
import traceback

from alembic import command
from butlers.migrations import _build_alembic_config

db_url, target_schema, ready_fd, release_fd = sys.argv[1:]
try:
    config = _build_alembic_config(db_url, chains=["core"], target_schema=target_schema)
    os.write(int(ready_fd), b"1")
    if os.read(int(release_fd), 1) != b"1":
        raise RuntimeError("concurrent core-upgrade barrier was not released")
    command.upgrade(config, "core@head")
except BaseException:
    traceback.print_exc()
    raise
"""


_CORE_197_DOWNGRADE_PROCESS = """
import os
import sys
import traceback

from alembic import command
from butlers.migrations import _build_alembic_config

db_url, target_schema, ready_fd, release_fd = sys.argv[1:]
try:
    config = _build_alembic_config(db_url, chains=["core"], target_schema=target_schema)
    os.write(int(ready_fd), b"1")
    if os.read(int(release_fd), 1) != b"1":
        raise RuntimeError("concurrent core-downgrade barrier was not released")
    command.downgrade(config, "core_197")
except BaseException:
    traceback.print_exc()
    raise
"""


def _run_concurrent_core_head_upgrades(
    db_url: str, target_schemas: tuple[str, str]
) -> dict[str, tuple[int, str, str]]:
    """Release two fresh Python processes together at the core_198 boundary."""
    ready_read, ready_write = os.pipe()
    release_read, release_write = os.pipe()
    processes: dict[str, subprocess.Popen[str]] = {}
    try:
        for target_schema in target_schemas:
            processes[target_schema] = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _CORE_HEAD_UPGRADE_PROCESS,
                    db_url,
                    target_schema,
                    str(ready_write),
                    str(release_read),
                ],
                cwd=Path(__file__).resolve().parents[2],
                pass_fds=(ready_write, release_read),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        os.close(ready_write)
        ready_write = -1
        os.close(release_read)
        release_read = -1

        ready = b""
        while len(ready) < len(target_schemas):
            readable, _, _ = select.select([ready_read], [], [], 45)
            if not readable:
                raise TimeoutError("concurrent core-upgrade processes did not reach the barrier")
            chunk = os.read(ready_read, len(target_schemas) - len(ready))
            if not chunk:
                raise RuntimeError("concurrent core-upgrade process exited before the barrier")
            ready += chunk
        assert ready == b"1" * len(target_schemas)
        assert os.write(release_write, b"1" * len(target_schemas)) == len(target_schemas)
        os.close(release_write)
        release_write = -1

        results: dict[str, tuple[int, str, str]] = {}
        for target_schema, process in processes.items():
            stdout, stderr = process.communicate(timeout=45)
            assert process.returncode is not None
            results[target_schema] = (process.returncode, stdout, stderr)
        return results
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
        for process in processes.values():
            if process.poll() is None:
                process.communicate(timeout=5)
        for file_descriptor in (ready_read, ready_write, release_read, release_write):
            if file_descriptor >= 0:
                os.close(file_descriptor)


def _run_concurrent_core_197_downgrades(
    db_url: str, target_schemas: tuple[str, str]
) -> dict[str, tuple[int, str, str]]:
    """Release two bootstrap downgrades together at the core_198 boundary."""
    ready_read, ready_write = os.pipe()
    release_read, release_write = os.pipe()
    processes: dict[str, subprocess.Popen[str]] = {}
    try:
        for target_schema in target_schemas:
            processes[target_schema] = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    _CORE_197_DOWNGRADE_PROCESS,
                    db_url,
                    target_schema,
                    str(ready_write),
                    str(release_read),
                ],
                cwd=Path(__file__).resolve().parents[2],
                pass_fds=(ready_write, release_read),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        os.close(ready_write)
        ready_write = -1
        os.close(release_read)
        release_read = -1

        ready = b""
        while len(ready) < len(target_schemas):
            readable, _, _ = select.select([ready_read], [], [], 45)
            if not readable:
                raise TimeoutError("concurrent core-downgrade processes did not reach the barrier")
            chunk = os.read(ready_read, len(target_schemas) - len(ready))
            if not chunk:
                raise RuntimeError("concurrent core-downgrade process exited before the barrier")
            ready += chunk
        assert ready == b"1" * len(target_schemas)
        assert os.write(release_write, b"1" * len(target_schemas)) == len(target_schemas)
        os.close(release_write)
        release_write = -1

        results: dict[str, tuple[int, str, str]] = {}
        for target_schema, process in processes.items():
            stdout, stderr = process.communicate(timeout=45)
            assert process.returncode is not None
            results[target_schema] = (process.returncode, stdout, stderr)
        return results
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
        for process in processes.values():
            if process.poll() is None:
                process.communicate(timeout=5)
        for file_descriptor in (ready_read, ready_write, release_read, release_write):
            if file_descriptor >= 0:
                os.close(file_descriptor)


def _rerun_actual_init_db(bootstrap_url: str, migration_url: str) -> None:
    """Execute the checked-in bootstrap source again, as production does.

    This is intentionally not a hand-written ACL approximation: the broad
    public grants in init-db must run first so the finalizer proves it repairs
    them on every rerun.
    """
    migration_role = unquote(urlparse(migration_url).username or "")
    assert migration_role
    engine = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    raw_connection = engine.raw_connection()
    try:
        raw_connection.autocommit = True
        with raw_connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('butlers.connecting_user', %s, false)",
                (migration_role,),
            )
            cursor.execute(init_db_sql_for_dbapi())
    finally:
        raw_connection.close()
        engine.dispose()


async def _decode_jsonb(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


def _seed_legacy_breaker_edge(db_url: str) -> tuple[uuid.UUID, int]:
    """Create an already-open edge before the representation migration runs."""
    entry_id = uuid.uuid4()
    now = datetime.now(UTC)
    engine = create_engine(db_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
                    VALUES (:id, 'runtime-attention-legacy', 'codex', 'legacy-model')
                    """
                ),
                {"id": entry_id},
            )
            trigger_id: int | None = None
            for offset in range(5):
                trigger_id = conn.execute(
                    text(
                        """
                        INSERT INTO public.model_dispatch_attempts (
                            catalog_entry_id, ts, butler, outcome, error_code, error_message
                        )
                        VALUES (:catalog_entry_id, :ts, 'general', 'runtime_failure',
                                'RuntimeFailure', 'provider detail must never enter the outbox')
                        RETURNING id
                        """
                    ),
                    {
                        "catalog_entry_id": entry_id,
                        "ts": now - timedelta(minutes=5 - offset),
                    },
                ).scalar_one()
    finally:
        engine.dispose()
    assert trigger_id is not None
    return entry_id, trigger_id


@pytest.fixture(scope="module")
def upgraded_db_url(postgres_container) -> str:
    """An upgraded database proves the migration does not page old incidents."""
    db_url = create_migration_db(postgres_container, migration_db_name())
    _upgrade_to_core_197(db_url)
    _seed_legacy_breaker_edge(db_url)
    _upgrade_to_core_head(db_url)
    return db_url


@pytest.fixture(scope="module")
def core_only_db_url(postgres_container) -> str:
    """A fresh core-only database has no specialist-schema prerequisites."""
    db_url = create_migration_db(postgres_container, migration_db_name())
    asyncio.run(run_migrations(db_url, chain="core"))
    return db_url


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def upgraded_pool(upgraded_db_url: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(upgraded_db_url, min_size=1, max_size=3, init=_decode_jsonb)
    yield pool
    await pool.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def core_only_pool(core_only_db_url: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(core_only_db_url, min_size=1, max_size=2, init=_decode_jsonb)
    yield pool
    await pool.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def core_only_admin_pool(postgres_container, core_only_db_url: str) -> asyncpg.Pool:
    db_name = urlparse(core_only_db_url).path.lstrip("/")
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name).replace(
        "postgresql+psycopg2://", "postgresql://", 1
    )
    pool = await asyncpg.create_pool(bootstrap_url, min_size=1, max_size=2, init=_decode_jsonb)
    yield pool
    await pool.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def upgraded_admin_pool(postgres_container, upgraded_db_url: str) -> asyncpg.Pool:
    db_name = urlparse(upgraded_db_url).path.lstrip("/")
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name).replace(
        "postgresql+psycopg2://", "postgresql://", 1
    )
    pool = await asyncpg.create_pool(
        bootstrap_url,
        min_size=1,
        max_size=2,
        init=_decode_jsonb,
    )
    yield pool
    await pool.close()


async def _call_as_role(
    pool: asyncpg.Pool,
    role: str,
    statement: str,
    *args: object,
) -> object:
    async with pool.acquire() as conn:
        await conn.execute(f"SET ROLE {_quote_ident(role)}")
        try:
            return await conn.fetchval(statement, *args)
        finally:
            await conn.execute("RESET ROLE")


async def _execute_as_role(
    pool: asyncpg.Pool,
    role: str,
    statement: str,
    *args: object,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(f"SET ROLE {_quote_ident(role)}")
        try:
            await conn.execute(statement, *args)
        finally:
            await conn.execute("RESET ROLE")


async def _fetchrow_as_role(
    pool: asyncpg.Pool,
    role: str,
    statement: str,
    *args: object,
) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        await conn.execute(f"SET ROLE {_quote_ident(role)}")
        try:
            return await conn.fetchrow(statement, *args)
        finally:
            await conn.execute("RESET ROLE")


async def _seed_breaker_edge(pool: asyncpg.Pool, alias: str) -> tuple[uuid.UUID, int]:
    entry_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
            VALUES ($1, $2, 'codex', 'runtime-attention-test-model')
            """,
            entry_id,
            alias,
        )
        trigger_id: int | None = None
        for offset in range(5):
            trigger_id = await conn.fetchval(
                """
                INSERT INTO public.model_dispatch_attempts (
                    catalog_entry_id, ts, butler, outcome, error_code, error_message
                )
                VALUES ($1, $2, 'general', 'runtime_failure', 'RuntimeFailure',
                        'unsafe provider detail must not be copied')
                RETURNING id
                """,
                entry_id,
                now - timedelta(minutes=5 - offset),
            )
    assert isinstance(trigger_id, int)
    return entry_id, trigger_id


async def _seed_fleet_halt_evidence(pool: asyncpg.Pool) -> None:
    entry_id = uuid.uuid4()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
            VALUES ($1, 'runtime-attention-fleet-halt', 'codex', 'fleet-halt-model')
            """,
            entry_id,
        )
        await conn.execute(
            """
            INSERT INTO public.model_dispatch_attempts (
                catalog_entry_id, ts, butler, outcome, failure_reason
            )
            VALUES ($1, now(), 'general', 'quota_skip',
                    'Monthly spend ceiling reached: test evidence')
            """,
            entry_id,
        )


@pytest.mark.asyncio(loop_scope="module")
async def test_upgraded_database_creates_no_historical_runtime_attention_episode(
    upgraded_pool: asyncpg.Pool,
    upgraded_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001: migration itself never backfills/pages."""
    assert (
        await upgraded_pool.fetchval(f"SELECT to_regclass('{_OUTBOX}')")
        == "runtime_attention_outbox"
    )
    assert await upgraded_admin_pool.fetchval(f"SELECT count(*) FROM {_OUTBOX}") == 0


@pytest.mark.asyncio(loop_scope="module")
async def test_core_only_database_has_guarded_outbox_without_specialist_schema(
    core_only_pool: asyncpg.Pool,
    core_only_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001: core-only deployment remains migratable."""
    assert (
        await core_only_pool.fetchval(f"SELECT to_regclass('{_OUTBOX}')")
        == "runtime_attention_outbox"
    )
    assert await core_only_pool.fetchval("SELECT to_regclass('relationship.entity_facts')") is None
    assert await core_only_pool.fetchval("SELECT to_regclass('switchboard.notifications')") is None
    assert await core_only_pool.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'public'
              AND indexname = 'idx_model_dispatch_attempts_catalog_ts_id'
        )
        """
    )
    assert await core_only_pool.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'public'
              AND indexname = 'idx_model_dispatch_attempts_outcome_ts_id'
        )
        """
    )
    acl_shape = await core_only_admin_pool.fetchrow(
        """
        SELECT
            owner_role.rolcanlogin = false
                AND owner_role.rolinherit = false
                AND owner_role.rolsuper = false
                AND owner_role.rolbypassrls = false AS constrained_owner,
            model_breaker.prosecdef
                AND model_breaker.proconfig = ARRAY[
                    'search_path=pg_catalog, pg_temp'
                ]::text[] AS fixed_definer_path,
            fleet_halt.prosecdef
                AND fleet_halt.proconfig = ARRAY[
                    'search_path=pg_catalog, pg_temp'
                ]::text[] AS fixed_fleet_path,
            lease_guard.prosecdef
                AND lease_guard.proconfig = ARRAY[
                    'search_path=pg_catalog, pg_temp'
                ]::text[] AS fixed_lease_guard_path,
            operator_upgrade.prosecdef
                AND pg_get_userbyid(operator_upgrade.proowner)
                    = 'runtime_attention_outbox_owner'
                AND operator_upgrade.proconfig = ARRAY[
                    'search_path=pg_catalog, pg_temp'
                ]::text[] AS fenced_operator_upgrade,
            operator_deactivate.prosecdef
                AND pg_get_userbyid(operator_deactivate.proowner)
                    = 'runtime_attention_outbox_owner'
                AND operator_deactivate.proconfig = ARRAY[
                    'search_path=pg_catalog, pg_temp'
                ]::text[] AS fenced_operator_deactivate,
            has_table_privilege(owner_role.oid, 'public.model_catalog'::regclass, 'SELECT')
                AND has_table_privilege(
                    owner_role.oid, 'public.model_dispatch_attempts'::regclass, 'SELECT'
                )
                AND NOT has_table_privilege(
                    owner_role.oid, 'public.model_catalog'::regclass, 'INSERT'
                )
                AND NOT has_table_privilege(
                    owner_role.oid, 'public.model_dispatch_attempts'::regclass, 'UPDATE'
                )
                AND NOT has_table_privilege(
                    owner_role.oid, 'public.model_catalog'::regclass, 'DELETE'
                )
                AND NOT has_table_privilege(
                    owner_role.oid, 'public.model_dispatch_attempts'::regclass, 'DELETE'
                ) AS source_read_only,
            NOT EXISTS (
                SELECT 1
                FROM aclexplode(COALESCE(model_breaker.proacl, acldefault('f', model_breaker.proowner)))
                    AS acl
                WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
            )
                AND NOT has_function_privilege(
                    'connector_writer'::regrole,
                    'public.append_runtime_attention_model_breaker(bigint)'::regprocedure,
                    'EXECUTE'
                )
                AND NOT has_function_privilege(
                    'connector_writer'::regrole,
                    'public.append_runtime_attention_fleet_halt()'::regprocedure,
                    'EXECUTE'
                ) AS no_public_or_connector_execute,
            NOT EXISTS (
                SELECT 1
                FROM aclexplode(
                    COALESCE(admin_schema.nspacl, acldefault('n', admin_schema.nspowner))
                ) AS acl
                WHERE acl.grantee <> bootstrap_owner.oid
            )
                AND NOT EXISTS (
                    SELECT 1
                    FROM aclexplode(
                        COALESCE(
                            bootstrap_configuration.relacl,
                            acldefault('r', bootstrap_configuration.relowner)
                        )
                    ) AS acl
                    WHERE acl.grantee <> bootstrap_owner.oid
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM pg_proc AS admin_function
                    CROSS JOIN LATERAL aclexplode(
                        COALESCE(
                            admin_function.proacl,
                            acldefault('f', admin_function.proowner)
                        )
                    ) AS acl
                    WHERE admin_function.oid IN (
                        'runtime_attention_admin.install_interface()'::regprocedure,
                        'runtime_attention_admin.finalize_interface()'::regprocedure,
                        'runtime_attention_admin.rollback_interface()'::regprocedure
                    )
                      AND acl.privilege_type = 'EXECUTE'
                      AND acl.grantee <> bootstrap_owner.oid
                ) AS bootstrap_interface_private
        FROM pg_roles AS owner_role
        JOIN pg_proc AS model_breaker
          ON model_breaker.oid = 'public.append_runtime_attention_model_breaker(bigint)'::regprocedure
        JOIN pg_proc AS fleet_halt
          ON fleet_halt.oid = 'public.append_runtime_attention_fleet_halt()'::regprocedure
        JOIN pg_proc AS lease_guard
          ON lease_guard.oid = 'public.runtime_attention_delivery_lease_guard()'::regprocedure
        JOIN pg_proc AS operator_upgrade
          ON operator_upgrade.oid = 'public.runtime_attention_upgrade_operator_v3()'::regprocedure
        JOIN pg_proc AS operator_deactivate
          ON operator_deactivate.oid = 'public.runtime_attention_deactivate_operator_v3()'::regprocedure
        JOIN pg_namespace AS admin_schema
          ON admin_schema.nspname = 'runtime_attention_admin'
        JOIN pg_roles AS bootstrap_owner ON bootstrap_owner.oid = admin_schema.nspowner
        JOIN pg_class AS bootstrap_configuration
          ON bootstrap_configuration.relnamespace = admin_schema.oid
         AND bootstrap_configuration.relname = 'bootstrap_configuration'
        WHERE owner_role.rolname = 'runtime_attention_outbox_owner'
        """
    )
    assert acl_shape is not None
    assert all(dict(acl_shape).values())


@pytest.mark.asyncio(loop_scope="module")
async def test_core_only_outbox_stages_bounded_delivery_evidence_with_switchboard_write_access(
    core_only_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001 and REQ-database-security-007.

    Delivery data stays bounded to the closed CHECK-constraint vocabulary --
    that half of "safe and inert" is unconditional. But the delivery worker is
    now activated (roster/switchboard/modules/__init__.py schedules it at
    startup), so the earlier "unavailable for runtime-role updates" carve-out
    is lifted: Switchboard's UPDATE grant covers these columns so a proven
    terminal delivery outcome can actually reach the CHECK constraint, the API
    safe-reason projection, and the UI.
    """
    staged_columns = await core_only_admin_pool.fetch(
        """
        SELECT attribute.attname
        FROM pg_attribute AS attribute
        WHERE attribute.attrelid = 'public.runtime_attention_outbox'::regclass
          AND attribute.attname = ANY (
              ARRAY['delivery_error_class', 'delivery_error_detail', 'notification_ref']
          )
          AND attribute.attnum > 0
          AND NOT attribute.attisdropped
        ORDER BY attribute.attname
        """
    )
    assert [row["attname"] for row in staged_columns] == [
        "delivery_error_class",
        "delivery_error_detail",
        "notification_ref",
    ]
    # This is deliberately a scalar UUID, not a cross-schema foreign key: a
    # core-only database lacks switchboard.notifications but must remain safe
    # to migrate before any worker is activated.
    staged = await core_only_admin_pool.fetchrow(
        f"""
        INSERT INTO {_OUTBOX} (
            source, fleet_halt_month, source_snapshot, payload,
            lifecycle_state, claim_token, claim_epoch, delivery_lease_epoch,
            claimed_by_instance, claimed_at, claim_expires_at,
            delivery_error_class, delivery_error_detail, notification_ref
        )
        VALUES (
            'fleet_halt', date '2099-01-01',
            jsonb_build_object('month', '2099-01-01', 'denied_count', 1, 'first_denied_at', NULL),
            jsonb_build_object('classification', 'monthly_spend_ceiling', 'door', '/spend'),
            'uncertain', gen_random_uuid(), 1, 1,
            'migration-contract-test', now(), now() + interval '30 seconds',
            'transport_uncertain', 'transport_timeout', gen_random_uuid()
        )
        RETURNING delivery_error_class, delivery_error_detail, notification_ref
        """
    )
    assert staged is not None
    assert dict(staged)["delivery_error_class"] == "transport_uncertain"
    assert dict(staged)["delivery_error_detail"] == "transport_timeout"
    assert isinstance(dict(staged)["notification_ref"], uuid.UUID)
    assert await core_only_admin_pool.fetchval(
        """
        SELECT NOT EXISTS (
            SELECT 1
            FROM pg_constraint AS constraint_row
            WHERE constraint_row.conrelid = 'public.runtime_attention_outbox'::regclass
              AND constraint_row.contype = 'f'
        )
        """
    )

    with pytest.raises(asyncpg.CheckViolationError, match="delivery_evidence"):
        await core_only_admin_pool.execute(
            f"""
            INSERT INTO {_OUTBOX} (
                source, fleet_halt_month, source_snapshot, payload,
                lifecycle_state, claim_token, claim_epoch, delivery_lease_epoch,
                claimed_by_instance, claimed_at, claim_expires_at,
                delivery_error_class, delivery_error_detail
            )
            VALUES (
                'fleet_halt', date '2099-02-01',
                jsonb_build_object('month', '2099-02-01', 'denied_count', 1, 'first_denied_at', NULL),
                jsonb_build_object('classification', 'monthly_spend_ceiling', 'door', '/spend'),
                'uncertain', gen_random_uuid(), 1, 1,
                'migration-contract-test', now(), now() + interval '30 seconds',
                'transport_uncertain', 'provider_secret=must_not_persist'
            )
            """
        )

    with pytest.raises(asyncpg.CheckViolationError, match="delivery_evidence"):
        await core_only_admin_pool.execute(
            f"""
            INSERT INTO {_OUTBOX} (
                source, fleet_halt_month, source_snapshot, payload,
                lifecycle_state, claim_token, claim_epoch, delivery_lease_epoch,
                claimed_by_instance, claimed_at, claim_expires_at,
                delivery_error_class
            )
            VALUES (
                'fleet_halt', date '2099-02-15',
                jsonb_build_object('month', '2099-02-15', 'denied_count', 1, 'first_denied_at', NULL),
                jsonb_build_object('classification', 'monthly_spend_ceiling', 'door', '/spend'),
                'uncertain', gen_random_uuid(), 1, 1,
                'migration-contract-test', now(), now() + interval '30 seconds',
                'transport_uncertain'
            )
            """
        )

    with pytest.raises(asyncpg.CheckViolationError, match="delivery_evidence"):
        await core_only_admin_pool.execute(
            f"""
            INSERT INTO {_OUTBOX} (
                source, fleet_halt_month, source_snapshot, payload, notification_ref
            )
            VALUES (
                'fleet_halt', date '2099-03-01',
                jsonb_build_object('month', '2099-03-01', 'denied_count', 1, 'first_denied_at', NULL),
                jsonb_build_object('classification', 'monthly_spend_ceiling', 'door', '/spend'),
                gen_random_uuid()
            )
            """
        )

    assert await core_only_admin_pool.fetchval(
        """
        SELECT
            has_column_privilege(
                'butler_switchboard_rw'::regrole,
                'public.runtime_attention_outbox'::regclass,
                'delivery_error_class',
                'UPDATE'
            )
            AND has_column_privilege(
                'butler_switchboard_rw'::regrole,
                'public.runtime_attention_outbox'::regclass,
                'delivery_error_detail',
                'UPDATE'
            )
            AND has_column_privilege(
                'butler_switchboard_rw'::regrole,
                'public.runtime_attention_outbox'::regclass,
                'notification_ref',
                'UPDATE'
            )
        """
    )

    # The grant is real, not just catalog-visible: Switchboard can write a
    # vocabulary-valid terminal evidence pair to a row it currently claims ...
    async def _seed_claimed_row(month: str) -> uuid.UUID:
        return await core_only_admin_pool.fetchval(
            f"""
            INSERT INTO {_OUTBOX} (
                source, fleet_halt_month, source_snapshot, payload,
                lifecycle_state, claim_token, claim_epoch, delivery_lease_epoch,
                claimed_by_instance, claimed_at, claim_expires_at
            )
            VALUES (
                'fleet_halt', date '{month}',
                jsonb_build_object('month', '{month}', 'denied_count', 1, 'first_denied_at', NULL),
                jsonb_build_object('classification', 'monthly_spend_ceiling', 'door', '/spend'),
                'sending', gen_random_uuid(), 1, 1,
                'migration-contract-test', now(), now() + interval '30 seconds'
            )
            RETURNING id
            """
        )

    valid_id = await _seed_claimed_row("2099-04-01")
    invalid_id = await _seed_claimed_row("2099-04-02")
    async with core_only_admin_pool.acquire() as connection:
        await connection.execute('SET ROLE "butler_switchboard_rw"')
        try:
            written = await connection.fetchrow(
                f"""
                UPDATE {_OUTBOX}
                SET lifecycle_state = 'uncertain',
                    delivery_error_class = 'transport_uncertain',
                    delivery_error_detail = 'transport_timeout',
                    notification_ref = gen_random_uuid()
                WHERE id = $1
                RETURNING delivery_error_class, delivery_error_detail, notification_ref
                """,
                valid_id,
            )
            # ... but a class/detail pair outside the closed vocabulary is
            # still rejected by the CHECK constraint on the same sending ->
            # uncertain transition, not merely by the grant.
            with pytest.raises(asyncpg.CheckViolationError, match="delivery_evidence"):
                await connection.execute(
                    f"""
                    UPDATE {_OUTBOX}
                    SET lifecycle_state = 'uncertain',
                        delivery_error_class = 'transport_uncertain',
                        delivery_error_detail = 'provider_secret=leak'
                    WHERE id = $1
                    """,
                    invalid_id,
                )
        finally:
            await connection.execute("RESET ROLE")
    assert written is not None
    assert written["delivery_error_class"] == "transport_uncertain"
    assert written["delivery_error_detail"] == "transport_timeout"
    assert isinstance(written["notification_ref"], uuid.UUID)


@pytest.mark.asyncio(loop_scope="module")
async def test_validated_producers_append_only_safe_server_derived_episodes(
    upgraded_pool: asyncpg.Pool,
    upgraded_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001 and REQ-database-security-007."""
    entry_id, trigger_id = await _seed_breaker_edge(upgraded_pool, "runtime-attention-safe")

    episode_id = await _call_as_role(
        upgraded_pool,
        _MODEL_PRODUCER,
        "SELECT public.append_runtime_attention_model_breaker($1)",
        trigger_id,
    )
    assert isinstance(episode_id, uuid.UUID)
    # The triggering-edge uniqueness also makes a recorder retry idempotent.
    assert (
        await _call_as_role(
            upgraded_pool,
            _MODEL_PRODUCER,
            "SELECT public.append_runtime_attention_model_breaker($1)",
            trigger_id,
        )
        == episode_id
    )

    row = await upgraded_admin_pool.fetchrow(
        f"""
        SELECT source, lifecycle_state, triggering_attempt_id, source_snapshot, payload,
               claim_epoch, claim_token, manual_reissue_of,
               delivery_error_class, delivery_error_detail, notification_ref
        FROM {_OUTBOX}
        WHERE id = $1
        """,
        episode_id,
    )
    assert row is not None
    assert dict(row) == {
        "source": "model_breaker",
        "lifecycle_state": "pending",
        "triggering_attempt_id": trigger_id,
        "source_snapshot": {
            "catalog_entry_id": str(entry_id),
            "alias": "runtime-attention-safe",
            "model_id": "runtime-attention-test-model",
            "triggering_attempt_id": trigger_id,
            "consecutive_failures": 5,
        },
        "payload": {
            "classification": "model_breaker_open",
            "consecutive_failures": 5,
            "door": f"/settings/models?highlight={entry_id}",
        },
        "claim_epoch": 0,
        "claim_token": None,
        "manual_reissue_of": None,
        "delivery_error_class": None,
        "delivery_error_detail": None,
        "notification_ref": None,
    }
    assert "unsafe provider detail" not in json.dumps(dict(row))

    await _seed_fleet_halt_evidence(upgraded_pool)
    fleet_episode_id = await _call_as_role(
        upgraded_pool,
        _MODEL_PRODUCER,
        "SELECT public.append_runtime_attention_fleet_halt()",
    )
    assert isinstance(fleet_episode_id, uuid.UUID)
    fleet_row = await upgraded_admin_pool.fetchrow(
        f"SELECT source, source_snapshot, payload FROM {_OUTBOX} WHERE id = $1",
        fleet_episode_id,
    )
    assert fleet_row is not None
    assert fleet_row["source"] == "fleet_halt"
    assert fleet_row["source_snapshot"]["denied_count"] >= 1
    assert fleet_row["payload"]["classification"] == "monthly_spend_ceiling"


@pytest.mark.asyncio(loop_scope="module")
async def test_constraints_reject_non_edge_forgery_keep_source_snapshot_and_fence_reissues(
    upgraded_pool: asyncpg.Pool,
    upgraded_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001: constraints preserve durable truth."""
    entry_id = uuid.uuid4()
    async with upgraded_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
            VALUES ($1, 'runtime-attention-non-edge', 'codex', 'non-edge-model')
            """,
            entry_id,
        )
        non_edge_attempt_id = await conn.fetchval(
            """
            INSERT INTO public.model_dispatch_attempts (catalog_entry_id, butler, outcome)
            VALUES ($1, 'general', 'runtime_failure')
            RETURNING id
            """,
            entry_id,
        )
    assert isinstance(non_edge_attempt_id, int)
    with pytest.raises(asyncpg.CheckViolationError, match="breaker edge"):
        await _call_as_role(
            upgraded_pool,
            _MODEL_PRODUCER,
            "SELECT public.append_runtime_attention_model_breaker($1)",
            non_edge_attempt_id,
        )

    # Even a privileged fixture cannot create an outbox row carrying a raw
    # provider/error sentinel: the durable JSON projection is allowlisted.
    with pytest.raises(asyncpg.CheckViolationError, match="snapshot_allowlist"):
        await upgraded_admin_pool.execute(
            f"""
            INSERT INTO {_OUTBOX} (
                source, triggering_attempt_id, source_snapshot, payload
            )
            VALUES (
                'model_breaker', 999999999,
                $1::jsonb,
                $2::jsonb
            )
            """,
            {
                "catalog_entry_id": "forged",
                "alias": "forged",
                "model_id": "forged",
                "triggering_attempt_id": 999999999,
                "consecutive_failures": 5,
                "error_message": "provider secret sentinel",
            },
            {
                "classification": "model_breaker_open",
                "consecutive_failures": 5,
                "door": "/settings/models?highlight=forged",
            },
        )

    retained_entry_id, retained_trigger_id = await _seed_breaker_edge(
        upgraded_pool, "runtime-attention-retained"
    )
    retained_episode_id = await _call_as_role(
        upgraded_pool,
        _MODEL_PRODUCER,
        "SELECT public.append_runtime_attention_model_breaker($1)",
        retained_trigger_id,
    )
    assert isinstance(retained_episode_id, uuid.UUID)
    await upgraded_admin_pool.execute(
        "DELETE FROM public.model_catalog WHERE id = $1", retained_entry_id
    )
    retained = await upgraded_admin_pool.fetchrow(
        f"SELECT triggering_attempt_id, source_snapshot, payload FROM {_OUTBOX} WHERE id = $1",
        retained_episode_id,
    )
    assert retained is not None
    assert retained["triggering_attempt_id"] == retained_trigger_id
    assert retained["source_snapshot"]["catalog_entry_id"] == str(retained_entry_id)
    with pytest.raises(asyncpg.CheckViolationError, match="snapshots and retention are immutable"):
        await upgraded_admin_pool.execute(
            f"UPDATE {_OUTBOX} SET source_snapshot = '{{}}'::jsonb WHERE id = $1",
            retained_episode_id,
        )
    with pytest.raises(asyncpg.CheckViolationError, match="snapshots and retention are immutable"):
        await upgraded_admin_pool.execute(
            f"UPDATE {_OUTBOX} SET payload = '{{}}'::jsonb WHERE id = $1",
            retained_episode_id,
        )
    with pytest.raises(asyncpg.CheckViolationError, match="snapshots and retention are immutable"):
        await upgraded_admin_pool.execute(
            f"UPDATE {_OUTBOX} "
            "SET retention_until = retention_until + interval '1 day' WHERE id = $1",
            retained_episode_id,
        )
    assert (
        await upgraded_admin_pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM public.model_dispatch_attempts WHERE id = $1)",
            retained_trigger_id,
        )
        is False
    )

    reissue_snapshot = {
        **retained["source_snapshot"],
        "reissue_of": str(retained_episode_id),
    }
    reissue_payload = retained["payload"]
    await upgraded_admin_pool.execute(
        f"""
        INSERT INTO {_OUTBOX} (
            source, lifecycle_state, source_snapshot, payload, manual_reissue_of
        )
        VALUES ('model_breaker', 'pending', $1::jsonb, $2::jsonb, $3)
        """,
        reissue_snapshot,
        reissue_payload,
        retained_episode_id,
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await upgraded_admin_pool.execute(
            f"""
            INSERT INTO {_OUTBOX} (
                source, lifecycle_state, source_snapshot, payload, manual_reissue_of
            )
            VALUES ('model_breaker', 'pending', $1::jsonb, $2::jsonb, $3)
            """,
            reissue_snapshot,
            reissue_payload,
            retained_episode_id,
        )


@pytest.mark.asyncio(loop_scope="module")
async def test_operator_rollback_disables_reissue_without_deleting_evidence_or_attempts(
    upgraded_pool: asyncpg.Pool,
    upgraded_admin_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-003: rollback is additive and evidence-safe."""
    assert (
        await upgraded_pool.fetchval(
            "SELECT reissue_enabled FROM public.runtime_attention_operator_control WHERE singleton"
        )
        is True
    )
    entry_id = uuid.uuid4()
    episode_id = uuid.uuid4()
    claim_token = uuid.uuid4()
    await upgraded_admin_pool.execute(
        """
        INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
        VALUES ($1, $2, 'codex', $3)
        """,
        entry_id,
        f"rollback-{entry_id}",
        f"rollback-model-{entry_id}",
    )
    attempt_id = await upgraded_admin_pool.fetchval(
        """
        INSERT INTO public.model_dispatch_attempts (catalog_entry_id, butler, outcome)
        VALUES ($1, 'general', 'runtime_failure') RETURNING id
        """,
        entry_id,
    )
    await upgraded_admin_pool.execute(
        """
        INSERT INTO public.runtime_attention_outbox (
            id, source, lifecycle_state, triggering_attempt_id, source_snapshot, payload,
            claim_token, claim_epoch, delivery_lease_epoch, claimed_by_instance,
            claimed_at, claim_expires_at, delivery_error_class, delivery_error_detail
        ) VALUES (
            $1, 'model_breaker', 'uncertain', $2::bigint,
            jsonb_build_object(
                'catalog_entry_id', $3::text, 'alias', 'rollback-model',
                'model_id', 'rollback-model', 'triggering_attempt_id', $2::bigint,
                'consecutive_failures', 5
            ),
            '{"classification":"model_breaker_open","consecutive_failures":5,"door":"/settings/models"}'::jsonb,
            $4, 1, 1, 'dead-worker', now() - interval '2 minutes',
            now() - interval '1 minute', 'transport_uncertain', 'worker_recovery'
        )
        """,
        episode_id,
        attempt_id,
        str(entry_id),
        claim_token,
    )
    successor = await upgraded_pool.fetchrow(
        "SELECT * FROM public.reissue_runtime_attention_episode($1)", episode_id
    )
    assert successor is not None
    before_attempts = await upgraded_admin_pool.fetchval(
        "SELECT count(*) FROM public.model_dispatch_attempts WHERE catalog_entry_id = $1",
        entry_id,
    )

    try:
        await upgraded_admin_pool.execute(
            "SELECT public.runtime_attention_deactivate_operator_v3()"
        )
        with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
            await upgraded_pool.fetchrow(
                "SELECT * FROM public.reissue_runtime_attention_episode($1)", episode_id
            )
        assert (
            await upgraded_admin_pool.fetchval(
                "SELECT count(*) FROM public.runtime_attention_outbox WHERE id = $1 OR manual_reissue_of = $1",
                episode_id,
            )
            == 2
        )
        assert (
            await upgraded_admin_pool.fetchval(
                "SELECT count(*) FROM public.model_dispatch_attempts WHERE catalog_entry_id = $1",
                entry_id,
            )
            == before_attempts
        )
    finally:
        await upgraded_admin_pool.execute(
            "UPDATE public.runtime_attention_operator_control SET reissue_enabled = true WHERE singleton"
        )


@pytest.mark.asyncio(loop_scope="module")
async def test_effective_role_boundary_allows_only_validated_producers_and_switchboard_claims(
    upgraded_pool: asyncpg.Pool,
) -> None:
    """REQ-database-security-007: exercise effective PostgreSQL permissions."""
    entry_id, trigger_id = await _seed_breaker_edge(upgraded_pool, "runtime-attention-acl")
    episode_id = await _call_as_role(
        upgraded_pool,
        _MODEL_PRODUCER,
        "SELECT public.append_runtime_attention_model_breaker($1)",
        trigger_id,
    )
    assert isinstance(episode_id, uuid.UUID)

    for role in (_MODEL_PRODUCER, _CONNECTOR):
        for statement in (
            f"SELECT count(*) FROM {_OUTBOX}",
            (
                f"INSERT INTO {_OUTBOX} (source, lifecycle_state, source_snapshot, payload) "
                "VALUES ('model_breaker', 'pending', '{}'::jsonb, '{}'::jsonb)"
            ),
            f"UPDATE {_OUTBOX} SET lifecycle_state = 'failed' WHERE id = '{episode_id}'::uuid",
            f"DELETE FROM {_OUTBOX} WHERE id = '{episode_id}'::uuid",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await _execute_as_role(upgraded_pool, role, statement)

    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _call_as_role(
            upgraded_pool,
            _CONNECTOR,
            "SELECT public.append_runtime_attention_model_breaker($1)",
            trigger_id,
        )

    direct_attempt_id = await upgraded_pool.fetchval(
        "SELECT id FROM public.model_dispatch_attempts WHERE catalog_entry_id = $1 ORDER BY id DESC LIMIT 1",
        entry_id,
    )
    assert isinstance(direct_attempt_id, int)
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await _call_as_role(
            upgraded_pool,
            _CONNECTOR,
            "SELECT public.append_runtime_attention_model_breaker($1)",
            direct_attempt_id,
        )

    await _execute_as_role(
        upgraded_pool,
        _SWITCHBOARD,
        f"""
        UPDATE {_OUTBOX}
        SET lifecycle_state = 'sending',
            claim_token = gen_random_uuid(),
            claim_epoch = claim_epoch + 1,
            delivery_lease_epoch = 1,
            claimed_by_instance = 'switchboard-test',
            claimed_at = now(),
            claim_expires_at = now() + interval '30 seconds'
        WHERE id = '{episode_id}'::uuid
        """,
    )
    switchboard_state = await _call_as_role(
        upgraded_pool,
        _SWITCHBOARD,
        f"SELECT lifecycle_state FROM {_OUTBOX} WHERE id = '{episode_id}'::uuid",
    )
    assert switchboard_state == "sending"
    with pytest.raises(asyncpg.CheckViolationError, match="fenced claim identity"):
        await _execute_as_role(
            upgraded_pool,
            _SWITCHBOARD,
            f"""
            UPDATE {_OUTBOX}
            SET claim_token = gen_random_uuid(), claim_epoch = claim_epoch + 1
            WHERE id = '{episode_id}'::uuid
            """,
        )


@pytest.mark.asyncio(loop_scope="module")
async def test_switchboard_cannot_skip_claim_fencing_or_regress_delivery_lease_epoch(
    upgraded_pool: asyncpg.Pool,
) -> None:
    """REQ-runtime-attention-outbox-001 fences state and singleton-lease changes."""
    entry_id, trigger_id = await _seed_breaker_edge(upgraded_pool, "runtime-attention-fences")
    episode_id = await _call_as_role(
        upgraded_pool,
        _MODEL_PRODUCER,
        "SELECT public.append_runtime_attention_model_breaker($1)",
        trigger_id,
    )
    assert isinstance(episode_id, uuid.UUID)
    assert isinstance(entry_id, uuid.UUID)

    # A terminal state cannot be written straight from pending: it must retain
    # a fresh fenced sending claim first.
    with pytest.raises(asyncpg.CheckViolationError, match="requires a fenced sending claim"):
        await _execute_as_role(
            upgraded_pool,
            _SWITCHBOARD,
            f"""
            UPDATE {_OUTBOX}
            SET lifecycle_state = 'sent', delivered_at = now()
            WHERE id = '{episode_id}'::uuid
            """,
        )

    # A new singleton lease starts at epoch one; a stale holder cannot choose
    # an arbitrary epoch or move a live fence backwards.
    with pytest.raises(asyncpg.CheckViolationError, match="lease acquisition must advance"):
        await _execute_as_role(
            upgraded_pool,
            _SWITCHBOARD,
            """
            INSERT INTO public.runtime_attention_delivery_lease (
                lease_token, lease_epoch, holder_instance, acquired_at, expires_at
            )
            VALUES (gen_random_uuid(), 9, 'switchboard-test', now(), now() + interval '30 seconds')
            """,
        )

    await _execute_as_role(
        upgraded_pool,
        _SWITCHBOARD,
        """
        INSERT INTO public.runtime_attention_delivery_lease (
            lease_token, lease_epoch, holder_instance, acquired_at, expires_at
        )
        VALUES (gen_random_uuid(), 1, 'switchboard-test', now(), now() + interval '30 seconds')
        """,
    )
    with pytest.raises(asyncpg.CheckViolationError, match="lease epoch may not move backwards"):
        await _execute_as_role(
            upgraded_pool,
            _SWITCHBOARD,
            """
            UPDATE public.runtime_attention_delivery_lease
            SET lease_epoch = 0
            WHERE lease_name = 'runtime_attention_delivery'
            """,
        )


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.pg_clock
async def test_concurrent_half_open_failures_emit_one_deterministic_edge(
    upgraded_pool: asyncpg.Pool,
    upgraded_admin_pool: asyncpg.Pool,
) -> None:
    """A stale breaker reopens once even when same-timestamp failures race.

    The lower id is the first ordered new failure after the stale window, so
    it is the only valid closed-to-open transition.  Concurrent calls for the
    later equal-timestamp failure must not create a duplicate episode.
    """
    entry_id = uuid.uuid4()
    stale_ts = datetime.now(UTC) - timedelta(minutes=16)
    tied_ts = datetime.now(UTC)
    async with upgraded_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
            VALUES ($1, 'runtime-attention-half-open', 'codex', 'half-open-model')
            """,
            entry_id,
        )
        for _ in range(5):
            await conn.execute(
                """
                INSERT INTO public.model_dispatch_attempts (catalog_entry_id, ts, butler, outcome)
                VALUES ($1, $2, 'general', 'runtime_failure')
                """,
                entry_id,
                stale_ts,
            )
        trigger_ids = [
            await conn.fetchval(
                """
                INSERT INTO public.model_dispatch_attempts (catalog_entry_id, ts, butler, outcome)
                VALUES ($1, $2, 'general', 'runtime_failure')
                RETURNING id
                """,
                entry_id,
                tied_ts,
            )
            for _ in range(2)
        ]
    assert all(isinstance(trigger_id, int) for trigger_id in trigger_ids)

    results = await asyncio.gather(
        *[
            _call_as_role(
                upgraded_pool,
                _MODEL_PRODUCER,
                "SELECT public.append_runtime_attention_model_breaker($1)",
                trigger_id,
            )
            for trigger_id in trigger_ids
        ],
        return_exceptions=True,
    )
    episode_ids = [result for result in results if isinstance(result, uuid.UUID)]
    assert len(episode_ids) == 1
    assert any(
        isinstance(result, asyncpg.CheckViolationError) and "already open" in str(result)
        for result in results
    )
    row = await upgraded_admin_pool.fetchrow(
        f"SELECT triggering_attempt_id FROM {_OUTBOX} WHERE id = $1", episode_ids[0]
    )
    assert row is not None
    assert row["triggering_attempt_id"] == min(trigger_ids)


def test_core_chain_is_idempotent_for_two_target_schemas_without_switchboard_dependency(
    postgres_container,
) -> None:
    """The database-global outbox installs once across two core-chain targets."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    asyncio.run(run_migrations(db_url, chain="core", schema="general"))
    asyncio.run(run_migrations(db_url, chain="core", schema="switchboard"))

    engine = create_engine(migration_bootstrap_db_url(postgres_container, db_name))
    try:
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_class WHERE oid = 'public.runtime_attention_outbox'::regclass"
                    )
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_constraint "
                        "WHERE conrelid = 'public.runtime_attention_outbox'::regclass AND contype = 'f'"
                    )
                ).scalar_one()
                == 0
            )
            assert_at_chain_head(conn, "general")
            assert_at_chain_head(conn, "switchboard")
    finally:
        engine.dispose()


def test_core_chain_serializes_global_runtime_attention_install_across_processes(
    postgres_container,
) -> None:
    """Two independent schema upgrades finalize one protected interface."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    target_schemas = ("general", "switchboard")
    for target_schema in target_schemas:
        command.upgrade(
            _build_alembic_config(db_url, chains=["core"], target_schema=target_schema),
            "core_197",
        )

    process_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    failed_processes = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in process_results.items()
        if returncode != 0
    }
    assert not failed_processes, "\n".join(failed_processes.values())

    engine = create_engine(migration_bootstrap_db_url(postgres_container, db_name))
    try:
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_class "
                        "WHERE oid = 'public.runtime_attention_outbox'::regclass"
                    )
                ).scalar_one()
                == 1
            )
            assert conn.execute(
                text(
                    "SELECT relrowsecurity AND relforcerowsecurity "
                    "FROM pg_class WHERE oid = 'public.runtime_attention_outbox'::regclass"
                )
            ).scalar_one()
            for target_schema in target_schemas:
                assert_at_chain_head(conn, target_schema)
    finally:
        engine.dispose()

    assert _has_exact_finalized_runtime_attention_interface(db_url)


def test_core_chain_serializes_global_runtime_attention_downgrade_and_reapply_across_processes(
    postgres_container,
) -> None:
    """core_199 refuses a teardown that would remove the old-binary fence."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    target_schemas = ("general", "switchboard")
    for target_schema in target_schemas:
        command.upgrade(
            _build_alembic_config(db_url, chains=["core"], target_schema=target_schema),
            "core_197",
        )

    upgrade_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    failed_upgrades = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in upgrade_results.items()
        if returncode != 0
    }
    assert not failed_upgrades, "\n".join(failed_upgrades.values())

    downgrade_results = _run_concurrent_core_197_downgrades(bootstrap_url, target_schemas)
    failed_downgrades = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in downgrade_results.items()
        if returncode != 0
    }
    downgrade_diagnostics = "\n".join(
        f"{target_schema}: returncode={returncode}\n{stderr}"
        for target_schema, (returncode, _stdout, stderr) in downgrade_results.items()
    )
    assert set(failed_downgrades) == set(target_schemas), downgrade_diagnostics
    assert all(
        "protected core_198 rollback preflight failed" in stderr
        for stderr in failed_downgrades.values()
    ), downgrade_diagnostics

    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            for target_schema in target_schemas:
                # The current-head preflight must refuse before core_231's
                # autocommit downgrade can commit any newer migration or stamp.
                # Derive the head so a later serial migration does not turn this
                # rollback-safety assertion into a stale revision literal.
                assert conn.execute(
                    text(f"SELECT version_num FROM {_quote_ident(target_schema)}.alembic_version")
                ).scalar_one() == get_chain_head("core")
            for relation in (
                "public.runtime_attention_outbox",
                "public.runtime_attention_delivery_lease",
                "public.idx_model_dispatch_attempts_catalog_ts_id",
                "public.idx_model_dispatch_attempts_outcome_ts_id",
            ):
                assert conn.execute(
                    text(f"SELECT to_regclass('{relation}') IS NOT NULL")
                ).scalar_one()
    finally:
        engine.dispose()
    assert _has_bootstrap_finalized_runtime_attention_interface(bootstrap_url)

    reapply_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    failed_reapplications = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in reapply_results.items()
        if returncode != 0
    }
    assert not failed_reapplications, "\n".join(failed_reapplications.values())

    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            for target_schema in target_schemas:
                assert_at_chain_head(conn, target_schema)
    finally:
        engine.dispose()
    assert _has_bootstrap_finalized_runtime_attention_interface(bootstrap_url)


@pytest.mark.parametrize(
    ("index_name", "index_definition"),
    [
        (
            "idx_model_dispatch_attempts_catalog_ts_id",
            "catalog_entry_id, ts DESC, id DESC",
        ),
        (
            "idx_model_dispatch_attempts_outcome_ts_id",
            "outcome, ts DESC, id DESC",
        ),
    ],
)
def test_core_chain_rejects_preexisting_exact_index_before_install_and_on_reapply(
    postgres_container,
    index_name: str,
    index_definition: str,
) -> None:
    """A reserved exact index remains external across rejected install attempts."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    _upgrade_to_core_197(db_url)

    engine = create_engine(bootstrap_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE INDEX {index_name}
                    ON public.model_dispatch_attempts ({index_definition})
                    """
                )
            )

        with pytest.raises(DBAPIError, match="reserved deterministic index already exists"):
            command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_198")

        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT to_regclass('public.{index_name}') IS NOT NULL")
            ).scalar_one()
            assert conn.execute(
                text("SELECT to_regclass('public.runtime_attention_outbox') IS NULL")
            ).scalar_one()

        # A clean install owns both reserved indexes, so its bounded empty
        # rollback may remove them before returning the installer handoff.
        with engine.begin() as conn:
            conn.execute(text(f"DROP INDEX public.{index_name}"))
        command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_198")
        command.downgrade(_build_alembic_config(bootstrap_url, chains=["core"]), "core_197")
        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT to_regclass('public.{index_name}') IS NULL")
            ).scalar_one()

        # Reapplication has the same ownership rule: an independently
        # recreated reserved name is rejected and preserved before mutation.
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE INDEX {index_name}
                    ON public.model_dispatch_attempts ({index_definition})
                    """
                )
            )
        with pytest.raises(DBAPIError, match="reserved deterministic index already exists"):
            command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_198")
        with engine.connect() as conn:
            assert conn.execute(
                text(f"SELECT to_regclass('public.{index_name}') IS NOT NULL")
            ).scalar_one()
            assert conn.execute(
                text("SELECT to_regclass('public.runtime_attention_outbox') IS NULL")
            ).scalar_one()
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("index_name", "index_definition"),
    [
        (
            "idx_model_dispatch_attempts_catalog_ts_id",
            "catalog_entry_id, ts DESC, id DESC",
        ),
        (
            "idx_model_dispatch_attempts_outcome_ts_id",
            "outcome, ts DESC, id DESC",
        ),
    ],
)
def test_core_chain_rejects_partial_runtime_attention_index_across_processes(
    postgres_container,
    index_name: str,
    index_definition: str,
) -> None:
    """A same-name partial index cannot satisfy the required full index proof."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    target_schemas = ("general", "switchboard")
    for target_schema in target_schemas:
        command.upgrade(
            _build_alembic_config(db_url, chains=["core"], target_schema=target_schema),
            "core_197",
        )

    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    poison_engine = create_engine(bootstrap_url)
    try:
        with poison_engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE INDEX {index_name}
                    ON public.model_dispatch_attempts ({index_definition})
                    WHERE false
                    """
                )
            )
    finally:
        poison_engine.dispose()

    process_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    successful_processes = {
        target_schema: stdout
        for target_schema, (returncode, stdout, _stderr) in process_results.items()
        if returncode == 0
    }
    assert not successful_processes

    failed_processes = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in process_results.items()
        if returncode != 0
    }
    assert all(
        "runtime-attention reserved deterministic index already exists" in stderr
        for stderr in failed_processes.values()
    )

    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            for target_schema in target_schemas:
                # pinned-revision: the poisoned head upgrade must fail, leaving
                # both schemas stamped at the pre-core_198 boundary.
                assert (
                    conn.execute(
                        text(
                            f"SELECT version_num FROM {_quote_ident(target_schema)}.alembic_version"
                        )
                    ).scalar_one()
                    == "core_197"
                )
            assert (
                conn.execute(
                    text("SELECT to_regclass('public.runtime_attention_outbox')")
                ).scalar_one()
                is None
            )
            assert (
                conn.execute(
                    text("SELECT to_regclass('public.runtime_attention_delivery_lease')")
                ).scalar_one()
                is None
            )
    finally:
        engine.dispose()

    assert not _has_exact_finalized_runtime_attention_interface(db_url)


@pytest.mark.parametrize(
    ("index_name", "index_definition", "predicate_type", "predicate_column"),
    [
        (
            "idx_model_dispatch_attempts_catalog_ts_id",
            "catalog_entry_id, ts DESC, id DESC",
            "uuid",
            "catalog_entry_id",
        ),
        (
            "idx_model_dispatch_attempts_outcome_ts_id",
            "outcome, ts DESC, id DESC",
            "text",
            "outcome",
        ),
    ],
)
def test_core_chain_rejects_invalid_runtime_attention_index_across_processes(
    postgres_container,
    index_name: str,
    index_definition: str,
    predicate_type: str,
    predicate_column: str,
) -> None:
    """An invalid same-name index cannot make the core_198 catalog proof pass."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    target_schemas = ("general", "switchboard")
    for target_schema in target_schemas:
        command.upgrade(
            _build_alembic_config(db_url, chains=["core"], target_schema=target_schema),
            "core_197",
        )

    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    seed_engine = create_engine(bootstrap_url)
    try:
        with seed_engine.begin() as conn:
            entry_id = uuid.uuid4()
            conn.execute(
                text(
                    """
                    INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
                    VALUES (:id, 'core-198-invalid-index', 'codex', 'invalid-index-model')
                    """
                ),
                {"id": entry_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO public.model_dispatch_attempts (
                        catalog_entry_id, butler, outcome
                    )
                    VALUES (:catalog_entry_id, 'general', 'runtime_failure')
                    """
                ),
                {"catalog_entry_id": entry_id},
            )
    finally:
        seed_engine.dispose()

    poison_engine = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with poison_engine.connect() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE FUNCTION public.core_198_poison_index_predicate(value {predicate_type})
                    RETURNS boolean
                    LANGUAGE plpgsql
                    IMMUTABLE
                    AS $$
                    BEGIN
                        RAISE EXCEPTION 'core_198 invalid-index fixture';
                    END;
                    $$
                    """
                )
            )
            with pytest.raises(DBAPIError, match="core_198 invalid-index fixture"):
                conn.execute(
                    text(
                        f"""
                        CREATE INDEX CONCURRENTLY {index_name}
                        ON public.model_dispatch_attempts ({index_definition})
                        WHERE public.core_198_poison_index_predicate({predicate_column})
                        """
                    )
                )
            assert conn.execute(
                text(
                    f"""
                    SELECT NOT index_row.indisvalid AND NOT index_row.indisready
                    FROM pg_index AS index_row
                    WHERE index_row.indexrelid =
                        'public.{index_name}'::regclass
                    """
                )
            ).scalar_one()
    finally:
        poison_engine.dispose()

    process_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    successful_processes = {
        target_schema: stdout
        for target_schema, (returncode, stdout, _stderr) in process_results.items()
        if returncode == 0
    }
    assert not successful_processes
    failed_processes = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in process_results.items()
        if returncode != 0
    }
    assert all(
        "runtime-attention reserved deterministic index already exists" in stderr
        for stderr in failed_processes.values()
    )
    assert not _has_exact_finalized_runtime_attention_interface(db_url)


@pytest.mark.parametrize(
    ("index_name", "index_definition"),
    [
        (
            "idx_model_dispatch_attempts_catalog_ts_id",
            "catalog_entry_id, ts ASC, id DESC",
        ),
        (
            "idx_model_dispatch_attempts_outcome_ts_id",
            "outcome, ts ASC, id DESC",
        ),
    ],
)
def test_core_chain_rejects_wrong_direction_runtime_attention_index_across_processes(
    postgres_container,
    index_name: str,
    index_definition: str,
) -> None:
    """The exact catalog proof rejects either index with a wrong sort direction."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    target_schemas = ("general", "switchboard")
    for target_schema in target_schemas:
        command.upgrade(
            _build_alembic_config(db_url, chains=["core"], target_schema=target_schema),
            "core_197",
        )

    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    poison_engine = create_engine(bootstrap_url)
    try:
        with poison_engine.begin() as conn:
            conn.execute(
                text(
                    f"""
                    CREATE INDEX {index_name}
                    ON public.model_dispatch_attempts ({index_definition})
                    """
                )
            )
    finally:
        poison_engine.dispose()

    process_results = _run_concurrent_core_head_upgrades(db_url, target_schemas)
    successful_processes = {
        target_schema: stdout
        for target_schema, (returncode, stdout, _stderr) in process_results.items()
        if returncode == 0
    }
    assert not successful_processes
    failed_processes = {
        target_schema: stderr
        for target_schema, (returncode, _stdout, stderr) in process_results.items()
        if returncode != 0
    }
    assert all(
        "runtime-attention reserved deterministic index already exists" in stderr
        for stderr in failed_processes.values()
    )
    assert not _has_exact_finalized_runtime_attention_interface(db_url)


def test_actual_init_db_rerun_repairs_function_only_acl_and_effective_roles(
    postgres_container,
) -> None:
    """Rerunning bootstrap cannot restore broad producer/connector public DML."""
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    _rerun_actual_init_db(bootstrap_url, db_url)
    _entry_id, trigger_id = _seed_legacy_breaker_edge(db_url)

    def execute_as(role: str | None, statement: str):
        engine = create_engine(db_url, isolation_level="AUTOCOMMIT")
        try:
            with engine.connect() as conn:
                if role is not None:
                    conn.execute(text(f"SET ROLE {_quote_ident(role)}"))
                try:
                    return conn.execute(
                        text(statement), {"trigger_id": trigger_id}
                    ).scalar_one_or_none()
                finally:
                    if role is not None:
                        conn.execute(text("RESET ROLE"))
        finally:
            engine.dispose()

    # The shared login inherits ordinary runtime memberships, but no active
    # role is not a producer identity.  ACL inheritance alone must not pass.
    with pytest.raises(DBAPIError, match="active canonical SET ROLE"):
        execute_as(None, "SELECT public.append_runtime_attention_model_breaker(:trigger_id)")

    episode_id = execute_as(
        _MODEL_PRODUCER, "SELECT public.append_runtime_attention_model_breaker(:trigger_id)"
    )
    assert isinstance(episode_id, uuid.UUID)

    for role, statement in (
        (
            _MODEL_PRODUCER,
            f"INSERT INTO {_OUTBOX} (source, source_snapshot, payload) "
            "VALUES ('model_breaker', '{}'::jsonb, '{}'::jsonb)",
        ),
        (_CONNECTOR, "SELECT public.append_runtime_attention_model_breaker(:trigger_id)"),
    ):
        with pytest.raises(DBAPIError):
            execute_as(role, statement)

    # A role with only PUBLIC grants and a deliberately nonproducer role both
    # lack the narrowly granted function interface.
    migration_role = unquote(urlparse(db_url).username or "")
    nonproducer_role = f"runtime_attention_nonproducer_{db_name}"
    public_only_role = f"runtime_attention_public_only_{db_name}"
    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f"CREATE ROLE {_quote_ident(nonproducer_role)} NOLOGIN"))
            conn.execute(text(f"CREATE ROLE {_quote_ident(public_only_role)} NOLOGIN"))
            conn.execute(
                text(
                    f"GRANT {_quote_ident(nonproducer_role)} TO {_quote_ident(migration_role)} WITH INHERIT TRUE"
                )
            )
            conn.execute(
                text(
                    f"GRANT {_quote_ident(nonproducer_role)} TO {_quote_ident(migration_role)} WITH SET TRUE"
                )
            )
            # Deliberately simulate an accidental direct EXECUTE grant.  The
            # function must still reject an active role outside the canonical
            # producer allowlist; ACL membership alone is not a producer
            # identity in this shared-login topology.
            conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {_quote_ident(nonproducer_role)}"))
            conn.execute(
                text(
                    "GRANT EXECUTE ON FUNCTION "
                    "public.append_runtime_attention_model_breaker(bigint) "
                    f"TO {_quote_ident(nonproducer_role)}"
                )
            )
            conn.execute(text(f"SET ROLE {_quote_ident(public_only_role)}"))
            try:
                with pytest.raises(DBAPIError):
                    conn.execute(
                        text("SELECT public.append_runtime_attention_model_breaker(:trigger_id)"),
                        {"trigger_id": trigger_id},
                    )
            finally:
                conn.execute(text("RESET ROLE"))
    finally:
        admin.dispose()
    with pytest.raises(DBAPIError, match="active canonical SET ROLE"):
        execute_as(
            nonproducer_role, "SELECT public.append_runtime_attention_model_breaker(:trigger_id)"
        )

    # Switchboard alone gets direct read/claim access, and its RLS policy also
    # requires the active role (the un-set shared-login read fails below).
    assert execute_as(_SWITCHBOARD, f"SELECT count(*) FROM {_OUTBOX}") == 1
    with pytest.raises(DBAPIError, match="SET ROLE butler_switchboard_rw"):
        execute_as(None, f"SELECT count(*) FROM {_OUTBOX}")


def test_empty_outbox_can_disable_and_reenable_producers_through_bootstrap(
    postgres_container,
) -> None:
    """core_199 rollback retains the fence and reactivation remains versioned."""
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    _upgrade_to_core_head(db_url)
    config = _build_alembic_config(bootstrap_url, chains=["core"])
    command.downgrade(config, "core_198")
    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT to_regclass('{_OUTBOX}') IS NOT NULL")).scalar_one()
            assert conn.execute(
                text(
                    "SELECT to_regclass('public.idx_model_dispatch_attempts_catalog_ts_id') IS NOT NULL"
                )
            ).scalar_one()
            assert conn.execute(
                text(
                    "SELECT to_regclass('public.idx_model_dispatch_attempts_outcome_ts_id') IS NOT NULL"
                )
            ).scalar_one()
            assert not conn.execute(
                text(
                    "SELECT producers_enabled FROM "
                    "public.runtime_attention_producer_control WHERE singleton"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    command.upgrade(config, "core@head")
    assert _has_bootstrap_finalized_runtime_attention_interface(bootstrap_url)
    # The regular migration role must still recognize the exact finalized
    # interface without becoming a bootstrap fallback.
    _upgrade_to_core_head(db_url)
    assert _has_exact_finalized_runtime_attention_interface(db_url)
    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT to_regclass('{_OUTBOX}') IS NOT NULL")).scalar_one()
            assert conn.execute(
                text(
                    "SELECT producers_enabled FROM "
                    "public.runtime_attention_producer_control WHERE singleton"
                )
            ).scalar_one()
            assert conn.execute(
                text(
                    "SELECT to_regclass('public.idx_model_dispatch_attempts_catalog_ts_id') IS NOT NULL"
                )
            ).scalar_one()
            assert conn.execute(
                text(
                    "SELECT to_regclass('public.idx_model_dispatch_attempts_outcome_ts_id') IS NOT NULL"
                )
            ).scalar_one()
    finally:
        engine.dispose()


def test_nonempty_outbox_survives_a_refused_core_197_downgrade(
    postgres_container,
) -> None:
    """REQ-runtime-attention-outbox-001: rollback never deletes durable evidence.

    From core@head this stops at the *outer* refusal, not the
    forward-remediation one.  Alembic walks core_199 down before core_198, and
    core_199's downgrade deliberately retains
    ``public.runtime_attention_producer_control`` and the legacy debounce-marker
    planter; ``_TRUSTED_BOOTSTRAP_ROLLBACK_SQL`` requires both to be absent, so
    core_198's downgrade stops at ``core_198 downgrade requires trusted
    bootstrap rollback interface`` without ever calling
    ``runtime_attention_admin.rollback_interface()``.  The refusal inside that
    function is reached only by a chain that never installed core_199's
    retained objects -- see
    ``test_core_198_downgrade_refuses_durable_evidence_and_names_forward_remediation``.

    What this test proves, and the empty-outbox sibling above cannot: a
    populated outbox is not a downgrade the chain will let through, and the
    evidence row is intact afterwards.
    """
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    _upgrade_to_core_head(db_url)
    engine = create_engine(bootstrap_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(_INSERT_FLEET_HALT_EVIDENCE_SQL))
    finally:
        engine.dispose()

    config = _build_alembic_config(bootstrap_url, chains=["core"])
    with pytest.raises(RuntimeError, match="protected core_198 rollback preflight failed"):
        command.downgrade(config, "core_197")

    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            assert_at_chain_head(conn)
            assert conn.execute(text(f"SELECT count(*) FROM {_OUTBOX}")).scalar_one() == 1
            assert conn.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = 'runtime_config' "
                    "AND column_name = 'core_groups_narrowing_reason'"
                    ")"
                )
            ).scalar_one()
    finally:
        engine.dispose()


def _run_bootstrap_rollback(engine: Engine) -> None:
    """Call the trusted bootstrap teardown on its own connection."""
    with engine.connect() as conn:
        # Fail loudly rather than hanging if the teardown lock never arrives.
        conn.execute(text("SET lock_timeout = '45s'"))
        conn.execute(text("SELECT runtime_attention_admin.rollback_interface()"))


def test_core_198_downgrade_refuses_durable_evidence_and_names_forward_remediation(
    postgres_container,
) -> None:
    """The evidence refusal itself, on the one chain state that can reach it.

    ``public.runtime_attention_producer_control`` and the legacy debounce-marker
    planter arrive with core_199 and are retained by its downgrade, so a
    database that stopped at core_198 is the only one whose core_197 downgrade
    gets past ``_TRUSTED_BOOTSTRAP_ROLLBACK_SQL`` and into
    ``runtime_attention_admin.rollback_interface()``.  Stage it there, then put
    durable evidence in the outbox: the operator is told to remediate forward,
    and nothing is torn down on the way out.
    """
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_198")

    engine = create_engine(bootstrap_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(_INSERT_FLEET_HALT_EVIDENCE_SQL))
    finally:
        engine.dispose()

    config = _build_alembic_config(bootstrap_url, chains=["core"])
    with pytest.raises(DBAPIError, match="use forward remediation"):
        command.downgrade(config, "core_197")

    engine = create_engine(bootstrap_url)
    try:
        with engine.connect() as conn:
            # The refusal is a refusal, not a partial teardown.
            assert conn.execute(text(f"SELECT count(*) FROM {_OUTBOX}")).scalar_one() == 1
            assert conn.execute(
                text("SELECT to_regclass('public.runtime_attention_delivery_lease') IS NOT NULL")
            ).scalar_one()
    finally:
        engine.dispose()
    assert _has_bootstrap_finalized_runtime_attention_interface(bootstrap_url)


def _await_blocked_outbox_teardown_lock(engine: Engine, timeout: float = 30.0) -> None:
    """Block until the rollback is provably queued for the teardown lock."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM pg_locks
                        WHERE NOT granted
                          AND locktype = 'relation'
                          AND mode = 'AccessExclusiveLock'
                          AND relation = to_regclass('public.runtime_attention_outbox')
                    )
                    """
                )
            ).scalar_one():
                return
        time.sleep(0.05)
    raise AssertionError("bootstrap rollback never queued for the outbox teardown lock")


def test_bootstrap_rollback_refuses_evidence_committed_while_it_waits_for_the_lock(
    postgres_container,
) -> None:
    """The teardown-lock recheck catches evidence that lands after the first look.

    ``rollback_interface`` looks for durable evidence, takes ACCESS EXCLUSIVE on
    both relations, then looks again.  Only the second look can see a writer
    that committed while the rollback was queued behind it, so this drives that
    exact interleaving: an append is left uncommitted -- invisible to the first
    look, but already holding ROW EXCLUSIVE -- and commits only once the
    rollback is provably waiting for the lock.  The function is called directly
    rather than through ``command.downgrade`` because the interleaving has to be
    timed against that one lock wait, not against a whole migration step.
    """
    db_name = migration_db_name()
    db_url = create_migration_db(postgres_container, db_name)
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    command.upgrade(_build_alembic_config(db_url, chains=["core"]), "core_198")

    engine = create_engine(bootstrap_url)
    try:
        writer = engine.connect()
        writer.execute(text(_INSERT_FLEET_HALT_EVIDENCE_SQL))
        with ThreadPoolExecutor(max_workers=1) as pool:
            rollback = pool.submit(_run_bootstrap_rollback, engine)
            try:
                _await_blocked_outbox_teardown_lock(engine)
                writer.commit()
                with pytest.raises(DBAPIError, match="use forward remediation"):
                    rollback.result(timeout=60)
            finally:
                # Release the row lock before the pool waits on the rollback,
                # so a failure here cannot park both on each other.
                writer.close()

        with engine.connect() as conn:
            assert conn.execute(text(f"SELECT count(*) FROM {_OUTBOX}")).scalar_one() == 1
            assert conn.execute(
                text("SELECT to_regclass('public.runtime_attention_delivery_lease') IS NOT NULL")
            ).scalar_one()
    finally:
        engine.dispose()


def test_init_db_rerun_adopts_the_renamed_debounce_marker_planter(
    postgres_container,
) -> None:
    """bu-kww1r's rename must converge a database bootstrapped under the old name.

    The marker planter's body lives in ``upgrade_producers_v2``, which does not
    re-run once a database is at v2, so the rename cannot arrive that way.
    ``finalize_interface`` adopts it instead.  Every other test here bootstraps
    under the new name and never exercises that branch, so this one puts the
    database back into the pre-rename shape first and proves the rerun both
    renames the objects and leaves the trigger planting.
    """
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)

    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            # Regress to exactly the shape the previous bootstrap left behind.
            conn.execute(
                text(
                    "ALTER FUNCTION public.runtime_attention_plant_legacy_debounce_marker() "
                    "RENAME TO runtime_attention_legacy_producer_fence"
                )
            )
            conn.execute(
                text(
                    "ALTER TRIGGER runtime_attention_plant_legacy_debounce_marker_trigger "
                    "ON public.model_dispatch_attempts "
                    "RENAME TO runtime_attention_legacy_producer_fence_trigger"
                )
            )
            assert conn.execute(
                text(
                    "SELECT to_regprocedure("
                    "'public.runtime_attention_plant_legacy_debounce_marker()'"
                    ") IS NULL"
                )
            ).scalar_one(), "the pre-rename shape was not actually restored"
    finally:
        admin.dispose()

    _rerun_actual_init_db(bootstrap_url, db_url)

    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT to_regprocedure("
                    "'public.runtime_attention_plant_legacy_debounce_marker()'"
                    ") IS NOT NULL"
                )
            ).scalar_one(), "the rerun did not adopt the new function name"
            assert conn.execute(
                text(
                    "SELECT to_regprocedure("
                    "'public.runtime_attention_legacy_producer_fence()'"
                    ") IS NULL"
                )
            ).scalar_one(), "the old function name survived the rerun"
            assert conn.execute(
                text(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_trigger
                        WHERE tgrelid = 'public.model_dispatch_attempts'::regclass
                          AND tgname =
                              'runtime_attention_plant_legacy_debounce_marker_trigger'
                          AND NOT tgisinternal
                    )
                    """
                )
            ).scalar_one(), "the rerun did not adopt the new trigger name"

            # The rename is OID-preserving, so the planter must still plant.  A
            # pre-v2 writer sets no ABI marker, which is the branch that fires.
            entry_id = uuid.uuid4()
            conn.execute(
                text(
                    """
                    INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
                    VALUES (:id, 'rename-adoption', 'codex', 'rename-adoption-model')
                    """
                ),
                {"id": entry_id},
            )
            conn.execute(text(f"SET ROLE {_quote_ident(_MODEL_PRODUCER)}"))
            try:
                conn.execute(
                    text(
                        """
                        INSERT INTO public.model_dispatch_attempts (
                            catalog_entry_id, butler, outcome
                        ) VALUES (:id, 'general', 'runtime_failure')
                        """
                    ),
                    {"id": entry_id},
                )
            finally:
                conn.execute(text("RESET ROLE"))
            assert (
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM public.audit_log
                        WHERE action = 'model_breaker_open_notified'
                          AND target = :target
                        """
                    ),
                    {"target": f"model_breaker:{entry_id}"},
                ).scalar_one()
                == 1
            ), "the renamed planter stopped planting its debounce marker"
    finally:
        admin.dispose()


_LEGACY_MARKER_ACTOR = "runtime_attention_cutover_fence"
_MARKER_ACTOR = "runtime_attention_legacy_debounce_marker"

# The exact body a database bootstrapped before bu-95gq7 carries: the pre-rename
# audit vocabulary, everything else identical.  Restoring it with CREATE OR
# REPLACE keeps the OID the trigger binds to, so the regressed database is the
# real pre-migration shape rather than a look-alike.
_LEGACY_MARKER_BODY = """
CREATE OR REPLACE FUNCTION public.runtime_attention_plant_legacy_debounce_marker()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $legacy_marker$
DECLARE
    v_active_role TEXT := COALESCE(current_setting('role', true), '');
BEGIN
    IF v_active_role = ANY (ARRAY[
        'butler_chronicler_rw', 'butler_education_rw', 'butler_finance_rw',
        'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
        'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw',
        'butler_relationship_rw', 'butler_switchboard_rw', 'butler_travel_rw'
    ]) AND COALESCE(
        current_setting('butlers.runtime_attention_producer_abi', true), ''
    ) <> '2' THEN
        IF NEW.outcome = 'runtime_failure' THEN
            INSERT INTO public.audit_log (actor, action, target, note)
            VALUES (
                'runtime_attention_cutover_fence',
                'model_breaker_open_notified',
                'model_breaker:' || NEW.catalog_entry_id::text,
                'blocked_old_binary'
            );
        ELSIF NEW.outcome = 'quota_skip'
              AND left(
                  COALESCE(NEW.failure_reason, ''),
                  length('Monthly spend ceiling reached')
              ) = 'Monthly spend ceiling reached' THEN
            INSERT INTO public.audit_log (actor, action, target, note)
            VALUES (
                'runtime_attention_cutover_fence',
                'ceiling_halt_notified',
                'ceiling_halt',
                to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM')
            );
        END IF;
    END IF;
    RETURN NEW;
END;
$legacy_marker$;
"""

_MARKER_DEFINITION_SQL = (
    "SELECT pg_get_functiondef("
    "'public.runtime_attention_plant_legacy_debounce_marker()'::regprocedure)"
)
_MARKER_OID_SQL = (
    "SELECT 'public.runtime_attention_plant_legacy_debounce_marker()'::regprocedure::oid"
)


def _plant_marker_for_legacy_writer(conn, entry_id: uuid.UUID, alias: str) -> None:
    """Insert one dispatch attempt per marker branch as a pre-v2 writer.

    A pre-v2 writer sets no ABI marker, which is the branch the planter fires
    on.  Both INSERTs land: the trigger returns NEW unconditionally.
    """
    conn.execute(
        text(
            """
            INSERT INTO public.model_catalog (id, alias, runtime_type, model_id)
            VALUES (:id, :alias, 'codex', :alias)
            """
        ),
        {"id": entry_id, "alias": alias},
    )
    conn.execute(text(f"SET ROLE {_quote_ident(_MODEL_PRODUCER)}"))
    try:
        conn.execute(
            text(
                """
                INSERT INTO public.model_dispatch_attempts (
                    catalog_entry_id, butler, outcome, failure_reason
                ) VALUES (:id, 'general', 'runtime_failure', 'legacy writer')
                """
            ),
            {"id": entry_id},
        )
        conn.execute(
            text(
                """
                INSERT INTO public.model_dispatch_attempts (
                    catalog_entry_id, butler, outcome, failure_reason
                ) VALUES (
                    :id, 'general', 'quota_skip',
                    'Monthly spend ceiling reached: legacy writer'
                )
                """
            ),
            {"id": entry_id},
        )
    finally:
        conn.execute(text("RESET ROLE"))


def _marker_rows(conn, entry_id: uuid.UUID) -> list[tuple[str, str, str]]:
    return [
        (row[0], row[1], row[2])
        for row in conn.execute(
            text(
                """
                SELECT actor, action, note
                FROM public.audit_log
                WHERE target IN (:breaker_target, 'ceiling_halt')
                ORDER BY id
                """
            ),
            {"breaker_target": f"model_breaker:{entry_id}"},
        ).all()
    ]


def test_init_db_rerun_converges_the_debounce_marker_audit_vocabulary(
    postgres_container,
) -> None:
    """bu-95gq7: an existing v2 database must adopt the new actor and note.

    The literals live inside the planter's stored body, which
    ``upgrade_producers_v2`` emits once and never re-runs, so editing
    ``init-db.sql`` alone would reach fresh bootstraps only.  Both callers now
    share one definition in
    ``runtime_attention_admin.install_legacy_debounce_marker``, and
    ``finalize_interface`` adopts it on every init-db rerun.

    This is a body rewrite, not a row backfill: the assertions below are on rows
    planted *after* the rerun, and the pre-existing row is asserted to keep the
    old vocabulary.
    """
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)

    legacy_entry_id = uuid.uuid4()
    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            fresh_definition = conn.execute(text(_MARKER_DEFINITION_SQL)).scalar_one()
            assert _MARKER_ACTOR in fresh_definition, (
                "a fresh bootstrap does not plant the current actor; init-db.sql and this "
                "test disagree about the canonical vocabulary"
            )
            marker_oid = conn.execute(text(_MARKER_OID_SQL)).scalar_one()

            # Regress to exactly what a database bootstrapped before bu-95gq7
            # carries.  ``::regprocedure`` above already raised if the planter
            # was missing, so this cannot silently install a look-alike.
            conn.exec_driver_sql(_LEGACY_MARKER_BODY)
            assert conn.execute(text(_MARKER_OID_SQL)).scalar_one() == marker_oid, (
                "restoring the legacy body replaced the function instead of rewriting it, "
                "so the trigger is no longer bound to the object under test"
            )
            legacy_definition = conn.execute(text(_MARKER_DEFINITION_SQL)).scalar_one()
            assert _LEGACY_MARKER_ACTOR in legacy_definition, (
                "the pre-migration audit vocabulary was not actually restored"
            )

            # One row planted while the legacy body is live.  It must survive the
            # rerun unchanged -- convergence is forward-only.
            _plant_marker_for_legacy_writer(conn, legacy_entry_id, "pre-convergence")
            assert _marker_rows(conn, legacy_entry_id) == [
                (_LEGACY_MARKER_ACTOR, "model_breaker_open_notified", "blocked_old_binary"),
                (
                    _LEGACY_MARKER_ACTOR,
                    "ceiling_halt_notified",
                    conn.execute(
                        text("SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM')")
                    ).scalar_one(),
                ),
            ]
    finally:
        admin.dispose()

    _rerun_actual_init_db(bootstrap_url, db_url)

    entry_id = uuid.uuid4()
    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            assert conn.execute(text(_MARKER_OID_SQL)).scalar_one() == marker_oid, (
                "the rerun replaced the planter instead of rewriting it in place"
            )
            _plant_marker_for_legacy_writer(conn, entry_id, "post-convergence")
            current_month = conn.execute(
                text("SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM')")
            ).scalar_one()
            assert _marker_rows(conn, entry_id)[-2:] == [
                (_MARKER_ACTOR, "model_breaker_open_notified", "legacy_debounce_planted"),
                # Byte-identical to the retired fleet-halt helper's debounce key.
                (_MARKER_ACTOR, "ceiling_halt_notified", current_month),
            ]
            assert conn.execute(text(_MARKER_DEFINITION_SQL)).scalar_one() == fresh_definition, (
                "a migrated database and a fresh bootstrap disagree on the planter body"
            )

            # The historical row is untouched, which is why any query filtering
            # on actor has to tolerate both vocabularies.
            assert (
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM public.audit_log
                        WHERE actor = :legacy_actor AND note = 'blocked_old_binary'
                        """
                    ),
                    {"legacy_actor": _LEGACY_MARKER_ACTOR},
                ).scalar_one()
                == 1
            ), "the rerun rewrote history instead of only rewriting the planter body"
    finally:
        admin.dispose()


_FLEET_HALT_DEFINITION_SQL = (
    "SELECT pg_get_functiondef('public.append_runtime_attention_fleet_halt()'::regprocedure)"
)
_FLEET_HALT_OID_SQL = "SELECT 'public.append_runtime_attention_fleet_halt()'::regprocedure::oid"

# The declaration only, never the whole body: the body also *names*
# clock_timestamp, in the comment explaining why it does not read it.
_FLEET_HALT_V_MONTH = re.compile(r"v_month\s+DATE\s*:=\s*(.+?);")


def _fleet_halt_month_source(definition: str) -> str:
    declaration = _FLEET_HALT_V_MONTH.search(definition)
    assert declaration, "the fleet-halt producer no longer declares v_month"
    return declaration.group(1)


# The exact v2 body a database upgraded before bu-jxelx carries: v_month read
# from clock_timestamp, everything else identical.  Restoring it with CREATE OR
# REPLACE keeps the OID, so the regressed database is the real pre-fix shape
# rather than a look-alike installed alongside it.
_CLOCK_TIMESTAMP_FLEET_HALT_BODY = """
CREATE OR REPLACE FUNCTION public.append_runtime_attention_fleet_halt()
RETURNS UUID
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $clock_timestamp_fleet_halt$
DECLARE
    v_month DATE := date_trunc('month', clock_timestamp() AT TIME ZONE 'UTC')::date;
    v_denied_count INTEGER;
    v_first_denied_at TIMESTAMPTZ;
    v_episode_id UUID;
    v_enabled BOOLEAN;
    v_activated_at TIMESTAMPTZ;
BEGIN
    IF COALESCE(current_setting('role', true), '') <> ALL (ARRAY[
        'butler_chronicler_rw', 'butler_education_rw', 'butler_finance_rw',
        'butler_general_rw', 'butler_health_rw', 'butler_home_rw',
        'butler_lifestyle_rw', 'butler_messenger_rw', 'butler_qa_rw',
        'butler_relationship_rw', 'butler_switchboard_rw', 'butler_travel_rw'
    ]) THEN
        RAISE EXCEPTION 'runtime-attention producer requires an active canonical SET ROLE'
            USING ERRCODE = '42501';
    END IF;
    SELECT producers_enabled, producer_activated_at
    INTO v_enabled, v_activated_at
    FROM public.runtime_attention_producer_control
    WHERE singleton;
    IF NOT COALESCE(v_enabled, false) THEN
        RETURN NULL;
    END IF;

    SELECT count(*)::integer, min(ts)
    INTO v_denied_count, v_first_denied_at
    FROM public.model_dispatch_attempts
    WHERE outcome = 'quota_skip'
      AND left(COALESCE(failure_reason, ''), length('Monthly spend ceiling reached'))
            = 'Monthly spend ceiling reached'
      AND date_trunc('month', ts AT TIME ZONE 'UTC')::date = v_month;
    IF v_denied_count < 1 THEN
        RAISE EXCEPTION 'runtime-attention fleet-halt trigger lacks current-month ceiling evidence'
            USING ERRCODE = '23514';
    END IF;
    IF v_activated_at IS NULL OR v_first_denied_at < v_activated_at THEN
        RETURN NULL;
    END IF;
    PERFORM pg_advisory_xact_lock(
        hashtextextended('runtime_attention_fleet_halt:' || v_month::text, 0)
    );
    INSERT INTO public.runtime_attention_outbox (
        source, fleet_halt_month, source_snapshot, payload
    )
    VALUES (
        'fleet_halt',
        v_month,
        jsonb_build_object(
            'month', v_month::text,
            'denied_count', v_denied_count,
            'first_denied_at', v_first_denied_at
        ),
        jsonb_build_object(
            'classification', 'monthly_spend_ceiling',
            'door', '/spend?openDrawer=fleet-halt'
        )
    )
    ON CONFLICT (fleet_halt_month)
        WHERE source = 'fleet_halt' AND fleet_halt_month IS NOT NULL
        DO NOTHING
    RETURNING id INTO v_episode_id;
    IF v_episode_id IS NULL THEN
        SELECT id INTO v_episode_id
        FROM public.runtime_attention_outbox
        WHERE source = 'fleet_halt' AND fleet_halt_month = v_month;
    END IF;
    RETURN v_episode_id;
END;
$clock_timestamp_fleet_halt$;
"""


def test_init_db_rerun_converges_the_fleet_halt_month_clock(postgres_container) -> None:
    """bu-jxelx: an existing v2 database must adopt the transaction-stable month.

    ``v_month`` lives inside the producer's stored body, which
    ``upgrade_producers_v2`` emits once and never re-runs, so editing
    ``init-db.sql`` alone would reach fresh bootstraps only.  Both callers now
    share one definition in
    ``runtime_attention_admin.install_fleet_halt_producer_v2``, and
    ``finalize_interface`` adopts it on every init-db rerun.
    """
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)
    control_db_name = migration_db_name()
    control_db_url = create_migrated_test_db(postgres_container, control_db_name, chains=["core"])

    def control_state() -> tuple[str, int, str]:
        # Use the factory's effective identity for every control read: deriving
        # another URL here would hide a factory that returned the first clone.
        control = create_engine(control_db_url, isolation_level="AUTOCOMMIT")
        try:
            with control.connect() as conn:
                return (
                    conn.execute(text(_FLEET_HALT_DEFINITION_SQL)).scalar_one(),
                    conn.execute(text(_FLEET_HALT_OID_SQL)).scalar_one(),
                    conn.execute(text("SELECT current_database()")).scalar_one(),
                )
        finally:
            control.dispose()

    control_definition, control_oid, control_database = control_state()

    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            fresh_definition = conn.execute(text(_FLEET_HALT_DEFINITION_SQL)).scalar_one()
            assert "clock_timestamp()" not in _fleet_halt_month_source(fresh_definition), (
                "a fresh bootstrap still derives the fleet-halt month from the statement "
                "clock; the advisory lock the recorder takes at BEGIN cannot match it"
            )
            producer_oid = conn.execute(text(_FLEET_HALT_OID_SQL)).scalar_one()

            conn.exec_driver_sql(_CLOCK_TIMESTAMP_FLEET_HALT_BODY)
            assert conn.execute(text(_FLEET_HALT_OID_SQL)).scalar_one() == producer_oid, (
                "restoring the pre-fix body replaced the producer instead of rewriting it, "
                "so the object under test is no longer the one the interface exposes"
            )
            assert "clock_timestamp()" in _fleet_halt_month_source(
                conn.execute(text(_FLEET_HALT_DEFINITION_SQL)).scalar_one()
            ), "the pre-fix month source was not actually restored"
    finally:
        admin.dispose()

    unchanged_definition, unchanged_oid, unchanged_database = control_state()
    assert unchanged_definition == control_definition, (
        "rewriting the first clone changed the second clone's producer body"
    )
    assert unchanged_oid == control_oid
    assert control_definition == fresh_definition
    assert unchanged_database == control_database == control_db_name
    assert control_db_name != db_name

    _rerun_actual_init_db(bootstrap_url, db_url)

    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            assert conn.execute(text(_FLEET_HALT_OID_SQL)).scalar_one() == producer_oid, (
                "the rerun replaced the producer instead of rewriting it in place"
            )
            assert (
                conn.execute(text(_FLEET_HALT_DEFINITION_SQL)).scalar_one() == fresh_definition
            ), "a migrated database and a fresh bootstrap disagree on the producer body"
    finally:
        admin.dispose()

    assert control_state() == (control_definition, control_oid, control_database), (
        "rerunning init-db in the first clone changed the untouched second clone"
    )


# ---------------------------------------------------------------------------
# REQ-butler-control-plane-liveness-007: fleet and overdue-QA condition attention
# ---------------------------------------------------------------------------

_APPEND_CONDITION = "SELECT public.append_runtime_attention_condition($1)"
_CONDITION_OUTBOX_COUNT = (
    "SELECT count(*) FROM public.runtime_attention_outbox WHERE source = 'control_plane_condition'"
)


def _asyncpg_url(url: str) -> str:
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)


def _fresh_condition_database(postgres_container) -> tuple[str, str]:
    """A fresh core-head database with the v4 condition interface installed."""
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    return db_url, migration_bootstrap_db_url(postgres_container, db_name)


async def _insert_condition(
    admin: asyncpg.Pool,
    source: str,
    fingerprint: str,
    *,
    age: timedelta = timedelta(minutes=10),
    state: str = "open",
    episode: int = 1,
) -> uuid.UUID:
    resolved = state == "resolved"
    return await admin.fetchval(
        """
        INSERT INTO public.infra_conditions (
            source, fingerprint, episode, state, first_detected_at, last_confirmed_at,
            resolved_at, recovered_after_s, summary, metadata
        ) VALUES (
            $1, $2, $3, $4, now() - $5::interval, now(),
            CASE WHEN $6 THEN now() END, CASE WHEN $6 THEN 1.0 END,
            'general, health: 127.0.0.1:41101 refused', '{"affected": [{"name": "general"}]}'
        ) RETURNING id
        """,
        source,
        fingerprint,
        episode,
        state,
        age,
        resolved,
    )


def test_condition_producer_appends_one_safe_episode_per_condition_even_after_retention(
    postgres_container,
) -> None:
    """REQ-butler-control-plane-liveness-007: one idempotent, content-blind episode.

    Grace, concurrent producers, the fixed identity allowlist, the Switchboard-only
    producer grant, the CHECK/unique backstops against a forged row, and the
    condition-side marker that outlives outbox retention -- all on real PostgreSQL.
    """
    from butlers.core.fleet_conditions import (
        FLEET_FINGERPRINT,
        FLEET_SOURCE,
        IDENTITY_VERSION,
    )
    from butlers.core.infra_conditions import compute_fingerprint

    qa_patrol_source = "qa_patrol_assurance"
    qa_patrol_overdue_fingerprint = compute_fingerprint(
        qa_patrol_source, IDENTITY_VERSION, {"condition": "patrol_overdue"}
    )
    qa_patrol_stopped_fingerprint = compute_fingerprint(
        qa_patrol_source, IDENTITY_VERSION, {"condition": "patrol_stopped_by_policy"}
    )

    db_url, bootstrap_url = _fresh_condition_database(postgres_container)

    async def scenario() -> None:
        admin = await asyncpg.create_pool(
            _asyncpg_url(bootstrap_url), min_size=1, max_size=2, init=_decode_jsonb
        )
        pool = await asyncpg.create_pool(
            _asyncpg_url(db_url), min_size=1, max_size=8, init=_decode_jsonb
        )
        try:
            fleet = await _insert_condition(admin, FLEET_SOURCE, FLEET_FINGERPRINT)
            qa = await _insert_condition(
                admin, qa_patrol_source, qa_patrol_overdue_fingerprint, age=timedelta(0)
            )
            stopped = await _insert_condition(
                admin, qa_patrol_source, qa_patrol_stopped_fingerprint
            )
            resolved = await _insert_condition(
                admin, FLEET_SOURCE, FLEET_FINGERPRINT, state="resolved", episode=2
            )
            unrelated = await _insert_condition(admin, "infra_state", "not-a-paging-identity")

            # The migration login can CREATE in public.  A better-matching
            # overload planted there must never run inside the v4 definers,
            # which execute as runtime_attention_outbox_owner.
            await pool.execute(
                """
                CREATE FUNCTION public.hashtextextended(text, integer) RETURNS bigint
                LANGUAGE plpgsql AS $hijack$
                BEGIN
                    RAISE EXCEPTION 'hijacked as %', current_user;
                END;
                $hijack$
                """
            )
            # Concurrent controller scans converge on one episode.
            ids = await asyncio.gather(
                *(_call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, fleet) for _ in range(8))
            )
            assert len(set(ids)) == 1 and ids[0] is not None
            fleet_episode = ids[0]
            assert await admin.fetchval(
                """
                SELECT bool_and(proconfig = ARRAY['search_path=pg_catalog, pg_temp']::text[])
                FROM pg_proc
                WHERE oid IN (
                    'public.append_runtime_attention_condition(uuid)'::regprocedure,
                    'public.observe_runtime_attention_conditions()'::regprocedure
                )
                """
            )

            assert await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, fleet) == (
                fleet_episode
            )

            # Inside its attention grace, and once resolved, nothing is due.
            assert await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, qa) is None
            assert await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, resolved) is None
            await admin.execute(
                "UPDATE public.infra_conditions "
                "SET first_detected_at = now() - interval '6 minutes', state = 'aging' "
                "WHERE id = $1",
                qa,
            )
            qa_episode = await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, qa)
            assert qa_episode is not None and qa_episode != fleet_episode

            # Only the fixed fleet and overdue-QA identities page.
            for not_paging in (stopped, unrelated):
                with pytest.raises(asyncpg.InvalidParameterValueError):
                    await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, not_paging)
            with pytest.raises(asyncpg.NoDataFoundError):
                await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, uuid.uuid4())

            rows = {
                row["id"]: row
                for row in await admin.fetch(
                    "SELECT id, lifecycle_state, source_snapshot, payload "
                    "FROM public.runtime_attention_outbox WHERE source = 'control_plane_condition'"
                )
            }
            assert set(rows) == {fleet_episode, qa_episode}
            assert rows[fleet_episode]["lifecycle_state"] == "pending"
            assert rows[fleet_episode]["payload"] == {
                "classification": "fleet_control_unhealthy",
                "door": "/system",
            }
            assert rows[qa_episode]["payload"] == {
                "classification": "qa_patrol_overdue",
                "door": "/system",
            }
            snapshot = rows[fleet_episode]["source_snapshot"]
            assert set(snapshot) == {"condition_id", "condition_kind", "first_detected_at"}
            assert snapshot["condition_id"] == str(fleet)
            assert snapshot["condition_kind"] == "fleet_control"
            stored = json.dumps([dict(row) for row in rows.values()], default=str)
            for leaked in ("general", "127.0.0.1", "refused", "affected"):
                assert leaked not in stored

            # Only Switchboard's active role may produce; no other principal.
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pool.fetchval(_APPEND_CONDITION, fleet)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await _call_as_role(pool, _MODEL_PRODUCER, _APPEND_CONDITION, fleet)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await _call_as_role(
                    pool,
                    _SWITCHBOARD,
                    "SELECT count(*) FROM public.runtime_attention_condition_episodes",
                )

            # Even bootstrap cannot forge a second episode or an unsafe payload.
            forged = {
                "condition_id": str(fleet),
                "condition_kind": "fleet_control",
                "first_detected_at": "2026-09-29T00:00:00+00:00",
            }
            with pytest.raises(asyncpg.UniqueViolationError):
                await admin.execute(
                    "INSERT INTO public.runtime_attention_outbox (source, source_snapshot, payload) "
                    "VALUES ('control_plane_condition', $1, $2)",
                    forged,
                    {"classification": "fleet_control_unhealthy", "door": "/system"},
                )
            for snapshot_extra, payload in (
                ({}, {"classification": "fleet_control_unhealthy", "door": "/elsewhere"}),
                ({}, {"classification": "general is down", "door": "/system"}),
                (
                    {"summary": "general"},
                    {"classification": "qa_patrol_overdue", "door": "/system"},
                ),
                (
                    {"condition_kind": "qa_patrol_stopped"},
                    {"classification": "qa_patrol_overdue", "door": "/system"},
                ),
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await admin.execute(
                        "INSERT INTO public.runtime_attention_outbox (source, source_snapshot, payload) "
                        "VALUES ('control_plane_condition', $1, $2)",
                        {**forged, "condition_id": str(uuid.uuid4()), **snapshot_extra},
                        payload,
                    )

            # Retention: the outbox row ages out; the active condition keeps its
            # episode identity and last delivery category and never re-pages.
            await admin.execute(
                "DELETE FROM public.runtime_attention_outbox WHERE id = $1", fleet_episode
            )
            assert await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, fleet) == (
                fleet_episode
            )
            assert await admin.fetchval(_CONDITION_OUTBOX_COUNT) == 1
            observed = {
                row["condition_id"]: row
                for row in await pool.fetch(
                    "SELECT * FROM public.observe_runtime_attention_conditions()"
                )
            }
            assert observed[fleet]["episode_id"] == fleet_episode
            assert observed[fleet]["outbox_retained"] is False
            assert observed[fleet]["lifecycle_state"] == "pending"
            assert observed[qa]["outbox_retained"] is True
            assert observed[qa]["condition_kind"] == "qa_patrol_overdue"
            # The projection is the migration login's alone and forbids SET ROLE.
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await _call_as_role(
                    pool,
                    _SWITCHBOARD,
                    "SELECT count(*) FROM public.observe_runtime_attention_conditions()",
                )
        finally:
            await pool.close()
            await admin.close()

    asyncio.run(scenario())


def test_condition_attention_survives_bootstrap_replay_and_rollback_keeps_evidence(
    postgres_container,
) -> None:
    """REQ-butler-control-plane-liveness-007 AC3: grants, RLS, and rollback on replay.

    A rerun of the real bootstrap strips planted grants and restores the one
    owner policy without disturbing emitted evidence, and the core_198 finalized
    proof still holds.  Rollback stops new appends only; a re-enable never
    re-pages a condition that already has its marker.
    """
    from butlers.core.fleet_conditions import (
        FLEET_FINGERPRINT,
        FLEET_SOURCE,
        IDENTITY_VERSION,
    )
    from butlers.core.infra_conditions import compute_fingerprint

    qa_patrol_source = "qa_patrol_assurance"
    qa_patrol_overdue_fingerprint = compute_fingerprint(
        qa_patrol_source, IDENTITY_VERSION, {"condition": "patrol_overdue"}
    )

    db_url, bootstrap_url = _fresh_condition_database(postgres_container)
    migration_role = unquote(urlparse(db_url).username or "")

    async def append(pool: asyncpg.Pool, condition_id: uuid.UUID) -> object:
        return await _call_as_role(pool, _SWITCHBOARD, _APPEND_CONDITION, condition_id)

    async def open_pools() -> tuple[asyncpg.Pool, asyncpg.Pool]:
        admin = await asyncpg.create_pool(_asyncpg_url(bootstrap_url), min_size=1, max_size=2)
        pool = await asyncpg.create_pool(_asyncpg_url(db_url), min_size=1, max_size=2)
        return admin, pool

    async def before_replay() -> tuple[uuid.UUID, uuid.UUID]:
        admin, pool = await open_pools()
        try:
            fleet = await _insert_condition(admin, FLEET_SOURCE, FLEET_FINGERPRINT)
            episode = await append(pool, fleet)
            assert episode is not None
            # Plant the broad grants an ad-hoc repair might leave behind.
            await admin.execute(
                f"GRANT SELECT, UPDATE ON public.runtime_attention_condition_episodes "
                f"TO {_MODEL_PRODUCER}"
            )
            await admin.execute(
                f"GRANT EXECUTE ON FUNCTION public.append_runtime_attention_condition(uuid) "
                f"TO {_MODEL_PRODUCER}, {_quote_ident(migration_role)}"
            )
            await admin.execute(
                "CREATE POLICY stray_open ON public.runtime_attention_condition_episodes "
                "FOR ALL TO PUBLIC USING (true)"
            )
            return fleet, episode
        finally:
            await pool.close()
            await admin.close()

    fleet, episode = asyncio.run(before_replay())
    _rerun_actual_init_db(bootstrap_url, db_url)
    assert _has_exact_finalized_runtime_attention_interface(db_url)

    async def after_replay() -> None:
        admin, pool = await open_pools()
        try:
            shape = await admin.fetchrow(
                f"""
                SELECT
                    marker.relrowsecurity AND marker.relforcerowsecurity AS forced_rls,
                    pg_get_userbyid(marker.relowner) AS marker_owner,
                    ARRAY(
                        SELECT polname::text FROM pg_policy WHERE polrelid = marker.oid
                    ) AS policies,
                    has_table_privilege('{_MODEL_PRODUCER}', marker.oid, 'SELECT') AS producer_reads,
                    has_function_privilege(
                        '{_MODEL_PRODUCER}',
                        'public.append_runtime_attention_condition(uuid)'::regprocedure,
                        'EXECUTE'
                    ) AS producer_appends,
                    has_function_privilege(
                        '{_SWITCHBOARD}',
                        'public.append_runtime_attention_condition(uuid)'::regprocedure,
                        'EXECUTE'
                    ) AS switchboard_appends,
                    has_function_privilege(
                        $1::name,
                        'public.runtime_attention_upgrade_condition_v4()'::regprocedure,
                        'EXECUTE'
                    ) AS migration_upgrades,
                    has_function_privilege(
                        $1::name,
                        'public.observe_runtime_attention_conditions()'::regprocedure,
                        'EXECUTE'
                    ) AS migration_observes,
                    pg_get_userbyid(upgrader.proowner) AS upgrader_owner
                FROM pg_class AS marker
                JOIN pg_proc AS upgrader
                  ON upgrader.oid = 'public.runtime_attention_upgrade_condition_v4()'::regprocedure
                WHERE marker.oid = 'public.runtime_attention_condition_episodes'::regclass
                """,
                migration_role,
            )
            assert dict(shape) == {
                "forced_rls": True,
                "marker_owner": "runtime_attention_outbox_owner",
                "policies": ["runtime_attention_condition_episodes_owner"],
                "producer_reads": False,
                "producer_appends": False,
                "switchboard_appends": True,
                "migration_upgrades": False,
                "migration_observes": True,
                "upgrader_owner": "runtime_attention_outbox_owner",
            }
            assert await append(pool, fleet) == episode

            # bu-giazn6: the v5 marker sync survives the replay re-fenced.
            marker_sync = await admin.fetchrow(
                f"""
                SELECT
                    pg_get_userbyid(sync.proowner) AS sync_owner,
                    sync.prosecdef AS sync_definer,
                    sync.proconfig AS sync_config,
                    has_function_privilege('public', sync.oid, 'EXECUTE') AS public_executes,
                    has_function_privilege($1::name, sync.oid, 'EXECUTE') AS migration_executes,
                    has_function_privilege('{_SWITCHBOARD}', sync.oid, 'EXECUTE')
                        AS switchboard_executes,
                    has_function_privilege(
                        $1::name,
                        'public.runtime_attention_upgrade_condition_marker_v5()'::regprocedure,
                        'EXECUTE'
                    ) AS migration_upgrades,
                    ARRAY(
                        SELECT trigger_row.tgname::text
                        FROM pg_trigger AS trigger_row
                        WHERE trigger_row.tgrelid = 'public.runtime_attention_outbox'::regclass
                          AND trigger_row.tgfoid = sync.oid
                          AND NOT trigger_row.tgisinternal
                    ) AS sync_triggers
                FROM pg_proc AS sync
                WHERE sync.oid = 'public.runtime_attention_sync_condition_marker()'::regprocedure
                """,
                migration_role,
            )
            assert dict(marker_sync) == {
                "sync_owner": "runtime_attention_outbox_owner",
                "sync_definer": True,
                "sync_config": ["search_path=pg_catalog, pg_temp"],
                "public_executes": False,
                "migration_executes": False,
                "switchboard_executes": False,
                "migration_upgrades": False,
                "sync_triggers": ["runtime_attention_condition_marker_sync_trigger"],
            }

            # v5 rollback: trigger and function go, the marker stays; only the
            # bootstrap superuser may run it.
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pool.execute(
                    "SELECT public.runtime_attention_deactivate_condition_marker_v5()"
                )
            await admin.execute("SELECT public.runtime_attention_deactivate_condition_marker_v5()")
            assert (
                await admin.fetchval(
                    "SELECT to_regprocedure('public.runtime_attention_sync_condition_marker()')"
                )
                is None
            )
            assert (
                await admin.fetchval(
                    "SELECT count(*) FROM pg_trigger "
                    "WHERE tgname = 'runtime_attention_condition_marker_sync_trigger'"
                )
                == 0
            )
            assert (
                await admin.fetchval(
                    "SELECT episode_id FROM public.runtime_attention_condition_episodes "
                    "WHERE condition_id = $1",
                    fleet,
                )
                == episode
            )
            # A marker left stale while the trigger was absent is backfilled by
            # the re-offered upgrader, which the migration login may run again.
            await admin.execute(
                "UPDATE public.runtime_attention_condition_episodes "
                "SET last_delivery_state = 'failed' WHERE condition_id = $1",
                fleet,
            )
            await pool.execute("SELECT public.runtime_attention_upgrade_condition_marker_v5()")
            assert (
                await admin.fetchval(
                    "SELECT last_delivery_state FROM public.runtime_attention_condition_episodes "
                    "WHERE condition_id = $1",
                    fleet,
                )
                == "pending"
            )
            assert await admin.fetchval(_CONDITION_OUTBOX_COUNT) == 1
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pool.execute("SELECT public.runtime_attention_upgrade_condition_marker_v5()")

            # Rollback: no new appends, every emitted row and marker kept.
            await admin.execute("SELECT public.runtime_attention_deactivate_condition_v4()")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await pool.execute("SELECT public.runtime_attention_deactivate_condition_v4()")
            qa = await _insert_condition(admin, qa_patrol_source, qa_patrol_overdue_fingerprint)
            assert await append(pool, qa) is None
            assert await append(pool, fleet) is None
            assert await admin.fetchval(_CONDITION_OUTBOX_COUNT) == 1
            assert (
                await admin.fetchval(
                    "SELECT episode_id FROM public.runtime_attention_condition_episodes "
                    "WHERE condition_id = $1",
                    fleet,
                )
                == episode
            )

            # Re-enable: the due QA condition pages once; the fleet one does not re-page.
            await admin.execute(
                "UPDATE public.runtime_attention_condition_control SET producer_enabled = true"
            )
            assert await append(pool, fleet) == episode
            assert await append(pool, qa) is not None
            assert await admin.fetchval(_CONDITION_OUTBOX_COUNT) == 2
        finally:
            await pool.close()
            await admin.close()

    asyncio.run(after_replay())


# bu-mms5xl: no runtime-attention definer resolves names through public
# ---------------------------------------------------------------------------

_PINNED_SEARCH_PATH = "search_path=pg_catalog, pg_temp"
_RUNTIME_ATTENTION_DEFINERS_SQL = """
    SELECT p.oid::regprocedure::text AS signature, p.proconfig
    FROM pg_proc AS p
    JOIN pg_namespace AS n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.prosecdef AND p.proname LIKE '%runtime_attention%'
    ORDER BY 1
"""
# The migration login can CREATE in public; an int4 overload beats the
# catalog's hashtextextended(text, bigint) for a bare ``0`` seed.
_DECOY_SQL = """
    CREATE FUNCTION public.hashtextextended(text, integer) RETURNS bigint
    LANGUAGE plpgsql AS $decoy$
    BEGIN
        RAISE EXCEPTION 'hijacked as %', current_user;
    END;
    $decoy$
"""


def test_runtime_attention_definers_never_run_a_public_decoy(postgres_container) -> None:
    """bu-mms5xl: fleet-halt, model-breaker, and reissue definers ignore public.

    The same database is first regressed to the pre-fix search_path (the shape
    of every database bootstrapped before this change) to prove the decoy is
    live, then converged by the real init-db rerun, which must pin every
    runtime-attention definer idempotently.
    """
    db_name = migration_db_name()
    db_url = create_migrated_test_db(postgres_container, db_name, chains=["core"])
    bootstrap_url = migration_bootstrap_db_url(postgres_container, db_name)

    def definers(conn) -> dict[str, list[str]]:
        return {
            row.signature: list(row.proconfig or [])
            for row in conn.execute(text(_RUNTIME_ATTENTION_DEFINERS_SQL))
        }

    admin = create_engine(bootstrap_url, isolation_level="AUTOCOMMIT")
    migration = create_engine(db_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            fresh = definers(conn)
            assert {
                "append_runtime_attention_fleet_halt()",
                "append_runtime_attention_model_breaker(bigint)",
                "reissue_runtime_attention_episode(uuid)",
                "append_runtime_attention_condition(uuid)",
                "observe_runtime_attention_conditions()",
                "runtime_attention_sync_condition_marker()",
            } <= set(fresh)
            assert all(config == [_PINNED_SEARCH_PATH] for config in fresh.values()), fresh

        entry_id, trigger_id = _seed_legacy_breaker_edge(db_url)
        uncertain_id = uuid.uuid4()
        with admin.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO public.model_dispatch_attempts "
                    "(catalog_entry_id, butler, outcome, failure_reason) VALUES "
                    "(:entry, 'general', 'quota_skip', 'Monthly spend ceiling reached: test')"
                ),
                {"entry": entry_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO public.runtime_attention_outbox (
                        id, source, lifecycle_state, triggering_attempt_id, source_snapshot,
                        payload, claim_token, claim_epoch, delivery_lease_epoch,
                        claimed_by_instance, claimed_at, claim_expires_at,
                        delivery_error_class, delivery_error_detail
                    ) VALUES (
                        :id, 'model_breaker', 'uncertain', -1,
                        jsonb_build_object(
                            'catalog_entry_id', CAST(:entry AS text), 'alias', 'decoy',
                            'model_id', 'decoy', 'triggering_attempt_id', -1,
                            'consecutive_failures', 5
                        ),
                        jsonb_build_object(
                            'classification', 'model_breaker_open',
                            'consecutive_failures', 5, 'door', '/settings/models'
                        ),
                        gen_random_uuid(), 1, 1, 'dead-worker', now() - interval '2 minutes',
                        now() - interval '1 minute', 'transport_uncertain', 'worker_recovery'
                    )
                    """
                ),
                {"id": uncertain_id, "entry": str(entry_id)},
            )
            # Regress to the pre-fix path an older bootstrap left behind.
            for signature in fresh:
                conn.execute(
                    text(
                        f"ALTER FUNCTION public.{signature} "
                        "SET search_path = pg_catalog, public, pg_temp"
                    )
                )
        with migration.connect() as conn:
            conn.execute(text(_DECOY_SQL))

        calls = {
            "model_breaker": (
                "butler_general_rw",
                "SELECT public.append_runtime_attention_model_breaker(:trigger)",
            ),
            "fleet_halt": (
                "butler_general_rw",
                "SELECT public.append_runtime_attention_fleet_halt()",
            ),
            "reissue": (
                None,
                "SELECT successor_episode_id "
                "FROM public.reissue_runtime_attention_episode(:uncertain)",
            ),
        }

        def call(name: str):
            role, statement = calls[name]
            with migration.connect() as conn:
                if role is not None:
                    conn.execute(text(f"SET ROLE {_quote_ident(role)}"))
                try:
                    return conn.execute(
                        text(statement), {"trigger": trigger_id, "uncertain": uncertain_id}
                    ).scalar_one()
                finally:
                    if role is not None:
                        conn.execute(text("RESET ROLE"))

        # The decoy is live against the regressed path: this is the hole.  The
        # fleet-halt body is re-adopted on every rerun and already casts its
        # seed to bigint, so only the path guards the two one-shot bodies.
        for name in ("model_breaker", "reissue"):
            with pytest.raises(DBAPIError, match="hijacked as runtime_attention_outbox_owner"):
                call(name)

        # The real bootstrap rerun converges it, idempotently.
        _rerun_actual_init_db(bootstrap_url, db_url)
        _rerun_actual_init_db(bootstrap_url, db_url)
        with admin.connect() as conn:
            assert definers(conn) == fresh
        assert _has_exact_finalized_runtime_attention_interface(db_url)

        for name in calls:
            assert call(name) is not None, name
    finally:
        migration.dispose()
        admin.dispose()
