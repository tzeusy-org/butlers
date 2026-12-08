"""Read-only QA handoff outbox ConfigMap projector job (bu-ejow5p.10 Component [2]).

Reads structure-only rows from ``public.v_qa_handoff_packets`` (at most ``max_open`` active
open rows plus ``pending_head_limit`` pending rows), re-validates every packet against the
Component [1] allowlist schema, and writes a versioned JSON document to a single named
Kubernetes ConfigMap using ``resourceVersion`` compare-and-swap.

Failure semantics ("failure never impersonates health"):
- On any database read error, writes ``complete: false`` with a fixed ``cause`` token and
  preserves the prior ConfigMap's packets instead of clearing them to an empty list.
- On an oversized payload (> 900 KiB), refuses the oversized packet set and writes
  ``complete: false`` with ``cause: "oversize"``.
- On a 409 Conflict from Kubernetes CAS update, retries once with a fresh read, then exits
  non-zero.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

import asyncpg

from butlers.core.qa.handoff_packet import (
    HandoffPacketValidationError,
    project_handoff_packet,
    serialize_handoff_packet,
)

logger = logging.getLogger(__name__)

OUTBOX_SCHEMA_VERSION: Final[int] = 1
OUTBOX_DATA_KEY: Final[str] = "outbox.json"
MAX_OUTBOX_BYTES: Final[int] = 900 * 1024
DEFAULT_MAX_OPEN: Final[int] = 5
DEFAULT_PENDING_HEAD_LIMIT: Final[int] = 5
MAX_CAS_ATTEMPTS: Final[int] = 2

_SA_DIR: Final[Path] = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_ROLE_IDENT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_K8S_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]([-a-z0-9]{0,251}[a-z0-9])?$")

_OPEN_PACKETS_SQL: Final[str] = """
SELECT handoff_id, incident_key, source_butler, exception_type, call_site,
       fingerprints, source_types, severity_min, occurrence_total, patrols_seen,
       first_seen, last_seen, state, generation, regression_of, dossier_case_id
FROM public.v_qa_handoff_packets
WHERE state IN ('offered', 'merged_seen', 'deployed')
ORDER BY severity_min ASC, occurrence_total DESC, first_seen ASC, handoff_id ASC
LIMIT $1
"""

_PENDING_HEAD_SQL: Final[str] = """
SELECT handoff_id, incident_key, source_butler, exception_type, call_site,
       fingerprints, source_types, severity_min, occurrence_total, patrols_seen,
       first_seen, last_seen, state, generation, regression_of, dossier_case_id
