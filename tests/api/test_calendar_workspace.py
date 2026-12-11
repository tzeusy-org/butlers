"""Tests for calendar workspace API endpoints.

Condensed to 3 tests (bu-2yw2d) from 10 (bu-egmz6).

Keeps: required-params validation (422), workspace read structure, sync trigger count.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastmcp.exceptions import ToolError

from butlers.api.db import DatabaseManager
from butlers.api.deps import ButlerUnreachableError, MCPClientManager, get_db, get_mcp_manager


def _audit_row(
    *,
    action_type: str = "workspace_user_create",
    action_status: str = "applied",
    source_butler: str | None = None,
    source_session_id: str | None = None,
    request_id: str | None = None,
    origin_ref: str | None = None,
) -> dict:
    now = datetime.now(tz=UTC)
    return {
        "id": uuid4(),
        "idempotency_key": f"key-{uuid4()}",
        "request_id": request_id,
        "action_type": action_type,
        "action_status": action_status,
        "origin_ref": origin_ref,
        "action_payload": {"title": "Test event", "start_at": "2026-06-20T10:00:00Z"},
        "error": None,
        "created_at": now,
        "updated_at": now,
        "applied_at": now if action_status == "applied" else None,
        "source_butler": source_butler,
        "source_session_id": source_session_id,
    }


def _count_row(count: int) -> dict:
    return {"count": count}


pytestmark = pytest.mark.unit


def _mock_mcp_result(payload: object) -> object:
    block = MagicMock()
    block.text = json.dumps(payload)
    result = MagicMock()
    result.content = [block]
    return result


def _workspace_event_row(
    *,
    lane: str,
    source_key: str,
    source_kind: str,
    butler_name: str | None,
    calendar_id: str | None = None,
    metadata: dict | None = None,
) -> dict:
    start = datetime(2026, 2, 22, 14, 0, tzinfo=UTC)
    end = datetime(2026, 2, 22, 15, 0, tzinfo=UTC)
    synced_at = datetime.now(tz=UTC)
    return {
        "instance_id": uuid4(),
        "source_id": uuid4(),
        "source_key": source_key,
        "source_kind": source_kind,
        "lane": lane,
        "provider": "google" if lane == "user" else "internal",
        "calendar_id": calendar_id,
        "butler_name": butler_name,
        "display_name": source_key,
        "writable": True,
        "source_metadata": {"projection": "test"},
        "event_id": uuid4(),
        "origin_ref": str(uuid4()),
        "origin_instance_ref": str(uuid4()),
        "title": "Calendar item",
        "description": "desc",
        "location": "loc",
        "event_timezone": "UTC",
        "all_day": False,
        "event_status": "confirmed",
        "visibility": "default",
        "recurrence_rule": None,
        "event_metadata": metadata or {},
        "instance_timezone": "UTC",
        "instance_starts_at": start,
        "instance_ends_at": end,
        "instance_status": "confirmed",
        "instance_metadata": {},
        "cursor_name": "provider_sync" if lane == "user" else "projection",
        "last_synced_at": synced_at,
        "last_success_at": synced_at,
        "last_error_at": None,
        "last_error": None,
        "full_sync_required": False,
    }


def _workspace_source_row(
    *,
    source_key: str,
    source_kind: str,
    lane: str,
    butler_name: str | None,
    provider: str,
    calendar_id: str | None = None,
    writable: bool = False,
    metadata: dict | None = None,
) -> dict:
    synced_at = datetime.now(tz=UTC)
    return {
        "source_id": uuid4(),
        "source_key": source_key,
        "source_kind": source_kind,
        "lane": lane,
        "provider": provider,
        "calendar_id": calendar_id,
        "butler_name": butler_name,
        "display_name": source_key,
        "writable": writable,
        "source_metadata": metadata if metadata is not None else {"projection": "test"},
        "cursor_name": "provider_sync" if lane == "user" else "projection",
        "last_synced_at": synced_at,
        "last_success_at": synced_at,
        "last_error_at": None,
        "last_error": None,
        "full_sync_required": False,
    }


def _proposal_row(
    *,
    butler_name: str | None = "general",
    title: str = "Dentist appointment",
    status: str = "pending",
    confidence: float | None = 0.82,
    source_snippet: str | None = "Your appointment is confirmed for Feb 22 at 2pm",
    source_event_id: str | None = "ingest-evt-1",
    entity_ids: list | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict:
    start = start or datetime(2026, 2, 22, 14, 0, tzinfo=UTC)
    end = end or datetime(2026, 2, 22, 15, 0, tzinfo=UTC)
    now = datetime.now(tz=UTC)
    return {
        "proposal_id": uuid4(),
        "butler_name": butler_name,
        "title": title,
        "start_at": start,
        "end_at": end,
        "description": "From your inbox",
        "location": "123 Main St",
        "timezone": "UTC",
        "source_event_id": source_event_id,
        "source_snippet": source_snippet,
        "confidence": confidence,
        "entity_ids": entity_ids if entity_ids is not None else [],
        "status": status,
        "accepted_event_id": None,
        "created_at": now,
        "updated_at": now,
    }


def _overlay_row(
    *,
    butler: str,
    date: str,
    entries: list[dict] | None = None,
    has_entries: bool | None = None,
    envelope_butler: str | None = "__match__",
    generated_at: datetime | None = None,
    cadence_seconds: int = 86400,
    complete: bool | None = None,
    claims: list[dict] | None = None,
) -> dict:
    """Build a ``calendar.v_overlay_contributions`` row (column + JSONB value).

    ``butler`` is the view's hardcoded source column. ``envelope_butler`` is the
    ``value->>'butler'`` field; ``"__match__"`` (default) makes it equal the
    column (the valid case), and an explicit value exercises the mismatch guard.
    """
    payload_entries = entries or []
    payload_butler = butler if envelope_butler == "__match__" else envelope_butler
    value = {
        "butler": payload_butler,
        "date": date,
        "has_entries": (len(payload_entries) > 0) if has_entries is None else has_entries,
        "entries": payload_entries,
    }
    if generated_at is not None:
        value["generated_at"] = generated_at.isoformat()
        value["cadence_seconds"] = cadence_seconds
    if complete is not None:
        value["complete"] = complete
    if claims is not None:
        value["claims"] = claims
    return {"butler": butler, "key": f"calendar/overlay/{date}", "value": value}


def _build_app(
    app,
    *,
    workspace_rows: dict[str, list[dict]] | None = None,
    source_rows: dict[str, list[dict]] | None = None,
    proposal_rows: dict[str, list[dict]] | None = None,
    proposals_raise: bool = False,
    overlay_rows: dict[str, list[dict]] | None = None,
    overlays_raise: bool = False,
    proposals_failed: list[str] | None = None,
    overlays_failed: list[str] | None = None,
    entity_link_rows: dict[str, list[dict]] | None = None,
    entity_people_failed: list[str] | None = None,
    workspace_failed: list[str] | None = None,
    sources_failed: list[str] | None = None,
    mcp_clients: dict[str, AsyncMock] | None = None,
    calendar_butlers: list[str] | None = None,
) -> tuple:
    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.butler_names = ["general", "relationship"]
    mock_db.butlers_with_module = MagicMock(return_value=calendar_butlers)

    def _scan(rows_map: dict[str, list[dict]] | None, butler_names) -> dict[str, list[dict]]:
        rows_to_scan = rows_map or {}
        if butler_names is not None:
            rows_to_scan = {k: v for k, v in rows_to_scan.items() if k in butler_names}
        return rows_to_scan

    async def _fan_out(query: str, args=(), butler_names=None):
        if "FROM calendar.v_overlay_contributions" in query:
            if overlays_raise:
                raise RuntimeError('relation "calendar.v_overlay_contributions" does not exist')
            return _scan(overlay_rows, butler_names)
        if "FROM calendar_event_proposals AS p" in query:
            if proposals_raise:
                # Simulate the table being absent / query failing for every
                # schema. The real fan_out isolates this per-butler, but a
                # top-level raise must also fail open (empty entries, no 500).
                raise RuntimeError('relation "calendar_event_proposals" does not exist')
            return _scan(proposal_rows, butler_names)
        if "FROM calendar_event_entities ee" in query:
            return _scan(entity_link_rows, butler_names)
        if "FROM calendar_event_instances AS i" in query:
            return _scan(workspace_rows, butler_names)
        if "FROM calendar_sources AS s" in query:
            return _scan(source_rows, butler_names)
        return {}

    async def _fan_out_with_status(query: str, args=(), butler_names=None, deadline_seconds=None):
        # Each fan-out surface reports only its own simulated failures so the
        # honesty flags stay independent: ``entity_people_failed`` flips
        # ``people_source_available`` (bu-qs64f); ``workspace_failed`` flips
        # ``entries_source_available`` (bu-yjfk2). A failure on the wrong query
        # would conflate the two signals. ``sources_failed`` flips
        # ``sources_available`` (bu-sn71y) on the calendar_sources fan-out.
        if "FROM calendar_event_entities ee" in query:
            failed = list(entity_people_failed or [])
        elif "FROM calendar_event_instances AS i" in query:
            failed = list(workspace_failed or [])
        elif "FROM calendar_sources AS s" in query:
            failed = list(sources_failed or [])
        elif "FROM calendar_event_proposals AS p" in query:
            failed = list(proposals_failed or [])
        elif "FROM calendar.v_overlay_contributions" in query:
            failed = list(overlays_failed or [])
        else:
            failed = []
        return await _fan_out(query, args, butler_names), failed

    mock_db.fan_out_with_status = AsyncMock(side_effect=_fan_out_with_status)

    mock_mgr = AsyncMock(spec=MCPClientManager)
    mcp_map = mcp_clients or {}

    async def _get_client(name: str):
        return mcp_map[name]

    mock_mgr.get_client = AsyncMock(side_effect=_get_client)

    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_mcp_manager] = lambda: mock_mgr
    return app, mock_db, mock_mgr


# ---------------------------------------------------------------------------
# 422 when required params missing
# ---------------------------------------------------------------------------


async def test_workspace_requires_view_start_and_end(app):
    app, _, _ = _build_app(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace")
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Workspace read — returns entries + source_freshness + lanes
# ---------------------------------------------------------------------------


async def test_workspace_returns_entries_and_source_freshness(app):
    source_key = "provider:google:primary"
    user_row = _workspace_event_row(
        lane="user",
        source_key=source_key,
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event", "provider_event_id": "evt-1"},
    )
    app, _, _ = _build_app(app, workspace_rows={"general": [user_row]})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["entries"]) == 1
    entry = body["entries"][0]
    assert entry["view"] == "user"
    # bu-jemrk: ``event_id`` (calendar_events.id) is propagated distinctly from
    # the per-instance ``entry_id`` so the meeting-prep rail keys on the right id.
    assert entry["event_id"] == str(user_row["event_id"])
    assert entry["event_id"] != entry["entry_id"]
    # Regression guard (bu-99m0s): the v1 read-model strictly reads
    # ``origin_instance_ref`` from every workspace row, so it must round-trip
    # into the entry metadata rather than raising KeyError -> HTTP 500.
    assert entry["metadata"]["origin_instance_ref"] == user_row["origin_instance_ref"]
    assert len(body["source_freshness"]) == 1
    # No linked-people rows configured → empty list, resolution ran cleanly.
    assert entry["linked_people"] == []
    assert body["people_source_available"] is True


# ---------------------------------------------------------------------------
# Linked people hydration on existing events (bu-qs64f)
# ---------------------------------------------------------------------------


async def test_workspace_hydrates_linked_people_on_existing_events(app):
    """Regular workspace rows carry resolved linked people from the junction."""
    source_key = "provider:google:primary"
    user_row = _workspace_event_row(
        lane="user",
        source_key=source_key,
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    event_id = user_row["event_id"]
    ada = uuid4()
    grace = uuid4()
    # Junction rows (calendar_event_entities ⨝ public.entities) for this event.
    entity_link_rows = {
        "general": [
            {"event_id": event_id, "entity_id": ada, "canonical_name": "Ada Lovelace"},
            {"event_id": event_id, "entity_id": grace, "canonical_name": "Grace Hopper"},
        ]
    }
    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [user_row]},
        entity_link_rows=entity_link_rows,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["people_source_available"] is True
    people = body["entries"][0]["linked_people"]
    assert [p["display_label"] for p in people] == ["Ada Lovelace", "Grace Hopper"]
    assert {p["entity_id"] for p in people} == {str(ada), str(grace)}


async def test_workspace_linked_people_missing_name_falls_back_to_unknown(app):
    """A link to a tombstoned/missing entity still surfaces (label 'Unknown')."""
    user_row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    ghost = uuid4()
    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [user_row]},
        entity_link_rows={
            "general": [
                {"event_id": user_row["event_id"], "entity_id": ghost, "canonical_name": None}
            ]
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )
    assert resp.status_code == 200
    people = resp.json()["data"]["entries"][0]["linked_people"]
    assert people == [{"entity_id": str(ghost), "display_label": "Unknown"}]


async def test_workspace_linked_people_degraded_flag_on_resolution_failure(app):
    """When the entity-resolution query fails for a schema, the flag flips false."""
    user_row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [user_row]},
        entity_link_rows={"general": []},
        entity_people_failed=["general"],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )
    assert resp.status_code == 200
    body = resp.json()["data"]
    # People are never silently dropped — the entry renders, but the honest
    # degraded flag tells the FE resolution failed (show "people unavailable").
    assert body["people_source_available"] is False
    assert body["entries"][0]["linked_people"] == []
    # The events fan-out itself was clean, so entries_source_available stays true
    # — the two honesty signals are independent.
    assert body["entries_source_available"] is True


async def test_workspace_read_clean_reports_entries_source_available(app):
    """A clean events fan-out sets entries_source_available=true (default)."""
    user_row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    app, _, _ = _build_app(app, workspace_rows={"general": [user_row]})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )
    assert resp.status_code == 200
    assert resp.json()["data"]["entries_source_available"] is True


async def test_workspace_read_partial_fan_out_failure_flags_degraded(app):
    """A partial events fan-out failure silently drops the failed schema's
    entries, so entries_source_available must be false rather than let a short
    grid read as an honest empty window (bu-yjfk2)."""
    user_row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [user_row]},
        calendar_butlers=["general", "relationship"],
        workspace_failed=["relationship"],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )
    assert resp.status_code == 200
    body = resp.json()["data"]
    # The responding schema's entry still renders ...
    assert len(body["entries"]) == 1
    # ... but the grid is honestly flagged incomplete.
    assert body["entries_source_available"] is False


async def test_workspace_read_partial_sources_fan_out_flags_degraded(app):
    """A partial calendar_sources fan-out failure flags sources_available=False on
    the workspace read (independent of the events flag) so source_freshness is not
    read as a complete all-clear (bu-sn71y)."""
    user_row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [user_row]},
        calendar_butlers=["general", "relationship"],
        sources_failed=["relationship"],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["sources_available"] is False
    # The events fan-out was clean, so its independent flag stays true.
    assert body["entries_source_available"] is True


# ---------------------------------------------------------------------------
# Server-side facets + keyset pagination (bu-xr1i95)
# ---------------------------------------------------------------------------


def _paged_event_row(*, idx: int, writable: bool = True) -> dict:
    """A workspace event row at a distinct, strictly-increasing start time."""
    row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event"},
    )
    base = datetime(2026, 2, 22, 9, 0, tzinfo=UTC)
    row["instance_starts_at"] = base + timedelta(hours=idx)
    row["instance_ends_at"] = base + timedelta(hours=idx, minutes=30)
    row["title"] = f"Event {idx}"
    row["writable"] = writable
    return row


def _build_paginating_app(app, *, rows: list[dict]):
    """Build an app whose fan_out mock faithfully simulates keyset pagination.

    The workspace branch sorts rows by ``(starts_at, id)``, applies the keyset
    ``> cursor`` predicate when present, and honors the SQL ``LIMIT`` (always the
    last positional arg) — mirroring what Postgres would do, so the router's
    page slicing / has_more / next_cursor logic is exercised end-to-end.
    """
    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.butler_names = ["general"]
    mock_db.butlers_with_module = MagicMock(return_value=["general"])

    async def _fan_out(query: str, args=(), butler_names=None):
        if "FROM calendar_event_instances AS i" in query:
            data = sorted(rows, key=lambda r: (r["instance_starts_at"], r["instance_id"]))
            if "(i.starts_at, i.id) >" in query:
                cursor_starts, cursor_id = args[-3], args[-2]
                data = [
                    r
                    for r in data
                    if (r["instance_starts_at"], r["instance_id"]) > (cursor_starts, cursor_id)
                ]
            limit = args[-1]
            return {"general": data[:limit]}
        return {}

    async def _fan_out_with_status(query: str, args=(), butler_names=None, deadline_seconds=None):
        return await _fan_out(query, args, butler_names), []

    mock_db.fan_out_with_status = AsyncMock(side_effect=_fan_out_with_status)
    mock_mgr = AsyncMock(spec=MCPClientManager)
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_mcp_manager] = lambda: mock_mgr
    return app, mock_db


_PAGE_PARAMS = {
    "view": "user",
    "start": "2026-02-22T00:00:00Z",
    "end": "2026-02-23T00:00:00Z",
}


async def test_workspace_unknown_status_facet_returns_400(app):
    app, _, _ = _build_app(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace", params={**_PAGE_PARAMS, "status": "bogus"}
        )
    assert resp.status_code == 400


async def test_workspace_unknown_source_type_facet_returns_400(app):
    app, _, _ = _build_app(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace", params={**_PAGE_PARAMS, "source_type": "bogus"}
        )
    assert resp.status_code == 400


async def test_workspace_valid_facets_pass_through(app):
    """Valid facet params are accepted (server-side wiring); 200, not 400."""
    row = _paged_event_row(idx=0)
    app, _ = _build_paginating_app(app, rows=[row])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                **_PAGE_PARAMS,
                "status": "active",
                "source_type": "provider_event",
                "editable": "true",
            },
        )
    assert resp.status_code == 200


async def test_workspace_malformed_cursor_returns_400(app):
    app, _ = _build_paginating_app(app, rows=[])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace", params={**_PAGE_PARAMS, "cursor": "!!not-base64!!"}
        )
    assert resp.status_code == 400


async def test_workspace_keyset_pagination_walks_all_pages_without_overlap(app):
    rows = [_paged_event_row(idx=i) for i in range(5)]
    app, _ = _build_paginating_app(app, rows=rows)

    seen_ids: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Page 1
        resp = await client.get("/api/calendar/workspace", params={**_PAGE_PARAMS, "limit": 2})
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert "total" not in body  # keyset convention: no total
        assert len(body["entries"]) == 2
        assert body["has_more"] is True
        assert isinstance(body["next_cursor"], str) and body["next_cursor"]
        seen_ids += [e["entry_id"] for e in body["entries"]]

        # Page 2 — follows the cursor, strictly-next, no overlap
        resp = await client.get(
            "/api/calendar/workspace",
            params={**_PAGE_PARAMS, "limit": 2, "cursor": body["next_cursor"]},
        )
        body = resp.json()["data"]
        assert len(body["entries"]) == 2
        assert body["has_more"] is True
        page2_ids = [e["entry_id"] for e in body["entries"]]
        assert not (set(page2_ids) & set(seen_ids))  # no overlap
        seen_ids += page2_ids

        # Page 3 — last page
        resp = await client.get(
            "/api/calendar/workspace",
            params={**_PAGE_PARAMS, "limit": 2, "cursor": body["next_cursor"]},
        )
        body = resp.json()["data"]
        assert len(body["entries"]) == 1
        assert body["has_more"] is False
        assert body["next_cursor"] is None
        seen_ids += [e["entry_id"] for e in body["entries"]]

    # Every event surfaced exactly once across the three pages.
    assert len(seen_ids) == 5
    assert len(set(seen_ids)) == 5


def _repeated_title_row(*, idx: int, title: str) -> dict:
    row = _paged_event_row(idx=0)
    row["instance_id"] = uuid4()
    row["instance_starts_at"] = datetime(2026, 2, 22, 0, 0, tzinfo=UTC) + timedelta(minutes=idx)
    row["instance_ends_at"] = row["instance_starts_at"] + timedelta(minutes=1)
    row["title"] = title
    return row


async def test_workspace_discloses_a_suppressed_same_title_group(app):
    rows = [_repeated_title_row(idx=i, title="Standup") for i in range(25)]
    rows.append(_repeated_title_row(idx=30, title="Dentist"))
    app, _ = _build_paginating_app(app, rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace", params={**_PAGE_PARAMS, "limit": 100})

    body = resp.json()["data"]
    assert [e["title"] for e in body["entries"]] == ["Dentist"]
    (group,) = body["suppressed_groups"]
    assert (group["title"], group["day"], group["count"]) == ("Standup", "2026-02-22", 25)
    assert len(group["entries"]) == 25
    assert body["has_more"] is False


async def test_a_group_at_the_threshold_is_not_suppressed(app):
    rows = [_repeated_title_row(idx=i, title="Standup") for i in range(20)]
    app, _ = _build_paginating_app(app, rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace", params={**_PAGE_PARAMS, "limit": 100})

    body = resp.json()["data"]
    assert len(body["entries"]) == 20
    assert body["suppressed_groups"] == []


async def test_suppression_does_not_hide_that_more_pages_remain(app):
    rows = [_repeated_title_row(idx=i, title="Standup") for i in range(25)]
    rows.append(_repeated_title_row(idx=40, title="Dentist"))
    app, _ = _build_paginating_app(app, rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace", params={**_PAGE_PARAMS, "limit": 25})

    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["suppressed_groups"][0]["count"] == 25
    assert body["has_more"] is True
    assert body["next_cursor"]


async def test_a_page_that_dedup_shrinks_still_reports_the_rows_behind_it(app):
    first = _paged_event_row(idx=0)
    twin = _paged_event_row(idx=0)  # a cross-calendar copy: same title and start, other origin
    twin["instance_starts_at"] = first["instance_starts_at"]
    rows = [first, twin, _paged_event_row(idx=1), _paged_event_row(idx=2)]
    app, _ = _build_paginating_app(app, rows=rows)

    seen: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        cursor = None
        for _ in range(5):
            params = {**_PAGE_PARAMS, "limit": 2}
            if cursor:
                params["cursor"] = cursor
            body = (await client.get("/api/calendar/workspace", params=params)).json()["data"]
            seen += [e["title"] for e in body["entries"]]
            if not body["has_more"]:
                break
            cursor = body["next_cursor"]

    assert "Event 1" in seen and "Event 2" in seen, seen


async def test_workspace_window_selects_events_by_interval_overlap(app):
    app, mock_db = _build_paginating_app(app, rows=[])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get("/api/calendar/workspace", params=_PAGE_PARAMS)

    query = mock_db.fan_out_with_status.await_args_list[0].args[0]
    # An event that starts before the window and ends inside it (Fri 22:00 to Sat 02:00 for a
    # Saturday window) is selected by its end, not only by its start.
    assert "i.starts_at < $2" in query and "i.ends_at > $3" in query


async def test_workspace_editable_facet_filters_server_side(app):
    """The editable facet narrows to writable sources (simulated server-side)."""
    writable = _paged_event_row(idx=0, writable=True)
    read_only = _paged_event_row(idx=1, writable=False)

    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.butler_names = ["general"]
    mock_db.butlers_with_module = MagicMock(return_value=["general"])

    async def _fan_out(query: str, args=(), butler_names=None):
        if "FROM calendar_event_instances AS i" in query:
            data = [writable, read_only]
            # The endpoint passes editable as a bound param; simulate the
            # server-side ``s.writable = $n`` predicate over the projection.
            if "s.writable" in query:
                want = args[-2]  # editable value precedes the trailing LIMIT
                data = [r for r in data if bool(r["writable"]) is bool(want)]
            return {"general": data[: args[-1]]}
        return {}

    async def _fan_out_with_status(query: str, args=(), butler_names=None, deadline_seconds=None):
        return await _fan_out(query, args, butler_names), []

    mock_db.fan_out_with_status = AsyncMock(side_effect=_fan_out_with_status)
    mock_mgr = AsyncMock(spec=MCPClientManager)
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_mcp_manager] = lambda: mock_mgr

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace", params={**_PAGE_PARAMS, "editable": "true"}
        )
    assert resp.status_code == 200
    entries = resp.json()["data"]["entries"]
    assert len(entries) == 1
    assert entries[0]["editable"] is True


# ---------------------------------------------------------------------------
# Proposals lane (view=proposals) — pending-only projection (bu-dn65mb)
# ---------------------------------------------------------------------------


async def test_workspace_proposals_returns_pending_only(app):
    """view=proposals projects pending proposals into proposed_event entries.

    Accepted/dismissed proposals are excluded at the SQL boundary (the query
    carries ``status='pending'``), so the mock returns only the pending rows
    that the WHERE clause would match.  The projected entry must be tagged
    ``source_type=proposed_event``, non-editable, with confidence/source_snippet
    /source_event_id provenance in metadata.
    """
    pending = _proposal_row(
        title="Dentist appointment",
        confidence=0.82,
        source_snippet="confirmed for Feb 22 at 2pm",
        source_event_id="ingest-evt-1",
    )
    app, _, _ = _build_app(app, proposal_rows={"general": [pending]})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "proposals",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert len(body["entries"]) == 1
    entry = body["entries"][0]
    assert entry["view"] == "proposals"
    assert entry["source_type"] == "proposed_event"
    # bu-jemrk: a pending proposal has no backing calendar_events row, so
    # ``event_id`` must be null (the prep rail is hidden for these entries).
    assert entry["event_id"] is None
    assert entry["editable"] is False
    assert entry["title"] == "Dentist appointment"
    assert entry["metadata"]["confidence"] == 0.82
    assert entry["metadata"]["source_snippet"] == "confirmed for Feb 22 at 2pm"
    assert entry["metadata"]["source_event_id"] == "ingest-evt-1"
    # Proposals have no provider sources/lanes.
    assert body["source_freshness"] == []
    assert body["lanes"] == []


async def test_workspace_proposals_fail_open_on_missing_table(app):
    """A missing calendar_event_proposals table degrades to empty, never 500."""
    app, _, _ = _build_app(app, proposals_raise=True)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "proposals",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["source_freshness"] == []
    assert body["lanes"] == []
    # A failed read is not "nothing to review" (bu-5ii4gj.4).
    assert body["proposals_available"] is False


async def _get_proposals(app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(
            "/api/calendar/workspace",
            params={
                "view": "proposals",
                "start": "2026-02-22T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )


async def test_workspace_proposals_healthy_read_is_available_with_no_drops(app):
    app, _, _ = _build_app(app, proposal_rows={"general": [_proposal_row()]})
    body = (await _get_proposals(app)).json()["data"]
    assert body["proposals_available"] is True
    assert body["proposals_dropped_rows"] == 0


async def test_workspace_proposals_partial_schema_failure_is_unavailable(app):
    app, _, _ = _build_app(
        app, proposal_rows={"general": [_proposal_row()]}, proposals_failed=["relationship"]
    )
    body = (await _get_proposals(app)).json()["data"]
    assert len(body["entries"]) == 1  # what did read is still shown
    assert body["proposals_available"] is False


async def test_workspace_proposals_counts_a_malformed_row_instead_of_hiding_it(app):
    bad = _proposal_row()
    bad["start_at"] = None
    app, _, _ = _build_app(app, proposal_rows={"general": [_proposal_row(), bad]})
    body = (await _get_proposals(app)).json()["data"]
    assert len(body["entries"]) == 1
    assert body["proposals_dropped_rows"] == 1


# ---------------------------------------------------------------------------
# Overlays lane (view=overlays) — cached domain-context projection (bu-5m9ve8)
# ---------------------------------------------------------------------------


async def _get_overlays(app, *, start="2026-02-22T00:00:00Z", end="2026-02-23T00:00:00Z"):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(
            "/api/calendar/workspace",
            params={"view": "overlays", "start": start, "end": end},
        )


async def test_workspace_overlays_projects_in_range(app):
    """view=overlays projects cached contributions into overlay_contribution entries.

    Each in-range entry is tagged ``source_type=overlay_contribution``,
    non-editable, with ``kind``/``priority``/``source_butler``/``meta`` in
    metadata, and ``has_domain_context`` is true. Out-of-range envelopes do not
    contribute entries.
    """
    in_range = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[
            {
                "kind": "bill_due",
                "label": "Electric Co",
                "priority": "high",
                "meta": {"amount": 84.2, "currency": "SGD"},
            }
        ],
    )
    out_of_range = _overlay_row(
        butler="finance",
        date="2026-03-15",
        entries=[{"kind": "bill_due", "label": "Future Bill", "priority": "low", "meta": {}}],
    )
    app, _, _ = _build_app(
        app,
        overlay_rows={"finance": [in_range, out_of_range]},
        calendar_butlers=["finance", "travel"],
    )

    # The window covers the SGT date 2026-02-22 (anchored at Asia/Singapore
    # midnight = 2026-02-21T16:00Z). Use a wide UTC window to include it.
    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["has_domain_context"] is True
    assert len(body["entries"]) == 1
    entry = body["entries"][0]
    assert entry["view"] == "overlays"
    assert entry["source_type"] == "overlay_contribution"
    # bu-jemrk: overlay contributions have no backing calendar_events row, so
    # ``event_id`` must be null (no prep rail for synthetic overlay entries).
    assert entry["event_id"] is None
    assert entry["editable"] is False
    assert entry["title"] == "Electric Co"
    assert entry["all_day"] is True
    assert entry["metadata"]["kind"] == "bill_due"
    assert entry["metadata"]["priority"] == "high"
    assert entry["metadata"]["source_butler"] == "finance"
    assert entry["metadata"]["meta"] == {"amount": 84.2, "currency": "SGD"}
    # Overlays are read-only domain context — no provider sources/lanes.
    assert body["source_freshness"] == []
    assert body["lanes"] == []


_OVERLAY_NOW = datetime(2026, 2, 22, 12, 0, tzinfo=UTC)


def _pin_overlay_now(monkeypatch):
    monkeypatch.setattr(_cw, "_overlay_now", lambda: _OVERLAY_NOW)


async def test_workspace_overlays_name_a_stale_producer_and_never_call_its_entries_current(
    app, monkeypatch
):
    """Finance's job last ran 49h ago (cadence 24h): stale, named, and its entries marked."""
    _pin_overlay_now(monkeypatch)
    entry = [{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}]
    stale = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=entry,
        generated_at=_OVERLAY_NOW - timedelta(hours=49),
    )
    fresh = _overlay_row(
        butler="travel",
        date="2026-02-22",
        entries=[{"kind": "departure", "label": "To Tokyo", "priority": "high", "meta": {}}],
        generated_at=_OVERLAY_NOW - timedelta(hours=2),
    )
    app, _, _ = _build_app(
        app, overlay_rows={"finance": [stale, fresh]}, calendar_butlers=["finance", "travel"]
    )

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    body = resp.json()["data"]
    states = {f["butler"]: f for f in body["overlay_freshness"]}
    assert states["finance"]["state"] == "stale"
    assert states["finance"]["stale_since"] is not None
    assert states["travel"]["state"] == "ok"
    assert states["health"]["state"] == "missing" and states["relationship"]["state"] == "missing"
    by_butler = {e["butler_name"]: e for e in body["entries"]}
    assert by_butler["finance"]["metadata"]["stale"] is True
    assert "stale" not in by_butler["travel"]["metadata"]
    assert body["has_domain_context"] is True  # the envelopes exist; they are just not current


