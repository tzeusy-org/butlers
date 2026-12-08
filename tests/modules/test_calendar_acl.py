"""Sole-writer evaluation of a Google calendar ACL (bu-5ii4gj.10 G2).

The ACL rules are SYNTHETIC, shaped after the public Calendar API v3 Acl resource reference
(``role``, ``scope.{type, value}``); nothing here was recorded from a real account.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from butlers.modules.calendar.acl import (
    ACL_CACHE_KEY,
    ACL_CACHE_TTL,
    evaluate_sole_writer,
    resolve_sole_writer,
)
from butlers.modules.calendar.errors import CalendarRequestError

OWNER = "owner@example.test"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def _rule(role: str, scope_type: str = "user", value: str | None = OWNER) -> dict[str, Any]:
    scope: dict[str, Any] = {"type": scope_type}
    if value is not None:
        scope["value"] = value
    return {"role": role, "scope": scope}


@pytest.mark.parametrize(
    ("label", "rules", "expected", "reason"),
    [
        ("owner only", [_rule("owner")], True, "sole_writer"),
        ("owner address case", [_rule("owner", value="Owner@Example.TEST")], True, "sole_writer"),
        ("owner as writer", [_rule("writer")], True, "sole_writer"),
        (
            "readers beside the owner",
            [
                _rule("owner"),
                _rule("reader", value="friend@example.test"),
                _rule("freeBusyReader", "domain", "example.test"),
                _rule("reader", "default", None),
                _rule("none", value="gone@example.test"),
            ],
            True,
            "sole_writer",
        ),
        (
            "second owner",
            [_rule("owner"), _rule("owner", value="other@example.test")],
            False,
            "other_writer",
        ),
        (
            "second writer",
            [_rule("owner"), _rule("writer", value="other@example.test")],
            False,
            "other_writer",
        ),
        (
            "group writer",
            [_rule("owner"), _rule("writer", "group", "team@example.test")],
            False,
            "other_writer",
        ),
        (
            "domain writer",
            [_rule("owner"), _rule("writer", "domain", "example.test")],
            False,
            "other_writer",
        ),
        (
            "public writer",
            [_rule("owner"), _rule("writer", "default", None)],
            False,
            "other_writer",
        ),
        (
            "the only writer is someone else",
            [_rule("owner", value="x@example.test")],
            False,
            "other_writer",
        ),
        ("no rules", [], False, "no_owner_rule"),
        ("readers only", [_rule("reader")], False, "no_owner_rule"),
        ("owner via a group", [_rule("owner", "group", OWNER)], False, "other_writer"),
        (
            "unknown role",
            [_rule("owner"), _rule("superuser", value="other@example.test")],
            False,
            "unclassified_rule",
        ),
        (
            "unknown scope type",
            [_rule("owner"), _rule("reader", "robot", "bot@example.test")],
            False,
            "unclassified_rule",
        ),
        (
            "rule without a role",
            [_rule("owner"), {"scope": {"type": "user", "value": "a@b.test"}}],
            False,
            "unclassified_rule",
        ),
        ("rule that is not an object", [_rule("owner"), "reader"], False, "unclassified_rule"),
        (
            "user scope without a value",
            [_rule("owner"), _rule("reader", "user", None)],
            False,
            "unclassified_rule",
        ),
    ],
)
def test_sole_writer_table(label, rules, expected, reason) -> None:
    verdict = evaluate_sole_writer(rules, OWNER)
    assert verdict.sole_writer is expected, label
    assert verdict.reason == reason, label
    assert verdict.known is True


def test_an_unknown_owner_address_is_never_a_sole_writer() -> None:
    for owner in (None, "", "   "):
        verdict = evaluate_sole_writer([_rule("owner")], owner)
        assert verdict.sole_writer is False
        assert verdict.reason == "owner_unknown"


def test_the_snapshot_hash_ignores_order_and_ids_and_changes_with_the_rules() -> None:
    first = [_rule("owner"), _rule("reader", value="a@example.test")]
    reordered = [
        {**_rule("reader", value="a@example.test"), "id": "user:a", "etag": "x"},
        {**_rule("owner"), "id": "user:o", "etag": "y"},
    ]
    changed = [_rule("owner"), _rule("writer", value="a@example.test")]
    base = evaluate_sole_writer(first, OWNER).snapshot_hash
    assert evaluate_sole_writer(reordered, OWNER).snapshot_hash == base
    assert evaluate_sole_writer(changed, OWNER).snapshot_hash != base
    assert len(base) == 64 and OWNER not in base


class _Provider:
    def __init__(self, rules: Any = None, error: Exception | None = None) -> None:
        self.rules = rules
        self.error = error
        self.calls = 0

    async def get_calendar_acl(self, *, calendar_id: str) -> list[dict[str, Any]]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.rules


async def test_a_fresh_read_is_cached_and_reused_within_the_ttl() -> None:
    provider = _Provider([_rule("owner")])
    verdict, cache = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=None, now=NOW
    )
    assert verdict.sole_writer is True and cache is not None
    assert provider.calls == 1

    later = NOW + ACL_CACHE_TTL - timedelta(seconds=1)
    again, cache2 = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=cache, now=later
    )
    assert again.sole_writer is True and again.snapshot_hash == verdict.snapshot_hash
    assert provider.calls == 1
    assert cache2 == cache


async def test_a_stale_cache_is_refreshed() -> None:
    provider = _Provider([_rule("owner")])
    _, cache = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=None, now=NOW
    )
    provider.rules = [_rule("owner"), _rule("writer", value="other@example.test")]
    verdict, cache2 = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=cache, now=NOW + ACL_CACHE_TTL
    )
    assert provider.calls == 2
    assert verdict.sole_writer is False and cache2 is not None


@pytest.mark.parametrize(
    "error",
    [
        CalendarRequestError(status_code=403, message="forbidden"),
        CalendarRequestError(status_code=500, message="boom"),
        NotImplementedError("no acl"),
        RuntimeError("network"),
    ],
)
async def test_a_failed_refresh_is_unknown_and_discards_the_cache(error) -> None:
    good = _Provider([_rule("owner")])
    _, cache = await resolve_sole_writer(
        good, calendar_id="cal", owner_email=OWNER, cached=None, now=NOW
    )
    failing = _Provider(error=error)
    verdict, cache2 = await resolve_sole_writer(
        failing,
        calendar_id="cal",
        owner_email=OWNER,
        cached=cache,
        now=NOW + ACL_CACHE_TTL + timedelta(seconds=1),
    )
    assert verdict.known is False and verdict.sole_writer is False
    assert verdict.reason == "unreadable"
    assert cache2 is None


async def test_a_cache_for_another_owner_or_a_malformed_cache_is_not_trusted() -> None:
    provider = _Provider([_rule("owner")])
    _, cache = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=None, now=NOW
    )
    verdict, _ = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email="else@example.test", cached=cache, now=NOW
    )
    assert provider.calls == 2 and verdict.sole_writer is False

    for bad in ({"read_at": "not a time"}, {"sole_writer": True}, "text", 7):
        await resolve_sole_writer(
            provider, calendar_id="cal", owner_email=OWNER, cached=bad, now=NOW
        )
    assert provider.calls == 2 + 4


async def test_a_cache_dated_in_the_future_is_not_trusted() -> None:
    provider = _Provider([_rule("owner")])
    _, cache = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=OWNER, cached=None, now=NOW + timedelta(hours=3)
    )
    await resolve_sole_writer(provider, calendar_id="cal", owner_email=OWNER, cached=cache, now=NOW)
    assert provider.calls == 2


def test_the_cache_key_is_namespaced_in_source_metadata() -> None:
    assert ACL_CACHE_KEY == "acl_sole_writer"
    assert ACL_CACHE_TTL == timedelta(hours=1)


def _google_provider():
    from unittest.mock import AsyncMock

    from butlers.modules.calendar.google import _GoogleOAuthCredentials, _GoogleProvider
    from butlers.modules.calendar.models import CalendarConfig

    return _GoogleProvider(
        CalendarConfig(provider="google", timezone="UTC"),
        _GoogleOAuthCredentials(
            client_id="client-id", client_secret="client-secret", refresh_token="refresh-token"
        ),
    ), AsyncMock


async def test_the_google_provider_reads_every_acl_page() -> None:
    provider, AsyncMock = _google_provider()
    provider._request_google_json = AsyncMock(
        side_effect=[
            {"items": [_rule("owner")], "nextPageToken": "t2"},
            {"items": [_rule("reader", value="a@example.test")]},
        ]
    )
    rules = await provider.get_calendar_acl(calendar_id="a@group.calendar.example")
    assert len(rules) == 2
    first, second = provider._request_google_json.await_args_list
    assert first.args[1] == "/calendars/a%40group.calendar.example/acl"
    assert "pageToken" not in first.kwargs["params"]
    assert second.kwargs["params"]["pageToken"] == "t2"


async def test_the_google_provider_refuses_an_endless_acl() -> None:
    provider, AsyncMock = _google_provider()
    provider._request_google_json = AsyncMock(return_value={"items": [], "nextPageToken": "again"})
    with pytest.raises(CalendarRequestError):
        await provider.get_calendar_acl(calendar_id="cal")


async def test_a_naive_now_is_refused() -> None:
    provider = _Provider([_rule("owner")])
    with pytest.raises(ValueError):
        await resolve_sole_writer(
            provider,
            calendar_id="cal",
            owner_email=OWNER,
            cached=None,
            now=datetime(2026, 12, 8, 12, 0),
        )
    assert provider.calls == 0


@pytest.mark.parametrize("owner", [None, "", "   "])
async def test_an_empty_owner_address_reads_nothing_and_caches_nothing(owner) -> None:
    provider = _Provider([_rule("owner")])
    verdict, cache = await resolve_sole_writer(
        provider, calendar_id="cal", owner_email=owner, cached=None, now=NOW
    )
    assert provider.calls == 0 and cache is None
    assert verdict.known is False and verdict.sole_writer is False
    assert verdict.reason == "owner_unknown"
