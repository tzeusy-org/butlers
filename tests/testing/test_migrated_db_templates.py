"""Migrated test databases are clones of one per-process template (bu-ly3lv5.8)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from textwrap import dedent
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, text

from butlers.testing import migration


class _Server:
    def __init__(self, url: str = "postgresql://admin:pw@localhost:5432/test") -> None:
        self.url = url

    def get_connection_url(self) -> str:
        return self.url


def _key(server: _Server | None = None, **request: object) -> str:
    request = {"chains": ["core"], "schemas": {}, "revisions": {}, **request}
    return migration.template_key(server or _Server(), **request)  # type: ignore[arg-type]


@pytest.mark.unit
def test_template_key_names_one_migrated_state_on_one_server() -> None:
    assert _key(schemas={"a": "x", "b": "y"}) == _key(schemas={"b": "y", "a": "x"})
    assert _key(chains=["core", "memory"]) != _key(chains=["memory", "core"])
    assert _key(revisions={"core": "core_170"}) != _key()
    assert _key(schemas={"memory": "memory"}) != _key()
    assert _key(_Server("postgresql://admin:pw@localhost:5433/test")) != _key()
    followups = (("core", "private"), ("memory", "private"))
    assert _key(followup_migrations=followups) != _key()
    assert _key(followup_migrations=followups) != _key(followup_migrations=followups[::-1])
    assert _key(followup_migrations=followups) != _key(
        followup_migrations=(("core", "other"), ("memory", "other"))
    )


@pytest.mark.unit
@pytest.mark.parametrize(("setting", "templated"), [(None, True), ("1", True), ("0", False)])
def test_templates_are_the_default_and_can_be_switched_off(
    monkeypatch: pytest.MonkeyPatch, setting: str | None, templated: bool
) -> None:
    calls: list[str] = []
    template = migration._Template(name="tmpl", db_url="postgresql://u:p@h:1/tmpl")
    monkeypatch.setattr(
        migration, "_migrated_template", lambda *a, **k: calls.append("template") or template
    )
    monkeypatch.setattr(
        migration, "_clone_template", lambda c, t, name: calls.append(f"clone:{name}") or "clone"
    )
    monkeypatch.setattr(
        migration, "create_migration_db", lambda c, name: calls.append(f"fresh:{name}") or "fresh"
    )
    monkeypatch.setattr(migration, "_migrate", lambda url, **k: calls.append(f"migrate:{url}"))
    if setting is None:
        monkeypatch.delenv(migration._TEMPLATES_ENV, raising=False)
    else:
        monkeypatch.setenv(migration._TEMPLATES_ENV, setting)

    result = migration.create_migrated_test_db(_Server(), "db1", chains=["core"])

    if templated:
        assert (result, calls) == ("clone", ["template", "clone:db1"])
    else:
        assert (result, calls) == ("fresh", ["fresh:db1", "migrate:fresh"])


def _scalar(url: str, sql: str) -> object:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return conn.execute(text(sql)).scalar()
    finally:
        engine.dispose()


@pytest.mark.integration
def test_pytest_workers_release_migrated_databases_on_pass_and_failure(
    postgres_container, tmp_path: Path
) -> None:
    admin_url = postgres_container.get_connection_url()
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    sentinel = f"tmpl_unowned_{migration.migration_db_name()}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{sentinel}" WITH IS_TEMPLATE true'))
    try:
        with admin.connect() as conn:
            inventory = text("SELECT datname FROM pg_database")
            before = set(conn.execute(inventory).scalars())
            tests = tmp_path / "test_fixture_teardown.py"
            tests.write_text(
                dedent(
                    """
                    import fcntl
                    import os
                    from pathlib import Path
                    from urllib.parse import urlparse

                    import pytest

                    from butlers.testing import migration

                    class ReusedPostgres:
                        def get_connection_url(self):
                            return os.environ["TEARDOWN_TEST_POSTGRES_URL"]

                        def get_container_host_ip(self):
                            return urlparse(self.get_connection_url()).hostname

                        def get_exposed_port(self, port):
                            return urlparse(self.get_connection_url()).port

                    @pytest.fixture(scope="session")
                    def postgres_container():
                        return ReusedPostgres()

                    @pytest.fixture
                    def migrated_db(postgres_container, monkeypatch, request):
                        monkeypatch.setenv("BUTLERS_TEST_DB_TEMPLATES", request.param)
                        # Workers reuse one server. Serialize bootstrap, which
                        # provisions server-wide roles before migrating the DB.
                        with Path(__file__).with_suffix(".lock").open("w") as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX)
                            return migration.create_migrated_test_db(
                                postgres_container,
                                migration.migration_db_name(),
                                chains=["core"],
                                revisions={"core": "core_002"},
                            )

                    @pytest.mark.parametrize("migrated_db", ["1"], indirect=True)
                    def test_pass(migrated_db):
                        assert migrated_db

                    @pytest.mark.parametrize("migrated_db", ["0"], indirect=True)
                    def test_failure(migrated_db):
                        assert migrated_db
                        pytest.fail("intentional failure after creating the database")
                    """
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "conftest",
                    "-o",
                    "addopts=",
                    "--confcutdir",
                    str(tmp_path),
                    "-n",
                    "auto",
                    "-q",
                    str(tests),
                ],
                cwd=Path(__file__).resolve().parents[2],
                env={
                    **os.environ,
                    "TEARDOWN_TEST_POSTGRES_URL": admin_url,
                    "PYTEST_XDIST_AUTO_WORKERS": "2",
                },
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if (
                result.returncode != 1
                or "intentional failure after creating the database" not in result.stdout
                or "1 failed, 1 passed" not in result.stdout
            ):
                pytest.fail("expected one pass and one deliberate failure after database setup")
            assert set(conn.execute(inventory).scalars()) == before
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'ALTER DATABASE "{sentinel}" WITH IS_TEMPLATE false'))
            conn.execute(text(f'DROP DATABASE "{sentinel}"'))
        admin.dispose()


@pytest.mark.integration
def test_clones_are_independent_migrated_databases_with_the_template_privileges(
    postgres_container, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(migration._TEMPLATES_ENV, raising=False)
    metadata_events = []
    original_event = migration._storage_database

    def record_event(event, container, name, kind):
        metadata_events.append((event, container, name, kind))
        original_event(event, container, name, kind)

    monkeypatch.setattr(migration, "_storage_database", record_event)
    migrations: list[str] = []
    real_migrate = migration._migrate
    monkeypatch.setattr(
        migration, "_migrate", lambda url, **k: migrations.append(url) or real_migrate(url, **k)
    )
    key = migration.template_key(postgres_container, chains=["core"], schemas={}, revisions={})
    cached_template = migration._TEMPLATES.get(key)
    first = migration.create_migrated_test_db(
        postgres_container, migration.migration_db_name(), chains=["core"]
    )
    first_name = urlparse(first).path.lstrip("/")
    assert ("created", postgres_container, first_name, "C") in metadata_events
    assert ("ready", postgres_container, first_name, "C") in metadata_events
    selected_template = migration._TEMPLATES[key]
    if cached_template is not None:
        assert cached_template is selected_template
        assert not any(kind == "T" for _, _, _, kind in metadata_events)
    else:
        assert ("ready", postgres_container, selected_template.name, "T") in metadata_events
    from butlers.testing import storage

    admin = create_engine(postgres_container.get_connection_url())
    try:
        with admin.connect() as connection:
            metadata = storage._metadata(connection.execute(text(storage._METADATA_SQL)).all())
            assert type(metadata[first_name]) is int and metadata[first_name] > 0
            ready_templates = {
                name for event, _, name, kind in metadata_events if event == "ready" and kind == "T"
            }
            assert selected_template.name in metadata and ready_templates <= set(metadata)
            assert (
                type(metadata[selected_template.name]) is int
                and metadata[selected_template.name] > 0
            )
            assert (
                connection.execute(
                    text(
                        "SELECT datistemplate AND NOT datallowconn FROM pg_database WHERE datname = :name"
                    ),
                    {"name": selected_template.name},
                ).scalar_one()
                is True
            )
    finally:
        admin.dispose()

    second = migration.create_migrated_test_db(
        postgres_container, migration.migration_db_name(), chains=["core"]
    )
    fresh_name = migration.migration_db_name()
    monkeypatch.setenv(migration._TEMPLATES_ENV, "0")
    fresh = migration.create_migrated_test_db(postgres_container, fresh_name, chains=["core"])

    # At most one template build per key and process, then the scratch control.
    assert len(migrations) <= 2 and migrations[-1] == fresh

    version = "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM alembic_version"
    assert _scalar(first, version) == _scalar(second, version) == _scalar(fresh, version)

    engine = create_engine(first, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text("CREATE TABLE clone_isolation_probe (id int)"))
    finally:
        engine.dispose()
    probe = "SELECT to_regclass('public.clone_isolation_probe') IS NOT NULL"
    assert _scalar(first, probe) is True
    assert _scalar(second, probe) is False

    admin = create_engine(postgres_container.get_connection_url(), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            # Database privileges that init-db.sql grants are not copied by
            # CREATE DATABASE; the clone must carry them like a scratch database.
            def shape(url: str) -> set[tuple[str, str, bool]]:
                name = urlparse(url).path.lstrip("/")
                login = urlparse(url).username
                acl = migration._database_acl(conn, name)
                return {("<login>" if g == login else g, p, o) for g, p, o in acl}

            assert shape(first) == shape(fresh)
            settings = [
                migration._database_role_settings(conn, urlparse(url).path.lstrip("/"))
                for url in (first, second, fresh)
            ]
            assert settings[0] == settings[1] == settings[2]
            template = conn.execute(
                text(
                    "SELECT datallowconn FROM pg_database "
                    "WHERE datistemplate AND datname LIKE 'tmpl\\_%'"
                )
            ).all()
            assert template and not any(allowed for (allowed,) in template)
    finally:
        admin.dispose()


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="session")
async def test_chronicler_preparation_is_reused_by_independent_real_clones(
    db, fresh_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    from butlers import migrations
    from butlers.chronicler.editorial import record_coverage_witness
    from tests.chronicler import _private_memory_setup as setup

    monkeypatch.delenv(migration._TEMPLATES_ENV, raising=False)
    # A cold per-process cache: any earlier test that prepared ("chronicler",) would otherwise
    # warm the template and leave nothing for this test to observe being prepared once.
    monkeypatch.setattr(migration, "_TEMPLATES", {})
    monkeypatch.setattr(migration, "_TEMPLATE_LOCKS", {})
    prepared_steps: list[tuple[str, str | None]] = []
    real_migrate = migrations.run_migrations

    async def track_preparation(url, *, chain, schema, **kwargs):
        prepared_steps.append((chain, schema))
        return await real_migrate(url, chain=chain, schema=schema, **kwargs)

    monkeypatch.setattr(migrations, "run_migrations", track_preparation)
    monkeypatch.setattr(setup, "run_migrations", track_preparation)
    first = await setup.open_prepared_chronicler_pool(db, fresh_db, "chronicler")
    probe_day = date(2026, 5, 1)
    witness = (
        "SELECT origin FROM chronicler.covered_local_days WHERE local_date = $1 AND timezone = $2"
    )
    await record_coverage_witness(first, probe_day, "UTC")
    assert await first.fetchval(witness, probe_day, "UTC") == "day_close_success"
    second = await setup.open_prepared_chronicler_pool(db, fresh_db, "chronicler")

    assert await first.fetchval("SELECT current_database()") != await second.fetchval(
        "SELECT current_database()"
    )
    assert await second.fetchval(witness, probe_day, "UTC") is None
    second_probe_day = date(2026, 5, 2)
    await record_coverage_witness(second, second_probe_day, "UTC")
    assert await second.fetchval(witness, second_probe_day, "UTC") == "day_close_success"
    assert await first.fetchval(witness, second_probe_day, "UTC") is None
    for pool in (first, second):
        assert await pool.fetchval(
            "SELECT to_regclass('chronicler.covered_local_days') IS NOT NULL"
        )
        assert await pool.fetchval("SELECT to_regclass('chronicler_mem.facts') IS NOT NULL")

    expected = [
        ("core", "chronicler_mem"),
        ("memory", "chronicler_mem"),
        ("chronicler", "chronicler"),
    ]
    assert prepared_steps == expected

    monkeypatch.setenv(migration._TEMPLATES_ENV, "0")
    fresh = await setup.open_prepared_chronicler_pool(db, fresh_db, "chronicler")
    assert await fresh.fetchval("SELECT to_regclass('chronicler.covered_local_days') IS NOT NULL")
    assert await fresh.fetchval("SELECT to_regclass('chronicler_mem.facts') IS NOT NULL")
    assert await fresh.fetchval(witness, probe_day, "UTC") is None
    assert await fresh.fetchval(witness, second_probe_day, "UTC") is None
    assert prepared_steps == expected * 2


@pytest.mark.integration
def test_per_database_role_settings_are_replayed_onto_a_clone(postgres_container) -> None:
    """core_001's ``ALTER ROLE ... IN DATABASE ... SET search_path`` survives cloning."""
    source = migration.migration_db_name()
    clone = migration.migration_db_name()
    login = f"settings_{source}"
    admin = create_engine(postgres_container.get_connection_url(), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE ROLE "{login}" LOGIN'))
            conn.execute(text(f'CREATE DATABASE "{source}"'))
            conn.execute(
                text(
                    f'ALTER ROLE "{login}" IN DATABASE "{source}" SET search_path = memory, public'
                )
            )
            conn.execute(text(f"ALTER DATABASE \"{source}\" SET application_name = 'it''s'"))
            conn.execute(text(f'CREATE DATABASE "{clone}" TEMPLATE "{source}"'))
            assert migration._database_role_settings(conn, clone) == set()

            migration._replay_role_settings(conn, template=source, clone=clone)

            assert migration._database_role_settings(conn, clone) == {
                (login, "search_path=memory, public"),
                ("", "application_name=it's"),
            }
            conn.execute(text(f'DROP DATABASE "{clone}"'))
            conn.execute(text(f'DROP DATABASE "{source}"'))
            conn.execute(text(f'DROP ROLE "{login}"'))
    finally:
        admin.dispose()


@pytest.mark.unit
@pytest.mark.parametrize("stage", ["database_create", "migration", "finalize", "success"])
@pytest.mark.parametrize("disk_full", [False, True])
def test_template_storage_observes_complete_lifecycle(monkeypatch, stage, disk_full):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from butlers.testing import storage

    container = SimpleNamespace(
        get_connection_url=lambda: "postgresql://synthetic@localhost/synthetic",
        get_wrapped_container=lambda: SimpleNamespace(id="a" * 64),
    )
    monkeypatch.setattr(storage, "identity", lambda: {"worker": "gw0"})
    observer = storage.StorageObserver(container)
    monkeypatch.setattr(storage, "_ACTIVE", observer)
    monkeypatch.setattr(migration, "_TEMPLATES", {})
    monkeypatch.setattr(migration, "_TEMPLATE_LOCKS", {})
    calls = []
    failure = RuntimeError("fixed synthetic template failure")
    failure.orig = SimpleNamespace(pgcode="53100" if disk_full else "XX000")

    def operation(name):
        calls.append(name)
        if stage == name:
            raise failure

    def create(*args):
        operation("database_create")
        return "postgresql://synthetic@localhost/template"

    class Engine:
        @contextmanager
        def connect(self):
            yield self

        def execute(self, *args):
            operation("finalize")

        def dispose(self):
            calls.append("dispose")

    followups = (("core", "private"), ("memory", "private"))

    def migrate(url, *, followup_migrations, **kwargs):
        assert followup_migrations == followups
        assert migration._TEMPLATES == {}
        operation("migration")

    monkeypatch.setattr(migration, "create_migration_db", create)
    monkeypatch.setattr(migration, "_migrate", migrate)
    monkeypatch.setattr(migration, "create_engine", lambda *a, **k: Engine())
    request = dict(chains=["core"], schemas={}, revisions={}, followup_migrations=followups)
    if stage == "success":
        first = migration._migrated_template(container, **request)
        cold_snapshot = observer.database_snapshot()
        assert cold_snapshot[2][first.name][:2] == ("T", "ready")
        assert migration._migrated_template(container, **request) is first
        assert observer.database_snapshot() == cold_snapshot
        assert calls == ["database_create", "migration", "finalize", "finalize", "dispose"]
        assert observer.events == dict(
            template_created=1, clone_created=0, create_failed=0, storage_error=0
        )
        assert not observer.wake_event.is_set()
    else:
        with pytest.raises(RuntimeError) as raised:
            migration._migrated_template(container, **request)
        assert raised.value is failure
        assert observer.events == dict(
            template_created=0, clone_created=0, create_failed=1, storage_error=int(disk_full)
        )
        assert observer.wake_event.is_set()
        assert migration._TEMPLATES == {}
        assert calls.count("dispose") == int(stage == "finalize")
    states = list(observer.database_snapshot()[2].values())
    assert len(states) == 1 and states[0][0] == "T"
    assert states[0][1] == ("ready" if stage == "success" else "intent")
    assert all(not lock.locked() for lock in migration._TEMPLATE_LOCKS.values())
    assert observer.thread.ident is None


@pytest.mark.unit
def test_a_failing_real_followup_migration_leaves_no_ready_template(monkeypatch):
    """A follow-up that raises inside the real ``_migrate`` is a failed build, never a template."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from butlers import migrations
    from butlers.testing import storage

    container = SimpleNamespace(
        get_connection_url=lambda: "postgresql://synthetic@localhost/synthetic",
        get_wrapped_container=lambda: SimpleNamespace(id="a" * 64),
    )
    monkeypatch.setattr(storage, "identity", lambda: {"worker": "gw0"})
    observer = storage.StorageObserver(container)
    monkeypatch.setattr(storage, "_ACTIVE", observer)
    monkeypatch.setattr(migration, "_TEMPLATES", {})
    monkeypatch.setattr(migration, "_TEMPLATE_LOCKS", {})
    monkeypatch.setattr(
        migration, "create_migration_db", lambda *a: "postgresql://synthetic@localhost/template"
    )

    class Engine:
        @contextmanager
        def connect(self):
            yield self

        def execute(self, *args):
            raise AssertionError("a failed build must never be finalized as a template")

        def dispose(self):
            pass

    monkeypatch.setattr(migration, "create_engine", lambda *a, **k: Engine())
    failure = RuntimeError("fixed synthetic follow-up failure")
    ran: list[tuple[str, str | None]] = []

    async def run_migrations(url, *, chain, schema=None, **kwargs):
        ran.append((chain, schema))
        if chain == "memory":
            raise failure

    monkeypatch.setattr(migrations, "run_migrations", run_migrations)

    with pytest.raises(RuntimeError) as raised:
        migration._migrated_template(
            container,
            chains=[],
            schemas={},
            revisions={},
            followup_migrations=(("core", "private"), ("memory", "private")),
        )

    assert raised.value is failure
    assert ran == [("core", "private"), ("memory", "private")]
    assert migration._TEMPLATES == {}
    assert observer.events == dict(
        template_created=0, clone_created=0, create_failed=1, storage_error=0
    )
    states = list(observer.database_snapshot()[2].values())
    assert len(states) == 1 and states[0][1] == "intent"
    assert all(not lock.locked() for lock in migration._TEMPLATE_LOCKS.values())
