"""Regression tests for messenger roster scaffolding and runbook coverage."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
MESSENGER_DIR = REPO_ROOT / "roster" / "messenger"


def test_messenger_roster_files_and_config() -> None:
    """Messenger plugin manifest + jarvis direct comms wiring stay intact."""
    assert (MESSENGER_DIR / "plugin.toml").is_file()
    assert (MESSENGER_DIR / "CLAUDE.md").is_file()
    assert (MESSENGER_DIR / "MANIFESTO.md").is_file()

    with (MESSENGER_DIR / "plugin.toml").open("rb") as fh:
        plugin_data = tomllib.load(fh)
    plugin = plugin_data.get("plugin", {})
    assert plugin.get("name") == "messenger"

    with (REPO_ROOT / "roster" / "jarvis" / "butler.toml").open("rb") as fh:
        jarvis_data = tomllib.load(fh)
    modules = jarvis_data.get("modules", {})
    assert isinstance(modules.get("telegram"), dict) and isinstance(modules.get("email"), dict)

    guidance = (MESSENGER_DIR / "AGENTS.md").read_text().lower()
    for frag in ("route.execute", "notify.v1", "must not recursively call `notify`"):
        assert frag in guidance