async def test_an_incomplete_envelope_is_named_partial_and_its_entries_marked(app, monkeypatch):
    _pin_overlay_now(monkeypatch)
    entry = [{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}]
    partial = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=entry,
        generated_at=_OVERLAY_NOW - timedelta(hours=1),
        complete=False,
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [partial]}, calendar_butlers=["finance"])

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    body = resp.json()["data"]
    assert {f["butler"]: f["state"] for f in body["overlay_freshness"]}["finance"] == "partial"
    assert body["entries"][0]["metadata"]["partial"] is True
    assert "stale" not in body["entries"][0]["metadata"]


async def test_an_overlay_entry_carries_its_claim_key_presence_and_door(app, monkeypatch):
    _pin_overlay_now(monkeypatch)
    entries = [
        {
            "kind": "bill_due",
            "label": "Electric Co",
            "priority": "high",
            "meta": {},
            "claim_key": "finance:bill:b1",
        },
        {"kind": "bill_due", "label": "Water", "priority": "low", "meta": {}},
    ]
    claims = [
        {
            "claim_key": "finance:bill:b1",
            "presence": "reminder",
            "door": {"route": "/butlers/finance", "ref": "b1"},
        }
    ]
    row = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=entries,
        claims=claims,
        generated_at=_OVERLAY_NOW - timedelta(hours=1),
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [row]}, calendar_butlers=["finance"])

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    by_title = {e["title"]: e["metadata"] for e in resp.json()["data"]["entries"]}
    assert by_title["Electric Co"]["claim_key"] == "finance:bill:b1"
    assert by_title["Electric Co"]["claim_presence"] == "reminder"
    assert by_title["Electric Co"]["claim_door"] == {"route": "/butlers/finance", "ref": "b1"}
    assert "claim_key" not in by_title["Water"] and "claim_door" not in by_title["Water"]


