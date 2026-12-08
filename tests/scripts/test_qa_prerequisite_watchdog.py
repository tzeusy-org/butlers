"""Dry-run, --apply, and schedule proofs for scripts/qa_prerequisite_watchdog.py (bu-ejow5p.8, bu-ejow5p.19, REQ-qa-remediation-liveness-004)."""

from __future__ import annotations

import configparser
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _REPO_ROOT / "scripts" / "qa_prerequisite_watchdog.py"
_spec = importlib.util.spec_from_file_location("qa_prerequisite_watchdog", _SCRIPT)
assert _spec and _spec.loader
wd = importlib.util.module_from_spec(_spec)
sys.modules["qa_prerequisite_watchdog"] = wd
_spec.loader.exec_module(wd)

NOW = datetime(2026, 11, 23, tzinfo=UTC)


def _row(ident: str, status: str, assignee: str, updated: str, notes: str = "") -> dict[str, str]:
    row = {
        "_type": "issue",
        "id": ident,
        "status": status,
        "assignee": assignee,
        "updated_at": updated,
    }
    if notes:
        row["notes"] = notes
    return row


def _export(tmp_path: Path, rows: list[dict[str, str]]) -> Path:
    path = tmp_path / "export.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def _states(findings: list) -> dict[str, str]:
    return {f.item: f.state for f in findings}


