"""Telegram ``apr1`` approval callbacks are retired: an old button gets an expired-card answer.

Owner delivery's ``od1`` tokens are the only decision buttons a card carries. A callback still
carrying the retired ``apr1`` prefix comes from a card sent before them, long past its action's
expiry. It decides nothing, reads nothing from the API and never reaches ingestion.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from butlers.connectors.telegram_bot import TelegramBotConnector, TelegramBotConnectorConfig

_ACTION_ID = UUID("12345678-1234-5678-1234-567812345678")
_CONNECTOR_TOKEN = "test-only-approval-callback-connector-token"


def _response() -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"data": {}}
    return response


def _connector() -> TelegramBotConnector:
    connector = TelegramBotConnector(
        TelegramBotConnectorConfig(
            switchboard_mcp_url="http://localhost:41100/sse",
            endpoint_identity="telegram:bot:1",
            telegram_token="test-token",
            internal_api_url="http://dashboard-api:41200",
            approval_callback_secret="test-only-approval-callback-secret",
            approval_callback_connector_token=_CONNECTOR_TOKEN,
        ),
        db_pool=MagicMock(),
        cursor_pool=MagicMock(),
    )
    connector._http_client = MagicMock()
    connector._http_client.get = AsyncMock()
    connector._http_client.post = AsyncMock(return_value=_response())
    connector._submit_to_ingest = AsyncMock()
    return connector


def _update(data: str, *, sender: int = 9001) -> dict:
    return {
        "update_id": 73,
        "callback_query": {
            "id": "cbq1",
            "data": data,
            "from": {"id": sender},
            "message": {"chat": {"id": 9001}, "message_id": 44},
        },
    }


@pytest.mark.parametrize("sender", [9001, 4242], ids=["owner", "anyone-else"])
@pytest.mark.parametrize("verb", ["a", "r"])
async def test_a_retired_apr1_button_is_answered_as_an_expired_card(sender: int, verb: str) -> None:
    connector = _connector()
    token = f"apr1:{_ACTION_ID}:{verb}:0123456789abcdef"

    handled = await connector._maybe_handle_approval_callback(_update(token, sender=sender))

    assert handled is True
    posts = connector._http_client.post.call_args_list
    assert posts[0].args[0].endswith("/answerCallbackQuery")
    assert posts[0].kwargs["json"]["text"] == "This approval card has expired."
    assert posts[1].args[0].endswith("/editMessageReplyMarkup")  # the dead buttons are dropped
    assert len(posts) == 2
    # No decision route, no dossier read: nothing is decided or looked up.
    connector._http_client.get.assert_not_awaited()
    assert all("/api/approvals" not in call.args[0] for call in posts)


async def test_a_retired_apr1_button_never_reaches_ingestion() -> None:
    connector = _connector()

    await connector._process_update(_update(f"apr1:{_ACTION_ID}:a:0123456789abcdef"))

    connector._submit_to_ingest.assert_not_awaited()
    assert connector._http_client.post.call_args_list[0].kwargs["json"]["text"] == (
        "This approval card has expired."
    )


async def test_non_approval_callback_is_generically_acknowledged_without_ingestion() -> None:
    for callback in (
        "not-an-approval",
        "dsk1:12345678123456781234567812345678:0:historical-signature",
        "dsk1:malformed:☃",
    ):
        connector = _connector()

        await connector._process_update(_update(callback))

        connector._submit_to_ingest.assert_not_awaited()
        connector._http_client.get.assert_not_awaited()
        connector._http_client.post.assert_awaited_once()
        assert connector._http_client.post.call_args.args[0].endswith("/answerCallbackQuery")