async def test_an_envelope_with_no_generated_at_reads_as_stale(app, monkeypatch):
    _pin_overlay_now(monkeypatch)
    old = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}],
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [old]}, calendar_butlers=["finance"])

    body = (await _get_day_briefing(app)).json()["data"]

    assert {f["butler"]: f["state"] for f in body["overlay_freshness"]}["finance"] == "stale"


async def test_a_failed_overlay_read_names_every_contributor_as_failed(app, monkeypatch):
    _pin_overlay_now(monkeypatch)
    app, _, _ = _build_app(app, overlays_raise=True, calendar_butlers=["finance"])

    body = (await _get_day_briefing(app)).json()["data"]

    assert body["overlays_available"] is False
    assert {f["state"] for f in body["overlay_freshness"]} == {"failed"}
    assert {f["butler"] for f in body["overlay_freshness"]} == {
        "education",
        "finance",
        "health",
        "relationship",
        "travel",
    }


async def test_workspace_overlays_fail_open_on_missing_view(app):
    """A missing/unreadable view degrades to empty + has_domain_context=false, never 500."""
    app, _, _ = _build_app(app, overlays_raise=True, calendar_butlers=["finance"])

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["has_domain_context"] is False
    # A failed read is distinct from "no specialist contributed" (bu-5ii4gj.4).
    assert body["overlays_available"] is False


