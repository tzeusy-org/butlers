"""Asked for your time: the owner's time-ask ledger on the calendar workspace.

bu-5ii4gj.8 S1, REQ-calendar-time-asks-005. Owner cookie only. The routes list open asks with
their held slots, open an ask and preview three spread slots, place the private holds (offer, copy
delivery only) and withdraw. Provider work (free/busy, hold create and delete) happens on the
butler through three owner-authority tools; this module writes no provider event and sends no
message. A failed read is ``available=false``, never an empty list.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from butlers.api.deps import Db, MCPClientManager, get_mcp_manager
from butlers.api.models import ApiResponse
from butlers.api.owner_control import require_dashboard_owner_control
from butlers.api.pagination import Page, decode_cursor, encode_cursor
from butlers.api.routers.calendar_workspace import _call_mcp_tool
from butlers.modules.calendar.time_asks import OPEN_STATES, render_offer_text

logger = logging.getLogger(__name__)

#: The butler that owns people scheduling and so the ledger.
TIME_ASK_BUTLER = "relationship"

router = APIRouter(
    prefix="/api/calendar/workspace/time-asks",
    tags=["calendar"],
    dependencies=[Depends(require_dashboard_owner_control)],
)

_CURSOR_SCOPE = "calendar-time-asks"
_CONFLICT_REASONS = {
    "version_conflict",
    "not_a_draft",
    "not_open",
    "hold_cap",
    "open_cap",
    "no_slots",
    "in_progress",
    "counterparty_changed",
}


class TimeAskSlot(BaseModel):
    slot_no: int | None = None
    start_at: datetime
    end_at: datetime
    timezone: str
    hold_state: str | None = None
    lost_reason: str | None = None


class TimeAskItem(BaseModel):
    id: UUID
    state: str
    counterparty_name: str
    duration_minutes: int
    mode: str
    window_start: datetime
    window_end: datetime
    offer_revision: int
    version: int
    hold_expires_at: datetime | None = None
    held: int
    slots: list[TimeAskSlot]
    #: The exact reply the owner copies; present once the ask is offered.
    copy_text: str | None = None


class TimeAskPage(Page[TimeAskItem]):
    #: ``false`` when the ledger could not be read: the strip says "Asks unavailable".
    available: bool = True


class TimeAskResult(BaseModel):
    """A preview, an offer or a withdrawal. ``state`` is ``draft`` until every hold is placed."""

    available: bool = True
    ask_id: UUID | None = None
    state: str | None = None
    version: int | None = None
    slot_set_digest: str | None = None
    hold_expires_at: datetime | None = None
    slots: list[TimeAskSlot] = Field(default_factory=list)
    copy_text: str | None = None
    #: ``hold_failed`` when some hold could not be placed: nothing was offered and a retry only
    #: places the missing ones.
    reason: str | None = None
    released: int | None = None
    pending: int | None = None


class OpenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    counterparty_entity_id: UUID
    duration_minutes: int
    window_start: datetime
    window_end: datetime
    mode: Literal["call", "in_person", "unspecified"] = "unspecified"
    constraints: dict[str, Any] | None = None
    #: Refresh this draft instead of opening a new ask.
    ask_id: UUID | None = None


class OfferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot_set_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    version: int = Field(ge=1)
    #: Only ``copy`` exists in this slice: the owner pastes the text; nothing is sent.
    delivery: Literal["copy"] = "copy"


class WithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


def _slot(raw: dict[str, Any]) -> TimeAskSlot:
    return TimeAskSlot(
        slot_no=raw.get("slot_no"),
        start_at=raw["start_at"],
        end_at=raw["end_at"],
        timezone=raw["timezone"],
        hold_state=raw.get("hold_state"),
        lost_reason=raw.get("lost_reason"),
    )


def _result(raw: dict[str, Any]) -> TimeAskResult:
    """Map a tool answer to the route's body, or to the HTTP error it implies."""
    status = raw.get("status")
    if status == "refused":
        reason = str(raw.get("reason") or "refused")
        code = 409 if reason in _CONFLICT_REASONS else 422
        detail: dict[str, Any] = {"reason": reason}
        if raw.get("oldest_open"):
            detail["oldest_open"] = raw["oldest_open"]
        raise HTTPException(status_code=code, detail=detail)
    if status == "stale":
        # The calendar moved since the owner looked: nothing was written; show the new slots.
        raise HTTPException(
            status_code=409,
            detail={
                "reason": "stale",
                "slot_set_digest": raw.get("slot_set_digest"),
                "version": raw.get("version"),
                "slots": raw.get("slots", []),
            },
        )
    if status not in ("ok", "draft"):
        raise HTTPException(status_code=502, detail={"reason": "time_ask_tool_error"})
    ask_id = raw.get("ask_id")
    return TimeAskResult(
        available=bool(raw.get("available", True)),
        ask_id=UUID(ask_id) if ask_id else None,
        state=raw.get("state") or ("draft" if status == "draft" else None),
        version=raw.get("version"),
        slot_set_digest=raw.get("slot_set_digest"),
        hold_expires_at=raw.get("hold_expires_at"),
        slots=[_slot(s) for s in raw.get("slots", [])],
        copy_text=raw.get("copy_text"),
        reason=raw.get("reason"),
        released=raw.get("released"),
        pending=raw.get("pending"),
    )


