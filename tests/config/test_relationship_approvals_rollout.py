"""Regression tests for relationship owner carve-out approval storage."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from butlers.config import parse_approval_config
from butlers.modules.approvals.module import ApprovalsConfig

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_jarvis_enables_approvals_for_owner_carveout_and_physical_consequence() -> None:
    """Unified Super-Butler jarvis enables [modules.approvals] for all domain plugins."""
    path = REPO_ROOT / "roster" / "jarvis" / "butler.toml"
    with path.open("rb") as fh:
        config = tomllib.load(fh)

    modules = config.get("modules", {})
    approvals = modules.get("approvals")

    assert isinstance(approvals, dict), (
        "jarvis must enable [modules.approvals] so relationship owner carve-outs and "
        "home physical-consequence gates queue pending_actions"
    )
    validated = ApprovalsConfig.model_validate(approvals)
    assert "actions" in validated.groups
    approval_config = parse_approval_config(approvals)
    assert approval_config is not None
    assert approval_config.enabled is True
