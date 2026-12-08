"""An owner's own drag or delete of a Butlers-owned one-off is adopted, not reverted (G3).

REQ-module-calendar-065 (bu-5ii4gj.10 slices R-S4 and gesture S2). Google reports no editor
identity, so an edit on the Butlers calendar can only be called the owner's when the owner is that
calendar's sole writer by its ACL (:mod:`.acl`). Only a one-off native reminder is adopted, and
only a move of its time or a delete: a recurring item, a retitle, or any calendar anyone else can
write takes the revert path of :mod:`.mirror_drift`. An unknown ACL never adopts.

Adopting writes the reminder row through the same code the reminder tools use, one
``owner_edit_adopted`` receipt in ``calendar_action_log`` with the row's ``pre_state``, its
``post_state`` and the hash of the ACL snapshot relied on, and proposes one insight. The receipt is
written ``pending`` first and made ``applied`` only once the row is written, so a crash between
the two is finished by the next pass (the adoption is idempotent: it sets the row to Google's
terms).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from .acl import ACL_CACHE_KEY, SoleWriterVerdict, resolve_sole_writer

logger = logging.getLogger(__name__)

ADOPTED_ACTION = "owner_edit_adopted"
#: The reasons a divergence may carry and still be adopted: a pure move, or a delete.
ADOPTABLE_REASONS = (["moved"], ["deleted"])

_SOURCE_SQL = (
    "SELECT id, metadata FROM calendar_sources WHERE provider = $1 AND calendar_id = $2 "
    "ORDER BY created_at LIMIT 1"
)
_STORE_CACHE_SQL = (
    "UPDATE calendar_sources SET metadata = CASE WHEN $2::text IS NULL "
    "THEN metadata - $3::text "
    "ELSE jsonb_set(metadata, ARRAY[$3::text], $2::text::jsonb, true) END, "
    "updated_at = now() WHERE id = $1"
)
_APPLIED_COUNT_SQL = (
    "SELECT count(*) FROM calendar_action_log WHERE action_type = 'owner_edit_adopted' "
    "AND action_status = 'applied' AND action_payload ->> 'subject_id' = $1"
)


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def adoptable(divergence: dict[str, Any], *, recurrence_rule: Any) -> bool:
    """Whether the edit has the shape that may be adopted (the ACL is asked separately)."""
    if recurrence_rule:
        return False  # a recurring item or a series member is always reverted
    if divergence.get("reasons") not in ADOPTABLE_REASONS:
        return False
    if "moved" in divergence["reasons"]:
        seen = divergence.get("seen") or {}
        try:
            start = datetime.fromisoformat(seen["start"])
            end = datetime.fromisoformat(seen["end"])
        except (KeyError, TypeError, ValueError):
            return False
        return end > start
    return True


async def sole_writer_of(
    pool: Any, provider: Any, calendar_id: str, now: datetime
) -> SoleWriterVerdict:
    """Whether the owner is the only writer of the Butlers calendar, with the ACL cached.

    The cache lives in the calendar source's metadata for at most an hour; a failed refresh
    clears it. Never raises: anything unreadable is an unknown, not-adopting verdict.
    """
    try:
        source = await pool.fetchrow(_SOURCE_SQL, getattr(provider, "name", None), calendar_id)
        if source is None:
            return SoleWriterVerdict(False, False, "no_source")
        metadata = _object(source["metadata"])
        verdict, cache = await resolve_sole_writer(
            provider,
            calendar_id=calendar_id,
            owner_email=metadata.get("account_email"),
            cached=metadata.get(ACL_CACHE_KEY),
            now=now,
        )
        if cache != metadata.get(ACL_CACHE_KEY):
            await pool.execute(
                _STORE_CACHE_SQL,
                source["id"],
                json.dumps(cache) if cache is not None else None,
                ACL_CACHE_KEY,
            )
        return verdict
    except Exception:
        logger.warning("Calendar ACL could not be resolved; not adopting", exc_info=True)
        return SoleWriterVerdict(False, False, "unreadable")


def adoption_payload(
    *,
    subject_id: Any,
    title: str,
    pre_state: dict[str, Any],
    post_state: dict[str, Any],
    divergence: dict[str, Any],
    acl_hash: str | None,
) -> dict[str, Any]:
    return {
        "subject_id": str(subject_id),
        "kind": "reminder",
        "adopted": True,
        "reasons": divergence["reasons"],
        "title": title,
        "start": post_state["start"],
        "pre_state": pre_state,
        "post_state": post_state,
        "acl_snapshot_hash": acl_hash,
    }


async def _receipt_key(pool: Any, subject_id: Any, revision: str) -> str:
    applied = int(await pool.fetchval(_APPLIED_COUNT_SQL, str(subject_id)) or 0)
    return f"owner-edit-adopted:{subject_id}:{applied}:{revision}"


async def write_adoption_receipt(
    pool: Any, *, subject_id: Any, revision: str, payload: dict[str, Any]
) -> Any:
    """The pending receipt, once per revision and occurrence; its id, or ``None`` on a replay."""
    key = await _receipt_key(pool, subject_id, revision)
    return await pool.fetchval(
        "INSERT INTO calendar_action_log "
        "(idempotency_key, action_type, action_status, action_payload, action_result) "
        "VALUES ($1, $2, 'pending', $3::text::jsonb, "
        '\'{"announced": false, "attempts": 0}\'::jsonb) '
        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
        key,
        ADOPTED_ACTION,
        json.dumps(payload),
    )


async def pending_receipt(pool: Any, subject_id: Any, revision: str) -> Any:
    """The id of this revision's receipt while it is still pending (a crashed earlier pass)."""
    key = await _receipt_key(pool, subject_id, revision)
    return await pool.fetchval(
        "SELECT id FROM calendar_action_log WHERE idempotency_key = $1 "
        "AND action_status = 'pending'",
        key,
    )


async def mark_applied(pool: Any, receipt_id: Any) -> None:
    await pool.execute(
        "UPDATE calendar_action_log SET action_status = 'applied', applied_at = now(), "
        "updated_at = now() WHERE id = $1 AND action_status = 'pending'",
        receipt_id,
    )


__all__ = [
    "ADOPTED_ACTION",
    "adoptable",
    "adoption_payload",
    "mark_applied",
    "pending_receipt",
    "sole_writer_of",
    "write_adoption_receipt",
]