async def test_workspace_overlays_a_failed_reader_schema_is_unavailable(app):
    app, _, _ = _build_app(app, overlays_failed=["finance"], calendar_butlers=["finance"])
    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")
    body = resp.json()["data"]
    assert body["has_domain_context"] is False
    assert body["overlays_available"] is False


async def test_workspace_overlays_no_contributions_is_available_not_degraded(app):
    app, _, _ = _build_app(app, overlay_rows={}, calendar_butlers=["finance"])
    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")
    body = resp.json()["data"]
    assert body["has_domain_context"] is False
    assert body["overlays_available"] is True


async def test_workspace_overlays_butler_mismatch_skipped(app):
    """A row whose value->>'butler' disagrees with the source column is skipped."""
    mismatch = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[{"kind": "bill_due", "label": "Spoofed", "priority": "high", "meta": {}}],
        envelope_butler="travel",
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [mismatch]}, calendar_butlers=["finance"])

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    # Mismatched envelopes contribute no domain context.
    assert body["has_domain_context"] is False


async def test_workspace_overlays_empty_envelope_sets_domain_context(app):
    """An in-range envelope with has_entries=false yields no entries but domain context.

    Honest empty-state: the specialist contributed for the date (even with zero
    domain events), so ``has_domain_context`` is true while ``entries`` is empty.
    """
    empty = _overlay_row(butler="health", date="2026-02-22", entries=[], has_entries=False)
    app, _, _ = _build_app(app, overlay_rows={"health": [empty]}, calendar_butlers=["health"])

    resp = await _get_overlays(app, start="2026-02-21T00:00:00Z", end="2026-02-23T00:00:00Z")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["has_domain_context"] is True


async def test_workspace_user_view_excludes_overlay_contributions(app):
    """Overlay rows never appear in the user view (overlays are a separate lane)."""
    overlay = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}],
    )
    app, _, _ = _build_app(
        app,
        overlay_rows={"finance": [overlay]},
        calendar_butlers=["finance"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-02-21T00:00:00Z",
                "end": "2026-02-23T00:00:00Z",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert all(e["source_type"] != "overlay_contribution" for e in body["entries"])


# ---------------------------------------------------------------------------
# Day-briefing card (GET /day-briefing) — structured "tomorrow at a glance"
# reading the precomputed overlay view, grouped by butler/kind (bu-jj0b3n)
# ---------------------------------------------------------------------------


async def _get_day_briefing(app, *, date="2026-02-22", timezone=None):
    params = {"date": date}
    if timezone is not None:
        params["timezone"] = timezone
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get("/api/calendar/workspace/day-briefing", params=params)


async def test_day_briefing_groups_by_butler_and_kind(app):
    """A populated day returns a structured payload grouped by butler/kind, no LLM."""
    finance = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[
            {
                "kind": "bill_due",
                "label": "Electric Co",
                "priority": "high",
                "meta": {"amount": 84.2, "currency": "SGD"},
            },
            {
                "kind": "subscription_renewal",
                "label": "Spotify",
                "priority": "low",
                "meta": {"amount": 12, "currency": "SGD"},
            },
        ],
    )
    health = _overlay_row(
        butler="health",
        date="2026-02-22",
        entries=[
            {"kind": "appointment", "label": "Dentist", "priority": "high", "meta": {}},
        ],
    )
    # The cached view is read through ONE deterministic pool (the first
    # calendar butler), returning every butler's rows — so both envelopes sit
    # under that single reader key, exactly as the cross-schema UNION view yields.
    app, _, mock_mgr = _build_app(
        app,
        overlay_rows={"finance": [finance, health]},
        calendar_butlers=["finance", "health"],
    )

    resp = await _get_day_briefing(app, date="2026-02-22")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["date"] == "2026-02-22"
    assert body["has_domain_context"] is True
    assert body["has_entries"] is True
    # Flat chip-ready list carries every underlying item.
    assert len(body["entries"]) == 3
    assert all(e["source_type"] == "overlay_contribution" for e in body["entries"])

    # Grouped by butler (sorted), then kind (sorted).
    groups = body["groups"]
    assert [g["source_butler"] for g in groups] == ["finance", "health"]
    finance_group = groups[0]
    assert finance_group["count"] == 2
    assert [k["kind"] for k in finance_group["kinds"]] == ["bill_due", "subscription_renewal"]
    assert finance_group["kinds"][0]["entries"][0]["title"] == "Electric Co"
    health_group = groups[1]
    assert health_group["count"] == 1
    assert health_group["kinds"][0]["kind"] == "appointment"

    # NO per-open LLM call: the day-briefing read never touches MCP.
    mock_mgr.get_client.assert_not_called()


async def test_day_briefing_defaults_to_the_owner_zone_when_no_timezone_is_passed(app, monkeypatch):
    """An LA owner's overlay date is anchored at LA midnight, not Singapore midnight."""
    row = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}],
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [row]}, calendar_butlers=["finance"])
    monkeypatch.setattr(
        _cw, "load_configured_general_timezone", AsyncMock(return_value="America/Los_Angeles")
    )

    resp = await _get_day_briefing(app, date="2026-02-22")

    assert resp.status_code == 200
    [entry] = resp.json()["data"]["entries"]
    assert datetime.fromisoformat(entry["start_at"]) == datetime(2026, 2, 22, 8, 0, tzinfo=UTC)


async def test_day_briefing_falls_back_to_singapore_when_no_zone_was_ever_saved(app, monkeypatch):
    row = _overlay_row(
        butler="finance",
        date="2026-02-22",
        entries=[{"kind": "bill_due", "label": "Electric Co", "priority": "high", "meta": {}}],
    )
    app, _, _ = _build_app(app, overlay_rows={"finance": [row]}, calendar_butlers=["finance"])
    monkeypatch.setattr(_cw, "load_configured_general_timezone", AsyncMock(return_value=None))

    resp = await _get_day_briefing(app, date="2026-02-22")

    [entry] = resp.json()["data"]["entries"]
    assert datetime.fromisoformat(entry["start_at"]) == datetime(2026, 2, 21, 16, 0, tzinfo=UTC)


async def test_day_briefing_honest_empty_state_when_no_contribution(app):
    """No specialist contributed for the date → has_domain_context false, empty groups."""
    app, _, _ = _build_app(app, overlay_rows={}, calendar_butlers=["finance", "health"])

    resp = await _get_day_briefing(app, date="2026-02-22")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["groups"] == []
    assert body["has_domain_context"] is False
    assert body["has_entries"] is False


async def test_day_briefing_empty_envelope_sets_domain_context(app):
    """An in-range envelope with has_entries=false → domain context true, zero entries."""
    empty = _overlay_row(butler="health", date="2026-02-22", entries=[], has_entries=False)
    app, _, _ = _build_app(app, overlay_rows={"health": [empty]}, calendar_butlers=["health"])

    resp = await _get_day_briefing(app, date="2026-02-22")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["groups"] == []
    assert body["has_domain_context"] is True
    assert body["has_entries"] is False


async def test_day_briefing_fail_open_on_missing_view(app):
    """A missing/unreadable view degrades to the empty-state, never HTTP 500."""
    app, _, _ = _build_app(app, overlays_raise=True, calendar_butlers=["finance"])

    resp = await _get_day_briefing(app, date="2026-02-22")

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["entries"] == []
    assert body["groups"] == []
    assert body["has_domain_context"] is False


# ---------------------------------------------------------------------------
# Sync all — triggers each target butler
# ---------------------------------------------------------------------------


async def test_sync_all_triggers_each_target_butler(app, monkeypatch):
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general", "relationship"},
    )
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ],
        "relationship": [
            _workspace_source_row(
                source_key="provider:google:butlers",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="butlers-cal",
                writable=True,
            )
        ],
    }
    general_client = AsyncMock()
    relationship_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "queued-general"})
    )
    relationship_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "queued-relationship"})
    )
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client, "relationship": relationship_client},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert resp.status_code == 202
    data = resp.json()["data"]
    assert data["scope"] == "all"
    assert data["triggered_count"] == 2
    assert {target["status"] for target in data["targets"]} == {"queued"}
    for client in (general_client, relationship_client):
        arguments = client.call_tool.await_args.args[1]
        assert arguments["queue"] is True
        assert "calendar_id" not in arguments


async def test_sync_all_skips_butler_without_calendar_core_group(app, monkeypatch):
    """A butler whose calendar module omits the 'core' tool group (e.g. finance,
    ``groups = ["butler_events"]``) never registers ``calendar_force_sync``.

    The 'all' fan-out must drop such butlers entirely rather than call the
    missing tool: finance is absent from the response targets, its MCP client is
    never even requested, and the healthy target still fires. (bu-4xdno fix 2)
    """
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general"},
    )
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ],
        "finance": [
            _workspace_source_row(
                source_key="provider:google:finance",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="finance-cal",
                writable=True,
            )
        ],
    }
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "queued-general"})
    )
    app, _, mock_mgr = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client},
        # Both schemas hold provider sources; only finance is group-gated.
        calendar_butlers=["general", "finance"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert resp.status_code == 202
    data = resp.json()["data"]
    target_butlers = {t["butler_name"] for t in data["targets"]}
    assert "finance" not in target_butlers
    assert "general" in target_butlers
    assert data["triggered_count"] == 1
    # The gated butler's client is never constructed — it is filtered out
    # before the fan-out, not called-and-caught.
    requested = {call.args[0] for call in mock_mgr.get_client.await_args_list}
    assert "finance" not in requested


async def test_sync_all_target_toolerror_degrades_to_failed(app, monkeypatch):
    """If a target raises ``ToolError`` (e.g. the tool is unregistered), that
    single target degrades to ``status='failed'`` and the endpoint stays 200 —
    one failing source never blows up the aggregate. (bu-4xdno fix 1)
    """
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general", "relationship"},
    )
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ],
        "relationship": [
            _workspace_source_row(
                source_key="provider:google:butlers",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="butlers-cal",
                writable=True,
            )
        ],
    }
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(side_effect=ToolError("Unknown tool: calendar_force_sync"))
    relationship_client = AsyncMock()
    relationship_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "queued-relationship"})
    )
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client, "relationship": relationship_client},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert resp.status_code == 202
    data = resp.json()["data"]
    by_butler = {t["butler_name"]: t for t in data["targets"]}
    assert by_butler["general"]["status"] == "failed"
    assert "calendar_force_sync unavailable" in (by_butler["general"]["error"] or "")
    assert by_butler["relationship"]["status"] == "queued"
    # Only the healthy target counts as triggered.
    assert data["triggered_count"] == 1


