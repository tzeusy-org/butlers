"""Regression coverage for approvals ToolMeta handoff at daemon startup."""

from __future__ import annotations

from dataclasses import replace as dc_replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import FastMCP as RuntimeFastMCP

from butlers.config import ConfigError, load_config
from butlers.core.tool_catalog import ToolCatalogError
from butlers.daemon import ButlerDaemon
from butlers.modules.approvals.command_contracts import ApprovalCommandContractError
from butlers.modules.approvals.module import ApprovalsConfig, ApprovalsModule
from butlers.modules.base import ToolMeta
from butlers.modules.email import EmailConfig, EmailModule
from butlers.modules.memory import MemoryModule, MemoryModuleConfig
from butlers.modules.whatsapp import WhatsAppConfig, WhatsAppModule
from tests.modules.test_module_approvals import MockDB

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]


class _MetadataModule:
    name = "email"

    def tool_metadata(self) -> dict[str, ToolMeta]:
        return {"email_send_message": ToolMeta(arg_sensitivities={"to": True, "body": False})}


class _ApprovalsModuleProbe:
    name = "approvals"

    def __init__(self) -> None:
        self.received_tool_metadata: dict[str, ToolMeta] | None = None
        self.tool_executor = None

    def set_tool_metadata(self, metadata: dict[str, ToolMeta]) -> None:
        self.received_tool_metadata = metadata

    def tool_metadata(self) -> dict[str, ToolMeta]:
        return {}

    def set_approval_policy(self, _policy: object) -> None:
        pass

    def set_tool_executor(self, executor: object) -> None:
        self.tool_executor = executor

    async def execute_approved_card(self, action_id: object, *, tool_names: object) -> bool:
        return True


class _UnexpectedMetadataModule:
    name = "email"

    def tool_metadata(self) -> dict[str, ToolMeta]:
        raise AssertionError("ToolMeta must not be collected without an approvals module")


class _ConflictingMetadataModule:
    name = "email"

    def tool_metadata(self) -> dict[str, ToolMeta]:
        return {
            "email_send_message": ToolMeta(
                canonical_name="WRONG",
                module_name="OTHER",
                group_name="legacy",
                namespace="custom.legacy",
                llm_presentable=False,
                load_posture="eager",
            )
        }


def _register_stub_tools(mcp: RuntimeFastMCP, names: list[str]) -> None:
    """Register no-op tools so validate_approval_config sees them as known.

    Lets tests exercise a single module's gate wiring without registering
    every module a real roster butler activates.
    """
    for name in names:

        async def _stub() -> dict:
            return {}

        mcp.tool(name=name)(_stub)


def _approval_wiring_daemon(
    roster_name: str,
    modules: list[object],
    *,
    mcp: object | None = None,
) -> ButlerDaemon:
    """Build the real daemon boundary used by startup-wiring tests."""
    db = MockDB()
    butler_dir = _REPO_ROOT / "roster" / roster_name
    cfg_dir = (
        butler_dir if (butler_dir / "butler.toml").exists() else _REPO_ROOT / "roster" / "jarvis"
    )
    daemon = ButlerDaemon(cfg_dir, db=db)
    daemon.config = load_config(cfg_dir)
    if roster_name != daemon.config.name:
        daemon.config = dc_replace(daemon.config, name=roster_name)
        if roster_name == "home":
            daemon.config.modules["approvals"] = {"enabled": True, "gated_tools": {}}
    daemon.mcp = mcp if mcp is not None else RuntimeFastMCP(f"test-{roster_name}")
    daemon._modules = modules
    return daemon


async def test_enabled_home_roster_injects_metadata_and_applies_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Jarvis's enabled approvals runtime receives metadata and applies its gate setup."""
    approvals = _ApprovalsModuleProbe()
    apply_gates = AsyncMock(return_value={})
    monkeypatch.setattr("butlers.daemon.apply_approval_gates", apply_gates)

    daemon = _approval_wiring_daemon(
        "home",
        [_MetadataModule(), approvals],
        mcp=RuntimeFastMCP("test-home"),
    )

    result = await daemon._apply_approval_gates()

    assert result == {}
    assert approvals.received_tool_metadata == {
        "email_send_message": ToolMeta(arg_sensitivities={"to": True, "body": False}),
    }
    assert approvals.tool_executor is not None
    apply_gates.assert_awaited_once()
    assert apply_gates.await_args.args[1].enabled is True
    assert apply_gates.await_args.kwargs["tool_metadata"] == {
        "email_send_message": ToolMeta(arg_sensitivities={"to": True, "body": False}),
    }