def test_blocked_prerequisite_is_stalled_after_the_window(tmp_path: Path) -> None:
    path = _export(
        tmp_path,
        [
            _row("bu-ejow5p.11", "blocked", "lane-1", "2026-11-10T00:00:00Z"),
            _row("bu-6a9xxw.1", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-gjmx8w", "in_progress", "lane-2", "2026-11-01T00:00:00Z"),
            _row("bu-ratgnb", "open", "", "2026-11-22T00:00:00Z"),
        ],
    )
    findings = wd.evaluate(wd.load_issues(path), NOW, days=7)
    states = _states(findings)
    assert states["bu-ejow5p.11"] == "stalled"
    assert states["bu-6a9xxw.1"] == "ok"
    assert states["bu-gjmx8w"] == "ok"  # owned and not blocked
    assert states["bu-ratgnb"] == "ok"  # unowned but only one day old
    assert wd.exit_code(findings) == 1


def test_unowned_open_item_stalls_and_family_prefix_matches_children(tmp_path: Path) -> None:
    path = _export(
        tmp_path,
        [
            _row("bu-ejow5p.11", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-6a9xxw.1", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-6a9xxw.2", "open", "", "2026-11-01T00:00:00Z"),
            _row("bu-gjmx8w", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-ratgnb", "closed", "", "2026-11-01T00:00:00Z"),
        ],
    )
    findings = wd.evaluate(wd.load_issues(path), NOW)
    assert {f.item: f.state for f in findings if f.state == "stalled"} == {"bu-6a9xxw.2": "stalled"}


def test_missing_rows_and_unreadable_exports_claim_nothing(tmp_path: Path) -> None:
    only_one = _export(tmp_path, [_row("bu-gjmx8w", "closed", "", "2026-11-01T00:00:00Z")])
    findings = wd.evaluate(wd.load_issues(only_one), NOW)
    states = _states(findings)
    assert states["bu-ejow5p.11"] == "unknown"
    assert states["bu-6a9xxw.*"] == "unknown"
    assert wd.exit_code(findings) == 2

    missing = wd.evaluate(wd.load_issues(tmp_path / "absent.jsonl"), NOW)
    assert {f.state for f in missing} == {"unknown"}
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n")
    assert wd.load_issues(bad) is None


def test_cli_prints_report_and_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    path = _export(tmp_path, [_row("bu-ejow5p.11", "blocked", "x", "2026-11-01T00:00:00Z")])
    invoked: list[list[str]] = []

    def fail_if_called(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        raise AssertionError("dry-run must never invoke bd")

    code = wd.main([str(path), "--now", "2026-11-23T00:00:00Z"], runner=fail_if_called)
    out = capsys.readouterr().out
    assert code == 1
    assert invoked == []
    assert "stalled  bu-ejow5p.11: blocked for 22d" in out
    assert "--actor qa-prerequisite-watchdog" in out


def test_apply_files_idempotent_stall_notes_only_for_stalled_items(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    path = _export(
        tmp_path,
        [
            _row("bu-ejow5p.11", "blocked", "lane-1", "2026-11-10T00:00:00Z"),
            _row("bu-6a9xxw.1", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-gjmx8w", "in_progress", "lane-2", "2026-11-01T00:00:00Z"),
            # bu-ratgnb omitted -> unknown; must never receive a write.
        ],
    )
    live_notes: dict[str, str] = {"bu-ejow5p.11": ""}
    live_updated: dict[str, str] = {"bu-ejow5p.11": "2026-11-10T00:00:00Z"}
    calls: list[list[str]] = []

    def fake_bd(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "show" in cmd:
            ident = cmd[cmd.index("show") + 1]
            payload = [
                {
                    "id": ident,
                    "status": "blocked",
                    "assignee": "lane-1",
                    "updated_at": live_updated[ident],
                    "notes": live_notes[ident],
                }
            ]
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "note" in cmd:
            ident = cmd[-2]
            text = cmd[-1]
            live_notes[ident] = (live_notes[ident] + "\n" + text).strip()
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected bd command: {cmd}")

    repo = tmp_path / "repo"
    argv = [
        str(path),
        "--now",
        "2026-11-23T00:00:00Z",
        "--apply",
        "--actor",
        "qa-watchdog-dev",
        "--repo-root",
        str(repo),
    ]
    assert wd.main(argv, runner=fake_bd) == 1
    out = capsys.readouterr().out
    assert "apply    bu-ejow5p.11: filed" in out
    note_cmds = [c for c in calls if "note" in c]
    assert len(note_cmds) == 1
    assert note_cmds[0][:6] == ["bd", "-C", str(repo), "note", "--actor", "qa-watchdog-dev"]
    assert note_cmds[0][6] == "bu-ejow5p.11"
    assert "[stall_key=blocked@2026-11-10T00:00:00Z]" in note_cmds[0][7]

    # Re-running against the exact same stale export sees the live note and skips filing again.
    calls.clear()
    assert wd.main(argv, runner=fake_bd) == 1
    out2 = capsys.readouterr().out
    assert "apply    bu-ejow5p.11: skipped_existing (already noted in tracker)" in out2
    assert [c for c in calls if "note" in c] == []

    # Fresh export carrying the note skips even `bd show` (zero bd calls).
    fresh_dir = tmp_path / "fresh"
    fresh_dir.mkdir()
    fresh_export = _export(
        fresh_dir,
        [
            _row(
                "bu-ejow5p.11",
                "blocked",
                "lane-1",
                "2026-11-10T00:00:00Z",
                notes=live_notes["bu-ejow5p.11"],
            ),
            _row("bu-6a9xxw.1", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-gjmx8w", "in_progress", "lane-2", "2026-11-01T00:00:00Z"),
            _row("bu-ratgnb", "closed", "", "2026-11-01T00:00:00Z"),
        ],
    )
    calls.clear()
    assert (
        wd.main([str(fresh_export), "--now", "2026-11-24T00:00:00Z", "--apply"], runner=fake_bd)
        == 1
    )
    assert calls == []

    # A later stall period with a newer updated_at refreshes the stall note.
    live_updated["bu-ejow5p.11"] = "2026-11-23T00:00:00Z"
    later_dir = tmp_path / "later"
    later_dir.mkdir()
    later_export = _export(
        later_dir,
        [
            _row(
                "bu-ejow5p.11",
                "blocked",
                "lane-1",
                "2026-11-23T00:00:00Z",
                notes=live_notes["bu-ejow5p.11"],
            ),
            _row("bu-6a9xxw.1", "closed", "", "2026-11-01T00:00:00Z"),
            _row("bu-gjmx8w", "in_progress", "lane-2", "2026-11-01T00:00:00Z"),
            _row("bu-ratgnb", "closed", "", "2026-11-01T00:00:00Z"),
        ],
    )
    calls.clear()
    assert (
        wd.main([str(later_export), "--now", "2026-12-02T00:00:00Z", "--apply"], runner=fake_bd)
        == 1
    )
    assert len([c for c in calls if "note" in c]) == 1
    assert "[stall_key=blocked@2026-11-23T00:00:00Z]" in live_notes["bu-ejow5p.11"]


def test_apply_never_writes_on_unreadable_export_or_failed_live_check(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    calls: list[list[str]] = []

    def fail_bd(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="dolt unreachable")

    # Missing export file with --apply: unknown (exit 2) and zero bd calls.
    code = wd.main(
        [str(tmp_path / "absent.jsonl"), "--now", "2026-11-23T00:00:00Z", "--apply"],
        runner=fail_bd,
    )
    assert code == 2
    assert calls == []

    # --export-from-bd failing: unknown (exit 2) and never attempts `bd note`.
    code = wd.main(
        ["--export-from-bd", "--now", "2026-11-23T00:00:00Z", "--apply"],
        runner=fail_bd,
    )
    assert code == 2
    assert len(calls) == 1 and "export" in calls[0]

    # Live `bd show` fails during --apply: fail closed (exit 3) and never invokes `bd note`.
    calls.clear()
    path = _export(tmp_path, [_row("bu-ejow5p.11", "blocked", "lane-1", "2026-11-10T00:00:00Z")])
    code = wd.main([str(path), "--now", "2026-11-23T00:00:00Z", "--apply"], runner=fail_bd)
    assert code == 3
    assert len(calls) == 1 and "show" in calls[0]
    assert "live issue unreadable" in capsys.readouterr().out


def test_export_from_bd_and_live_state_race_protection(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    live_rows: dict[str, dict[str, str]] = {
        "bu-ejow5p.11": _row("bu-ejow5p.11", "closed", "", "2026-11-22T00:00:00Z"),
        "bu-6a9xxw.2": _row("bu-6a9xxw.2", "in_progress", "lane-3", "2026-11-22T00:00:00Z"),
        "bu-gjmx8w": _row("bu-gjmx8w", "blocked", "lane-1", "2026-11-20T00:00:00Z"),
    }

    def fake_bd(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "export" in cmd:
            out_path = Path(cmd[cmd.index("-o") + 1])
            rows = [
                _row("bu-ejow5p.11", "blocked", "lane-1", "2026-11-10T00:00:00Z"),
                _row("bu-6a9xxw.2", "open", "", "2026-11-10T00:00:00Z"),
                _row("bu-gjmx8w", "blocked", "lane-1", "2026-11-10T00:00:00Z"),
                _row("bu-ratgnb", "closed", "", "2026-11-01T00:00:00Z"),
            ]
            out_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "show" in cmd:
            ident = cmd[cmd.index("show") + 1]
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps([live_rows[ident]]), stderr=""
            )
        raise AssertionError(f"non-stalled live issue must never receive bd note: {cmd}")

    code = wd.main(["--export-from-bd", "--now", "2026-11-23T00:00:00Z", "--apply"], runner=fake_bd)
    out = capsys.readouterr().out
    assert code == 1
    assert "apply    bu-ejow5p.11: skipped_closed" in out
    assert (
        "apply    bu-6a9xxw.2: skipped_not_stalled (no longer stalled (in_progress, owned))" in out
    )
    assert (
        "apply    bu-gjmx8w: skipped_not_stalled (no longer stalled (blocked for 3d, within 7d))"
        in out
    )

    # Live state missing a parseable updated_at fails closed (exit 3) without writing a note.
    live_rows["bu-gjmx8w"] = {"id": "bu-gjmx8w", "status": "blocked", "assignee": "lane-1"}
    code_unknown = wd.main(
        ["--export-from-bd", "--now", "2026-11-23T00:00:00Z", "--apply"], runner=fake_bd
    )
    assert code_unknown == 3
    assert "live issue unreadable (no readable updated_at)" in capsys.readouterr().out


def test_scheduled_dev_systemd_units_wire_apply_and_actor() -> None:
    service_path = _REPO_ROOT / "deploy/qa-watchdog/butlers-qa-prerequisite-watchdog.service"
    service_text = service_path.read_text(encoding="utf-8")
    service = configparser.ConfigParser(interpolation=None, strict=False)
    service.read(service_path)
    exec_start = service["Service"]["ExecStart"]
    assert service["Service"]["WorkingDirectory"] == "%h"
    assert "WorkingDirectory=%h/GitHub/butlers" not in service_text
    assert "uv run --directory ${BUTLERS_REPO_ROOT}" in exec_start
    assert "scripts/qa_prerequisite_watchdog.py" in exec_start
    assert "--export-from-bd" in exec_start
    assert "--apply" in exec_start
    assert "--actor" in exec_start
    assert service["Service"]["SuccessExitStatus"] == "0 1"
    path_idx = service_text.index("Environment=PATH=")
    env_file_idx = service_text.index("EnvironmentFile=")
    assert path_idx < env_file_idx
    assert "%h/.local/bin" in service_text[path_idx:env_file_idx]

    timer = configparser.ConfigParser(interpolation=None, strict=False)
    timer.read(_REPO_ROOT / "deploy/qa-watchdog/butlers-qa-prerequisite-watchdog.timer")
    assert timer["Timer"]["OnCalendar"] == "daily"
    assert timer["Timer"]["Unit"] == "butlers-qa-prerequisite-watchdog.service"