async def test_sync_acknowledgement_exposes_coalesced_command_correlation(app, monkeypatch):
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general"},
    )
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result(
            {"status": "queued", "request_id": "existing-command", "coalesced": True}
        )
    )
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["request_id"]
    target = data["targets"][0]
    assert target["butler_name"] == "general"
    assert target["status"] == "queued"
    assert target["request_id"] == "existing-command"
    assert target["coalesced"] is True
    assert target["recovery"] is False
    assert json.loads(target["detail"]) == {
        "status": "queued",
        "request_id": "existing-command",
        "coalesced": True,
    }


async def test_sync_all_unreachable_target_is_reported_without_losing_acknowledgement(
    app, monkeypatch
):
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general"},
    )
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    app, _, mcp_manager = _build_app(app, source_rows=source_rows)
    mcp_manager.get_client = AsyncMock(side_effect=ButlerUnreachableError("general offline"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["triggered_count"] == 0
    assert data["targets"][0]["status"] == "failed"
    assert "general offline" in (data["targets"][0]["error"] or "")
    assert "unreachable" in (data["targets"][0]["error"] or "")
    assert data["targets"][0]["request_id"] is None


def _duplicate_provider_source_rows() -> tuple[dict[str, list[dict]], dict[str, dict]]:
    """Return one logical provider source copied into stale/non-core and core schemas.

    The fixture deliberately preserves Finance's first fan-out position: router
    code must choose an operational owner by capability/freshness, not by map
    iteration order.  Real roster config leaves Finance without the calendar
    ``core`` group while General/Relationship expose ``calendar_force_sync``.
    """
    now = datetime.now(tz=UTC)
    common = {
        "source_key": "provider:google:owner@example.com",
        "source_kind": "provider_event",
        "lane": "user",
        "butler_name": None,
        "provider": "google",
        "calendar_id": "owner@example.com",
        "writable": True,
        "metadata": {"account_email": "owner@example.com"},
    }
    finance = _workspace_source_row(**common)
    finance["last_synced_at"] = None
    finance["last_success_at"] = None
    relationship = _workspace_source_row(**common)
    relationship["last_synced_at"] = now - timedelta(hours=2)
    relationship["last_success_at"] = now - timedelta(hours=2)
    general = _workspace_source_row(**common)
    general["last_synced_at"] = now
    general["last_success_at"] = now
    return (
        {"finance": [finance], "relationship": [relationship], "general": [general]},
        {"finance": finance, "relationship": relationship, "general": general},
    )


async def test_workspace_source_freshness_prefers_fresh_core_owner_over_stale_duplicate(app):
    source_rows, rows = _duplicate_provider_source_rows()
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        calendar_butlers=["finance", "relationship", "general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/calendar/workspace",
            params={
                "view": "user",
                "start": "2026-08-01T00:00:00Z",
                "end": "2026-08-02T00:00:00Z",
            },
        )

    assert response.status_code == 200
    freshness = response.json()["data"]["source_freshness"]
    assert len(freshness) == 1
    assert freshness[0]["source_id"] == str(rows["general"]["source_id"])
    assert freshness[0]["butler_name"] == "general"
    assert freshness[0]["sync_state"] == "fresh"


async def test_meta_prefers_fresh_core_owner_for_duplicate_provider_source(app):
    source_rows, rows = _duplicate_provider_source_rows()
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        calendar_butlers=["finance", "relationship", "general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/calendar/workspace/meta")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert len(payload["connected_sources"]) == 1
    assert payload["connected_sources"][0]["source_id"] == str(rows["general"]["source_id"])
    assert payload["connected_sources"][0]["butler_name"] == "general"
    assert payload["writable_calendars"][0]["butler_name"] == "general"


async def test_sync_all_queues_only_canonical_fresh_core_owner_for_duplicate_provider_source(
    app, monkeypatch
):
    monkeypatch.setattr(
        "butlers.api.routers.calendar_workspace._calendar_core_enabled_butlers",
        lambda: {"general", "relationship"},
    )
    source_rows, _ = _duplicate_provider_source_rows()
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "sync-request"})
    )
    relationship_client = AsyncMock()
    relationship_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "sync-request"})
    )
    app, _, mock_mgr = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client, "relationship": relationship_client},
        calendar_butlers=["finance", "relationship", "general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/api/calendar/workspace/sync", json={"all": True})

    assert response.status_code == 202
    payload = response.json()["data"]
    assert payload["triggered_count"] == 1
    assert len(payload["targets"]) == 1
    assert payload["targets"][0]["butler_name"] == "general"
    assert payload["targets"][0]["status"] == "queued"
    general_client.call_tool.assert_awaited_once()
    tool_name, arguments = general_client.call_tool.await_args.args
    assert tool_name == "calendar_force_sync"
    assert arguments["queue"] is True
    assert arguments["full"] is False
    assert arguments.get("request_id")
    assert "calendar_id" not in arguments
    relationship_client.call_tool.assert_not_awaited()
    requested = {call.args[0] for call in mock_mgr.get_client.await_args_list}
    assert "finance" not in requested


# ---------------------------------------------------------------------------
# Meta — primary resolver + submittable writable calendars (bu-608g8)
# ---------------------------------------------------------------------------


async def test_meta_resolves_primary_from_account_email(app):
    """The primary resolver must identify the primary calendar from DB sources.

    Google's primary calendar has an ``id`` equal to the account email, which
    discovery records in ``metadata.account_email``. The resolver returns that
    calendar_id (not null) without needing a live MCP call.
    """
    account_email = "owner@example.com"
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:owner@example.com",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id=account_email,
                writable=True,
                metadata={"account_email": account_email},
            ),
            _workspace_source_row(
                source_key="provider:google:work",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="work@example.com",
                writable=True,
                metadata={"account_email": account_email},
            ),
        ]
    }
    app, _, _ = _build_app(app, source_rows=source_rows, calendar_butlers=["general"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["primary_calendar_id"] == account_email


async def test_meta_clean_fan_out_reports_sources_available(app):
    """A clean /meta fan-out reports sources_available=True (bu-sn71y)."""
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    app, _, _ = _build_app(app, source_rows=source_rows, calendar_butlers=["general"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    assert resp.json()["data"]["sources_available"] is True


async def test_meta_partial_fan_out_failure_flags_degraded(app):
    """A partial calendar_sources fan-out failure flags sources_available=False
    while the responding schema's sources still surface — no false all-clear
    (bu-sn71y)."""
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        sources_failed=["relationship"],
        calendar_butlers=["general", "relationship"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data["connected_sources"]) == 1  # responding schema still surfaced
    assert data["sources_available"] is False  # ... but honestly flagged incomplete


async def test_meta_writable_calendars_carry_owning_butler(app):
    """User-lane writable calendars must resolve to an owning butler.

    ``s.butler_name`` is NULL for user-lane provider calendars; the owning
    butler is the schema (db_butler) the source lives in. Writable calendars
    must surface that butler so they are submittable, and only submittable
    calendars are returned.
    """
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="owner@example.com",
                writable=True,
                metadata={"account_email": "owner@example.com"},
            )
        ]
    }
    app, _, _ = _build_app(app, source_rows=source_rows, calendar_butlers=["general"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    data = resp.json()["data"]
    writable = data["writable_calendars"]
    assert len(writable) == 1
    assert writable[0]["butler_name"] == "general"
    assert writable[0]["calendar_id"] == "owner@example.com"


# ---------------------------------------------------------------------------
# Mutation response: conflicts and suggested_slots surfaced as first-class fields
# ---------------------------------------------------------------------------


async def test_mutate_user_event_conflict_response_surfaces_conflicts(app):
    """When the MCP tool returns a conflict response, the API surfaces
    ``conflicts`` and ``suggested_slots`` as first-class typed fields on the
    mutation response — not just nested inside the opaque ``result`` dict."""
    conflict_payload = [
        {
            "event_id": "evt-existing",
            "title": "Existing event",
            "start_at": "2026-06-20T10:00:00+00:00",
            "end_at": "2026-06-20T11:00:00+00:00",
            "timezone": "UTC",
        }
    ]
    suggested_slots_payload = [
        {
            "start_at": "2026-06-20T11:00:00+00:00",
            "end_at": "2026-06-20T11:30:00+00:00",
            "timezone": "UTC",
        }
    ]
    mcp_result = {
        "status": "conflict",
        "policy": "suggest",
        "provider": "google",
        "calendar_id": "primary",
        "conflicts": conflict_payload,
        "suggested_slots": suggested_slots_payload,
    }

    mock_client = AsyncMock()
    mock_client.call_tool = AsyncMock(return_value=_mock_mcp_result(mcp_result))

    # status call for projection freshness
    status_client = AsyncMock()
    status_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "ok", "projection_freshness": None})
    )

    async def _get_client(name: str):
        return mock_client

    app, mock_db, mock_mgr = _build_app(app)
    mock_mgr.get_client = AsyncMock(side_effect=_get_client)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/user-events",
            json={
                "butler_name": "general",
                "action": "create",
                "request_id": "req-conflict-1",
                "payload": {
                    "title": "New event",
                    "start_at": "2026-06-20T10:00:00Z",
                    "end_at": "2026-06-20T10:30:00Z",
                    "timezone": "UTC",
                },
            },
        )

    assert resp.status_code == 200
    data = resp.json()["data"]

    # result still has the raw MCP payload
    assert data["result"]["status"] == "conflict"

    # conflicts surfaced as first-class typed list
    assert len(data["conflicts"]) == 1
    c = data["conflicts"][0]
    assert c["event_id"] == "evt-existing"
    assert c["title"] == "Existing event"

    # suggested_slots surfaced as first-class typed list
    assert len(data["suggested_slots"]) == 1
    s = data["suggested_slots"][0]
    assert "start_at" in s
    assert "end_at" in s


async def test_mutate_user_event_success_response_has_empty_conflict_lists(app):
    """On a successful create (no conflict), the response carries empty
    ``conflicts`` and ``suggested_slots`` lists, not null."""
    mcp_result = {
        "status": "created",
        "provider": "google",
        "calendar_id": "primary",
        "event": {"event_id": "evt-new"},
    }

    mock_client = AsyncMock()
    mock_client.call_tool = AsyncMock(return_value=_mock_mcp_result(mcp_result))

    async def _get_client(name: str):
        return mock_client

    app, mock_db, mock_mgr = _build_app(app)
    mock_mgr.get_client = AsyncMock(side_effect=_get_client)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/user-events",
            json={
                "butler_name": "general",
                "action": "create",
                "request_id": "req-ok-1",
                "payload": {
                    "title": "No conflict event",
                    "start_at": "2026-06-20T10:00:00Z",
                    "end_at": "2026-06-20T10:30:00Z",
                },
            },
        )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["result"]["status"] == "created"
    assert data["conflicts"] == []
    assert data["suggested_slots"] == []


@pytest.mark.parametrize("action", ["update", "delete"])
async def test_mutate_user_event_rejects_update_and_delete_actions(app, action):
    """The dashboard only creates user events (quick-add); update/delete never reach MCP."""
    app, _, mock_mgr = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/calendar/workspace/user-events",
            json={
                "butler_name": "general",
                "action": action,
                "payload": {"event_id": "evt-1", "calendar_id": "primary"},
            },
        )

    assert response.status_code == 422
    mock_mgr.get_client.assert_not_awaited()


