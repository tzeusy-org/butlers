"""The exposure decision stays explicit, closed and independent of live discovery.

REQ-public-mcp-projection-001: a column or table with no manifest entry is never published, and
every published column carries a publishable class.
"""

import tomllib
from dataclasses import FrozenInstanceError
from importlib.resources import files

import pytest

from butlers.knowledge_read.manifest import (
    ManifestError,
    _parse_manifest,
    credential,
    load_manifest,
)
from tests.credential_key_cases import BENIGN_KEYS, CREDENTIAL_KEYS


def test_packaged_manifest_is_complete_immutable_and_derives_graph_keys():
    manifest = load_manifest()
    assert "relationship.external_fact_proposals" in {t.source for t in manifest.tables}
    assert len(manifest.tables) == 47
    assert sum(len(t.columns) for t in manifest.tables) == 482
    assert manifest.digest == load_manifest().digest
    tables = {t.source: t for t in manifest.tables}
    # D4/REQ012 source membership is independent of aggregate table/column counts.
    expected = {
        "knowledge": {f"{schema}.facts" for schema in ("general", "lifestyle", "education")},
        "travel": {f"travel.{name}" for name in ("facts", "trips", "legs", "documents")},
        "relationship": {
            "public.entities",
            "relationship.entity_facts",
            "relationship.facts",
            "public.entity_graph_edges",
            "public.entity_graph_withheld_counts",
        },
        "time": {"chronicler.episodes_public", "chronicler.rollups_public"},
        "finance": {
            f"finance.{name}"
            for name in (
                "accounts",
                "balance_snapshots",
                "bills",
                "budgets",
                "categories",
                "claim_match_bindings",
                "facts",
                "json_fields_public",
                "merchant_mappings",
                "obligation_ledger",
                "payment_destinations",
                "recurring_groups",
                "subscriptions",
                "transaction_corrections",
                "transactions",
            )
        },
        "health": {
            f"health.{name}"
            for name in (
                "calendar_event_instances",
                "calendar_events",
                "calendar_sources",
                "conditions",
                "conditions_public",
                "facts",
                "json_fields_public",
                "meals",
                "measurements_public",
                "medication_doses",
                "medications",
                "medications_public",
                "research",
                "symptoms",
                "visit_briefs",
            )
        },
        "proposals": {"relationship.external_fact_proposals"},
        "": {"mcp_surface.controls", "mcp_surface.manifest_state"},
    }
    assert set(tables) == set.union(*expected.values())
    for domain, sources in expected.items():
        assert {t.source for t in manifest.tables if t.domain == domain} == sources
    proposal = tables["relationship.external_fact_proposals"]
    assert proposal.domain == "proposals"
    assert proposal.columns == ("proposal_id", "state", "decided_at")
    assert proposal.key == proposal.identity == ("proposal_id",)
    assert proposal.filters == ()
    assert dict(proposal.types) == {
        "proposal_id": "uuid",
        "state": "text",
        "decided_at": "timestamp with time zone",
    }
    facts = [
        t
        for t in manifest.tables
        if t.domain not in ("finance", "health") and t.source.endswith((".facts", ".entity_facts"))
    ]
    keys = tuple(
        sorted(
            f"{t.source}:{p}" for t in facts for c, ps in t.filters if c == "predicate" for p in ps
        )
    )
    assert dict(tables["public.entity_graph_edges"].filters)["publish_key"] == keys
    assert dict(tables["public.entity_graph_withheld_counts"].filters)["source_key"] == tuple(
        sorted(t.source for t in facts)
    )
    assert tables["finance.facts"].filters == (("validity", ("active",)),)
    assert tables["health.facts"].filters == (("validity", ("active",)),)
    with pytest.raises(FrozenInstanceError):
        manifest.tables = ()
    for table in manifest.tables:
        assert set(table.key) <= set(table.identity) <= set(table.columns)
        assert not any(credential(c) for c in table.columns)
        assert not any(t in ("json", "jsonb", "vector") for _, t in table.types)
        assert table.publication_sql().startswith('TABLE "')


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("version = 1", "version = 2", "version"),
        ('domain = "knowledge"', 'domain = "unknown"', "domain"),
        ('source = "general.facts"', 'source = "general.state"', "private"),
        ('"content"', '"password"', "forbidden"),
        ('"text"', '"jsonb"', "types"),
        ('"sensitivity" = ["normal"]', '"sensitivity" = ["sensitive"]', "filters"),
        ('"validity" = ["active", "fading"]', '"validity" = ["active"]', "filters"),
        ('derived = "edges"', 'derived = "counts"', "derived"),
        ('key = ["id"]', 'key = ["missing"]', "key"),
    ],
)
def test_closed_manifest_refuses_positioned_policy_mutations(old, new, reason):
    data = files("butlers.knowledge_read").joinpath("projection.toml").read_text()
    assert old in data
    mutated = data.replace(old, new, 1)
    with pytest.raises(ManifestError, match=reason):
        load_manifest(mutated.encode())
    assert load_manifest(data.encode()).tables


