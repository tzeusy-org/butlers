"""Runtime database roles, derived from the roster.

Every butler connects as ``butler_<schema>_rw`` (``Database._validate_runtime_role``
refuses any other pairing), and ``<schema>`` comes from the butler's
``roster/<butler>/butler.toml`` (``[butler.db] schema``, else the butler name: the
one-database default ``butlers.config`` applies; every roster butler uses the shared
``butlers`` database). This module is the one place that turns the roster into
role names, so a migration that grants to "every butler" cannot silently omit a
butler added after it was written (the fleet lists written before the concierge
existed all omit ``butler_concierge_rw``).

New Alembic revisions grant through :func:`butler_roles` or :func:`runtime_roles`
instead of spelling the fleet out. ``tests/config/test_db_authority_roles.py`` keeps
the remaining hand-written fleet copies (the four ``scripts/init-db.sql`` arrays and
``butlers.bootstrap_prerequisite._BUTLERS``) equal to this derivation, and
``tests/config/test_literal_role_list_ratchet.py`` forbids new literal fleet lists.

The roster is read, never guessed: a missing roster or an unreadable manifest raises,
so a revision cannot grant to a silently empty or partial fleet.
"""

from __future__ import annotations

import re
import tomllib
from functools import cache
from pathlib import Path

ROSTER_DIR = Path(__file__).resolve().parents[3] / "roster"
CONNECTOR_ROLE = "connector_writer"

_SCHEMA = re.compile(r"^[a-z][a-z0-9_]*$")


class RosterRoleError(RuntimeError):
    """The roster cannot produce a trustworthy role list."""


def butler_role(schema: str) -> str:
    """Return the runtime role for one butler schema."""
    if not _SCHEMA.fullmatch(schema):
        raise RosterRoleError(f"invalid butler schema name: {schema!r}")
    return f"butler_{schema}_rw"


def _manifest_schema(manifest: Path) -> str:
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RosterRoleError(f"unreadable butler manifest: {manifest}") from exc
    if manifest.name == "plugin.toml":
        plugin = data.get("plugin")
        if not isinstance(plugin, dict) or not isinstance(plugin.get("name"), str):
            raise RosterRoleError(f"plugin manifest has no [plugin] name: {manifest}")
        schema = plugin.get("schema", plugin["name"])
        if not isinstance(schema, str):
            raise RosterRoleError(f"plugin manifest schema is not a string: {manifest}")
        butler_role(schema)
        return schema
    butler = data.get("butler")
    if not isinstance(butler, dict) or not isinstance(butler.get("name"), str):
        raise RosterRoleError(f"butler manifest has no [butler] name: {manifest}")
    db = butler.get("db", {})
    if not isinstance(db, dict):
        raise RosterRoleError(f"butler manifest [butler.db] is not a table: {manifest}")
    if "schema" not in db and db.get("name", "butlers") != "butlers":
        raise RosterRoleError(f"butler outside the shared database names no schema: {manifest}")
    schema = db.get("schema", butler["name"])
    if not isinstance(schema, str):
        raise RosterRoleError(f"butler manifest schema is not a string: {manifest}")
    butler_role(schema)
    return schema


def _manifest_declares_plugins(manifest: Path) -> bool:
    if manifest.name != "butler.toml":
        return False
    data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    butler = data.get("butler")
    return isinstance(butler, dict) and bool(butler.get("plugins"))


def butler_schemas(roster_dir: Path = ROSTER_DIR) -> tuple[str, ...]:
    """Return every roster butler and domain plugin schema, sorted.

    Reads both ``butler.toml`` and ``plugin.toml`` manifests. When a unified
    Super-Butler ``butler.toml`` declares ``plugins`` and reuses a domain
    plugin's schema as its primary schema, the shared schema is deduplicated;
    duplicate schemas across two ``butler.toml`` or two ``plugin.toml``
    manifests still fail loudly.

    Cached per resolved roster path for the life of the process; a roster edited
    mid-process is not re-read.
    """
    return _butler_schemas(roster_dir.resolve())


@cache
def _butler_schemas(roster_dir: Path) -> tuple[str, ...]:
    if not roster_dir.is_dir():
        raise RosterRoleError(f"roster directory not found: {roster_dir}")
    butler_manifests = sorted(roster_dir.glob("*/butler.toml"))
    plugin_manifests = sorted(roster_dir.glob("*/plugin.toml"))
    if not butler_manifests and not plugin_manifests:
        raise RosterRoleError(f"roster has no butler manifests: {roster_dir}")

    butler_schema_list = [_manifest_schema(path) for path in butler_manifests]
    if len(set(butler_schema_list)) != len(butler_schema_list):
        raise RosterRoleError(f"roster declares a schema twice: {sorted(butler_schema_list)}")

    plugin_schema_list = [_manifest_schema(path) for path in plugin_manifests]
    if len(set(plugin_schema_list)) != len(plugin_schema_list):
        raise RosterRoleError(f"roster declares a schema twice: {sorted(plugin_schema_list)}")

    plugin_schema_set = set(plugin_schema_list)
    for manifest, schema in zip(butler_manifests, butler_schema_list, strict=True):
        if schema in plugin_schema_set and not _manifest_declares_plugins(manifest):
            raise RosterRoleError(
                f"roster declares a schema twice: {sorted(butler_schema_list + plugin_schema_list)}"
            )

    return tuple(sorted(set(butler_schema_list) | plugin_schema_set))


def butler_roles(roster_dir: Path = ROSTER_DIR) -> tuple[str, ...]:
    """Return every butler's runtime role (``butler_<schema>_rw``), sorted by schema."""
    return tuple(butler_role(schema) for schema in butler_schemas(roster_dir))


def module_roles(module: str, roster_dir: Path = ROSTER_DIR) -> tuple[str, ...]:
    """Return the runtime role of every roster butler or plugin enabling ``[modules.<module>]``.

    For a grant only the butlers/plugins hosting a module need (a cross-schema read behind a
    module's tools), so the grant is the roster's own answer instead of a hand list or every
    butler. Fails closed: a missing or empty roster, an unreadable manifest, or a module that
    no manifest enables raises :class:`RosterRoleError` rather than returning an empty list.
    """
    butler_schemas(roster_dir)  # a missing or empty roster raises here, before any manifest scan
    roles = _module_roles(module, roster_dir.resolve())
    if not roles:
        raise RosterRoleError(f"no roster butler enables [modules.{module}]")
    return roles


@cache
def _module_roles(module: str, roster_dir: Path) -> tuple[str, ...]:
    roles: set[str] = set()
    manifests = sorted(roster_dir.glob("*/butler.toml")) + sorted(roster_dir.glob("*/plugin.toml"))
    for manifest in manifests:
        schema = _manifest_schema(manifest)  # an unreadable manifest raises
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        modules = data.get("modules", {})
        if isinstance(modules, dict) and isinstance(modules.get(module), dict):
            roles.add(butler_role(schema))
    return tuple(sorted(roles))


def runtime_roles(roster_dir: Path = ROSTER_DIR) -> tuple[str, ...]:
    """Return every runtime login role: each butler role, then the connector writer."""
    return (*butler_roles(roster_dir), CONNECTOR_ROLE)
