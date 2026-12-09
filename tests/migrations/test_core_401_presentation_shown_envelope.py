"""core_401: the shown-envelope column's chain position, shape and idempotence."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from butlers.testing.migration import load_migration

_ROOT = Path(__file__).resolve().parents[2]
_PATH = _ROOT / "alembic/versions/core/core_401_presentation_shown_envelope.py"


def _module():
    return load_migration(_PATH, "core_401")


def _run(fn: str) -> list[str]:
    module = _module()
    statements: list[str] = []
    op = MagicMock()
    op.execute.side_effect = statements.append
    with patch.object(module, "op", op):
        getattr(module, fn)()
    return statements


def test_core_401_extends_core_400() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == ("core_401", "core_400")


def test_upgrade_adds_one_checked_column_under_the_advisory_lock() -> None:
    sql = _run("upgrade")
    assert "pg_advisory_xact_lock" in sql[0]
    joined = "\n".join(sql)
    assert "ADD COLUMN IF NOT EXISTS shown_envelope_digest TEXT" in joined
    assert "DROP CONSTRAINT IF EXISTS ck_owner_delivery_shown_envelope_digest" in joined
    assert "[0-9a-f]{64}" in joined


def test_the_guard_pins_the_digest_in_the_immutable_identity() -> None:
    guard = next(s for s in _run("upgrade") if "owner_delivery_presentation_guard" in s)
    assert guard.count("shown_envelope_digest") == 2
    assert "identity is immutable" in guard


def test_upgrade_is_idempotent_and_downgrade_keeps_the_additive_column() -> None:
    assert _run("upgrade") == _run("upgrade")
    assert _run("downgrade") == []


def test_the_approvals_migration_chains_after_026() -> None:
    module = load_migration(
        _ROOT / "src/butlers/modules/approvals/migrations/027_goal_envelope.py", "approvals_027"
    )
    assert (module.revision, module.down_revision) == ("approvals_027", "approvals_026")