def test_credential_segments_keep_allowed_neighbors():
    assert credential("metadata.apiKey") and credential("metadata.access_token")
    assert credential("metadata.pin")
    assert not credential("metadata.fingerprint") and not credential("shipping")


# bu-y66o00.71: acronym, concatenated, digit-suffixed and authorization-style keys. The same
# cases drive the SQL twin in tests/migrations/test_public_projection_source.py.
@pytest.mark.parametrize("key", CREDENTIAL_KEYS)
def test_every_credential_key_style_is_refused(key):
    assert credential(key) and credential(f"metadata.{key}") and credential(f"metadata.{key}.x")


@pytest.mark.parametrize("key", BENIGN_KEYS)
def test_benign_neighbors_of_credential_words_stay_publishable(key):
    assert not credential(key) and not credential(f"metadata.{key}")


@pytest.mark.parametrize("path", ["metadata.APIKey", "metadata.cvv2", "metadata.apikey"])
def test_a_newly_covered_credential_path_cannot_be_marked(path):
    data = files("butlers.knowledge_read").joinpath("projection.toml").read_text()
    with pytest.raises(ManifestError, match="unsafe identifier mark"):
        load_manifest(data.replace("metadata.external_ref", path, 1).encode())


# Task 6.1: a credential-named JSON path cannot be marked dlp = "identifier" (which would skip
# the entropy rule) in any key style. The DB-side twin, which keeps such leaves out of
# json_fields_public, is tests/migrations/test_public_projection_source.py.
@pytest.mark.parametrize(
    "path",
    [
        "metadata.api_key",
        "metadata.apiKey",
        "metadata.api-key",
        "metadata.client_secret",
        "metadata.clientSecret",
        "metadata.Client-Secret",
        "metadata.portal.password",
        "metadata.session-cookie",
    ],
)
def test_a_credential_json_path_cannot_be_marked_in_any_key_style(path):
    data = files("butlers.knowledge_read").joinpath("projection.toml").read_text()
    assert "metadata.external_ref" in data
    with pytest.raises(ManifestError, match="unsafe identifier mark"):
        load_manifest(data.replace("metadata.external_ref", path, 1).encode())


def test_credential_guard_has_a_type_consistent_control():
    data = files("butlers.knowledge_read").joinpath("projection.toml").read_text()
    # Change both the selected column and its declared type key. The only violated
    # boundary is the credential name, not a later missing/type declaration error.
    assert data.count('"state"') == 6
    with pytest.raises(ManifestError, match="forbidden column"):
        load_manifest(data.replace('"state"', '"password"', 2).encode())
    assert (
        "state"
        in next(
            t for t in load_manifest(data.encode()).tables if t.source == "mcp_surface.controls"
        ).columns
    )


