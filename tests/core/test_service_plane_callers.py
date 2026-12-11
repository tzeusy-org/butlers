"""Callers move to the named relays only when the switch is on (bu-2c1g7v).

With ``BUTLERS_SERVICE_PLANE_AUTH`` off, domain-event fan-out uses the legacy
Switchboard ``route`` path exactly as before; with it on, it calls the relay
and never touches the generic route proxy.
"""

from __future__ import annotations

from typing import Any

import butlers.core.service_plane.client as relay_client
from butlers.core.service_plane.relays import RelayRefused
from butlers.core_tools import _domain_events


class _LegacyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, args))
        return {"result": {"accepted": True}}


class _Relay:
    def __init__(self, reply: Any = None, refuse: str | None = None, status: int = 403) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.urls: list[str] = []
        self.reply = reply
        self.refuse = refuse
        self.status = status

    async def __call__(
        self, name: str, args: dict[str, Any], *, daemon: str, switchboard_url: str, **_: Any
    ) -> Any:
        self.calls.append((name, args, daemon))
        self.urls.append(switchboard_url)
        if self.refuse:
            raise RelayRefused(self.refuse, status=self.status)
        return self.reply


_EVENT = {"event_id": "e1", "event_type": "t.v1", "source_butler": "health", "payload": {"a": 1}}


class _Transport:
    url = "http://butlers-control:41100/mcp"


class _ConfiguredClient:
    """The daemon's Switchboard client: built from ``config.switchboard_url``."""

    transport = _Transport()


async def test_switch_off_keeps_fan_out_on_the_legacy_route(monkeypatch) -> None:
    monkeypatch.delenv("BUTLERS_SERVICE_PLANE_AUTH", raising=False)
    relay = _Relay()
    monkeypatch.setattr(relay_client, "call_relay", relay)
    legacy: list[dict[str, Any]] = []

    async def fake_dispatch(client: Any, pool: Any, butler: str, **kwargs: Any) -> Any:
        legacy.append(kwargs)
        return {"ok": True}, None, False

    monkeypatch.setattr(_domain_events, "dispatch_via_switchboard_route", fake_dispatch)

    await _domain_events._dispatch_receive_via_switchboard(
        object(), None, "health", target_butler="finance", args=_EVENT
    )

    assert relay.calls == []
    assert legacy[0]["tool_name"] == "receive_domain_event"


async def test_switch_on_fans_out_through_the_relay_and_classifies_refusal_as_permanent(
    monkeypatch,
) -> None:
    monkeypatch.setenv("BUTLERS_SERVICE_PLANE_AUTH", "1")

    async def no_legacy(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the generic route proxy must not be used")

    monkeypatch.setattr(_domain_events, "dispatch_via_switchboard_route", no_legacy)
    relay = _Relay(reply={"result": {"status": "task_created"}})
    monkeypatch.setattr(relay_client, "call_relay", relay)

    data, error, _ = await _domain_events._dispatch_receive_via_switchboard(
        _ConfiguredClient(), None, "health", target_butler="finance", args=_EVENT
    )

    assert error is None and data is not None
    ((name, args, daemon),) = relay.calls
    assert (name, daemon) == ("domain_event.receive", "health")
    # The relay goes to the Switchboard the daemon is configured for, not an env default.
    assert relay.urls == ["http://butlers-control:41100/mcp"]
    assert args == {
        "subscriber": "finance",
        "event_id": "e1",
        "event_type": "t.v1",
        "payload": {"a": 1},
    }

    monkeypatch.setattr(relay_client, "call_relay", _Relay(refuse="target_not_allowed"))
    data, error, retryable = await _domain_events._dispatch_receive_via_switchboard(
        _ConfiguredClient(), None, "health", target_butler="finance", args=_EVENT
    )

    assert data is None and error == "relay_refused: target_not_allowed" and retryable is False

    for code in ("not_found", "unknown_relay"):
        monkeypatch.setattr(relay_client, "call_relay", _Relay(refuse=code, status=404))
        data, error, retryable = await _domain_events._dispatch_receive_via_switchboard(
            _ConfiguredClient(), None, "health", target_butler="finance", args=_EVENT
        )
        assert data is None and error == f"relay_unavailable: {code}" and retryable is True


async def test_switch_on_without_a_configured_switchboard_is_retryable_not_legacy(
    monkeypatch,
) -> None:
    monkeypatch.setenv("BUTLERS_SERVICE_PLANE_AUTH", "1")

    async def no_legacy(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the generic route proxy must not be used")

    monkeypatch.setattr(_domain_events, "dispatch_via_switchboard_route", no_legacy)
    relay = _Relay()
    monkeypatch.setattr(relay_client, "call_relay", relay)

    for client in (None, object()):
        data, error, retryable = await _domain_events._dispatch_receive_via_switchboard(
            client, None, "health", target_butler="finance", args=_EVENT
        )
        assert (data, retryable) == (None, True)
        assert error == "relay_unavailable: no configured Switchboard"
    assert relay.calls == []


async def test_switch_on_keeps_the_switchboard_sweep_in_process(monkeypatch) -> None:
    """The reconciliation sweep runs inside Switchboard (control_plane_internal)."""
    monkeypatch.setenv("BUTLERS_SERVICE_PLANE_AUTH", "1")
    relay = _Relay()
    monkeypatch.setattr(relay_client, "call_relay", relay)
    legacy: list[Any] = []

    async def in_process(client: Any, pool: Any, butler: str, **kwargs: Any) -> Any:
        legacy.append(client)
        return {"status": "task_created"}, None, False

    monkeypatch.setattr(_domain_events, "dispatch_via_switchboard_route", in_process)
    sweep_client = _domain_events._SwitchboardInProcessRouteClient(None)

    data, error, _ = await _domain_events._dispatch_receive_via_switchboard(
        sweep_client, None, "health", target_butler="finance", args=_EVENT
    )

    assert error is None and data == {"status": "task_created"}
    assert legacy == [sweep_client]
    assert relay.calls == []
