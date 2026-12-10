"""Qualify the existing visitor-bound lead status against real graph ownership."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic_ai_harness")
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from jvagent.action.leadgen.leadgen_action import LeadGenAction
from jvagent.action.leadgen.store import LeadRecord
from jvagent.harness.native import build_native_agent
from jvagent.memory.conversation import Conversation
from jvagent.memory.user import User
from jvagent.tooling.context import bind_dispatch_context


@pytest.mark.asyncio
async def test_native_status_uses_graph_caller_and_ignores_model_identity(
    tmp_path: Path,
) -> None:
    user = await User.create(memory_id="memory", user_id="caller")
    other = await User.create(memory_id="memory", user_id="other")
    own = await LeadRecord.get_or_create_for_user(user, required_fields=["full_name"])
    await own.set_yaml({"full_name": "Casey"})
    other_record = await LeadRecord.get_or_create_for_user(
        other, required_fields=["email"]
    )
    await other_record.set_yaml({"email": "private fixture"})
    conversation = await Conversation.create(user_id=user.user_id, session_id="session")
    await user.connect(conversation, direction="out")
    interaction = await conversation.add_interaction(
        utterance="Lead status", session_id="session"
    )
    v = SimpleNamespace(
        _agent=SimpleNamespace(id="agent"),
        user_id=user.user_id,
        session_id="session",
        channel="default",
        interaction=interaction,
    )
    action = LeadGenAction(
        default_fields={"full_name": {"required": True}, "email": {"required": True}}
    )
    directory = tmp_path / "status"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: status\ndescription: Own status\nallowed-tools: [leadgen__status]\n---\nRead status.\n"
    )
    observed: list[dict[str, Any]] = []

    def respond(messages: Any, info: Any) -> ModelResponse:
        returns = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if not returns:
            return ModelResponse(
                parts=[ToolCallPart("leadgen__status", {"user_id": "other"})]
            )
        observed.append(json.loads(returns[-1].content))
        return ModelResponse(parts=[TextPart("done")])

    async def access(name: str) -> bool:
        return True

    agent = build_native_agent(
        FunctionModel(respond),
        skill_directory=directory,
        tools=await action.get_tools(),
        access_check=access,
        instructions="Read own status.",
    )
    with bind_dispatch_context(v):
        await agent.run("Status")
    assert observed[0]["missing_fields"] == ["email"]
    assert observed[0]["score"] == 50
    assert (await LeadRecord.get_for_user(user)).get_required_fields() == ["full_name"]


@pytest.mark.asyncio
async def test_native_retrieve_does_not_create_or_rewrite_a_profile() -> None:
    user = await User.create(memory_id="memory", user_id="caller")
    conversation = await Conversation.create(user_id=user.user_id, session_id="session")
    await user.connect(conversation, direction="out")
    interaction = await conversation.add_interaction(
        utterance="Lead profile", session_id="session"
    )
    visitor = SimpleNamespace(
        _agent=SimpleNamespace(id="agent"),
        user_id=user.user_id,
        session_id="session",
        channel="default",
        interaction=interaction,
    )
    action = LeadGenAction(default_fields={"email": {"required": True}})
    tools = {tool.name: tool for tool in await action.get_native_tools()}
    assert set(tools) == {"leadgen__status", "leadgen__retrieve"}
    retrieve = tools["leadgen__retrieve"]
    assert retrieve.requires_tool_permission and retrieve.effect_class == "read"
    assert retrieve.parameters_schema["additionalProperties"] is False
    result = json.loads(await retrieve.execute(visitor=visitor))
    assert result["status"] == "empty_profile"
    assert result["missing_fields"] == ["email"]
    assert await LeadRecord.get_for_user(user) is None

    record = await LeadRecord.get_or_create_for_user(user, required_fields=["name"])
    await record.set_yaml({"name": "Casey", "_private": "hidden"})
    result = json.loads(await retrieve.execute(visitor=visitor))
    assert result["fields"] == {"name": "Casey"}
    assert result["missing_fields"] == ["email"]
    assert (await LeadRecord.get_for_user(user)).get_required_fields() == ["name"]


@pytest.mark.asyncio
async def test_local_capture_validates_before_graph_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from jvagent.action.leadgen import engine

    graph = AsyncMock()
    monkeypatch.setattr(engine, "get_user_and_interaction", graph)
    action = LeadGenAction(
        native_local_capture=True,
        default_fields={"email": {"validator": "email"}},
    )
    tools = {tool.name: tool for tool in await action.get_native_tools()}
    capture = tools["leadgen__capture"]
    assert capture.requires_tool_permission
    assert (
        capture.parameters_schema["properties"]["fields"]["additionalProperties"]
        is False
    )
    for fields in (
        {"_leadgen_sync_digest": "forged"},
        {"unknown": "value"},
        {"email": "invalid"},
        {"email": "   "},
    ):
        result = json.loads(await capture.execute(visitor=object(), fields=fields))
        assert result["status"] == "invalid-argument"
    graph.assert_not_called()
    action.sync_destinations = [{"server": "fixture"}]
    with pytest.raises(ValueError, match="without skill hooks or sync"):
        await action.get_native_tools()


@pytest.mark.asyncio
async def test_interrupted_local_capture_recovers_only_its_own_durable_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from jvagent.action.leadgen import native_capture
    from jvagent.harness import effect_recovery
    from jvagent.harness.step_store import InteractionStepStore

    user = await User.create(memory_id="memory", user_id="caller")
    conversation = await Conversation.create(user_id="caller", session_id="session")
    await user.connect(conversation, direction="out")
    interaction = await conversation.add_interaction(
        utterance="Capture", session_id="session"
    )
    interaction.native_run = {"run_id": "capture-run", "status": "running"}
    await interaction.save()
    action = await LeadGenAction.create(
        agent_id="agent",
        native_local_capture=True,
        default_fields={"interest": {"merge": True}},
    )
    host = SimpleNamespace(id="agent", get_actions=AsyncMock(return_value=[action]))
    monkeypatch.setattr(Conversation, "get_agent", AsyncMock(return_value=host))
    visitor = SimpleNamespace(
        _agent=host,
        user_id="caller",
        session_id="session",
        channel="default",
        conversation=conversation,
        interaction=interaction,
    )
    profile = await LeadRecord.get_or_create_for_user(user)
    await profile.set_yaml({"interest": "old"})
    directory = tmp_path / "capture"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: capture\ndescription: Capture\nallowed-tools: [leadgen__capture]\n---\nSave interest.\n"
    )

    async def allow(name: Any) -> bool:
        return True

    def respond(messages: Any, info: Any) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "leadgen__capture",
                    {"fields": {"interest": "new"}},
                    tool_call_id="capture-call",
                )
            ]
        )

    flush = native_capture.flush_deferred_entities
    writes = []

    async def interrupt_after_save(record: LeadRecord, *, strict: bool) -> None:
        await flush(record, strict=strict)
        writes.append(record.id)
        raise asyncio.CancelledError()

    monkeypatch.setattr(native_capture, "flush_deferred_entities", interrupt_after_save)
    sdk = build_native_agent(
        FunctionModel(respond),
        skill_directory=directory,
        tools=await action.get_native_tools(),
        access_check=allow,
        tool_access_check=allow,
        step_store=InteractionStepStore(interaction, agent_id="agent"),
        instructions="Capture",
        conversation_id="session",
    )
    with bind_dispatch_context(visitor), pytest.raises(asyncio.CancelledError):
        await sdk.run("Capture", run_id="capture-run", conversation_id="session")
    monkeypatch.setattr(
        effect_recovery, "require_dead_native_owner", lambda metadata: None
    )
    readback = await LeadRecord.get_for_user(user)
    assert readback and readback.get_yaml() == {"interest": "old, new"}
    # Resolve a fresh persisted Action for operator verification.
    host.get_actions.return_value = [await LeadGenAction.get(action.id)]

    async def inspect() -> Any:
        return await effect_recovery.inspect_effect_recovery(interaction, conversation)

    inspection = await inspect()
    assert inspection.facts["verified_result"] == {
        "status": "verified",
        "fields_verified": ["interest"],
    }
    assert "old, new" not in str(inspection.facts)
    assert writes == [readback.id]
    # The previous wheel writes the frontmatter and drops unknown graph fields.
    readback.native_capture_receipt = ""
    await readback.save()
    readback = await LeadRecord.get_for_user(user)
    assert readback and readback.get_yaml() == {"interest": "old, new"}
    assert (await inspect()).facts == inspection.facts
    await readback.set_yaml(
        {**readback.get_yaml(), "_leadgen_native_capture_receipt": "0" * 64}
    )
    assert (await inspect()).facts == inspection.facts
    readback.native_capture_receipt = "0" * 64
    await readback.save()
    with pytest.raises(ValueError, match="matching durable receipt"):
        await inspect()
    readback.native_capture_receipt = ""
    await readback.update_yaml({"interest": "changed"})
    with pytest.raises(ValueError, match="matching durable receipt"):
        await inspect()
    await readback.update_yaml(
        {"interest": "old, new"}, native_capture_receipt="another-call"
    )
    with pytest.raises(ValueError, match="matching durable receipt"):
        await inspect()
    host.get_actions.return_value[0].default_fields = {"interest": {"merge": False}}
    with pytest.raises(ValueError, match="resource is unbound or changed"):
        await inspect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "skill_name, verified_sender, pending_legacy",
    [
        ("product_inquiry_leads", True, False),
        ("example_leadgen", False, False),
        ("product_inquiry_leads", True, True),
    ],
)
async def test_scoped_capture_uses_stock_skill_and_requires_file_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skill_name: str,
    verified_sender: bool,
    pending_legacy: bool,
) -> None:
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    import yaml
    from jvspatial.storage.interfaces.local import LocalFileInterface

    from jvagent.action.leadgen import native_storage, sync
    from jvagent.action.mcp.mcp_action import MCPAction
    from jvagent.core.app import App
    from jvagent.harness.effect_recovery import inspect_effect_recovery
    from jvagent.harness.step_store import InteractionStepStore
    from jvagent.tooling.channel_identity import bind_verified_channel_sender

    source = (
        Path(__file__).resolve().parents[3]
        / "examples/jvagent_app/agents/jvagent/leadgen_agent"
    )
    config = {
        a["action"]: a["context"]
        for a in yaml.safe_load((source / "agent.yaml").read_text())["actions"]
    }
    fixture = LocalFileInterface(root_dir=str(tmp_path / "files"))
    monkeypatch.setenv("JVSPATIAL_FILES_ROOT_PATH", str(fixture.root_dir))
    monkeypatch.setattr(
        App,
        "get",
        AsyncMock(
            return_value=SimpleNamespace(
                file_storage_enabled=True,
                get_file_interface=AsyncMock(return_value=fixture),
                now=AsyncMock(side_effect=lambda: datetime.now(timezone.utc)),
            )
        ),
    )
    action = LeadGenAction(
        agent_id="agent",
        native_scoped_capture_skills=[skill_name],
        **config["jvagent/leadgen"],
    )
    action._registry.discover([str(source / "skills")])
    destination = MCPAction(agent_id="agent", **config["jvagent/mcp"])
    monkeypatch.setattr(
        LeadGenAction, "get_action", AsyncMock(return_value=destination)
    )
    user = await User.create(
        user_id="12025550101", name="Avery Vale", memory_id="memory"
    )
    previous = {"name": "Avery Vale"}
    if pending_legacy:
        old_record = await LeadRecord.get_or_create_for_user(user)
        await old_record.set_yaml(previous)
        await old_record.set_sync_receipts(
            {
                "a"
                * 64: {
                    "connector": "leadfile",
                    "profile": sync.compute_digest(previous),
                    "request": "b" * 64,
                    "status": "pending",
                }
            }
        )
    conv = await Conversation.create(user_id=user.user_id, session_id="session")
    await user.connect(conv, direction="out")
    turn = await conv.add_interaction(
        utterance="Fixture lead", session_id="session", channel="whatsapp"
    )
    turn.native_run = {"status": "running", "run_id": "lead-file"}
    await turn.save()
    host = SimpleNamespace(id="agent", get_actions=AsyncMock(return_value=[action]))
    monkeypatch.setattr(Conversation, "get_agent", AsyncMock(return_value=host))

    class Visitor:
        _agent = host
        agent_id = host.id
        user_id = user.user_id
        session_id = "session"
        channel = "whatsapp"
        interaction = turn
        conversation = conv

    visitor = Visitor()
    if verified_sender:
        bind_verified_channel_sender(
            visitor, agent_id="agent", sender=user.user_id, channel="whatsapp"
        )
    else:
        visitor._public_identity = object()

    native_name = skill_name.replace("_", "-")
    fields = {"interested_products": "trial"}
    if not verified_sender:
        fields.update(full_name="Robin Vale", email="robin@example.invalid")
    args = {"fields": fields, "skill": native_name}
    observed = []

    def respond(messages: Any, info: Any) -> ModelResponse:
        for message in messages:
            for part in message.parts:
                if (
                    isinstance(part, ToolReturnPart)
                    and part.tool_name == "leadgen__capture"
                ):
                    observed.append(json.loads(part.content))
                    return ModelResponse(parts=[TextPart("Checked")])
        assert "leadgen__capture" in {t.name for t in info.function_tools}
        return ModelResponse(
            parts=[ToolCallPart("leadgen__capture", args, tool_call_id="capture")]
        )

    async def allow(name: Any) -> bool:
        return True

    # Interrupt the adapter after storage so the SDK has a started effect only.
    import asyncio

    original_store = native_storage.store_file

    async def interrupted(*args: Any) -> None:
        await original_store(*args)
        raise asyncio.CancelledError()

    monkeypatch.setattr(native_storage, "store_file", interrupted)
    sdk = build_native_agent(
        FunctionModel(respond),
        skill_directory=source / "skills" / skill_name,
        action_skill_bases=await action.get_native_skill_bases(),
        tools=await action.get_native_tools(),
        access_check=allow,
        tool_access_check=allow,
        available_actions=["LeadGenAction", "MCPAction"],
        step_store=InteractionStepStore(turn, agent_id=host.id),
        instructions="Capture",
        conversation_id=conv.session_id,
    )
    if pending_legacy:
        with bind_dispatch_context(visitor):
            await sdk.run(
                turn.utterance, run_id="lead-file", conversation_id=conv.session_id
            )
        profile = await LeadRecord.get_for_user(user)
        assert profile and profile.get_yaml() == previous
        assert observed[0]["status"] == "needs-reconciliation"
        assert observed[0]["fields_saved"] == []
        assert not list(fixture.root_dir.rglob("lead.json"))
        return
    with bind_dispatch_context(visitor), pytest.raises(asyncio.CancelledError):
        await sdk.run(
            turn.utterance, run_id="lead-file", conversation_id=conv.session_id
        )
    profile = (await LeadRecord.get_for_user(user)).get_yaml()
    expected_contact = (
        {"name": "Avery Vale", "phone": user.user_id}
        if verified_sender
        else {"name": "Robin Vale", "email": "robin@example.invalid"}
    )
    assert profile == {"interested_products": "trial", **expected_contact}
    (path,) = fixture.root_dir.rglob("lead.json")
    assert path.parent.name == user.user_id
    assert json.loads(path.read_text().removeprefix("Lead profile: ")) == profile
    monkeypatch.setattr(
        "jvagent.harness.effect_recovery.require_dead_native_owner",
        lambda metadata: None,
    )
    receipt = await inspect_effect_recovery(turn, conv)
    assert receipt.facts["verified_result"] == {
        "status": "verified",
        "storage": "scoped-file",
    }
    path.write_text("superseded")
    with pytest.raises(ValueError, match="differs"):
        await inspect_effect_recovery(turn, conv)