async def test_unconfigured_approvals_module_keeps_gate_setup_inactive() -> None:
    """No configured approvals module means no gate or metadata setup work."""
    daemon = _approval_wiring_daemon("home", [_UnexpectedMetadataModule()])
    daemon.config = SimpleNamespace(name="review", modules={})

    result = await daemon._apply_approval_gates()

    assert result == {}


async def test_daemon_finalizes_complete_catalog_after_approval_phase() -> None:
    daemon = _approval_wiring_daemon("home", [])
    daemon.config = SimpleNamespace(name="home", modules={})

    @daemon.mcp.tool(description="Notify the owner.")
    async def notify(message: str) -> dict[str, str]:
        return {"message": message}

    daemon._registered_tool_names = {"notify"}
    daemon._tool_module_map = {"notify": "core"}
    names_before = {tool.name for tool in await daemon.mcp.list_tools()}

    await daemon._apply_approval_gates()
    first = await daemon._finalize_tool_catalog()
    second = await daemon._finalize_tool_catalog()

    assert first is second
    assert daemon.tool_catalog is first
    assert first.classification_complete is True
    assert first["notify"].namespace == "core.notifications"
    assert {tool.name for tool in await daemon.mcp.list_tools()} == names_before

    daemon._tool_catalog = None
    daemon._tool_module_map = {}
    with pytest.raises(ToolCatalogError, match="no owner"):
        await daemon._finalize_tool_catalog()
    assert daemon._tool_catalog is None

    legacy = _approval_wiring_daemon("home", [])
    legacy.config = SimpleNamespace(name="home", modules={})

    @legacy.mcp.tool()
    async def legacy_catalog_tool() -> None:
        pass

    legacy._registered_tool_names = {"legacy_catalog_tool"}
    legacy._tool_module_map = {"legacy_catalog_tool": "legacy"}
    legacy._resolved_tool_metadata = {
        "legacy_catalog_tool": ToolMeta(
            canonical_name="legacy_catalog_tool",
            module_name="legacy",
            group_name="legacy",
            namespace="legacy.legacy",
            llm_presentable=True,
            load_posture="eager",
        )
    }
    complete = await legacy._finalize_tool_catalog()
    legacy._resolved_tool_metadata = {"legacy_catalog_tool": ToolMeta()}
    incomplete = await legacy._finalize_tool_catalog()

    assert complete.classification_complete is True
    assert incomplete.classification_complete is False
    assert complete.generation_digest != incomplete.generation_digest
    assert incomplete is legacy.tool_catalog


async def test_conflicting_module_exposure_metadata_fails_before_central_merge() -> None:
    daemon = _approval_wiring_daemon("home", [_ConflictingMetadataModule()])
    daemon.config = SimpleNamespace(name="home", modules={})
    _register_stub_tools(daemon.mcp, ["email_send_message"])
    daemon._registered_tool_names = {"email_send_message"}
    daemon._tool_module_map = {"email_send_message": "email"}

    with pytest.raises(ToolCatalogError, match="canonical name mismatch"):
        await daemon._apply_approval_gates()


