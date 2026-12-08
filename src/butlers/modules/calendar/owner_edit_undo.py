"""``calendar_undo_owner_edit``: the owner's undo of an adopted drag or delete (G3b).

REQ-module-calendar-065. Adopting an owner's move or delete of a one-off native reminder parks one
approvals card whose call is this tool with the adoption's receipt id. Approving it puts the
reminder row back to the receipt's ``pre_state``, but only while the row is still exactly the
receipt's ``post_state``; a reminder the owner changed since is left alone and the card declines
``changed_since_adoption``. The mirror then carries the restored terms to Google: a moved event is
patched back, and a deleted one (whose provider id the adoption forgot) is created again, possibly
under a new id.

Called without an approval for exactly this receipt, the tool never writes: it parks the card (or
returns the one already parked) and answers ``pending``. It is parked directly and never
gate-wrapped, so no standing rule can admit it: every undo is its own decision.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from butlers.modules.approvals.execution_context import get_approval_execution_context

from . import owner_edit
from .invitation_guard import pool_of
from .mirror_drift import iso_seconds
from .reminders import ReminderPreconditionFailed

if TYPE_CHECKING:
    from . import CalendarModule

logger = logging.getLogger(__name__)

UNDO_DECLINED = "undo_declined"
#: Fixed owner-facing text of an approved undo that wrote nothing. The approvals executor records a
#: result carrying ``error`` as a failed execution, so the card never reads as executed.
UNDO_DECLINED_TEXT = {
    "changed_since_adoption": (
        "Undo not applied: the reminder changed after Butlers followed your edit, "
        "so nothing was put back."
    ),
    "not_adopted": "Undo not applied: that edit was not adopted, so there is nothing to undo.",
}

_RECEIPT_SQL = (
    "SELECT id, action_status, action_payload, action_result, "
    "COALESCE(applied_at, created_at) AS adopted_at FROM calendar_action_log "
    "WHERE id = $1 AND action_type = 'owner_edit_adopted'"
)


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _matches_post_state(row: dict[str, Any], post_state: dict[str, Any]) -> str | None:
    """``None`` when the reminder is exactly as the adoption left it, else the decline reason."""
    try:
        same = (
            iso_seconds(row["starts_at"]) == post_state["start"]
            and iso_seconds(row["ends_at"]) == post_state["end"]
            and str(row["status"]) == post_state["status"]
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        same = False
    return None if same else "changed_since_adoption"


async def undo_owner_edit(module: CalendarModule, butler_name: str, *, receipt_id: str) -> dict:
    """Park the undo card (no approval), or run the approved undo (with one)."""
    pool = pool_of(module)
    if pool is None:
        return {"status": "refused", "reason": "database_unavailable"}
    try:
        receipt_uuid = uuid.UUID(str(receipt_id))
        receipt = await pool.fetchrow(_RECEIPT_SQL, receipt_uuid)
    except Exception:
        logger.warning("calendar_undo_owner_edit: receipt unreadable", exc_info=True)
        return {"status": "refused", "reason": "unknown_receipt", "receipt_id": receipt_id}
    if receipt is None:
        return {"status": "refused", "reason": "unknown_receipt", "receipt_id": receipt_id}
    if receipt["action_status"] != "applied":
        return {"status": "refused", "reason": "not_adopted", "receipt_id": receipt_id}

    if _object(receipt["action_result"]).get("undone"):
        return {"status": "already_undone", "receipt_id": receipt_id}
    adopted_at = receipt["adopted_at"]
    if adopted_at is not None and datetime.now(UTC) - adopted_at > owner_edit.UNDO_CARD_TTL:
        # A hard bound: no card is parked, re-parked or run past the window.
        return {"status": "undo_window_closed", "receipt_id": receipt_id}

    approval = get_approval_execution_context(
        tool_name=owner_edit.UNDO_TOOL, tool_args={"receipt_id": str(receipt_id)}
    )
    if approval is None:
        async with pool.acquire() as conn, conn.transaction():
            action_id = await owner_edit.park_undo_card(
                conn, butler_name=butler_name, receipt_id=receipt_uuid
            )
        return {"status": "pending", "action_id": str(action_id), "receipt_id": receipt_id}

    payload = _object(receipt["action_payload"])
    pre, post = _object(payload.get("pre_state")), _object(payload.get("post_state"))
    try:
        reminder_id = uuid.UUID(str(payload["subject_id"]))
        restored = {
            "start_at": datetime.fromisoformat(pre["start"]),
            "end_at": datetime.fromisoformat(pre["end"]),
            "enabled": str(pre.get("status")) != "cancelled",
        }
    except (KeyError, TypeError, ValueError):
        return {"status": "refused", "reason": "receipt_unreadable", "receipt_id": receipt_id}

    async def _mark_undone(conn: Any) -> None:
        await conn.execute(
            "UPDATE calendar_action_log SET action_result = action_result || "
            "'{\"undone\": true}'::jsonb, updated_at = now() WHERE id = $1",
            receipt_uuid,
        )

    try:
        await module._update_native_reminder_event(  # type: ignore[attr-defined]
            reminder_id=reminder_id,
            title=None,
            body=None,
            start_at=restored["start_at"],
            end_at=restored["end_at"],
            timezone=None,
            until_at=None,
            recurrence_rule=None,
            enabled=restored["enabled"],
            in_transaction=_mark_undone,
            precondition=lambda row: _matches_post_state(row, post),
        )
    except ReminderPreconditionFailed as declined:
        return {
            "status": UNDO_DECLINED,
            "reason": declined.reason,
            "error": UNDO_DECLINED_TEXT.get(declined.reason, UNDO_DECLINED_TEXT["not_adopted"]),
            "receipt_id": receipt_id,
        }
    except ValueError:
        return {"status": "refused", "reason": "reminder_gone", "receipt_id": receipt_id}
    return {"status": "undone", "receipt_id": receipt_id, "event_id": str(reminder_id)}


__all__ = ["UNDO_DECLINED", "UNDO_DECLINED_TEXT", "undo_owner_edit"]
