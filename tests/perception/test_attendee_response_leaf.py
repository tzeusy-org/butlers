"""The ``attendee_response`` leaf is accepted and refused identically in Python and SQL.

bu-5ii4gj.8.1 S2. The predicate language is mirrored in ``conditions/predicate.py`` and
``perception_private.valid_predicate`` (installed by ``scripts/init-db.sql`` and applied by
core_392). One shared case table runs through both validators in both directions; a predicate
one accepts and the other refuses is a registration the store would later reject (or the reverse).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from butlers.conditions.predicate import PredicateError, validate
from tests.perception.test_perception_postgres import prepared_database

pytestmark = [pytest.mark.integration, pytest.mark.db]

_SPEC = importlib.util.spec_from_file_location(
    "core_392", Path("alembic/versions/core/core_392_attendee_response_predicate.py")
)
migration = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(migration)  # type: ignore[union-attr]

EFFECT = "6f1c2f0e-3c1a-4d0e-9a52-0d9a5b0c7e11"
LEAF = {
    "tag": "attendee_response",
    "effect_id": EFFECT,
    "attendee_index": 0,
    "response_in": ["accepted"],
}
OTHER = {"tag": "decision", "subject_id": EFFECT, "outcome": "approved"}

ACCEPTED = {
    "the leaf": LEAF,
    "all four answers": {**LEAF, "response_in": ["accepted", "declined", "tentative", "cancelled"]},
    "the last index": {**LEAF, "attendee_index": 49},
    "inside all": {"tag": "all", "children": [LEAF, OTHER]},
    "inside any": {"tag": "any", "children": [LEAF, {**LEAF, "attendee_index": 1}]},
}
REFUSED = {
    "an unknown answer": {**LEAF, "response_in": ["maybe"]},
    "a needs-action answer": {**LEAF, "response_in": ["needs_action"]},
    "the reset value": {**LEAF, "response_in": ["reset"]},
    "an empty set": {**LEAF, "response_in": []},
    "a repeated answer": {**LEAF, "response_in": ["accepted", "accepted"]},
    "five answers": {
        **LEAF,
        "response_in": ["accepted", "declined", "tentative", "cancelled", "x"],
    },
    "a non-list set": {**LEAF, "response_in": "accepted"},
    "a null answer": {**LEAF, "response_in": [None]},
    "a number answer": {**LEAF, "response_in": [1]},
    "an index past the cap": {**LEAF, "attendee_index": 50},
    "a negative index": {**LEAF, "attendee_index": -1},
    "a string index": {**LEAF, "attendee_index": "0"},
    "a float index": {**LEAF, "attendee_index": 1.5},
    "a whole float index": {**LEAF, "attendee_index": 1.0},
    "a bool index": {**LEAF, "attendee_index": True},
    "a null index": {**LEAF, "attendee_index": None},
    "a missing index": {k: v for k, v in LEAF.items() if k != "attendee_index"},
    "a revision field": {**LEAF, "revision": 1},
    "an extra field": {**LEAF, "comment": "x"},
    "a missing answer set": {k: v for k, v in LEAF.items() if k != "response_in"},
    "a non-uuid effect": {**LEAF, "effect_id": "not-a-uuid"},
    "an upper-case effect": {**LEAF, "effect_id": EFFECT.upper()},
    "a braced effect": {**LEAF, "effect_id": "{" + EFFECT + "}"},
    "an unhyphenated effect": {**LEAF, "effect_id": EFFECT.replace("-", "")},
    "a null effect": {**LEAF, "effect_id": None},
    "too deep": {
        "tag": "all",
        "children": [{"tag": "all", "children": [{"tag": "all", "children": [LEAF]}]}],
    },
}


def _python_accepts(predicate: object) -> bool:
    try:
        validate(predicate)
    except PredicateError:
        return False
    return True


@pytest.fixture(scope="module")
def sql(postgres_container):
    with prepared_database(postgres_container) as (_, engine):

        def accepts(predicate: object) -> bool:
            with engine.connect() as connection:
                try:
                    value = connection.execute(
                        text("SELECT perception_private.valid_predicate(CAST(:p AS jsonb))"),
                        {"p": json.dumps(predicate)},
                    ).scalar_one()
                except Exception:  # a malformed uuid cast raises; the store refuses it too
                    return False
                return bool(value)

        yield accepts


def test_the_migration_pins_the_body_the_installer_defines() -> None:
    installer = Path("scripts/init-db.sql").read_text()
    body = re.search(
        r"valid_predicate\(p jsonb,depth integer DEFAULT 0\).*?\$predicate\$(.*?)\$predicate\$",
        installer,
        re.S,
    )
    assert body is not None
    assert hashlib.sha256(body.group(1).encode()).hexdigest() == migration._VALID_PREDICATE_SHA


@pytest.mark.parametrize("name", ACCEPTED)
def test_an_accepted_predicate_is_accepted_by_python_and_sql(name, sql) -> None:
    assert _python_accepts(ACCEPTED[name]), "python"
    assert sql(ACCEPTED[name]), "sql"


@pytest.mark.parametrize("name", REFUSED)
def test_a_refused_predicate_is_refused_by_python_and_sql(name, sql) -> None:
    assert not _python_accepts(REFUSED[name]), "python"
    assert not sql(REFUSED[name]), "sql"