async def test_mutate_user_event_rejects_entity_clear_on_create(app):
    """People-link clearing is an update-only concept, so a create must not carry it."""
    app, _, mock_mgr = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/calendar/workspace/user-events",
            json={
                "butler_name": "general",
                "action": "create",
                "payload": {"title": "x", "entity_ids": [], "clear_entity_ids": True},
            },
        )

    assert response.status_code == 422
    mock_mgr.get_client.assert_not_awaited()


# ---------------------------------------------------------------------------
# Audit trail — GET /api/calendar/workspace/audit
# ---------------------------------------------------------------------------


def _build_audit_app(
    app,
    *,
    audit_rows: dict[str, list[dict]] | None = None,
    calendar_butlers: list[str] | None = None,
    audit_failed: list[str] | None = None,
):
    """Build a test app wired with a fan_out mock that handles audit queries."""
    mock_db = MagicMock(spec=DatabaseManager)
    mock_db.butler_names = ["general"]
    mock_db.butlers_with_module = MagicMock(
        return_value=calendar_butlers if calendar_butlers is not None else ["general"]
    )

    _audit_rows = audit_rows or {}
    _audit_failed = audit_failed or []

    async def _fan_out(query: str, args=(), butler_names=None):
        if "FROM calendar_action_log" in query:
            rows_to_scan = _audit_rows
            if butler_names is not None:
                rows_to_scan = {k: v for k, v in rows_to_scan.items() if k in butler_names}
            if "count(*)" in query:
                # Return count rows
                return {k: [{"count": len(v)}] for k, v in rows_to_scan.items()}
            # Return data rows (limit already baked into LIMIT/OFFSET in SQL)
            return rows_to_scan
        return {}

    async def _fan_out_with_status(query: str, args=(), butler_names=None, deadline_seconds=None):
        failed = list(_audit_failed) if "FROM calendar_action_log" in query else []
        return await _fan_out(query, args, butler_names), failed

    mock_db.fan_out_with_status = AsyncMock(side_effect=_fan_out_with_status)

    mock_mgr = AsyncMock(spec=MCPClientManager)
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_mcp_manager] = lambda: mock_mgr
    return app, mock_db


