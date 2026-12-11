"""Unit tests for Phase 3 approval previews and unidentified-sender check-in filtering."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from butlers.modules.approvals import previews

pytestmark = pytest.mark.unit


def test_notify_entity_id_stays_open_only_on_telegram_but_renders_dashboard_preview() -> None:
    """Prepared check-in reach-outs park notify(entity_id=..., message=..., intent='send').

    Telegram cards keep entity-id-only notify calls open-only so the user reviews them in
    the dashboard; the dashboard preview shows the resolved contact name and exact args
    digest so approval succeeds instead of failing with 'Open only: approval is disabled'.
    """
    args = {
        "entity_id": "1e408ecf-c989-4c3a-a4cd-451ac48f3aef",
        "message": "Hey Alice, it's been a while since we caught up -- how have you been?",
        "intent": "send",
    }
    assert previews.resolve_call_preview("notify", args) is None

    dash = previews.dashboard_call_preview("notify", args, resolved_recipient="Alice Chen")
    assert dash is not None
    assert dash["title"] == "Send notification"
    assert dash["displayed_call"] == {
        "tool_name": "notify",
        "args_digest": previews.args_digest(args),
    }
    facts = {(f["label"], f["value"]) for f in dash["facts"]}
    assert ("Channel", "telegram") in facts
    assert ("To", "Alice Chen") in facts
    assert ("Recipient entity", args["entity_id"]) in facts
    assert ("Message", args["message"]) in facts

    # Approve verification calls dashboard_call_preview without resolved_recipient;
    # displayed_call must match identically so POST /approve validates cleanly.
    verify_dash = previews.dashboard_call_preview("notify", args)
    assert verify_dash is not None
    assert verify_dash["displayed_call"] == dash["displayed_call"]

    # Fail closed on unexpected extra arguments.
    assert previews.dashboard_call_preview("notify", {**args, "hidden": "x"}) is None


@pytest.mark.parametrize(
    ("tool_name", "args", "expected_title"),
    [
        (
            "memory_reclassify",
            {
                "memory_type": "fact",
                "memory_id": "00000000-0000-4000-8000-000000000001",
                "permanence_target": "stable",
            },
            "Reclassify memory permanence",
        ),
        (
            "whatsapp_reply_to_message",
            {
                "chat_jid": "6599990000@s.whatsapp.net",
                "message_id": "msg-42",
                "text": "Sounds good",
            },
            "Whatsapp reply to message",
        ),
        (
            "telegram_edit_message_text",
            {"chat_id": "12345", "message_id": 77, "text": "Updated summary"},
            "Telegram edit message text",
        ),
    ],
)
def test_new_exact_previews_render_and_fail_closed_on_extra_args(
    tool_name: str, args: dict[str, object], expected_title: str
) -> None:
    preview = previews.dashboard_call_preview(tool_name, args)
    assert preview is not None
    assert preview["title"] == expected_title
    assert preview["displayed_call"] == {
        "tool_name": tool_name,
        "args_digest": previews.args_digest(args),
    }
    assert previews.dashboard_call_preview(tool_name, {**args, "unexpected": "bad"}) is None


async def test_stale_contact_maintenance_skips_unidentified_whatsapp_senders() -> None:
    """Placeholder entities like 'Unknown WhatsApp sender <uuid>' never park check-ins."""
    from butlers.roster_imports import roster_module

    jobs_mod = roster_module("relationship", "jobs/relationship_jobs")

    unknown_entity = uuid.uuid4()
    unknown_contact = uuid.uuid4()
    pool = MagicMock()
    # Upcoming dates query -> [], stale contacts query -> one Unknown WhatsApp sender row,
    # interaction/gift queries -> [].
    pool.fetch = AsyncMock(
        side_effect=[
            [],  # upcoming dates
            [
                {
                    "id": unknown_contact,
                    "entity_id": unknown_entity,
                    "stay_in_touch_days": 21,
                    "contact_name": f"Unknown WhatsApp sender {unknown_entity}",
                    "last_interaction_at": datetime.now(UTC) - timedelta(days=27),
                    "days_since_last": 27.0,
                }
            ],
            [],  # gift reminders / remaining queries if any
            [],
        ]
    )
    pool.fetchval = AsyncMock(return_value=None)
    pool.fetchrow = AsyncMock(return_value=None)
    pool.execute = AsyncMock(return_value="OK")

    park_mock = AsyncMock()
    propose_mock = AsyncMock(return_value={"status": "accepted"})
    with (
        patch(
            "butlers.tools.relationship.dunbar.compute_dunbar_scores", AsyncMock(return_value=[])
        ),
        patch("butlers.tools.relationship.dunbar._fetch_overrides", AsyncMock(return_value={})),
        patch.object(jobs_mod, "park_prepared_action", park_mock),
        patch(
            "butlers.tools.switchboard.insight.broker.propose_insight_candidate",
            propose_mock,
        ),
    ):
        await jobs_mod.run_insight_scan(pool)

    park_mock.assert_not_awaited()
    propose_mock.assert_not_awaited()
