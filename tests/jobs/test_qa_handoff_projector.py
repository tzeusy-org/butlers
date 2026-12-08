"""Unit and real-Postgres tests for ``butlers.jobs.qa_handoff_projector`` (bu-ejow5p.10 AC [2])."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import create_engine, text

from alembic import command
from butlers.core.qa.handoff import admit_finding, compute_incident_key
from butlers.core.qa.handoff_packet import ALLOWED_PACKET_KEYS
from butlers.core.qa.models import QaFinding
from butlers.jobs.qa_handoff_projector import (
    OUTBOX_DATA_KEY,
    OUTBOX_SCHEMA_VERSION,
    ConfigMapConflictError,
    ConfigMapState,
    InClusterConfigMapClient,
    build_outbox_document,
    compute_packets_hash,
    fetch_handoff_packet_rows,
    project_outbox,
    serialize_outbox_document,
)
from butlers.migrations import _build_alembic_config
from butlers.testing.migration import (
    create_migration_db,
    init_db_sql_for_dbapi,
    migration_bootstrap_db_url,
    migration_db_name,
)

_NOW = datetime(2026, 12, 8, 3, 30, 0, tzinfo=UTC)


def _fp(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _packet_row(
    idx: int,
    *,
    state: str = "offered",
    source_butler: str = "chronicler",
    exception_type: str = "ValueError",
) -> dict[str, Any]:
    call_site = f"roster/{source_butler}/tools/job_{idx}.py:run_step"
    return {
        "handoff_id": uuid.uuid4(),
        "incident_key": compute_incident_key(source_butler, exception_type, call_site),
        "source_butler": source_butler,
        "exception_type": exception_type,
        "call_site": call_site,
        "fingerprints": [_fp(f"fp-{idx}")],
        "source_types": ["log_scanner"],
        "severity_min": 1,
        "occurrence_total": 5 + idx,
        "patrols_seen": 2,
        "first_seen": _NOW - timedelta(hours=2),
        "last_seen": _NOW - timedelta(minutes=5),
        "state": state,
        "generation": 1,
        "regression_of": None,
        "dossier_case_id": None,
    }


class _FakeConfigMapClient:
    def __init__(
        self,
        *,
        initial_data: dict[str, str] | None = None,
        conflicts_before_success: int = 0,
    ) -> None:
        self.version = 1
        self.data: dict[str, str] = dict(initial_data or {})
        self.conflicts_remaining = conflicts_before_success
        self.replace_calls: list[tuple[str, dict[str, str]]] = []

    async def get_configmap(self) -> ConfigMapState:
        return ConfigMapState(
            name="butlers-qa-handoff-outbox",
            namespace="butlers-dev",
            resource_version=str(self.version),
            data=dict(self.data),
            metadata={"name": "butlers-qa-handoff-outbox", "namespace": "butlers-dev"},
        )

    async def replace_configmap(self, current: ConfigMapState, data: dict[str, str]) -> None:
        self.replace_calls.append((current.resource_version, dict(data)))
        if self.conflicts_remaining > 0:
            self.conflicts_remaining -= 1
            self.version += 1
            raise ConfigMapConflictError("simulated 409 conflict")
        self.version += 1
        self.data = dict(data)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_projector_happy_path_matches_component_one_allowlist() -> None:
    rows = [_packet_row(0), _packet_row(1), _packet_row(2, state="pending")]
    client = _FakeConfigMapClient()

    async def _fetch():
        return rows

    result = await project_outbox(fetch_rows=_fetch, client=client, now_fn=lambda: _NOW)
    assert result.complete is True
    assert result.cause is None
    assert result.packet_count == 3

    written = json.loads(client.data[OUTBOX_DATA_KEY])
    assert written["schema"] == OUTBOX_SCHEMA_VERSION
    assert written["complete"] is True
    assert written["cause"] is None
    assert written["content_hash"] == compute_packets_hash(written["packets"])
    assert len(written["packets"]) == 3
    for packet in written["packets"]:
        assert set(packet.keys()) == ALLOWED_PACKET_KEYS


@pytest.mark.unit
@pytest.mark.asyncio
async def test_projector_db_error_writes_complete_false_and_preserves_prior_packets() -> None:
    prior_rows = [_packet_row(0), _packet_row(1)]
    prior_client = _FakeConfigMapClient()

    async def _seed_fetch():
        return prior_rows

    seeded = await project_outbox(fetch_rows=_seed_fetch, client=prior_client, now_fn=lambda: _NOW)
    prior_packets = seeded.document["packets"]

    async def _failing_fetch():
        raise asyncpg.PostgresConnectionError("database unreachable")

    later = _NOW + timedelta(minutes=10)
    result = await project_outbox(
        fetch_rows=_failing_fetch, client=prior_client, now_fn=lambda: later
    )

    assert result.complete is False
    assert result.cause == "db_unavailable"
    assert result.packet_count == 2
    written = json.loads(prior_client.data[OUTBOX_DATA_KEY])
    assert written["complete"] is False
    assert written["cause"] == "db_unavailable"
    assert written["packets"] == prior_packets
    assert written["source_patrol_coverage"]["status"] == "unknown"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_projector_oversize_refuses_and_writes_complete_false_with_cause_oversize() -> None:
    prior_packet = _packet_row(0)
    prior_doc = build_outbox_document(
        packets=[
            {
                "schema_version": 1,
                "handoff_id": str(prior_packet["handoff_id"]),
                "incident_key": prior_packet["incident_key"],
                "source_butler": prior_packet["source_butler"],
                "exception_type": prior_packet["exception_type"],
                "call_site": prior_packet["call_site"],
                "fingerprints": prior_packet["fingerprints"],
                "source_types": prior_packet["source_types"],
                "severity_min": prior_packet["severity_min"],
                "occurrence_total": prior_packet["occurrence_total"],
                "patrols_seen": prior_packet["patrols_seen"],
                "first_seen": prior_packet["first_seen"].isoformat(),
                "last_seen": prior_packet["last_seen"].isoformat(),
                "state": prior_packet["state"],
                "generation": prior_packet["generation"],
                "regression_of": None,
                "dossier_case_id": None,
            }
        ],
        generated_at=_NOW - timedelta(minutes=10),
        complete=True,
    )
    prior_bytes = serialize_outbox_document(prior_doc)
    client = _FakeConfigMapClient(initial_data={OUTBOX_DATA_KEY: prior_bytes.decode("utf-8")})
    big_rows = [_packet_row(i) for i in range(6)]

    async def _fetch():
        return big_rows

    # Cap just above prior_bytes so the 6-packet payload triggers oversize while prior fits.
    result = await project_outbox(
        fetch_rows=_fetch,
        client=client,
        now_fn=lambda: _NOW,
        max_bytes=len(prior_bytes) + 128,
    )
    assert result.complete is False
    assert result.cause == "oversize"
    assert result.packet_count == 1
    written = json.loads(client.data[OUTBOX_DATA_KEY])
    assert written["complete"] is False
    assert written["cause"] == "oversize"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_projector_cas_conflict_retries_once_then_fails() -> None:
    rows = [_packet_row(0)]

    async def _fetch():
        return rows

    # 1 conflict -> retries once and succeeds.
    retry_ok = _FakeConfigMapClient(conflicts_before_success=1)
    res = await project_outbox(fetch_rows=_fetch, client=retry_ok, now_fn=lambda: _NOW)
    assert res.complete is True
    assert [rv for rv, _ in retry_ok.replace_calls] == ["1", "2"]

    # 2 conflicts -> exhausts retry budget and raises ConfigMapConflictError.
    retry_fail = _FakeConfigMapClient(conflicts_before_success=2)
    with pytest.raises(ConfigMapConflictError):
        await project_outbox(fetch_rows=_fetch, client=retry_fail, now_fn=lambda: _NOW)
    assert len(retry_fail.replace_calls) == 2


@pytest.mark.unit
@pytest.mark.parametrize("empty_rv", ["", "   "])
def test_in_cluster_client_refuses_empty_resource_version(
    monkeypatch: pytest.MonkeyPatch, empty_rv: str
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "198.51.100.64")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "6443")
    client = InClusterConfigMapClient(
        namespace="butlers-dev",
        name="butlers-qa-handoff-outbox",
    )
    state = ConfigMapState(
        name="butlers-qa-handoff-outbox",
        namespace="butlers-dev",
        resource_version=empty_rv,
        data={},
        metadata={"name": "butlers-qa-handoff-outbox", "namespace": "butlers-dev"},
    )
    with pytest.raises(RuntimeError, match="resourceVersion"):
        client._replace_sync(state, {OUTBOX_DATA_KEY: "{}"})


def _replay_init_db(postgres_container: Any, db_name: str, migration_user: str) -> None:
    engine = create_engine(
        migration_bootstrap_db_url(postgres_container, db_name), isolation_level="AUTOCOMMIT"
    )
    raw = engine.raw_connection()
    try:
        raw.autocommit = True
        with raw.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('butlers.connecting_user', %s, false)", (migration_user,)
            )
            cursor.execute(init_db_sql_for_dbapi())
    finally:
        raw.close()
        engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_projector_role_reads_view_only_and_cannot_read_base_table(
    db_pool: asyncpg.Pool,
    postgres_container: Any,
) -> None:
    finding = QaFinding(
        fingerprint=_fp("projector-view-fp"),
        source_type="log_scanner",
        source_butler="chronicler",
        severity=1,
        exception_type="ValueError",
        event_summary="Private summary that must never appear in v_qa_handoff_packets",
        call_site="roster/chronicler/tools/sync.py:sync_batch",
        occurrence_count=3,
        first_seen=_NOW - timedelta(minutes=10),
        last_seen=_NOW,
        timestamp=_NOW,
    )
    admitted = await admit_finding(db_pool, finding, patrols_seen=2)
    assert admitted.outcome == "offered" and admitted.handoff is not None

    # View ownership matches public.qa_handoffs (ordinary migration owner, never superuser).
    async with db_pool.acquire() as conn:
        owners = await conn.fetchrow(
            """
            SELECT
                (SELECT relowner FROM pg_class WHERE oid = 'public.qa_handoffs'::regclass)
                    AS base_owner,
                (SELECT relowner FROM pg_class WHERE oid = 'public.v_qa_handoff_packets'::regclass)
                    AS view_owner,
                current_database() AS db_name,
                current_user AS migration_user
            """
        )
        assert owners is not None
        assert owners["view_owner"] == owners["base_owner"]
        db_name = str(owners["db_name"])
        migration_user = str(owners["migration_user"])

        # Even the table owner cannot mutate through the OFFSET 0 non-updatable view.
        with pytest.raises(
            asyncpg.ObjectNotInPrerequisiteStateError, match="cannot delete from view"
        ):
            async with conn.transaction():
                await conn.execute("DELETE FROM public.v_qa_handoff_packets")

    rows = await fetch_handoff_packet_rows(db_pool, db_role="qa_handoff_projector")
    assert len(rows) == 1
    assert rows[0]["handoff_id"] == admitted.handoff["id"]

    # qa_handoff_projector must NOT read base/unrelated tables or mutate the view.
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "qa_handoff_projector"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.fetch("SELECT * FROM public.qa_handoffs")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.fetch("SELECT * FROM public.qa_findings")
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute("DELETE FROM public.v_qa_handoff_packets")
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute("UPDATE public.v_qa_handoff_packets SET state = 'dismissed'")
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute(
                        "INSERT INTO public.v_qa_handoff_packets (handoff_id) "
                        "VALUES (gen_random_uuid())"
                    )

        # Unrelated runtime role must NOT read or mutate public.v_qa_handoff_packets.
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "butler_general_rw"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.fetch("SELECT * FROM public.v_qa_handoff_packets")
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute("DELETE FROM public.v_qa_handoff_packets")

    # Replaying scripts/init-db.sql must keep public.v_qa_handoff_packets fenced from
    # runtime roles while keeping qa_handoff_projector working cleanly.
    _replay_init_db(postgres_container, db_name, migration_user)

    rows_after_replay = await fetch_handoff_packet_rows(db_pool, db_role="qa_handoff_projector")
    assert len(rows_after_replay) == 1
    assert rows_after_replay[0]["handoff_id"] == admitted.handoff["id"]

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute('SET LOCAL ROLE "butler_general_rw"')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.fetch("SELECT * FROM public.v_qa_handoff_packets")
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute("DELETE FROM public.v_qa_handoff_packets")


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker not available")
def test_core_397_multi_schema_downgrade_keeps_view_until_last_schema(
    postgres_container: Any,
) -> None:
    db_url = create_migration_db(postgres_container, migration_db_name())
    first = _build_alembic_config(db_url, chains=["core"], target_schema="general")
    second = _build_alembic_config(db_url, chains=["core"], target_schema="health")
    command.upgrade(first, "core_397")
    command.upgrade(second, "core_397")

    def _view_exists() -> bool:
        engine = create_engine(db_url)
        try:
            with engine.connect() as conn:
                return bool(
                    conn.execute(
                        text("SELECT to_regclass('public.v_qa_handoff_packets') IS NOT NULL")
                    ).scalar()
                )
        finally:
            engine.dispose()

    def _owners_match() -> bool:
        engine = create_engine(db_url)
        try:
            with engine.connect() as conn:
                return bool(
                    conn.execute(
                        text(
                            "SELECT (SELECT relowner FROM pg_class "
                            "WHERE oid = 'public.qa_handoffs'::regclass) = "
                            "(SELECT relowner FROM pg_class "
                            "WHERE oid = 'public.v_qa_handoff_packets'::regclass)"
                        )
                    ).scalar()
                )
        finally:
            engine.dispose()

    assert _view_exists() is True
    assert _owners_match() is True
    command.downgrade(first, "core_396")
    assert _view_exists() is True
    command.downgrade(second, "core_396")
    assert _view_exists() is False
