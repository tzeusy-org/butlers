"""The logical backup and restore scripts never carry the public MCP projection.

Scope of what this proves: the restore-drill path (``deploy/backup/pg_dump.sh``,
``scripts/pg_restore.sh``, ``scripts/pg_verify_restore.sh``) is one logical dump of the
application database, so a drill copy holds no projection database, subscription or slot. It
does not exercise a CNPG cluster-level restore. That scenario (REQ-public-mcp-projection-008)
rests on the conninfo pin: ``tests/knowledge_read/test_projection_transition.py`` pins the
socket-only conninfo and its refusal text, and
``test_a_subscription_that_leaves_the_instance_socket_is_refused`` runs the refusal.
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