async def test_enabled_gates_receive_the_deterministic_approval_push_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daemon, not an LLM tool, owns park → Switchboard push wiring."""
    config = load_config(_REPO_ROOT / "roster" / "jarvis")
    approvals = _ApprovalsModuleProbe()
    apply_gates = AsyncMock(return_value={})
    push_runtime = object()
    monkeypatch.setattr("butlers.daemon.apply_approval_gates", apply_gates)

    warn_if_secret_missing = AsyncMock()
    mcp = RuntimeFastMCP("test-jarvis")
    _register_stub_tools(mcp, list(config.modules["approvals"]["gated_tools"]))
    daemon = _approval_wiring_daemon(
        "jarvis",
        [_MetadataModule(), approvals],
        mcp=mcp,
    )
    daemon.config = config
    monkeypatch.setattr(daemon, "_build_approval_push_runtime", lambda: push_runtime)
    monkeypatch.setattr(
        daemon,
        "_warn_if_approval_callback_secret_missing",
        warn_if_secret_missing,
    )

    result = await daemon._apply_approval_gates()

    assert result == {}
    assert apply_gates.await_args.kwargs["approval_push_runtime"] is push_runtime
    assert daemon._approval_push_runtime is push_runtime
    warn_if_secret_missing.assert_awaited_once()


async def test_direct_owner_registry_validation_cannot_be_skipped_by_lightweight_probe() -> None:
    """A non-daemon probe cannot turn owner-command validation into a no-op."""
    approvals = _ApprovalsModuleProbe()
    daemon = SimpleNamespace(
        config=SimpleNamespace(name="switchboard", modules={"approvals": {}}),
        _active_modules=[approvals],
        mcp=RuntimeFastMCP("switchboard-missing-owner-command"),
    )

    with pytest.raises(ApprovalCommandContractError, match="connector_disconnect"):
        await ButlerDaemon._apply_approval_gates(daemon)


async def test_startup_rejects_gated_tool_that_no_module_registered() -> None:
    """bu-0edh2: real daemon startup fails closed on an unregistered gated tool.

    validate_approval_config() must actually run inside _apply_approval_gates(),
    not just be exercised by a unit test that calls it directly.
    """
    approvals = _ApprovalsModuleProbe()
    daemon = SimpleNamespace(
        config=SimpleNamespace(
            name="home",
            modules={
                "approvals": {
                    "enabled": True,
                    "gated_tools": {"phantom_delete_everything": {}},
                }
            },
        ),
        _active_modules=[approvals],
        mcp=RuntimeFastMCP("home-unregistered-gated-tool"),
    )

    with pytest.raises(ConfigError, match="phantom_delete_everything"):
        await ButlerDaemon._apply_approval_gates(daemon)


class _DeclaredWriteToolModule:
    name = "spotify"

    def tool_metadata(self) -> dict[str, ToolMeta]:
        return {"spotify_play": ToolMeta(arg_sensitivities={"_write": True})}


async def test_startup_rejects_chat_reachable_write_tool_missing_gated_entry() -> None:
    """bu-0edh2: real daemon startup fails closed on an ungated declared write tool."""
    approvals = _ApprovalsModuleProbe()
    mcp = RuntimeFastMCP("home-ungated-write-tool")
    _register_stub_tools(mcp, ["spotify_play"])
    daemon = SimpleNamespace(
        config=SimpleNamespace(
            name="home",
            modules={"approvals": {"enabled": True, "gated_tools": {}}},
        ),
        _active_modules=[_DeclaredWriteToolModule(), approvals],
        mcp=mcp,
    )

    with pytest.raises(ConfigError, match="spotify_play"):
        await ButlerDaemon._apply_approval_gates(daemon)


async def test_relationship_registration_dispatches_legacy_merge_via_memory_callable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real Relationship module registration owns legacy merge recovery.

    Relationship enables the approvals action surface and gates only the new
    curation replay command. Its registered executor must still resolve the
    canonical legacy merge memory callable directly, rather than re-enter a
    gate or depend on another butler. The legacy action name is deliberately
    mapped only at this runtime boundary; the row itself remains untouched
    until the successful execution transition persists its result and audit
    event.
    """
    config = dc_replace(load_config(_REPO_ROOT / "roster" / "jarvis"), name="relationship")
    # This focused registry contains Memory and Approvals only; scope gated_tools accordingly.
    config.modules["approvals"]["gated_tools"] = {
        "memory_reclassify": config.modules["approvals"]["gated_tools"]["memory_reclassify"],
    }
    db = MockDB()
    db.schema = "relationship"
    memory = MemoryModule()
    approvals = ApprovalsModule()

    daemon = ButlerDaemon(_REPO_ROOT / "roster" / "jarvis", db=db)
    daemon.config = config
    daemon.mcp = RuntimeFastMCP("relationship")
    daemon._modules = [memory, approvals]
    daemon._module_configs = {
        "memory": MemoryModuleConfig(**config.modules["memory"]),
        "approvals": ApprovalsConfig(**config.modules["approvals"]),
    }

    await daemon._register_module_tools()

    merge = AsyncMock(
        return_value={
            "source_entity_id": "source",
            "target_entity_id": "target",
            "facts_repointed": 2,
        }
    )
    monkeypatch.setattr("butlers.modules.memory.tools.entities.entity_merge", merge)
    monkeypatch.setattr(memory, "_get_or_create_chronicler_pool", AsyncMock(return_value=None))
    monkeypatch.setattr(memory, "_get_or_create_relationship_pool", AsyncMock(return_value=None))

    originals = await daemon._apply_approval_gates()

    assert set(originals) == {"memory_reclassify"}
    assert approvals._tool_executor is not None

    action_id = db._insert_action(
        tool_name="entity_merge",
        tool_args={"source_entity_id": "source", "target_entity_id": "target"},
        status="approved",
    )
    dispatch_tool = await daemon.mcp.get_tool("dispatch_approved_action")

    result = await dispatch_tool.fn(action_id=str(action_id))

    assert result["status"] == "executed"
    assert result["tool_name"] == "entity_merge"  # provenance is not rewritten
    assert result["execution_result"]["success"] is True
    merge.assert_awaited_once_with(db, "source", "target")
    assert db.pending_actions[action_id]["status"] == "executed"
    event_types = [call["args"][0] for call in db.approval_events]
    assert "action_execution_succeeded" in event_types


