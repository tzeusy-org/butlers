"""Named relays refuse before contacting any target (RFC 0038 D7, bu-2c1g7v)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from butlers.core.service_plane.relays import (
    RelayEndpoint,
    RelayRefused,
    ServiceCaller,
    relay_call,
    target_is_llm_presentable,
)

_TRAVEL = ServiceCaller(workload="butlers-up", daemon="travel")


class _SnapshotArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trip_id: str


def _endpoint(tool: str = "memory_get_service") -> RelayEndpoint:
    # memory_get_service is declared presentable=False in the presentation inventory.
    return RelayEndpoint(
        name="memory.catalog_fetch",
        target_butlers=frozenset({"health"}),
        target_tool=tool,
        args_model=_SnapshotArgs,
        allowed_callers=frozenset({_TRAVEL}),
    )


class _Target:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, butler: str, tool: str, args: dict[str, Any]) -> Any:
        self.calls.append((butler, tool, args))
        return {"ok": True}


async def test_an_allowed_caller_reaches_the_one_fixed_target_with_validated_args() -> None:
    target = _Target()

    result = await relay_call(_endpoint(), _TRAVEL, {"trip_id": "t1"}, target)

    assert result == {"ok": True}
    assert target.calls == [("health", "memory_get_service", {"trip_id": "t1"})]


async def test_a_multi_target_relay_dispatches_only_to_a_listed_butler_its_prepare_picks() -> None:
    async def prepare(caller: ServiceCaller, validated: BaseModel) -> tuple[str, dict[str, Any]]:
        # A prepare may read (the memory catalog's owner row) before it picks.
        return validated.model_dump()["trip_id"], {"from": caller.daemon}

    endpoint = RelayEndpoint(
        name="multi",
        target_butlers=frozenset({"health", "finance"}),
        target_tool="memory_get_service",
        args_model=_SnapshotArgs,
        allowed_callers=frozenset({_TRAVEL}),
        prepare=prepare,
    )
    target = _Target()

    await relay_call(endpoint, _TRAVEL, {"trip_id": "health"}, target)
    with pytest.raises(RelayRefused) as refused:
        await relay_call(endpoint, _TRAVEL, {"trip_id": "messenger"}, target)

    assert refused.value.code == "target_not_allowed"
    assert target.calls == [("health", "memory_get_service", {"from": "travel"})]


async def test_a_multi_target_relay_without_prepare_refuses_rather_than_guessing() -> None:
    endpoint = RelayEndpoint(
        name="multi",
        target_butlers=frozenset({"health", "finance"}),
        target_tool="memory_get_service",
        args_model=_SnapshotArgs,
        allowed_callers=frozenset({_TRAVEL}),
    )
    target = _Target()

    with pytest.raises(RelayRefused) as refused:
        await relay_call(endpoint, _TRAVEL, {"trip_id": "t1"}, target)

    assert refused.value.code == "target_not_allowed"
    assert target.calls == []


@pytest.mark.parametrize(
    ("caller", "args", "tool", "code"),
    [
        (None, {"trip_id": "t1"}, "memory_get_service", "caller_unauthenticated"),
        (
            ServiceCaller(workload="butlers-up", daemon="finance"),
            {"trip_id": "t1"},
            "memory_get_service",
            "caller_not_allowed",
        ),
        (
            ServiceCaller(workload="dashboard-api", daemon="travel"),
            {"trip_id": "t1"},
            "memory_get_service",
            "caller_not_allowed",
        ),
        (_TRAVEL, {"trip_id": "t1"}, "medication_travel_snapshot", "target_llm_presentable"),
        (
            _TRAVEL,
            {"trip_id": "t1", "source_butler": "health"},
            "memory_get_service",
            "args_invalid",
        ),
        (_TRAVEL, {}, "memory_get_service", "args_invalid"),
    ],
    ids=[
        "unauthenticated",
        "wrong-daemon",
        "daemon-name-from-another-workload",
        "presentable-target",
        "extra-field-such-as-source_butler",
        "missing-field",
    ],
)
async def test_every_refusal_happens_before_the_target_is_contacted(
    caller: ServiceCaller | None, args: dict[str, Any], tool: str, code: str
) -> None:
    target = _Target()

    with pytest.raises(RelayRefused) as refused:
        await relay_call(_endpoint(tool), caller, args, target)

    assert refused.value.code == code
    assert target.calls == []


def test_an_undeclared_tool_counts_as_presentable() -> None:
    assert target_is_llm_presentable("no_such_tool_is_declared_anywhere")
    assert not target_is_llm_presentable("memory_get_service")