FROM public.v_qa_handoff_packets
WHERE state = 'pending'
ORDER BY severity_min ASC, occurrence_total DESC, first_seen ASC, handoff_id ASC
LIMIT $1
"""


class ConfigMapConflictError(RuntimeError):
    """Raised when a Kubernetes ConfigMap CAS update returns HTTP 409 Conflict."""


@dataclass(frozen=True)
class ConfigMapState:
    """Current ConfigMap snapshot needed for resourceVersion compare-and-swap."""

    name: str
    namespace: str
    resource_version: str
    data: dict[str, str]
    metadata: dict[str, Any]


@dataclass(frozen=True)
class ProjectionResult:
    """Outcome of one projector run."""

    complete: bool
    cause: str | None
    packet_count: int
    payload_bytes: int
    document: dict[str, Any]


class ConfigMapClient(Protocol):
    """Minimal Kubernetes ConfigMap read/replace surface (verbs: get, update only)."""

    async def get_configmap(self) -> ConfigMapState: ...

    async def replace_configmap(self, current: ConfigMapState, data: dict[str, str]) -> None: ...


class InClusterConfigMapClient:
    """In-cluster ConfigMap CAS client using only the mounted ServiceAccount token and CA."""

    def __init__(
        self,
        *,
        name: str,
        namespace: str,
        sa_dir: Path = _SA_DIR,
        timeout_s: float = 15.0,
    ) -> None:
        if not _K8S_NAME_RE.fullmatch(name):
            raise ValueError("invalid ConfigMap name")
        if not _K8S_NAME_RE.fullmatch(namespace):
            raise ValueError("invalid Kubernetes namespace")
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "").strip()
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "").strip()
        if not host or not port.isdigit():
            raise RuntimeError("KUBERNETES_SERVICE_HOST/PORT are required for in-cluster client")
        host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self._name = name
        self._namespace = namespace
        self._url = (
            f"https://{host_part}:{port}/api/v1/namespaces/"
            f"{urllib.parse.quote(namespace, safe='')}/configmaps/"
            f"{urllib.parse.quote(name, safe='')}"
        )
        self._token_path = sa_dir / "token"
        self._ca_path = sa_dir / "ca.crt"
        self._timeout_s = timeout_s

    def _ssl_context(self) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(self._ca_path))

    def _headers(self, *, content_type: str | None = None) -> dict[str, str]:
        token = self._token_path.read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if content_type is not None:
            headers["Content-Type"] = content_type
        return headers

    def _get_sync(self) -> ConfigMapState:
        req = urllib.request.Request(self._url, headers=self._headers(), method="GET")
        with urllib.request.urlopen(req, timeout=self._timeout_s, context=self._ssl_context()) as r:
            body = json.loads(r.read().decode("utf-8"))
        metadata = dict(body.get("metadata") or {})
        raw_data = body.get("data") or {}
        return ConfigMapState(
            name=str(metadata.get("name") or self._name),
            namespace=str(metadata.get("namespace") or self._namespace),
            resource_version=str(metadata.get("resourceVersion") or ""),
            data={str(k): str(v) for k, v in raw_data.items()},
            metadata=metadata,
        )

    def _replace_sync(self, current: ConfigMapState, data: dict[str, str]) -> None:
        if not current.resource_version or not current.resource_version.strip():
            raise RuntimeError("ConfigMap resourceVersion is required for compare-and-swap update")
        metadata = dict(current.metadata)
        metadata["name"] = current.name
        metadata["namespace"] = current.namespace
        metadata["resourceVersion"] = current.resource_version
        payload = json.dumps(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": metadata,
                "data": data,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url,
            data=payload,
            headers=self._headers(content_type="application/json"),
            method="PUT",
        )
        try:
            with urllib.request.urlopen(
                req, timeout=self._timeout_s, context=self._ssl_context()
            ) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise ConfigMapConflictError("ConfigMap resourceVersion conflict") from exc
            raise RuntimeError(f"ConfigMap update failed with HTTP {exc.code}") from exc

    async def get_configmap(self) -> ConfigMapState:
        return await asyncio.to_thread(self._get_sync)

    async def replace_configmap(self, current: ConfigMapState, data: dict[str, str]) -> None:
        await asyncio.to_thread(self._replace_sync, current, data)


def compute_packets_hash(packets: Sequence[Mapping[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hex digest over the serialized packet list."""
    canonical = json.dumps(list(packets), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def extract_prior_packets(raw_outbox: str | None) -> list[dict[str, Any]]:
    """Return validated prior packets from an existing ConfigMap document, or ``[]``."""
    if not raw_outbox:
        return []
    try:
        parsed = json.loads(raw_outbox)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []
    raw_packets = parsed.get("packets")
    if not isinstance(raw_packets, list):
        return []
    preserved: list[dict[str, Any]] = []
    for item in raw_packets:
        if not isinstance(item, Mapping):
            continue
        try:
            preserved.append(serialize_handoff_packet(project_handoff_packet(item)))
        except HandoffPacketValidationError:
            continue
    return preserved


def build_outbox_document(
    *,
    packets: list[dict[str, Any]],
    generated_at: datetime,
    complete: bool,
    cause: str | None = None,
    coverage_status: str = "complete",
) -> dict[str, Any]:
    """Build the versioned schema=1 outbox JSON document."""
    observed_sources = sorted(
        {
            str(src)
            for packet in packets
            for src in (packet.get("source_types") or ())
            if isinstance(src, str)
        }
    )
    ts = generated_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return {
        "schema": OUTBOX_SCHEMA_VERSION,
        "generated_at": ts,
        "source_patrol_coverage": {
            "status": coverage_status if complete else "unknown",
            "observed_source_types": observed_sources,
        },
        "content_hash": compute_packets_hash(packets),
        "complete": complete,
        "cause": cause,
        "packets": packets,
    }


def serialize_outbox_document(document: Mapping[str, Any]) -> bytes:
    """Render an outbox document as compact canonical UTF-8 JSON bytes."""
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


async def fetch_handoff_packet_rows(
    pool: asyncpg.Pool,
    *,
    max_open: int = DEFAULT_MAX_OPEN,
    pending_head_limit: int = DEFAULT_PENDING_HEAD_LIMIT,
    db_role: str | None = "qa_handoff_projector",
) -> list[dict[str, Any]]:
    """Read open + pending-head rows exclusively from ``public.v_qa_handoff_packets``."""
    if db_role and not _ROLE_IDENT_RE.fullmatch(db_role):
        raise ValueError(f"Invalid projector DB role identifier: {db_role!r}")
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            if db_role:
                await conn.execute(f'SET LOCAL ROLE "{db_role}"')
            open_rows = await conn.fetch(_OPEN_PACKETS_SQL, max_open)
            pending_rows = await conn.fetch(_PENDING_HEAD_SQL, pending_head_limit)
    return [dict(row) for row in (*open_rows, *pending_rows)]


def validate_packet_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Project and validate every DB row through Component [1]'s allowlist schema."""
    return [serialize_handoff_packet(project_handoff_packet(row)) for row in rows]


async def project_outbox(
    *,
    fetch_rows: Callable[[], Awaitable[Sequence[Mapping[str, Any]]]],
    client: ConfigMapClient,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    max_bytes: int = MAX_OUTBOX_BYTES,
    max_cas_attempts: int = MAX_CAS_ATTEMPTS,
) -> ProjectionResult:
    """Run one deterministic ConfigMap projection with fail-closed error and oversize handling."""
    read_complete = True
    read_cause: str | None = None
    fresh_packets: list[dict[str, Any]] | None = None

    try:
        rows = await fetch_rows()
        fresh_packets = validate_packet_rows(rows)
    except HandoffPacketValidationError as exc:
        logger.warning("QA handoff projector refused invalid row: reason=%s", exc.reason)
        read_complete = False
        read_cause = "invalid_packet"
    except Exception as exc:
        logger.warning("QA handoff projector DB read failed: error=%s", type(exc).__name__)
        read_complete = False
        read_cause = "db_unavailable"

    for attempt in range(1, max_cas_attempts + 1):
        current = await client.get_configmap()
        prior_packets = extract_prior_packets(current.data.get(OUTBOX_DATA_KEY))
        generated_at = now_fn()

        if read_complete and fresh_packets is not None:
            doc = build_outbox_document(
                packets=fresh_packets,
                generated_at=generated_at,
                complete=True,
                cause=None,
            )
            encoded = serialize_outbox_document(doc)
            if len(encoded) > max_bytes:
                doc = build_outbox_document(
                    packets=prior_packets,
                    generated_at=generated_at,
                    complete=False,
                    cause="oversize",
                )
                encoded = serialize_outbox_document(doc)
                if len(encoded) > max_bytes:
                    doc = build_outbox_document(
                        packets=[],
                        generated_at=generated_at,
                        complete=False,
                        cause="oversize",
                    )
                    encoded = serialize_outbox_document(doc)
        else:
            doc = build_outbox_document(
                packets=prior_packets,
                generated_at=generated_at,
                complete=False,
                cause=read_cause or "db_unavailable",
            )
            encoded = serialize_outbox_document(doc)
            if len(encoded) > max_bytes:
                doc = build_outbox_document(
                    packets=[],
                    generated_at=generated_at,
                    complete=False,
                    cause="oversize",
                )
                encoded = serialize_outbox_document(doc)

        updated_data = dict(current.data)
        updated_data[OUTBOX_DATA_KEY] = encoded.decode("utf-8")
        try:
            await client.replace_configmap(current, updated_data)
            return ProjectionResult(
                complete=bool(doc["complete"]),
                cause=doc["cause"],
                packet_count=len(doc["packets"]),
                payload_bytes=len(encoded),
                document=doc,
            )
        except ConfigMapConflictError:
            if attempt >= max_cas_attempts:
                raise
            logger.info("QA handoff projector CAS conflict on attempt %d; retrying once", attempt)

    raise ConfigMapConflictError("ConfigMap CAS retries exhausted")


async def _run_cli(args: argparse.Namespace) -> int:
    namespace = args.namespace or (_SA_DIR / "namespace").read_text(encoding="utf-8").strip()
    client = InClusterConfigMapClient(name=args.configmap_name, namespace=namespace)

    async def _fetch() -> list[dict[str, Any]]:
        ssl_mode = os.environ.get("POSTGRES_SSLMODE", "prefer")
        pool = await asyncpg.create_pool(
            host=os.environ["POSTGRES_HOST"],
            port=int(os.environ.get("POSTGRES_PORT", "5432")),
            database=os.environ.get("POSTGRES_DB", "butlers"),
            user=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            ssl=ssl_mode if ssl_mode != "disable" else False,
            min_size=1,
            max_size=2,
        )
        try:
            return await fetch_handoff_packet_rows(
                pool,
                max_open=args.max_open,
                pending_head_limit=args.pending_head_limit,
                db_role=args.db_role or None,
            )
        finally:
            await pool.close()

    try:
        result = await project_outbox(fetch_rows=_fetch, client=client)
    except ConfigMapConflictError:
        logger.error("QA handoff projector failed after ConfigMap CAS conflict retry")
        return 1
    logger.info(
        "QA handoff projector complete=%s cause=%s packets=%d bytes=%d",
        result.complete,
        result.cause,
        result.packet_count,
        result.payload_bytes,
    )
    return 0 if result.complete else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Project QA handoff packets into a ConfigMap.")
    parser.add_argument(
        "--configmap-name",
        default=os.environ.get("QA_HANDOFF_OUTBOX_CONFIGMAP", ""),
        help="Target ConfigMap name (default: QA_HANDOFF_OUTBOX_CONFIGMAP env).",
    )
    parser.add_argument(
        "--namespace",
        default=os.environ.get("QA_HANDOFF_OUTBOX_NAMESPACE", ""),
        help="Target Kubernetes namespace (default: QA_HANDOFF_OUTBOX_NAMESPACE or SA namespace).",
    )
    parser.add_argument(
        "--max-open",
        type=int,
        default=int(os.environ.get("QA_HANDOFF_MAX_OPEN", str(DEFAULT_MAX_OPEN))),
    )
    parser.add_argument(
        "--pending-head-limit",
        type=int,
        default=int(
            os.environ.get("QA_HANDOFF_PENDING_HEAD_LIMIT", str(DEFAULT_PENDING_HEAD_LIMIT))
        ),
    )
    parser.add_argument(
        "--db-role",
        default=os.environ.get("QA_HANDOFF_PROJECTOR_DB_ROLE", "qa_handoff_projector"),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = _parser().parse_args(argv)
    if not args.configmap_name:
        print("qa_handoff_projector: --configmap-name is required", file=sys.stderr)
        return 2
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
