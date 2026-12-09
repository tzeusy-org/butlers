"""A restore drill never brings the projection back (REQ-public-mcp-projection-008).

CNPG backs up the whole instance, but the Butlers backup and restore path is one logical dump of
the application database. The projection `butlers_public` and its subscription live in another
database, so a restored copy holds neither, and nothing it runs can consume the live primary's
slot. These checks pin that scope in the scripts, so a change that widens it fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DUMP = _ROOT / "deploy" / "backup" / "pg_dump.sh"
_RESTORE = _ROOT / "scripts" / "pg_restore.sh"
_VERIFY = _ROOT / "scripts" / "pg_verify_restore.sh"


def _code(path: Path) -> str:
    """The script without comment lines, so prose cannot satisfy or break a check."""
    return "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")
    )


def test_the_backup_is_one_logical_dump_of_the_application_database() -> None:
    code = _code(_DUMP)
    assert "pg_dumpall" not in code
    invocations = re.findall(r"^\s*(?:PGPASSWORD=\S+\s+)?pg_dump\s*\\?$", code, re.MULTILINE)
    assert len(invocations) == 1
    block = code[code.index("pg_dump \\") :]
    block = block[: block.index('"$@"')]
    assert '--dbname="${POSTGRES_DB}"' in block
    assert "--create" not in block and "--all" not in block


def test_the_restore_path_names_no_projection_database_or_subscription() -> None:
    for script in (_DUMP, _RESTORE, _VERIFY):
        code = _code(script)
        assert "butlers_public" not in code, script.name
        assert not re.search(r"\b(?:CREATE|ALTER|ENABLE)\s+SUBSCRIPTION\b", code, re.I), script.name
        assert "pg_create_logical_replication_slot" not in code, script.name
        assert "butlers_public_sub" not in code, script.name


def test_the_restore_target_is_a_scratch_database_not_the_projection() -> None:
    code = _code(_RESTORE)
    assert 'TARGET_DB="' in code or "TARGET_DB=" in code
    assert not re.search(r"TARGET_DB=\S*butlers_public", code)
