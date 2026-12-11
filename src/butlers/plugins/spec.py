"""Declarative DomainPlugin specification and discovery (`plugin.toml`).

A domain plugin encapsulates one life/operational domain (e.g. ``finance``,
``health``, ``travel``, ``relationship``, ``chronicler``, ``home``,
``education``, ``lifestyle``, ``general``) so it loads directly into a single
Super-Butler process without needing a standalone daemon, port, or Postgres
role.

Adding a new domain plugin requires only creating a directory under
``roster/<name>/`` with a ``plugin.toml`` manifest, a ``modules/__init__.py``
registering a :class:`~butlers.modules.base.Module` subclass, and optionally
``api/router.py``, ``migrations/``, and ``skills/``.
"""

from __future__ import annotations

import logging
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from butlers.config import (
    ConfigError,
    ScheduleSpec,
    _format_validation_error,
    resolve_env_vars,
)

logger = logging.getLogger(__name__)

_DEFAULT_ROSTER_DIR = Path(__file__).resolve().parents[3] / "roster"
_IDENT_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_SCHEMA_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _PluginSection(_StrictModel):
    """The ``[plugin]`` table in ``plugin.toml``."""

    name: str
    display_name: str | None = None
    description: str = ""
    schema_name: str | None = Field(default=None, alias="schema")
    enabled: bool = True
    keywords: list[str] = Field(default_factory=list)
    schedule: list[ScheduleSpec] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or _IDENT_PATTERN.fullmatch(stripped) is None:
            raise ValueError(
                f"Invalid plugin name {value!r}; expected lowercase identifier [a-z][a-z0-9_]*"
            )
        return stripped

    @field_validator("schema_name")
    @classmethod
    def _validate_schema(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped or _SCHEMA_PATTERN.fullmatch(stripped) is None:
            raise ValueError(f"Invalid plugin schema {value!r}; expected SQL identifier")
        return stripped

    @field_validator("keywords")
    @classmethod
    def _normalize_keywords(cls, value: list[str]) -> list[str]:
        return [kw.strip().lower() for kw in value if kw and kw.strip()]


class _OAuthProviderSection(_StrictModel):
    scopes: list[str] = Field(default_factory=list)

    @field_validator("scopes")
    @classmethod
    def _strip_scopes(cls, value: list[str]) -> list[str]:
        return [s.strip() for s in value if s and s.strip()]


class PluginToml(_StrictModel):
    """Top-level ``plugin.toml`` schema."""

    plugin: _PluginSection
    modules: dict[str, dict[str, Any]] = Field(default_factory=dict)
    oauth: dict[str, _OAuthProviderSection] = Field(default_factory=dict)


@dataclass(frozen=True)
class PluginConfig:
    """Validated domain plugin configuration parsed from ``plugin.toml``."""

    name: str
    display_name: str
    description: str = ""
    schema: str | None = None
    enabled: bool = True
    keywords: tuple[str, ...] = ()
    modules: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedules: tuple[ScheduleSpec, ...] = ()
    oauth: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class DomainPlugin:
    """A discovered domain plugin rooted at ``root_dir``."""

    config: PluginConfig
    root_dir: Path
    api_router_path: Path | None = None
    skills_dir: Path | None = None
    migrations_dir: Path | None = None
    instructions_path: Path | None = None

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def display_name(self) -> str:
        return self.config.display_name

    @property
    def description(self) -> str:
        return self.config.description

    @property
    def schema(self) -> str | None:
        return self.config.schema

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def list_skills(self) -> list[str]:
        """Return sorted skill names found under ``skills_dir``."""
        if self.skills_dir is None or not self.skills_dir.is_dir():
            return []
        skills: list[str] = []
        for entry in sorted(self.skills_dir.iterdir()):
            if entry.is_dir() and (entry / "SKILL.md").is_file():
                skills.append(entry.name)
            elif entry.is_file() and entry.suffix == ".md":
                skills.append(entry.stem)
        return skills


def load_plugin_config(plugin_dir: Path) -> PluginConfig:
    """Load and validate ``plugin.toml`` from *plugin_dir*."""
    toml_path = plugin_dir / "plugin.toml"
    if not toml_path.is_file():
        raise ConfigError(f"Plugin manifest not found: {toml_path}")

    try:
        raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {toml_path}: {exc}") from exc

    resolved = resolve_env_vars(raw)
    try:
        parsed = PluginToml.model_validate(resolved)
    except ValidationError as exc:
        raise ConfigError(f"Invalid {toml_path}: {_format_validation_error(exc)}") from exc

    section = parsed.plugin
    if section.name != plugin_dir.name:
        raise ConfigError(
            f"Plugin name {section.name!r} in {toml_path} does not match "
            f"directory name {plugin_dir.name!r}"
        )

    display_name = (section.display_name or section.name.replace("_", " ").title()).strip()
    return PluginConfig(
        name=section.name,
        display_name=display_name,
        description=section.description.strip(),
        schema=section.schema_name,
        enabled=section.enabled,
        keywords=tuple(section.keywords),
        modules=dict(parsed.modules),
        schedules=tuple(section.schedule),
        oauth={provider: list(spec.scopes) for provider, spec in parsed.oauth.items()},
    )


def _find_skills_dir(plugin_dir: Path) -> Path | None:
    for candidate in (plugin_dir / ".agents" / "skills", plugin_dir / "skills"):
        if candidate.is_dir():
            return candidate
    return None


def discover_plugins(roster_dir: Path | None = None) -> list[DomainPlugin]:
    """Scan *roster_dir* for subdirectories containing ``plugin.toml``."""
    base = roster_dir if roster_dir is not None else _DEFAULT_ROSTER_DIR
    if not base.is_dir():
        return []

    plugins: list[DomainPlugin] = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir() or not (entry / "plugin.toml").is_file():
            continue
        try:
            cfg = load_plugin_config(entry)
        except ConfigError as exc:
            logger.warning("Skipping invalid plugin %s: %s", entry.name, exc)
            continue

        api_router = entry / "api" / "router.py"
        migrations_dir = entry / "migrations"
        claude_md = entry / "CLAUDE.md"
        plugins.append(
            DomainPlugin(
                config=cfg,
                root_dir=entry,
                api_router_path=api_router if api_router.is_file() else None,
                skills_dir=_find_skills_dir(entry),
                migrations_dir=migrations_dir if migrations_dir.is_dir() else None,
                instructions_path=claude_md if claude_md.is_file() else None,
            )
        )

    return plugins
