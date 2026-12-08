"""Non-Docker loopback-only ephemeral Postgres adapter for pytest (bu-ejow5p.24).

Allows DB-backed tests and the QA dispatcher's red/green verifier to run against
an explicitly configured ephemeral, data-free Postgres sidecar (e.g. a loopback
``pgvector/pgvector:pg17`` container in Kubernetes) when Docker is unavailable.

Safety invariant: ONLY loopback hosts (``127.0.0.1``, ``localhost``, ``::1``)
are accepted, and libpq host-override query parameters (``host``, ``hostaddr``,
``service``, ``passfile``) are rejected, so a production or remote database can
never be targeted by test provisioning or teardown.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qsl, quote, unquote, urlsplit

logger = logging.getLogger(__name__)

#: Env vars checked in order for an opt-in loopback-only ephemeral Postgres DSN.
#: ``BUTLERS_EPHEMERAL_PG_DSN`` is the operator/CLI entry point;
#: ``QA_EPHEMERAL_PG_DSN`` is injected by the sanitized QA verifier and
#: isolated investigator pods (which strip all ``BUTLERS_*`` variables).
EPHEMERAL_PG_DSN_ENV_VARS: Final[tuple[str, ...]] = (
    "BUTLERS_EPHEMERAL_PG_DSN",
    "QA_EPHEMERAL_PG_DSN",
)

_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_POSTGRES_PORT: Final[int] = 5432


@dataclass(frozen=True, repr=False)
class EphemeralPostgresServer:
    """Drop-in ``PostgresContainer`` adapter backed by a loopback ephemeral Postgres."""

    host: str
    port: int
    username: str
    password: str
    dbname: str = "postgres"

    def __repr__(self) -> str:
        return (
            f"EphemeralPostgresServer(host={self.host!r}, port={self.port!r}, "
            f"username={self.username!r}, dbname={self.dbname!r})"
        )

    @classmethod
    def from_dsn(cls, raw: str) -> EphemeralPostgresServer:
        return parse_ephemeral_pg_dsn(raw)

    def get_container_host_ip(self) -> str:
        return self.host

    def get_exposed_port(self, port: int | str) -> str:
        if int(port) != _POSTGRES_PORT:
            raise ValueError(
                f"EphemeralPostgresServer only exposes Postgres port {_POSTGRES_PORT}, got {port!r}"
            )
        return str(self.port)

    def get_connection_url(
        self,
        host: str | None = None,
        driver: str | None = None,
    ) -> str:
        target_host = self.host if host is None else host
        formatted_host = f"[{target_host}]" if ":" in target_host else target_host
        dialect = f"postgresql+{driver}" if driver else "postgresql"
        user = quote(self.username, safe="")
        password = quote(self.password, safe="")
        dbname = quote(self.dbname, safe="")
        return f"{dialect}://{user}:{password}@{formatted_host}:{self.port}/{dbname}"


def parse_ephemeral_pg_dsn(raw: str) -> EphemeralPostgresServer:
    """Parse and strictly validate a loopback-only PostgreSQL DSN.

    Raises ``ValueError`` with a credential-free message for control characters,
    URI fragments (``#``, which libpq parses differently from RFC 3986
    ``urlsplit``), non-loopback hosts, unsupported schemes, invalid ports,
    missing usernames, or any query parameter other than ``sslmode=disable``.
    """
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Ephemeral Postgres DSN must not contain control characters")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Ephemeral Postgres DSN must be non-empty printable text")
    if "#" in cleaned:
        raise ValueError("Ephemeral Postgres DSN must not contain a URI fragment")

    parsed = urlsplit(cleaned)
    if parsed.fragment:
        raise ValueError("Ephemeral Postgres DSN must not contain a URI fragment")
    if parsed.scheme.lower() not in {"postgresql", "postgres"}:
        raise ValueError("Ephemeral Postgres DSN must use postgresql:// or postgres://")

    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        raise ValueError(
            "Ephemeral Postgres DSN must target a loopback host (127.0.0.1, localhost, or ::1)"
        )

    try:
        port = parsed.port if parsed.port is not None else _POSTGRES_PORT
    except ValueError as exc:
        raise ValueError("Ephemeral Postgres DSN has an invalid port") from exc
    if not (1 <= port <= 65535):
        raise ValueError("Ephemeral Postgres DSN port must be between 1 and 65535")

    if not parsed.username:
        raise ValueError("Ephemeral Postgres DSN must include a username")

    if "?" in cleaned or parsed.query:
        params = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=False)
        if not params:
            raise ValueError("Ephemeral Postgres DSN has an empty or malformed query string")
        for key, value in params:
            if key.lower() != "sslmode" or value.lower() != "disable":
                raise ValueError(
                    f"Ephemeral Postgres DSN forbids query parameter {key!r} "
                    "(only sslmode=disable is permitted)"
                )

    raw_db = parsed.path.lstrip("/")
    if "/" in raw_db:
        raise ValueError("Ephemeral Postgres DSN database path must be a single segment")
    dbname = unquote(raw_db) or "postgres"
    return EphemeralPostgresServer(
        host=hostname,
        port=port,
        username=unquote(parsed.username),
        password=unquote(parsed.password) if parsed.password is not None else "",
        dbname=dbname,
    )


def ephemeral_pg_dsn_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the validated ephemeral Postgres DSN from *environ*, or ``None`` if unset."""
    source = os.environ if environ is None else environ
    for name in EPHEMERAL_PG_DSN_ENV_VARS:
        raw = source.get(name, "").strip()
        if raw:
            parse_ephemeral_pg_dsn(raw)
            return raw
    return None


def drop_ephemeral_database(server: EphemeralPostgresServer, db_name: str) -> None:
    """Best-effort drop of a single scratch database on a reused ephemeral server."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    safe_name = db_name.replace('"', '""')
    engine = create_engine(server.get_connection_url(), isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid()"
                ),
                {"name": db_name},
            )
            conn.execute(text(f'DROP DATABASE IF EXISTS "{safe_name}"'))
    except SQLAlchemyError as exc:
        logger.debug("Best-effort ephemeral test database drop failed for %s: %s", db_name, exc)
    finally:
        engine.dispose()
