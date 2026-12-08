"""Is the owner the only writer of a calendar? (bu-5ii4gj.10 G2, REQ-module-calendar-065).

Google reports no editor identity, so an owner's own drag of a Butlers-owned event can only be told
from someone else's by the calendar's access control list. The owner is the sole writer when every
rule is a reader (``none``, ``freeBusyReader``, ``reader``) except exactly one ``owner`` or
``writer`` rule whose scope is a user equal to the owner's connected account address. Anything the
module cannot classify, an unreadable list, or an unknown owner address is "not the sole writer":
this answer only ever widens what Butlers does on the owner's behalf, so it fails closed.

The read is cached in the calendar source's metadata for at most :data:`ACL_CACHE_TTL`; a failed
refresh discards the cache instead of keeping a stale "sole writer".
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

ACL_CACHE_KEY = "acl_sole_writer"
ACL_CACHE_TTL = timedelta(hours=1)

_READER_ROLES = frozenset({"none", "freeBusyReader", "reader"})
_WRITER_ROLES = frozenset({"writer", "owner"})
_SCOPE_TYPES = frozenset({"user", "group", "domain", "default"})


@dataclass(frozen=True)
class SoleWriterVerdict:
    """The answer, why, and a digest of the rules it relied on (it holds no plaintext addresses)."""

    sole_writer: bool
    known: bool
    reason: str
    snapshot_hash: str | None = None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _normalized(rule: Any) -> tuple[str, str, str] | None:
    """``(role, scope type, scope value)`` for a classifiable rule, else ``None``."""
    if not isinstance(rule, dict):
        return None
    role = rule.get("role")
    scope = rule.get("scope")
    if role not in _READER_ROLES | _WRITER_ROLES or not isinstance(scope, dict):
        return None
    scope_type = scope.get("type")
    if scope_type not in _SCOPE_TYPES:
        return None
    value = scope.get("value")
    if scope_type == "default":
        value = ""
    elif not isinstance(value, str) or not value.strip():
        return None
    return str(role), str(scope_type), str(value).strip().casefold()


def evaluate_sole_writer(rules: list[Any], owner_email: str | None) -> SoleWriterVerdict:
    """Pure evaluation of one ACL snapshot; see the module docstring for the rule."""
    owner = (owner_email or "").strip().casefold()
    if not owner:
        return SoleWriterVerdict(False, True, "owner_unknown")
    normalized = [_normalized(rule) for rule in rules]
    if any(item is None for item in normalized):
        return SoleWriterVerdict(False, True, "unclassified_rule")
    parsed: list[tuple[str, str, str]] = [item for item in normalized if item is not None]
    snapshot_hash = _digest(json.dumps(sorted(parsed), separators=(",", ":")))
    writers = [item for item in parsed if item[0] in _WRITER_ROLES]
    if not writers:
        return SoleWriterVerdict(False, True, "no_owner_rule", snapshot_hash)
    if len(writers) == 1 and writers[0][1] == "user" and writers[0][2] == owner:
        return SoleWriterVerdict(True, True, "sole_writer", snapshot_hash)
    return SoleWriterVerdict(False, True, "other_writer", snapshot_hash)


def _cache_entry(verdict: SoleWriterVerdict, owner: str, now: datetime) -> dict[str, Any]:
    return {
        "sole_writer": verdict.sole_writer,
        "reason": verdict.reason,
        "snapshot_hash": verdict.snapshot_hash,
        "owner_digest": _digest(owner),
        "read_at": now.astimezone(UTC).isoformat(),
    }


def _from_cache(cached: Any, owner: str, now: datetime) -> SoleWriterVerdict | None:
    """The cached verdict when it is well formed, for this owner, and not stale or future."""
    if not isinstance(cached, dict):
        return None
    try:
        read_at = datetime.fromisoformat(str(cached["read_at"]))
        verdict = cached["sole_writer"]
        reason = cached["reason"]
        owner_digest = cached["owner_digest"]
    except (KeyError, ValueError):
        return None
    if read_at.tzinfo is None or not isinstance(verdict, bool) or not isinstance(reason, str):
        return None
    if owner_digest != _digest(owner) or not (timedelta(0) <= now - read_at < ACL_CACHE_TTL):
        return None
    snapshot_hash = cached.get("snapshot_hash")
    return SoleWriterVerdict(
        verdict, True, reason, snapshot_hash if isinstance(snapshot_hash, str) else None
    )


async def resolve_sole_writer(
    provider: Any,
    *,
    calendar_id: str,
    owner_email: str | None,
    cached: Any,
    now: datetime,
) -> tuple[SoleWriterVerdict, dict[str, Any] | None]:
    """The verdict for one calendar and the cache entry to store (``None`` clears it).

    A cache younger than :data:`ACL_CACHE_TTL` for the same owner is used as is. Otherwise the ACL
    is read; any failure, including a 403 for a role that may not read it, is an unknown verdict
    and clears the cache.
    """
    if now.tzinfo is None:
        raise ValueError("resolve_sole_writer needs a timezone-aware now")
    owner = (owner_email or "").strip().casefold()
    if not owner:
        # No owner address means nothing to compare with: no read, and nothing is cached.
        return SoleWriterVerdict(False, False, "owner_unknown"), None
    hit = _from_cache(cached, owner, now)
    if hit is not None:
        return hit, cached
    try:
        rules = await provider.get_calendar_acl(calendar_id=calendar_id)
    except Exception as exc:
        logger.info("Calendar ACL unreadable (%s); not adopting owner edits", type(exc).__name__)
        return SoleWriterVerdict(False, False, "unreadable"), None
    if not isinstance(rules, list):
        return SoleWriterVerdict(False, False, "unreadable"), None
    verdict = evaluate_sole_writer(rules, owner)
    return verdict, _cache_entry(verdict, owner, now)
