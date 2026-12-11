"""Regression tests for roster contacts module rollout configuration."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from butlers.modules.contacts import ContactsConfig

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
# Unified Super-Butler owns contacts sync once for all domains.
CONTACTS_SYNC_OWNER = "jarvis"


def _load_manifest_toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def test_contacts_rollout_config_and_docs() -> None:
    """Super-Butler jarvis has valid contacts sync config; docs stay accurate."""
    modules = _load_manifest_toml(REPO_ROOT / "roster" / "jarvis" / "butler.toml").get(
        "modules", {}
    )
    contacts = modules.get("contacts")
    assert isinstance(contacts, dict), "jarvis is missing [modules.contacts]"
    validated = ContactsConfig.model_validate(contacts)
    assert "google" in validated.provider_types
    assert validated.sync.enabled is True
    assert validated.sync.interval_minutes == 15

    guidance = (REPO_ROOT / "docs/modules/contacts.md").read_text().lower()
    for frag in ("google_oauth_client_id", "google_oauth_client_secret", "google_oauth_refresh"):
        assert frag in guidance


def test_exactly_one_roster_butler_syncs_contacts() -> None:
    """Every roster manifest is checked so only one syncer can ever run."""
    syncing = []
    manifests = sorted((REPO_ROOT / "roster").glob("*/butler.toml")) + sorted(
        (REPO_ROOT / "roster").glob("*/plugin.toml")
    )
    for toml_path in manifests:
        contacts = _load_manifest_toml(toml_path).get("modules", {}).get("contacts")
        if contacts is not None and ContactsConfig.model_validate(contacts).sync.enabled:
            syncing.append(toml_path.parent.name)

    assert syncing == [CONTACTS_SYNC_OWNER]
