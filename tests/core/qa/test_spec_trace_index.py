"""Unit tests for the QA path-to-capability spec-trace index (bu-ejow5p.22)."""

from __future__ import annotations

from pathlib import Path

import pytest

from butlers.core.qa.spec_trace_index import (
    SpecIndexUnavailableError,
    SpecTraceIndex,
    format_governing_spec,
    lookup_governing_specs,
    normalize_call_site_path,
    resolve_call_site_file,
)

pytestmark = pytest.mark.unit


def _req(capability: str, number: int) -> str:
    """Build a synthetic requirement ID without tripping the test citation guard."""
    return f"REQ-{capability}-{number:03d}"


def _write(root: Path, rel: str, content: str = "# stub\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_spec(root: Path, capability: str, body: str) -> Path:
    return _write(root, f"openspec/specs/{capability}/spec.md", body)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("src/butlers/connectors/spotify.py", "src/butlers/connectors/spotify.py"),
        ("src/butlers/connectors/spotify.py:42", "src/butlers/connectors/spotify.py"),
        ("src/butlers/connectors/spotify.py:_refresh_token", "src/butlers/connectors/spotify.py"),
        ("src/butlers/core/qa/dispatch.py:<module>", "src/butlers/core/qa/dispatch.py"),
        ("roster/finance/tools/budgets.py:record_budget", "roster/finance/tools/budgets.py"),
        ("roster/qa/butler.toml", "roster/qa/butler.toml"),
        ("", None),
        ("   ", None),
        ("../etc/passwd:1", None),
        ("src/butlers/../../etc/passwd:1", None),
        ("src/butlers/./foo.py:1", None),
        ("/abs/path/src/butlers/x.py:1", None),
        ("src\\butlers\\x.py:1", None),
        ("tests/core/qa/test_evidence_bundle.py:10", None),
        ("scripts/check_requirement_trace_lines.py:1", None),
        ("connector:spotify:primary", None),
        ("<unknown>:<unknown>", None),
        ("-rf.py:3", None),
        ("src/butlers/no_extension:1", None),
    ],
)
def test_normalize_call_site_path_accepts_only_repo_relative_src_and_roster_files(
    raw: str, expected: str | None
) -> None:
    assert normalize_call_site_path(raw) == expected


def test_resolve_and_lookup_block_symlink_escapes_and_missing_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    outside_spec = tmp_path / "outside-spec.md"
    outside_spec.write_text(
        "## Requirements\n\n### Requirement: Leaked\nOutside repo.\n",
        encoding="utf-8",
    )

    _write_spec(
        repo,
        "connector-spotify",
        "## Requirements\n\n### Requirement: Refresh\nRefresh tokens safely.\n"
        f"ID: {_req('connector-spotify', 1)}\nScope: v1-mandatory\n",
    )
    escape_link = repo / "src" / "butlers" / "connectors" / "spotify.py"
    escape_link.parent.mkdir(parents=True, exist_ok=True)
    escape_link.symlink_to(outside)

    # Symlinked call-site escaping repo_root must resolve to None and yield no coverage.
    assert resolve_call_site_file(repo, "src/butlers/connectors/spotify.py:1") is None
    assert lookup_governing_specs(repo, "src/butlers/connectors/spotify.py:1") == ()

    # Missing file under src/ must not invent coverage.
    assert lookup_governing_specs(repo, "src/butlers/connectors/missing.py:10") == ()

    # Symlinked spec file escaping repo_root must fail closed as unavailable.
    spec_link = repo / "openspec" / "specs" / "evil-cap" / "spec.md"
    spec_link.parent.mkdir(parents=True, exist_ok=True)
    spec_link.symlink_to(outside_spec)
    _write(repo, "src/butlers/connectors/real.py")
    with pytest.raises(SpecIndexUnavailableError):
        SpecTraceIndex.from_repo(repo)
    spec_link.unlink()

    # Intra-repo symlink pointing outside openspec/specs (e.g. README.md) must fail closed.
    readme = _write(repo, "README.md", "## Requirements\n\n### Requirement: Readme\nNot a spec.\n")
    spec_link.symlink_to(readme)
    with pytest.raises(SpecIndexUnavailableError):
        SpecTraceIndex.from_repo(repo)
    spec_link.unlink()

    # Intra-repo symlinked capability directory resolving outside openspec/specs must fail closed.
    dir_link = repo / "openspec" / "specs" / "dir-escape"
    dir_link.symlink_to(repo / "src")
    with pytest.raises(SpecIndexUnavailableError):
        SpecTraceIndex.from_repo(repo)
    dir_link.unlink()

    # Non-UTF-8 spec.md must raise SpecIndexUnavailableError rather than leaking UnicodeDecodeError.
    bad_utf8 = repo / "openspec" / "specs" / "evil-cap" / "spec.md"
    bad_utf8.write_bytes(b"\xff\xfe\x00invalid utf-8")
    with pytest.raises(SpecIndexUnavailableError):
        SpecTraceIndex.from_repo(repo)


