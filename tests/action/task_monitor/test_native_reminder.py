"""Reminder tool only creates an acknowledged task for the admitted caller."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from jvagent.action.task_monitor.native_reminder import native_reminder_tool
from jvagent.action.task_monitor.task_monitor import TaskMonitor
from jvagent.harness.mutation_tools import bind_mutation_effect
from jvagent.memory.conversation import Conversation
from jvagent.memory.distributed_conversation_lock import conversation_mutation_lock
from jvagent.memory.task_store import TaskStore
from jvagent.tooling.context import bind_dispatch_context


@pytest.mark.asyncio
async def test_native_web_reminder_reuses_intent_and_verifies_persisted_task(
    monkeypatch: Any,
    tmp_path: Path,
) -> None:
    pytest.importorskip("pydantic_ai_harness")
    conversation = await Conversation.create(user_id="caller", session_id="s")
    primary = tmp_path / "scheduler"
    primary.mkdir()
    delivery = tmp_path / "reminder-delivery"
    delivery.mkdir()
    (delivery / "SKILL.md").write_text(
        "---\nname: reminder-delivery\ndescription: Deliver\nallowed-tools: []\n"
        "---\nRepeat the stored reminder.\n"
    )
    action = SimpleNamespace(skill_directory=str(primary), skill_directories=[])
    agent = SimpleNamespace(
        id="agent",
        get_action_by_type=AsyncMock(
            side_effect=lambda name: action if name == "NativeHarnessAction" else None
        ),
    )
    monkeypatch.setattr(Conversation, "get_agent", AsyncMock(return_value=agent))
    visitor = SimpleNamespace(
        _agent=agent,
        agent_id=agent.id,
        user_id="caller",
        session_id="s",
        channel="default",
        conversation=conversation,
        interaction=SimpleNamespace(user_id="caller", session_id="s", id="turn"),
    )
    tool = native_reminder_tool("monitor", "reminder-delivery")
    arguments = {"message": "Rehearsal CEDAR-47", "delay_minutes": 1}
    with bind_dispatch_context(visitor):
        effect = await tool.effect_identity(
            run_id="test-run", tool_call_id="initial", arguments=arguments
        )
        assert effect == await tool.effect_identity(
            run_id="test-run", tool_call_id="repeated", arguments=arguments
        )
        with bind_mutation_effect(effect):
            async with conversation_mutation_lock(conversation.id):
                results = await asyncio.wait_for(
                    asyncio.gather(
                        tool.call(visitor=visitor, **arguments),
                        tool.call(visitor=visitor, **arguments),
                    ),
                    timeout=5,
                )
            first, second = (json.loads(result.content) for result in results)
            verify = await tool.verify_recovery(visitor=visitor, arguments=arguments)
            assert first == second
            assert verify.return_value["task_id"] == first["task_id"]
            with pytest.raises(ValueError, match="recorded intent"):
                await tool.verify_recovery(
                    visitor=visitor, arguments={**arguments, "message": "Changed"}
                )
        (delivery / "SKILL.md").write_text(
            "---\nname: reminder-delivery\ndescription: Deliver\nallowed-tools: [extra]\n"
            "---\nRepeat the reminder.\n"
        )
        new_effect = await tool.effect_identity(
            run_id="other", tool_call_id="other", arguments=arguments
        )
        with bind_mutation_effect(new_effect):
            with pytest.raises(ValueError, match="tool-free"):
                await tool.call(visitor=visitor, **arguments)
        visitor._native_task_dispatch = object()
        with pytest.raises(ValueError, match="current web conversation"):
            await tool.effect_identity(
                run_id="recur", tool_call_id="recur", arguments=arguments
            )
    persisted = await Conversation.get(conversation.id)
    task = TaskStore(persisted).get(first["task_id"])
    assert len(persisted.tasks) == 1
    assert task and task.status == "pending"
    assert task.data["context"] == arguments["message"]
    assert task.data["not_before"] == first["not_before"]


@pytest.mark.asyncio
async def test_native_web_reminder_requires_a_configured_skill() -> None:
    assert await TaskMonitor().get_native_tools() == []
    with pytest.raises(ValueError, match="installed skill name"):
        await TaskMonitor(native_web_reminder_skill="../foreign").get_native_tools()
    tool = (
        await TaskMonitor(
            native_web_reminder_skill="reminder-delivery"
        ).get_native_tools()
    )[0]
    assert tool.requires_tool_permission and tool.binds_visitor