async def test_owning_daemon_executes_approved_notify_over_its_proof_hop_once() -> None:
    """An approved notify runs in its owning daemon, never re-entering notify().

    RFC 0038 D13: the owning daemon's executor holds the approved row and hands
    its authenticated approved-notify hop the exact action id, stored-call digest
    and canonical envelope the single-use proof binds. Only then is the row
    marked executed.
    """
    from butlers.core.approved_delivery import approved_notify_request
    from butlers.modules.approvals.execution_context import approval_tool_args_digest

    config = dc_replace(load_config(_REPO_ROOT / "roster" / "jarvis"), name="relationship")
    config.modules["approvals"]["gated_tools"] = {
        "memory_reclassify": config.modules["approvals"]["gated_tools"]["memory_reclassify"],
    }
    db = MockDB()
    db.schema = "relationship"
    memory = MemoryModule()
    approvals = ApprovalsModule()
    daemon = ButlerDaemon(_REPO_ROOT / "roster" / "jarvis", db=db)
    daemon.config = config
    daemon.mcp = RuntimeFastMCP("relationship")
    daemon._modules = [memory, approvals]
    daemon._module_configs = {
        "memory": MemoryModuleConfig(**config.modules["memory"]),
        "approvals": ApprovalsConfig(**config.modules["approvals"]),
    }
    hop = AsyncMock(return_value={"status": "ok", "message_id": "m-1"})
    daemon._approved_notify_dispatch = hop
    daemon.switchboard_client = SimpleNamespace(call_tool=AsyncMock())
    await daemon._register_module_tools()
    await daemon._apply_approval_gates()

    tool_args = {"intent": "send", "channel": "telegram", "message": "Approved words"}
    action_id = db._insert_action(tool_name="notify", tool_args=tool_args, status="approved")
    dispatch_tool = await daemon.mcp.get_tool("dispatch_approved_action")

    result = await dispatch_tool.fn(action_id=str(action_id))

    assert result["status"] == "executed", result
    hop.assert_awaited_once()
    sent_action, sent_digest, envelope = hop.await_args.args
    assert str(sent_action) == str(action_id)
    assert sent_digest == approval_tool_args_digest(tool_args)
    assert envelope == approved_notify_request("relationship", tool_args)
    daemon.switchboard_client.call_tool.assert_not_awaited()
    assert db.pending_actions[action_id]["status"] == "executed"

    # The row is executed: a second dispatch cannot replay the send.
    replay = await dispatch_tool.fn(action_id=str(action_id))
    assert replay.get("status") != "pending_approval"
    hop.assert_awaited_once()