def test_canonical_path_to_capability_mapping_for_src_and_roster(tmp_path: Path) -> None:
    for cap in (
        "connector-home-assistant",
        "connector-filtered-events",
        "module-memory",
        "module-calendar",
        "core-modules",
        "staffer-qa",
        "qa-investigation-dispatch",
        "qa-log-scanner",
        "qa-triage",
        "healing-anonymizer",
        "core-spawner",
        "qa-dashboard",
        "butler-finance",
        "finance-budgets",
        "context-bus",
    ):
        _write_spec(
            tmp_path,
            cap,
            f"## Requirements\n\n### Requirement: {cap} rule\nNormative {cap} text.\n",
        )

    cases = [
        ("src/butlers/connectors/home_assistant_filter.py:12", ("connector-home-assistant",)),
        ("src/butlers/connectors/filtered_event_buffer.py:8", ("connector-filtered-events",)),
        ("src/butlers/modules/memory/storage.py:4", ("module-memory",)),
        ("src/butlers/modules/calendar_approval.py:2", ("module-calendar",)),
        ("src/butlers/modules/base.py:1", ("core-modules",)),
        ("src/butlers/modules/qa/__init__.py:1", ("staffer-qa",)),
        (
            "src/butlers/core/qa/evidence_bundle.py:10",
            ("qa-investigation-dispatch", "staffer-qa"),
        ),
        (
            "src/butlers/core/qa/sources/log_scanner.py:1",
            ("qa-log-scanner", "staffer-qa"),
        ),
        ("src/butlers/core/qa/triage.py:1", ("qa-triage", "staffer-qa")),
        ("src/butlers/core/healing/anonymizer.py:1", ("healing-anonymizer",)),
        ("src/butlers/core/spawner_guardrails.py:1", ("core-spawner",)),
        ("src/butlers/api/routers/qa.py:1", ("qa-dashboard",)),
        ("src/butlers/context_bus.py:1", ("context-bus",)),
        ("roster/finance/tools/budgets.py:20", ("finance-budgets", "butler-finance")),
        ("roster/qa/butler.toml", ("staffer-qa",)),
        # Unmapped files and files whose canonical spec does not exist get empty coverage.
        ("src/butlers/connectors/no_spec_yet.py:1", ()),
        ("src/butlers/core/unmapped_helper.py:1", ()),
        ("roster/shared/helper.py:1", ()),
    ]
    for call_site, _expected in cases:
        rel = normalize_call_site_path(call_site)
        assert rel is not None
        _write(tmp_path, rel)

    index = SpecTraceIndex.from_repo(tmp_path)
    for call_site, expected in cases:
        assert index.resolve_capabilities(call_site) == expected, call_site