async def test_audit_returns_entries_and_total(app):
    """GET /api/calendar/workspace/audit returns entries + total count."""
    session_id = "sess-abc123"
    rows = {
        "general": [
            _audit_row(
                action_type="workspace_user_create",
                action_status="applied",
                source_butler="general",
                source_session_id=session_id,
                origin_ref="evt-google-1",
            ),
            _audit_row(
                action_type="workspace_user_delete",
                action_status="failed",
                source_butler=None,
                source_session_id=None,
            ),
        ]
    }
    app, _ = _build_audit_app(app, audit_rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/audit")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 2
    assert len(data["entries"]) == 2

    # Verify provenance fields are surfaced
    applied_entry = next(e for e in data["entries"] if e["action_status"] == "applied")
    assert applied_entry["action_type"] == "workspace_user_create"
    assert applied_entry["source_butler"] == "general"
    assert applied_entry["source_session_id"] == session_id
    assert applied_entry["origin_ref"] == "evt-google-1"

    failed_entry = next(e for e in data["entries"] if e["action_status"] == "failed")
    assert failed_entry["source_butler"] is None
    assert failed_entry["source_session_id"] is None


async def test_audit_empty_when_no_rows(app):
    """GET /api/calendar/workspace/audit returns empty list when no log rows exist."""
    app, _ = _build_audit_app(app, audit_rows={"general": []})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/audit")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 0
    assert data["entries"] == []
    # Clean fan-out (genuinely empty log) reports sources_available=true.
    assert data["sources_available"] is True


async def test_audit_clean_fan_out_reports_sources_available(app):
    """A successful audit fan-out sets sources_available=true (default honesty)."""
    rows = {"general": [_audit_row(action_type="workspace_user_create", action_status="applied")]}
    app, _ = _build_audit_app(app, audit_rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/audit")

    assert resp.status_code == 200
    assert resp.json()["data"]["sources_available"] is True


async def test_audit_partial_fan_out_failure_flags_degraded(app):
    """A partial audit fan-out failure silently drops a schema's rows and
    undercounts total, so the response must set sources_available=false rather
    than let the shorter log read as a complete history (bu-yjfk2)."""
    rows = {"general": [_audit_row(action_type="workspace_user_create", action_status="applied")]}
    app, _ = _build_audit_app(
        app,
        audit_rows=rows,
        calendar_butlers=["general", "relationship"],
        audit_failed=["relationship"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/audit")

    assert resp.status_code == 200
    data = resp.json()["data"]
    # The responding schema's row is still surfaced ...
    assert len(data["entries"]) == 1
    # ... but the log is honestly flagged incomplete.
    assert data["sources_available"] is False


async def test_audit_payload_summary_redacts_to_allowlist(app):
    """The audit payload_summary carries only allowlisted keys, never raw internal fields.

    Guards _extract_payload_summary: action_payload JSONB may contain arbitrary
    fields, but the audit response must surface only the recognised allowlist
    (title/start_at/...) and drop anything else (e.g. internal_field).
    """
    rows = {
        "general": [
            _audit_row(
                action_type="workspace_user_create",
                action_status="applied",
            )
        ]
    }
    # Override the payload to contain a mix of allowlisted + internal fields.
    rows["general"][0]["action_payload"] = {
        "title": "My event",
        "start_at": "2026-06-20T10:00:00Z",
        "internal_field": "should-not-appear",
    }
    app, _ = _build_audit_app(app, audit_rows=rows)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/audit")

    assert resp.status_code == 200
    entry = resp.json()["data"]["entries"][0]
    summary = entry["payload_summary"]
    assert "title" in summary
    assert "start_at" in summary
    # Non-allowlisted internal field is redacted out of the summary.
    assert "internal_field" not in summary
    assert set(summary) == {"title", "start_at"}


# ---------------------------------------------------------------------------
# Single-entry lookup — GET /api/calendar/workspace/entries/{entry_id}
# ---------------------------------------------------------------------------


async def test_entry_detail_returns_entry(app):
    """GET /entries/{id} returns 200 with the matching entry."""
    from uuid import UUID

    row = _workspace_event_row(
        lane="user",
        source_key="provider:google:primary",
        source_kind="provider_event",
        butler_name=None,
        calendar_id="primary",
        metadata={"source_type": "provider_event", "provider_event_id": "evt-detail"},
    )
    instance_id: UUID = row["instance_id"]

    app, _, _ = _build_app(
        app,
        workspace_rows={"general": [row]},
        calendar_butlers=["general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/api/calendar/workspace/entries/{instance_id}")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["entry_id"] == str(instance_id)
    # bu-jemrk: the single-entry read also carries the backing calendar_events.id.
    assert data["event_id"] == str(row["event_id"])
    assert data["title"] == "Calendar item"
    assert data["view"] == "user"


async def test_entry_detail_returns_404_when_not_found(app):
    """GET /entries/{id} returns 404 when no matching instance exists."""
    from uuid import uuid4

    app, _, _ = _build_app(app, workspace_rows={}, calendar_butlers=["general"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/api/calendar/workspace/entries/{uuid4()}")

    assert resp.status_code == 404


async def test_entry_detail_returns_503_when_lookup_degraded(app):
    """GET /entries/{id} returns 503 (not a misleading 404) when the entry is
    missing BUT a targeted schema failed the fan-out — the entry may live in the
    degraded schema (bu-sn71y)."""
    from uuid import uuid4

    # query_calendar_workspace_entry fans out an instance query, so its failure is
    # simulated via workspace_failed (the calendar_event_instances surface).
    app, _, _ = _build_app(
        app,
        workspace_rows={},
        workspace_failed=["relationship"],
        calendar_butlers=["general", "relationship"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/api/calendar/workspace/entries/{uuid4()}")

    assert resp.status_code == 503
    assert "relationship" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Sync-health & cursor-recovery cockpit (bu-wwftzj)
# ---------------------------------------------------------------------------


async def test_sync_forwards_full_recovery_flag(app):
    """POST /workspace/sync with full=true forwards full to calendar_force_sync.

    The command is acknowledged without running the recovery in the request;
    the flag still reaches the durable queue worker and the response echoes it.
    """
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result(
            {"status": "queued", "request_id": "queued-general", "full": True}
        )
    )
    app, _, _ = _build_app(
        app,
        source_rows=source_rows,
        mcp_clients={"general": general_client},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/sync",
            json={"source_key": "provider:google:primary", "butler": "general", "full": True},
        )

    assert resp.status_code == 202
    data = resp.json()["data"]
    assert data["full"] is True
    assert data["scope"] == "source"
    assert data["targets"][0]["status"] == "queued"
    assert data["targets"][0]["recovery"] is False

    # The full flag must be forwarded to the MCP tool call.
    call_args = general_client.call_tool.await_args
    assert call_args.args[0] == "calendar_force_sync"
    assert call_args.args[1]["full"] is True
    assert call_args.args[1]["queue"] is True
    assert call_args.args[1]["request_id"] == data["request_id"]


async def test_sync_incremental_default_does_not_force_full(app):
    """Omitting full preserves incremental behavior: full=false is forwarded."""
    source_rows = {
        "general": [
            _workspace_source_row(
                source_key="provider:google:primary",
                source_kind="provider_event",
                lane="user",
                butler_name=None,
                provider="google",
                calendar_id="primary",
                writable=True,
            )
        ]
    }
    general_client = AsyncMock()
    general_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "queued", "request_id": "queued-general"})
    )
    app, _, _ = _build_app(app, source_rows=source_rows, mcp_clients={"general": general_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/sync",
            json={"source_key": "provider:google:primary", "butler": "general"},
        )

    assert resp.status_code == 202
    data = resp.json()["data"]
    assert data["full"] is False
    assert data["targets"][0]["status"] == "queued"
    assert data["targets"][0]["recovery"] is False
    assert general_client.call_tool.await_args.args[1]["full"] is False
    assert general_client.call_tool.await_args.args[1]["queue"] is True


async def test_meta_carries_per_source_error_kind(app):
    """GET /workspace/meta classifies each source's last_error into error_kind."""
    token_expired = _workspace_source_row(
        source_key="provider:google:primary",
        source_kind="provider_event",
        lane="user",
        butler_name=None,
        provider="google",
        calendar_id="owner@example.com",
        writable=True,
        metadata={"account_email": "owner@example.com"},
    )
    token_expired["last_error"] = "sync token expired (410 Gone)"
    token_expired["last_success_at"] = None
    token_expired["last_error_at"] = datetime.now(tz=UTC)

    healthy = _workspace_source_row(
        source_key="provider:google:work",
        source_kind="provider_event",
        lane="user",
        butler_name=None,
        provider="google",
        calendar_id="work@example.com",
        writable=True,
        metadata={"account_email": "owner@example.com"},
    )

    app, _, _ = _build_app(
        app,
        source_rows={"general": [token_expired, healthy]},
        calendar_butlers=["general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    data = resp.json()["data"]
    by_key = {s["source_key"]: s for s in data["connected_sources"]}
    assert by_key["provider:google:primary"]["error_kind"] == "token_expired"
    # Raw last_error is still available alongside the derived classification.
    assert by_key["provider:google:primary"]["last_error"] == "sync token expired (410 Gone)"
    assert by_key["provider:google:work"]["error_kind"] == "none"


async def test_meta_flags_only_provider_sources_as_sync_applicable(app):
    """Internal sources never get a sync cursor, so they must not carry a sync verdict.

    Live incident (bu-ak7fij): cursorless ``internal_reminders`` rows made the grid
    plaque read "Never synced" while every provider source was fresh.
    """
    provider = _workspace_source_row(
        source_key="provider:google:primary",
        source_kind="provider_event",
        lane="user",
        butler_name=None,
        provider="google",
        calendar_id="owner@example.com",
        writable=True,
    )
    reminders = _workspace_source_row(
        source_key="internal_reminders:general",
        source_kind="internal_reminders",
        lane="butler",
        butler_name="general",
        provider="internal",
    )
    for key in ("cursor_name", "last_synced_at", "last_success_at"):
        reminders[key] = None

    app, _, _ = _build_app(
        app,
        source_rows={"general": [provider, reminders]},
        calendar_butlers=["general"],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get("/api/calendar/workspace/meta")

    assert resp.status_code == 200
    by_key = {s["source_key"]: s for s in resp.json()["data"]["connected_sources"]}
    assert by_key["provider:google:primary"]["sync_applicable"] is True
    assert by_key["internal_reminders:general"]["sync_applicable"] is False


# ---------------------------------------------------------------------------
# Butler-event recurrence dry-run preview (bu-15srd1)
#
# The preview endpoint is a pure recurrence projection — no DB / MCP / LLM — so
# these tests hit the bare app without _build_app().
# ---------------------------------------------------------------------------


async def test_butler_event_preview_returns_dates_no_write(app):
    """A valid weekly RRULE returns weekly projected dates and writes nothing.

    The endpoint takes no DB/MCP dependency, so reaching a 200 with projected
    dates is itself the no-write guarantee — there is no persistence path to hit.
    """
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={
                "rrule": "RRULE:FREQ=WEEKLY",
                "start_at": "2026-06-22T09:00:00Z",
                "limit": 6,
            },
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    # First occurrence is the start date itself; subsequent ones are 7 days apart.
    occ = [datetime.fromisoformat(s) for s in data["occurrences"]]
    assert len(occ) == 6
    assert occ[0] == datetime(2026, 6, 22, 9, 0, tzinfo=UTC)
    assert (occ[1] - occ[0]) == timedelta(days=7)
    assert data["effective_cron"] == "0 9 * * 1"  # Monday 09:00
    assert data["notes"] == []
    # 90-day window holds ~13 weekly hits; the cap leaves "+N more".
    assert data["total_in_window"] > 6
    assert data["more_count"] == data["total_in_window"] - 6


async def test_butler_event_preview_caps_daily_with_more_sentinel(app):
    """A daily rule fills the 90-day window and surfaces the +N more sentinel."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={
                "rrule": "RRULE:FREQ=DAILY",
                "start_at": "2026-06-22T09:00:00Z",
                "limit": 6,
            },
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data["occurrences"]) == 6
    # Daily over a 90-day window (inclusive of the start) -> 91 occurrences.
    assert data["total_in_window"] == 91
    assert data["more_count"] == 85


async def test_butler_event_preview_until_truncates_window(app):
    """An ``until_at`` earlier than the 90-day horizon bounds the projection."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={
                "rrule": "RRULE:FREQ=DAILY",
                "start_at": "2026-06-22T09:00:00Z",
                "until_at": "2026-06-25T09:00:00Z",
                "limit": 10,
            },
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    # 22, 23, 24, 25 -> 4 occurrences, none beyond the until bound.
    assert data["total_in_window"] == 4
    assert data["more_count"] == 0
    assert len(data["occurrences"]) == 4


async def test_butler_event_preview_lossy_interval_note(app):
    """A biweekly INTERVAL degrades to weekly and the loss is surfaced in notes."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={
                "rrule": "RRULE:FREQ=WEEKLY;INTERVAL=2",
                "start_at": "2026-06-22T09:00:00Z",
                "limit": 6,
            },
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    occ = [datetime.fromisoformat(s) for s in data["occurrences"]]
    # The scheduler ignores INTERVAL -> the projection fires every week, not every 2.
    assert (occ[1] - occ[0]) == timedelta(days=7)
    assert any("INTERVAL=2" in note for note in data["notes"])


async def test_butler_event_preview_cron_passthrough(app):
    """A raw cron expression is expanded verbatim with no lossy notes."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={
                "cron": "0 9 * * *",
                "start_at": "2026-06-22T00:00:00Z",
                "limit": 3,
            },
        )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["effective_cron"] == "0 9 * * *"
    assert data["notes"] == []
    assert len(data["occurrences"]) == 3


async def test_butler_event_preview_invalid_rrule_422(app):
    """An unparseable RRULE (no FREQ) fails fast with 422 and no partial result."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={"rrule": "totally-not-a-rule", "start_at": "2026-06-22T09:00:00Z"},
        )
    assert resp.status_code == 422


async def test_butler_event_preview_invalid_cron_422(app):
    """An unparseable cron expression returns 422."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={"cron": "not a cron", "start_at": "2026-06-22T09:00:00Z"},
        )
    assert resp.status_code == 422


async def test_butler_event_preview_requires_exactly_one_recurrence(app):
    """Supplying both (or neither) rrule and cron is a 422 validation error."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        both = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={"rrule": "RRULE:FREQ=DAILY", "cron": "0 9 * * *"},
        )
        neither = await client.post(
            "/api/calendar/workspace/butler-events/preview",
            json={},
        )
    assert both.status_code == 422
    assert neither.status_code == 422


# ---------------------------------------------------------------------------
# Butler-event snooze / dismiss actions (bu-ul4dgm)
#
# The butler-events mutation surface gains ``dismiss`` (wires ``reminder_dismiss``)
# and ``snooze`` (reschedules ``due_at`` through ``calendar_update_butler_event``).
# These exercise the router dispatch + 404 routing through the mocked MCP manager.
# ---------------------------------------------------------------------------


def _butler_events_app(app, *, call_tool):
    """Wire a workspace app whose single MCP client uses ``call_tool``."""
    app, mock_db, mock_mgr = _build_app(app)
    mock_client = AsyncMock()
    mock_client.call_tool = call_tool

    async def _get_client(name: str):
        return mock_client

    mock_mgr.get_client = AsyncMock(side_effect=_get_client)
    return app, mock_client


async def test_butler_event_dismiss_wires_reminder_dismiss(app):
    """``action=dismiss`` dispatches ``reminder_dismiss`` and preserves the envelope."""
    call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "dismissed", "event_id": "rem-1"})
    )
    app, mock_client = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={
                "butler_name": "general",
                "action": "dismiss",
                "request_id": "req-dismiss-1",
                "payload": {"event_id": "rem-1"},
            },
        )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["action"] == "dismiss"
    assert data["tool_name"] == "reminder_dismiss"
    assert data["result"]["status"] == "dismissed"

    # reminder_dismiss only accepts event_id — no request_id / extra args forwarded.
    tool_name, arguments = mock_client.call_tool.await_args_list[0].args
    assert tool_name == "reminder_dismiss"
    assert arguments == {"event_id": "rem-1"}


async def test_butler_event_dismiss_requires_event_id(app):
    """A dismiss with no event_id is a 422 and never touches the MCP layer."""
    call_tool = AsyncMock()
    app, mock_client = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={"butler_name": "general", "action": "dismiss", "payload": {}},
        )

    assert resp.status_code == 422
    mock_client.call_tool.assert_not_awaited()


async def test_butler_event_dismiss_unknown_id_returns_404(app):
    """An unknown dismiss target (tool raises) is remapped to a 404."""
    call_tool = AsyncMock(side_effect=RuntimeError("Reminder event rem-x not found"))
    app, _ = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={
                "butler_name": "general",
                "action": "dismiss",
                "payload": {"event_id": "rem-x"},
            },
        )

    assert resp.status_code == 404


async def test_butler_event_snooze_moves_due_at(app):
    """``action=snooze`` reschedules via calendar_update_butler_event using due_at."""
    call_tool = AsyncMock(
        return_value=_mock_mcp_result(
            {"status": "updated", "source_type": "butler_reminder", "reminder_id": "rem-2"}
        )
    )
    app, mock_client = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={
                "butler_name": "general",
                "action": "snooze",
                "request_id": "req-snooze-1",
                "payload": {"event_id": "rem-2", "due_at": "2026-06-23T09:00:00Z"},
            },
        )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["action"] == "snooze"
    assert data["tool_name"] == "calendar_update_butler_event"
    assert data["result"]["status"] == "updated"

    tool_name, arguments = mock_client.call_tool.await_args_list[0].args
    assert tool_name == "calendar_update_butler_event"
    assert arguments["event_id"] == "rem-2"
    # due_at is normalized to the update tool's start_at parameter.
    assert arguments["start_at"] == "2026-06-23T09:00:00Z"
    assert "due_at" not in arguments
    assert arguments["request_id"] == "req-snooze-1"


async def test_butler_event_snooze_requires_new_time(app):
    """A snooze with neither due_at nor start_at is a 422, no MCP dispatch."""
    call_tool = AsyncMock()
    app, mock_client = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={
                "butler_name": "general",
                "action": "snooze",
                "payload": {"event_id": "rem-2"},
            },
        )

    assert resp.status_code == 422
    mock_client.call_tool.assert_not_awaited()


async def test_butler_event_snooze_unknown_id_returns_404(app):
    """An unknown snooze target (tool returns an error envelope) is a 404."""
    call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "error", "error": "Reminder rem-x not found"})
    )
    app, _ = _butler_events_app(app, call_tool=call_tool)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/calendar/workspace/butler-events",
            json={
                "butler_name": "general",
                "action": "snooze",
                "payload": {"event_id": "rem-x", "due_at": "2026-06-23T09:00:00Z"},
            },
        )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Proposals accept / dismiss (bu-88exay)
#
# These patch the read-model accessors at the router boundary so the endpoint
# logic (idempotency, fail-closed accept, transition guards, audit) is exercised
# in isolation from SQL. The MCP create is driven through the real
# ``_call_mcp_tool`` path via the mocked manager.
# ---------------------------------------------------------------------------

import butlers.api.routers.calendar_workspace as _cw  # noqa: E402
from butlers.api.read_models.calendar_workspace import (  # noqa: E402
    CalendarProposalRow,
)


def _proposal_dto(
    *,
    status: str = "pending",
    accepted_event_id=None,
    butler_name: str = "general",
    proposal_id=None,
) -> CalendarProposalRow:
    start = datetime(2026, 2, 22, 14, 0, tzinfo=UTC)
    end = datetime(2026, 2, 22, 15, 0, tzinfo=UTC)
    now = datetime.now(tz=UTC)
    return CalendarProposalRow(
        proposal_id=proposal_id or uuid4(),
        butler_name=butler_name,
        title="Dentist appointment",
        start_at=start,
        end_at=end,
        description="From your inbox",
        location="123 Main St",
        timezone="UTC",
        source_event_id="ingest-evt-1",
        source_snippet="Your appointment is confirmed",
        confidence=0.82,
        entity_ids=[],
        status=status,
        accepted_event_id=accepted_event_id,
        created_at=now,
        updated_at=now,
        db_butler=butler_name,
    )


def _patch_proposal_reads(monkeypatch, *, fetch, update=None):
    monkeypatch.setattr(_cw, "query_calendar_proposal_by_id", fetch)
    if update is not None:
        monkeypatch.setattr(_cw, "update_calendar_proposal_status", update)


async def test_accept_proposal_creates_event_and_flips_status(app, monkeypatch):
    """Accept routes the stored payload through calendar_create_butler_event and
    marks the proposal accepted with the created event id."""
    proposal_id = uuid4()
    event_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    accepted = _proposal_dto(status="accepted", accepted_event_id=event_id, proposal_id=proposal_id)

    fetch = AsyncMock(return_value=pending)
    update = AsyncMock(return_value=accepted)
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "created", "event_id": str(event_id)})
    )
    app, _, mock_mgr = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/accept")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "accepted"
    assert data["accepted_event_id"] == str(event_id)

    # Routed through the butler-event create tool (Butlers subcalendar default).
    create_client.call_tool.assert_awaited_once()
    tool_name, args = create_client.call_tool.await_args.args
    assert tool_name == "calendar_create_butler_event"
    assert args["butler_name"] == "general"
    assert "calendar_id" not in args  # never targets the user's primary
    # The proposal's description/location survive accept (bu-cb0ap): they are
    # forwarded to the create tool rather than silently dropped.
    assert args["description"] == "From your inbox"
    assert args["location"] == "123 Main St"

    update.assert_awaited_once()
    assert update.await_args.kwargs["status"] == "accepted"
    assert update.await_args.kwargs["accepted_event_id"] == event_id


async def test_accept_proposal_idempotent_no_second_write(app, monkeypatch):
    """Accepting an already-accepted proposal returns the existing event id with
    no second provider write."""
    proposal_id = uuid4()
    event_id = uuid4()
    accepted = _proposal_dto(status="accepted", accepted_event_id=event_id, proposal_id=proposal_id)

    fetch = AsyncMock(return_value=accepted)
    update = AsyncMock()
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock()
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/accept")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "accepted"
    assert data["accepted_event_id"] == str(event_id)
    create_client.call_tool.assert_not_awaited()  # no second provider write
    update.assert_not_awaited()


async def test_accept_proposal_fail_closed_on_provider_error(app, monkeypatch):
    """If the provider create fails, the row is NOT marked accepted (stays
    pending) so the user can retry."""
    proposal_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)

    fetch = AsyncMock(return_value=pending)
    update = AsyncMock()
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock(side_effect=RuntimeError("provider boom"))
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/accept")

    assert resp.status_code == 503  # provider unreachable / MCP failure
    update.assert_not_awaited()  # row left pending — retry remains possible


async def test_accept_proposal_unknown_id_returns_404(app, monkeypatch):
    fetch = AsyncMock(return_value=None)
    _patch_proposal_reads(monkeypatch, fetch=fetch)
    app, _, _ = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{uuid4()}/accept")
    assert resp.status_code == 404


async def test_accept_dismissed_proposal_is_conflict(app, monkeypatch):
    proposal_id = uuid4()
    dismissed = _proposal_dto(status="dismissed", proposal_id=proposal_id)
    fetch = AsyncMock(return_value=dismissed)
    update = AsyncMock()
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)
    create_client = AsyncMock()
    create_client.call_tool = AsyncMock()
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/accept")
    assert resp.status_code == 409
    create_client.call_tool.assert_not_awaited()
    update.assert_not_awaited()


async def test_dismiss_proposal_flips_status_no_provider_write(app, monkeypatch):
    proposal_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    dismissed = _proposal_dto(status="dismissed", proposal_id=proposal_id)

    fetch = AsyncMock(return_value=pending)
    update = AsyncMock(return_value=dismissed)
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)
    app, _, mock_mgr = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/dismiss")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "dismissed"
    assert data["accepted_event_id"] is None
    update.assert_awaited_once()
    assert update.await_args.kwargs["status"] == "dismissed"
    # No provider write — the MCP manager is never asked for a client.
    mock_mgr.get_client.assert_not_awaited()


async def test_dismiss_proposal_idempotent_already_dismissed(app, monkeypatch):
    proposal_id = uuid4()
    dismissed = _proposal_dto(status="dismissed", proposal_id=proposal_id)
    fetch = AsyncMock(return_value=dismissed)
    update = AsyncMock()
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)
    app, _, _ = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/dismiss")
    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "dismissed"
    update.assert_not_awaited()


async def test_dismiss_accepted_proposal_is_conflict(app, monkeypatch):
    proposal_id = uuid4()
    accepted = _proposal_dto(status="accepted", accepted_event_id=uuid4(), proposal_id=proposal_id)
    fetch = AsyncMock(return_value=accepted)
    update = AsyncMock()
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)
    app, _, _ = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/dismiss")
    assert resp.status_code == 409
    update.assert_not_awaited()


async def test_dismiss_proposal_unknown_id_returns_404(app, monkeypatch):
    fetch = AsyncMock(return_value=None)
    _patch_proposal_reads(monkeypatch, fetch=fetch)
    app, _, _ = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{uuid4()}/dismiss")
    assert resp.status_code == 404


async def test_accept_proposal_lost_race_to_dismiss_is_conflict(app, monkeypatch):
    """If a proposal is concurrently dismissed after the guard read, the guarded
    update no-ops (returns None) and the refreshed row is dismissed → 409, not 500."""
    proposal_id = uuid4()
    event_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    dismissed = _proposal_dto(status="dismissed", proposal_id=proposal_id)

    # First read sees pending (passes the guard); refresh after the lost-race
    # update sees the concurrently-dismissed row.
    fetch = AsyncMock(side_effect=[pending, dismissed])
    update = AsyncMock(return_value=None)  # guarded update matched no pending row
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "created", "event_id": str(event_id)})
    )
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/accept")
    assert resp.status_code == 409


async def test_dismiss_proposal_lost_race_to_accept_is_conflict(app, monkeypatch):
    """If a proposal is concurrently accepted after the guard read, the guarded
    update no-ops (returns None) and the refreshed row is accepted → 409, not 500."""
    proposal_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    accepted = _proposal_dto(status="accepted", accepted_event_id=uuid4(), proposal_id=proposal_id)

    fetch = AsyncMock(side_effect=[pending, accepted])
    update = AsyncMock(return_value=None)
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)
    app, _, _ = _build_app(app)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(f"/api/calendar/workspace/proposals/{proposal_id}/dismiss")
    assert resp.status_code == 409


async def test_accept_proposal_applies_inline_overrides(app, monkeypatch):
    """Inline overrides in the request body take precedence over stored values."""
    proposal_id = uuid4()
    event_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    accepted = _proposal_dto(status="accepted", accepted_event_id=event_id, proposal_id=proposal_id)

    fetch = AsyncMock(return_value=pending)
    update = AsyncMock(return_value=accepted)
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "created", "event_id": str(event_id)})
    )
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/calendar/workspace/proposals/{proposal_id}/accept",
            json={"title": "Overridden title"},
        )

    assert resp.status_code == 200
    _tool, args = create_client.call_tool.await_args.args
    assert args["title"] == "Overridden title"
    # Unoverridden description/location still fall back to the stored proposal.
    assert args["description"] == "From your inbox"
    assert args["location"] == "123 Main St"


async def test_accept_proposal_overrides_description_and_location(app, monkeypatch):
    """Inline description/location overrides take precedence over stored values (bu-cb0ap)."""
    proposal_id = uuid4()
    event_id = uuid4()
    pending = _proposal_dto(status="pending", proposal_id=proposal_id)
    accepted = _proposal_dto(status="accepted", accepted_event_id=event_id, proposal_id=proposal_id)

    fetch = AsyncMock(return_value=pending)
    update = AsyncMock(return_value=accepted)
    _patch_proposal_reads(monkeypatch, fetch=fetch, update=update)

    create_client = AsyncMock()
    create_client.call_tool = AsyncMock(
        return_value=_mock_mcp_result({"status": "created", "event_id": str(event_id)})
    )
    app, _, _ = _build_app(app, mcp_clients={"general": create_client})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/api/calendar/workspace/proposals/{proposal_id}/accept",
            json={"description": "Bring insurance card", "location": "Suite 200"},
        )

    assert resp.status_code == 200
    _tool, args = create_client.call_tool.await_args.args
    assert args["description"] == "Bring insurance card"
    assert args["location"] == "Suite 200"


@pytest.mark.parametrize("changed", [False, True])
async def test_dashboard_guest_create_decides_only_the_exact_owning_call(app, monkeypatch, changed):
    from types import SimpleNamespace

    from butlers.api.routers import approvals, calendar_workspace
    from butlers.modules.approvals.execution_context import approval_tool_args_digest

    action_id = uuid4()
    arguments = {
        "title": "Guest meeting",
        "attendees": ["guest@example.test"],
        "start_at": "2026-06-20T10:00:00+00:00",
        "end_at": "2026-06-20T10:30:00+00:00",
        "calendar_id": "owner-calendar",
        "request_id": "guest-create",
    }
    parked = {**arguments, "conflict_policy": "suggest"}
    receipt = {
        "status": "approval_required",
        "action_id": str(action_id),
        "args_digest": approval_tool_args_digest(parked),
    }
    stored = {**parked, "title": "Changed after presentation"} if changed else parked
    pool = SimpleNamespace(
        fetchrow=AsyncMock(
            return_value={
                "tool_name": "calendar_create_event",
                "tool_args": stored,
                "status": "pending",
            }
        )
    )
    app, db, mgr = _build_app(app)
    db.pool.return_value = pool
    call = AsyncMock(return_value=receipt)
    monkeypatch.setattr(calendar_workspace, "_call_mcp_tool", call)
    monkeypatch.setattr(
        calendar_workspace, "_projection_freshness_after_mutation", AsyncMock(return_value=None)
    )
    decision = AsyncMock(return_value=SimpleNamespace(data=SimpleNamespace(dispatched=False)))
    monkeypatch.setattr(approvals, "approve_owning_action", decision)
    monkeypatch.setattr(approvals, "_decision_actor_id", lambda *a, **kw: "owner:test")
    monkeypatch.setattr("butlers.api.audit_emit.authenticated_principal", lambda: "owner:test")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/calendar/workspace/user-events",
            json={
                "butler_name": "general",
                "action": "create",
                "request_id": "guest-create",
                "payload": {k: v for k, v in arguments.items() if k != "request_id"},
            },
        )
    if changed:
        assert response.status_code == 409
        decision.assert_not_awaited()
    else:
        assert response.status_code == 200
        decision.assert_awaited_once()
        kwargs = decision.await_args.kwargs
        assert kwargs["target_pool"] is pool
        assert kwargs["action_butler"] == "general"
        assert kwargs["actor_id"] == "owner:test"
        assert kwargs["expected_tool_args"] == parked
        assert kwargs["expected_tool_name"] == "calendar_create_event"
        assert kwargs["promotion_eligible"] is False
        assert call.await_args.args[1] == "general"


async def test_day_briefing_a_failed_overlay_read_is_not_no_domain_context(app):
    app, _, _ = _build_app(app, overlays_raise=True, calendar_butlers=["finance"])
    body = (await _get_day_briefing(app)).json()["data"]
    assert body["has_domain_context"] is False
    assert body["overlays_available"] is False


async def test_day_briefing_with_no_contributions_is_available(app):
    app, _, _ = _build_app(app, overlay_rows={}, calendar_butlers=["finance"])
    body = (await _get_day_briefing(app)).json()["data"]
    assert body["has_domain_context"] is False
    assert body["overlays_available"] is True