async def test_messenger_registered_email_reply_replays_approved_parked_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A canonical parked reply executes once through Jarvis's native email handler."""
    config = load_config(_REPO_ROOT / "roster" / "jarvis")
    db = MockDB()
    db.schema = "messenger"
    email = EmailModule()
    approvals = ApprovalsModule()

    daemon = ButlerDaemon(_REPO_ROOT / "roster" / "jarvis", db=db)
    daemon.config = config
    daemon.mcp = RuntimeFastMCP("jarvis")
    daemon._modules = [email, approvals]
    daemon._module_configs = {
        "email": EmailConfig(**config.modules["email"]),
        "approvals": ApprovalsConfig(**config.modules["approvals"]),
    }

    await daemon._register_module_tools()
    registered = {tool.name for tool in await daemon.mcp.list_tools()}
    _register_stub_tools(
        daemon.mcp,
        [name for name in config.modules["approvals"]["gated_tools"] if name not in registered],
    )
    reply = AsyncMock(return_value={"status": "sent", "thread_id": "gmail-thread-7"})
    monkeypatch.setattr(email, "_reply_to_thread", reply)
    await daemon._apply_approval_gates()

    action_id = db._insert_action(
        tool_name="email_reply_to_thread",
        tool_args={
            "to": "chatterbox97@gmail.com",
            "thread_id": "gmail-thread-7",
            "body": "Thanks for the update.",
            "subject": "[relationship] Re: Update",
        },
        status="pending",
    )
    approved = await approvals._approve_action(
        str(action_id),
        actor={
            "type": "human",
            "id": "owner",
            "name": "Owner",
            "authenticated": True,
            "roles": ["owner"],
        },
    )
    assert approved["status"] == "executed"

    dispatch_tool = await daemon.mcp.get_tool("dispatch_approved_action")
    result = await dispatch_tool.fn(action_id=str(action_id))

    assert result["status"] == "executed"
    reply.assert_awaited_once_with(
        "chatterbox97@gmail.com",
        "gmail-thread-7",
        "Thanks for the update.",
        "[relationship] Re: Update",
    )
    assert db.pending_actions[action_id]["status"] == "executed"
    event_types = [call["args"][0] for call in db.approval_events]
    assert event_types == [
        "action_approved",
        "action_execution_succeeded",
    ]


@pytest.mark.parametrize(
    ("send_enabled", "expected_status", "expected_execution_event"),
    (
        (False, "approved", "action_execution_failed"),
        (True, "executed", "action_execution_succeeded"),
    ),
)
async def test_messenger_whatsapp_replay_respects_runtime_send_policy(
    monkeypatch: pytest.MonkeyPatch,
    send_enabled: bool,
    expected_status: str,
    expected_execution_event: str,
) -> None:
    config = load_config(_REPO_ROOT / "roster" / "jarvis")
    db = MockDB()
    db.schema = "messenger"
    whatsapp = WhatsAppModule()
    approvals = ApprovalsModule()

    daemon = ButlerDaemon(_REPO_ROOT / "roster" / "jarvis", db=db)
    daemon.config = config
    daemon.mcp = RuntimeFastMCP("jarvis")
    daemon._modules = [whatsapp, approvals]
    daemon._module_configs = {
        "whatsapp": WhatsAppConfig(send_tools=True, send_enabled=send_enabled),
        "approvals": ApprovalsConfig(**config.modules["approvals"]),
    }

    await daemon._register_module_tools()
    registered = {tool.name for tool in await daemon.mcp.list_tools()}
    _register_stub_tools(
        daemon.mcp,
        [name for name in config.modules["approvals"]["gated_tools"] if name not in registered],
    )
    send = AsyncMock(return_value={"status": "sent", "message_id": "wa-7"})
    monkeypatch.setattr(whatsapp, "_send_message", send)
    await daemon._apply_approval_gates()

    action_id = db._insert_action(
        tool_name="whatsapp_send_message",
        tool_args={
            "recipient": "15551234567@s.whatsapp.net",
            "text": "[relationship] Policy check",
        },
        status="pending",
    )
    result = await approvals._approve_action(
        str(action_id),
        actor={
            "type": "human",
            "id": "owner",
            "name": "Owner",
            "authenticated": True,
            "roles": ["owner"],
        },
    )

    assert result["status"] == expected_status
    if send_enabled:
        assert db.pending_actions[action_id]["execution_result"] is not None
        send.assert_awaited_once_with(
            recipient="15551234567@s.whatsapp.net",
            text="[relationship] Policy check",
        )
    else:
        assert db.pending_actions[action_id]["execution_result"] is None
        send.assert_not_awaited()
    event_types = [call["args"][0] for call in db.approval_events]
    assert expected_execution_event in event_types


class _DeferringModuleProbe:
    name = "calendar"

    def __init__(self) -> None:
        self.card_executor = None

    def tool_metadata(self) -> dict[str, ToolMeta]:
        return {}

    def set_approved_card_executor(self, execute: object) -> None:
        self.card_executor = execute


async def test_a_module_that_defers_its_own_steps_gets_the_approvals_card_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The approvals executor's retry is handed to a module that asks for it, and no other."""
    approvals = _ApprovalsModuleProbe()
    calendar = _DeferringModuleProbe()
    monkeypatch.setattr("butlers.daemon.apply_approval_gates", AsyncMock(return_value={}))
    daemon = _approval_wiring_daemon("home", [calendar, approvals], mcp=RuntimeFastMCP("test-home"))

    await daemon._apply_approval_gates()

    assert calendar.card_executor == approvals.execute_approved_card