def test_direct_refs_req_ids_fenced_blocks_and_excerpt_bounds(tmp_path: Path) -> None:
    _write(tmp_path, "src/butlers/connectors/telegram_bot.py")
    fenced_bt_id = _req("connector-telegram-bot", 999)
    fenced_tilde_id = _req("connector-telegram-bot", 998)
    canonical_id = _req("connector-telegram-bot", 2)
    voice_id = _req("telegram-voice-transcription", 1)
    module_id = _req("module-mention-spec", 3)

    _write_spec(
        tmp_path,
        "connector-telegram-bot",
        f"""# Telegram Bot Connector

## Requirements

### Requirement: Untagged Fallback Rule
This requirement has no ID yet and MUST still be returned without inventing a REQ-ID.

#### Scenario: Untraced scenario
- **WHEN** a message arrives
- **THEN** it is handled

### Requirement: Tagged Canonical Rule
The connector SHALL validate webhook tokens on every request.

```markdown
### Requirement: Fake Inside Backticks
ID: {fenced_bt_id}
Mentions src/butlers/connectors/telegram_bot.py inside a code fence.
```

~~~text
### Requirement: Fake Inside Tildes
ID: {fenced_tilde_id}
~~~

ID: {canonical_id}
Source: RFC 0010
Scope: v1-mandatory

#### Scenario: Valid token
- **WHEN** token matches
- **THEN** accepted
""",
    )
    _write_spec(
        tmp_path,
        "telegram-voice-transcription",
        """# Voice Transcription

## Requirements

### Requirement: Direct Path Mention
`src/butlers/connectors/telegram_bot.py` SHALL transcribe voice notes before routing.
"""
        + ("Extra normative detail. " * 25)
        + f"""

ID: {voice_id}
Source: bu-test
Scope: v1-mandatory
""",
    )
    _write_spec(
        tmp_path,
        "module-mention-spec",
        f"""# Module Mention

## Requirements

### Requirement: Direct Module Mention
The module `butlers.connectors.telegram_bot` MUST enforce strict backoff on 429 responses.

ID: {module_id}
Scope: v1-reserved
""",
    )

    index = SpecTraceIndex.from_repo(tmp_path)
    hits = index.lookup("src/butlers/connectors/telegram_bot.py:42", max_excerpt_chars=140)

    # Order: direct_path first, then direct_module, then canonical (REQ-ID before untagged).
    assert [(h.capability, h.req_id, h.match_reason) for h in hits] == [
        ("telegram-voice-transcription", voice_id, "direct_path"),
        ("module-mention-spec", module_id, "direct_module"),
        ("connector-telegram-bot", canonical_id, "canonical_path"),
        ("connector-telegram-bot", None, "canonical_path"),
    ]
    # Fenced fake requirements and IDs are never parsed.
    assert all("Fake Inside" not in h.requirement for h in hits)
    assert all(h.req_id not in {fenced_bt_id, fenced_tilde_id} for h in hits)
    # Excerpt is bounded and omits trace metadata lines.
    assert len(hits[0].excerpt) <= 140
    assert hits[0].excerpt.endswith(" ...[truncated]")
    assert "ID:" not in hits[0].excerpt and "Source:" not in hits[0].excerpt
    # Untagged requirement keeps req_id=None and does not fabricate an ID in its header.
    untagged_rendered = format_governing_spec(hits[3])
    header = untagged_rendered.split(" | ", 1)[0]
    assert "REQ-" not in header
    assert header.startswith("spec=connector-telegram-bot ")
    # Item cap is respected deterministically.
    capped = index.lookup(
        "src/butlers/connectors/telegram_bot.py:42", max_items=2, max_excerpt_chars=140
    )
    assert capped == hits[:2]


def test_determinism_missing_specs_dir_and_live_repo_smoke(tmp_path: Path) -> None:
    # Missing openspec/specs raises SpecIndexUnavailableError for valid call-sites,
    # while invalid call-sites return () without touching openspec/specs.
    assert lookup_governing_specs(tmp_path, "<unknown>:<unknown>") == ()
    with pytest.raises(SpecIndexUnavailableError):
        lookup_governing_specs(tmp_path, "src/butlers/connectors/spotify.py:1")

    # Smoke check against the real repository checkout for deterministic resolution.
    repo_root = Path(__file__).resolve().parents[3]
    first = lookup_governing_specs(
        repo_root, "src/butlers/core/qa/evidence_bundle.py:1", max_items=3
    )
    second = lookup_governing_specs(
        repo_root, "src/butlers/core/qa/evidence_bundle.py:1", max_items=3
    )
    assert first == second
    assert len(first) == 3
    assert first[0].capability == "qa-investigation-dispatch"
    assert first[0].req_id is not None and first[0].req_id.startswith(
        "REQ-qa-investigation-dispatch-"
    )

    roster_hits = lookup_governing_specs(repo_root, "roster/finance/butler.toml", max_items=2)
    assert roster_hits and roster_hits[0].capability == "butler-finance"
    assert lookup_governing_specs(repo_root, "src/butlers/does_not_exist_ever.py:1") == ()