def _pool(db: Any) -> Any:
    try:
        return db.pool(TIME_ASK_BUTLER)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="time_ask_butler_unavailable") from exc


@router.get("", response_model=ApiResponse[TimeAskPage])
async def list_time_asks(
    db: Db,
    limit: int = Query(25, ge=1, le=100),
    cursor: str | None = Query(None),
    include_closed: bool = Query(False),
) -> ApiResponse[TimeAskPage]:
    """Open asks (newest first) with their current slots and held count."""
    position = (
        decode_cursor(cursor, (datetime, UUID), scope=_CURSOR_SCOPE) if cursor is not None else None
    )
    try:
        pool = db.pool(TIME_ASK_BUTLER)
        rows = await pool.fetch(
            "SELECT a.id, a.state, a.duration_minutes, a.mode, a.window_start, a.window_end,"
            " a.offer_revision, a.version, a.hold_expires_at, a.created_at, e.canonical_name"
            " FROM calendar_time_asks a JOIN public.entities e ON e.id = a.counterparty_entity_id"
            " WHERE ($1::boolean OR a.state = ANY($2::text[]))"
            " AND ($3::timestamptz IS NULL OR (a.created_at, a.id) < ($3, $4::uuid))"
            " ORDER BY a.created_at DESC, a.id DESC LIMIT $5",
            include_closed,
            list(OPEN_STATES),
            position[0] if position else None,
            position[1] if position else None,
            limit + 1,
        )
        page_rows = rows[:limit]
        slot_rows = (
            await pool.fetch(
                "SELECT s.ask_id, s.slot_no, s.start_at, s.end_at, s.timezone, s.hold_state,"
                " s.lost_reason FROM calendar_time_ask_slots s"
                " JOIN calendar_time_asks a ON a.id = s.ask_id"
                " AND a.offer_revision = s.offer_revision"
                " WHERE s.ask_id = ANY($1::uuid[]) ORDER BY s.ask_id, s.slot_no",
                [r["id"] for r in page_rows],
            )
            if page_rows
            else []
        )
    except (asyncpg.PostgresError, HTTPException, KeyError, RuntimeError):
        logger.warning("time-ask ledger read failed", exc_info=True)
        return ApiResponse[TimeAskPage](
            data=TimeAskPage(items=[], limit=limit, available=False, sources_degraded=["time asks"])
        )
    by_ask: dict[UUID, list[Any]] = {}
    for slot in slot_rows:
        by_ask.setdefault(slot["ask_id"], []).append(slot)
    items: list[TimeAskItem] = []
    for row in page_rows:
        slots = by_ask.get(row["id"], [])
        payload = [
            TimeAskSlot(
                slot_no=s["slot_no"],
                start_at=s["start_at"],
                end_at=s["end_at"],
                timezone=s["timezone"],
                hold_state=s["hold_state"],
                lost_reason=s["lost_reason"],
            )
            for s in slots
        ]
        copy_text = None
        if row["state"] == "offered" and payload:
            copy_text = render_offer_text(
                row["canonical_name"].split()[0],
                [
                    {
                        "start_at": s.start_at.isoformat(),
                        "end_at": s.end_at.isoformat(),
                        "timezone": s.timezone,
                    }
                    for s in payload
                ],
                row["duration_minutes"],
            )
        items.append(
            TimeAskItem(
                id=row["id"],
                state=row["state"],
                counterparty_name=row["canonical_name"],
                duration_minutes=row["duration_minutes"],
                mode=row["mode"],
                window_start=row["window_start"],
                window_end=row["window_end"],
                offer_revision=row["offer_revision"],
                version=row["version"],
                hold_expires_at=row["hold_expires_at"],
                held=sum(1 for s in payload if s.hold_state == "placed"),
                slots=payload,
                copy_text=copy_text,
            )
        )
    next_cursor = None
    if len(rows) > limit and page_rows:
        last = page_rows[-1]
        next_cursor = encode_cursor((last["created_at"], last["id"]), scope=_CURSOR_SCOPE)
    return ApiResponse[TimeAskPage](
        data=TimeAskPage(items=items, next_cursor=next_cursor, limit=limit)
    )