def test_marks_and_entity_flags_cannot_expand_privacy():
    data = files("butlers.knowledge_read").joinpath("projection.toml").read_text()
    cases = (
        ("metadata.external_ref", "metadata.password", "unsafe identifier mark"),
        ('"deleted" = [false]', '"deleted" = [true]', "entity privacy"),
        ('"tombstoned" = [false]', '"tombstoned" = [true]', "episode privacy"),
        ('"deleted" = [false]', '"deleted" = ["false"]', "literal type"),
    )
    for old, new, reason in cases:
        assert old in data
        with pytest.raises(ManifestError, match=reason):
            load_manifest(data.replace(old, new, 1).encode())
    assert load_manifest(data.encode()).tables


def test_proposals_domain_is_exactly_the_payload_free_primary_status_source():
    import tomllib

    data = files("butlers.knowledge_read").joinpath("projection.toml").read_bytes()
    proposal = next(
        t
        for t in tomllib.loads(data.decode())["table"]
        if t["source"] == "relationship.external_fact_proposals"
    )
    import copy

    for field, value, reason in (
        ("source", "relationship.entity_facts", "excluded schema/domain"),
        ("source", "general.external_fact_proposals", "excluded schema/domain"),
        ("domain", "relationship", "excluded schema/domain"),
        (
            "columns",
            ["proposal_id", "state", "decided_at", "created_at"],
            "canonical status columns",
        ),
        ("row_filter", {"state": ["applied"]}, "canonical status columns"),
    ):
        # Append a modified single entry to a tiny document so policy validation,
        # not duplicate-source detection or graph completeness, is the first seam.
        mutated = copy.deepcopy(proposal)
        mutated[field] = value
        if field == "columns":
            mutated["types"]["created_at"] = "timestamp with time zone"
        from unittest.mock import patch

        with patch(
            "butlers.knowledge_read.manifest.tomllib.loads",
            return_value={"version": 1, "table": [mutated]},
        ):
            with pytest.raises(ManifestError, match=reason):
                load_manifest(data)
    assert load_manifest(data).tables


def _packaged() -> str:
    return files("butlers.knowledge_read").joinpath("projection.toml").read_text()


def test_every_packaged_column_has_a_publishable_class():
    manifest = load_manifest()
    for table in manifest.tables:
        assert tuple(c for c, _ in table.classes) == table.columns
        assert {k for _, k in table.classes} <= {
            "personal_record",
            "third_party_content",
            "system",
        }


def test_column_class_is_required():
    data = _packaged().replace('"id" = "system", ', "", 1)
    with pytest.raises(ManifestError, match="every column needs exactly one class"):
        load_manifest(data.encode())


def test_unknown_column_class_is_refused():
    data = _packaged().replace('"system"', '"public"', 1)
    with pytest.raises(ManifestError, match="unknown class"):
        load_manifest(data.encode())


@pytest.mark.parametrize("klass", ["credential", "third_party_pii"])
def test_unpublishable_column_classes_are_refused(klass):
    data = _packaged().replace('"system"', f'"{klass}"', 1)
    with pytest.raises(ManifestError, match="never publishable"):
        load_manifest(data.encode())


@pytest.mark.parametrize("value", [["x"], {"a": "b"}, 7])
def test_non_string_column_class_is_a_manifest_error(value):
    raw = tomllib.loads(_packaged())
    raw["table"][0]["classes"]["id"] = value
    with pytest.raises(ManifestError, match="unknown class"):
        _parse_manifest(raw)


def test_class_for_unpublished_column_is_refused_without_required_classes():
    raw = tomllib.loads(_packaged())
    raw["table"][0]["classes"] = {"not_a_column": "system"}
    with pytest.raises(ManifestError, match="class for unpublished column"):
        _parse_manifest(raw)


def test_search_vector_class_matches_its_content_class():
    checked = 0
    for table in load_manifest().tables:
        classes = dict(table.classes)
        if "search_vector" in classes:
            assert classes["search_vector"] == classes["content"], table.source
            checked += 1
    assert checked >= 6