@router.post("", response_model=ApiResponse[TimeAskResult])
async def open_time_ask(
    body: OpenRequest, db: Db, mgr: MCPClientManager = Depends(get_mcp_manager)
) -> ApiResponse[TimeAskResult]:
    """Open an ask (or refresh a draft) and preview three spread slots with the copy text."""
    _pool(db)
    raw = await _call_mcp_tool(
        mgr,
        TIME_ASK_BUTLER,
        "calendar_time_ask_preview",
        {
            "counterparty_entity_id": str(body.counterparty_entity_id),
            "duration_minutes": body.duration_minutes,
            "window_start": body.window_start.astimezone(UTC).isoformat(),
            "window_end": body.window_end.astimezone(UTC).isoformat(),
            "mode": body.mode,
            "constraints": body.constraints,
            "ask_id": str(body.ask_id) if body.ask_id else None,
        },
    )
    return ApiResponse[TimeAskResult](data=_result(raw))


@router.post("/{ask_id}/offer", response_model=ApiResponse[TimeAskResult])
async def offer_time_ask(
    ask_id: UUID,
    body: OfferRequest,
    db: Db,
    mgr: MCPClientManager = Depends(get_mcp_manager),
) -> ApiResponse[TimeAskResult]:
    """Place the private holds for the previewed slots; copy delivery only.

    A calendar that changed since the preview answers 409 with the new slots and writes nothing.
    A hold that fails leaves the ask a draft (``reason="hold_failed"``): nothing is offered, and a
    retry places only the missing ones.
    """
    _pool(db)
    raw = await _call_mcp_tool(
        mgr,
        TIME_ASK_BUTLER,
        "calendar_time_ask_offer",
        {"ask_id": str(ask_id), "slot_set_digest": body.slot_set_digest, "version": body.version},
    )
    return ApiResponse[TimeAskResult](data=_result(raw))


@router.post("/{ask_id}/withdraw", response_model=ApiResponse[TimeAskResult])
async def withdraw_time_ask(
    ask_id: UUID,
    body: WithdrawRequest,
    db: Db,
    mgr: MCPClientManager = Depends(get_mcp_manager),
) -> ApiResponse[TimeAskResult]:
    """Withdraw an open ask and release its holds; a delete that fails stays ``pending``."""
    _pool(db)
    raw = await _call_mcp_tool(
        mgr,
        TIME_ASK_BUTLER,
        "calendar_time_ask_withdraw",
        {"ask_id": str(ask_id), "version": body.version},
    )
    return ApiResponse[TimeAskResult](data=_result(raw))
