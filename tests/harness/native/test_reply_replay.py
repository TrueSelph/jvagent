"""Completed channel history is a graph read, never a model/effect replay."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("pydantic_ai_harness")
from pydantic_ai_harness.step_persistence import RunRecord, StepEvent

from jvagent.action.response.native_replay import replay_completed_replies
from jvagent.action.response.streaming import format_sse_chunk, stream_messages
from jvagent.harness.step_store import InteractionStepStore
from jvagent.memory.conversation import Conversation
from jvagent.memory.interaction import Interaction


async def fixture() -> tuple[Any, Any]:
    row = SimpleNamespace(
        id="interaction",
        conversation_id="conversation",
        session_id="session",
        user_id="caller",
        native_run={
            "status": "delivered",
            "run_id": "run",
            "delivery": {
                "version": 1,
                "message_id": "o.ResponseMessage.run",
                "channel": "default",
                "metadata": {
                    "is_proactive": False,
                    "observability": {"usage": {"total_tokens": 12}},
                    "host_system_context": "must not be projected",
                },
            },
        },
        native_steps={},
        save=AsyncMock(),
        closed=True,
        has_emitted=lambda: True,
        response="Approved answer",
        utterance="Original question",
        started_at=datetime.now(timezone.utc),
        completed_at=None,
        agent_trace=[
            {
                "message_id": "o.ResponseMessage.tool",
                "thought_type": "tool_call",
                "segment_id": "call",
                "content": "lookup",
                "started_at": "2026-11-05T00:00:00Z",
            }
        ],
    )
    store = InteractionStepStore(row)
    await store.register_run(RunRecord(run_id="run", conversation_id="session"))
    await store.append_event(
        StepEvent(run_id="run", kind="run_completed", step_index=1)
    )
    conversation = SimpleNamespace(
        id="conversation",
        session_id="session",
        user_id="caller",
        get_interactions=AsyncMock(return_value=[row]),
    )
    return conversation, row


async def prepare_web_delivery() -> tuple[Conversation, Interaction, str]:
    from jvspatial import flush_deferred_entities
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel
    from pydantic_ai_harness import StepPersistence

    conversation = await Conversation.create(user_id="caller", session_id="session")
    interaction = await conversation.create_interaction(
        utterance="Original question", session_id=conversation.session_id
    )
    store = InteractionStepStore(interaction, agent_id="agent")
    agent = Agent(
        TestModel(custom_output_text="Original answer"),
        capabilities=[
            StepPersistence(
                store=store,
                metadata=store.registration_metadata(),
                capture_frontier=True,
            )
        ],
    )
    result = await agent.run(
        interaction.utterance, run_id="web-delivery", conversation_id="session"
    )
    output = result.output
    interaction.native_run = {
        "status": "pending_delivery",
        "run_id": "web-delivery",
        "usage_complete": True,
        "output": output,
        "delivery": {
            "version": 1,
            "message_id": "o.ResponseMessage.web-delivery",
            "channel": "default",
            "metadata": {},
        },
    }
    await interaction.save()
    await flush_deferred_entities(interaction, strict=True)
    return conversation, interaction, output


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_web_delivery_recovers_after_notification_is_interrupted(
    monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    from jvspatial import flush_deferred_entities
    from pydantic_ai_harness.step_persistence import ToolEffectRecord

    from jvagent.action.response.channel_filter import ChannelFilter
    from jvagent.action.response.message import ResponseMessage
    from jvagent.action.response.response_bus import ResponseBus
    from jvagent.harness.recovery import NativeHistoryError, history_for_new_turn

    class GovernedFilter(ChannelFilter):
        async def filter(self, message: ResponseMessage) -> None:
            message.content = "Published answer"

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    conversation, interaction, output = await prepare_web_delivery()
    bus = ResponseBus()
    await bus.register_channel_filter(GovernedFilter(channels=["default"]))
    monkeypatch.setattr(
        bus,
        "_enqueue_and_notify",
        AsyncMock(side_effect=ConnectionAbortedError("Interrupted notification")),
    )
    with pytest.raises(ConnectionAbortedError, match="Interrupted notification"):
        await bus.publish(
            session_id=conversation.session_id,
            content=output,
            channel="default",
            interaction=interaction,
            interaction_id=interaction.id,
            user_id=conversation.user_id,
            message_id="o.ResponseMessage.web-delivery",
        )

    restored = await Interaction.find_one({"id": interaction.id})
    assert isinstance(restored, Interaction) and restored.has_emitted()
    assert restored.native_run["status"] == "pending_delivery" and not restored.closed
    assert restored.response == "Published answer"
    restored_conversation = await Conversation.find_one({"id": conversation.id})
    frames = [
        frame
        async for frame in replay_completed_replies(
            restored_conversation, user_id="caller"
        )
    ]
    assert [(frame["id"], frame["content"]) for frame in frames] == [
        ("o.ResponseMessage.web-delivery", "Published answer")
    ]
    assert [
        frame
        async for frame in replay_completed_replies(
            restored_conversation, user_id="foreign"
        )
    ] == []
    arguments = {
        "conversation_id": conversation.id,
        "user_id": "caller",
        "session_id": "session",
        "conversation": restored_conversation,
    }
    history = await history_for_new_turn(restored, **arguments)
    assert history.source == {"source_run_id": "web-delivery", "frontier": "delivered"}
    assert restored.native_run["status"] == "pending_delivery"

    restored.response = "Different published bytes"
    await restored.save()
    await flush_deferred_entities(restored, strict=True)
    with pytest.raises(NativeHistoryError, match="requires reconciliation"):
        await history_for_new_turn(restored, **arguments)
    assert [
        frame
        async for frame in replay_completed_replies(
            restored_conversation, user_id="caller"
        )
    ] == []

    restored.response = "Published answer"
    await InteractionStepStore(restored).record_tool_effect(
        ToolEffectRecord(
            run_id="web-delivery",
            tool_call_id="unsettled",
            tool_name="write",
            status="started",
        )
    )
    with pytest.raises(NativeHistoryError, match="delivery requires reconciliation"):
        await history_for_new_turn(restored, **arguments)
    assert [
        frame
        async for frame in replay_completed_replies(
            restored_conversation, user_id="caller"
        )
    ] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["adapter", "different_content", "write_failed"])
async def test_unconfirmed_web_routes_do_not_create_a_recovery_receipt(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from jvagent.action.response.response_bus import ResponseBus
    from jvagent.harness.recovery import NativeHistoryError, history_for_new_turn

    conversation, interaction, output = await prepare_web_delivery()
    bus = ResponseBus()
    if route == "adapter":
        adapter = SimpleNamespace(channel="default", send=AsyncMock(return_value=True))
        await bus.register_channel_adapter(adapter)
    elif route == "different_content":
        output = "Something other than the registered output"
    elif route == "write_failed":
        monkeypatch.setattr(
            Interaction,
            "save",
            AsyncMock(side_effect=OSError("Publication write failed")),
        )
    arguments = {
        "session_id": conversation.session_id,
        "content": output,
        "channel": "default",
        "interaction": interaction,
        "interaction_id": interaction.id,
        "user_id": conversation.user_id,
        "message_id": "o.ResponseMessage.web-delivery",
    }
    if route == "write_failed":
        with pytest.raises(OSError, match="Publication write failed"):
            await bus.publish(**arguments)
    else:
        await bus.publish(**arguments)
    restored = await Interaction.find_one({"id": interaction.id})
    assert isinstance(restored, Interaction)
    assert "web_commit_sha256" not in restored.native_run["delivery"]
    with pytest.raises(NativeHistoryError, match="requires reconciliation"):
        await history_for_new_turn(
            restored,
            conversation_id=conversation.id,
            user_id=conversation.user_id,
            session_id=conversation.session_id,
        )


@pytest.mark.asyncio
async def test_replay_has_stable_ids_governed_text_trace_and_usage() -> None:
    conversation, row = await fixture()
    row.native_run["output"] = "Ungoverned model output must not replace response"
    frames = [x async for x in replay_completed_replies(conversation, user_id="caller")]
    assert [x["id"] for x in frames] == [
        "o.ResponseMessage.tool",
        "o.ResponseMessage.run",
    ]
    assert frames[-1]["content"] == "Approved answer"
    assert frames[-1]["metadata"]["observability"]["usage"]["total_tokens"] == 12
    assert "must not be projected" not in str(frames)
    assert "Approved answer" in format_sse_chunk(frames[-1])
    assert frames[-1]["timestamp"].endswith("+00:00")
    assert frames[-1]["metadata"]["replay_input"]["content"] == "Original question"
    assert frames == [
        x async for x in replay_completed_replies(conversation, user_id="caller")
    ]
    conversation.get_interactions.assert_awaited_with(limit=20, reverse=True)


@pytest.mark.asyncio
async def test_replay_projects_only_validated_messenger_components() -> None:
    conversation, row = await fixture()
    choice = {
        "v": 1,
        "component": "choices",
        "id": "ui_" + "a" * 24,
        "props": {"options": [{"label": "Oak"}]},
        "fallback": "Choose Oak.",
    }
    row.native_run["delivery"]["metadata"]["ui"] = [
        {**choice, "internal_only": "do not disclose"},
        {**choice, "id": "other", "fallback": "malformed"},
    ]
    frames = [
        frame
        async for frame in replay_completed_replies(conversation, user_id="caller")
    ]
    assert frames[-1]["metadata"]["ui"] == [choice]
    row.native_run["delivery"]["channel"] = "whatsapp"
    frames = [
        frame
        async for frame in replay_completed_replies(conversation, user_id="caller")
    ]
    assert "ui" not in frames[-1]["metadata"]


@pytest.mark.asyncio
async def test_invalid_import_does_not_hide_completed_native_replies() -> None:
    conversation, _ = await fixture()
    conversation.native_history_import = {"status": "applied", "messages": "private"}
    frames = [x async for x in replay_completed_replies(conversation, user_id="caller")]
    assert len(frames) == 2
    assert frames[-1]["content"] == "Approved answer"
    assert "private" not in str(frames)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        "caller",
        "interaction_owner",
        "session",
        "conversation",
        "running",
        "pending_delivery",
        "delivery_unknown",
        "cancelled",
        "failed",
        "open",
        "unemitted",
        "old_receipt",
        "message_id",
        "missing_registration",
        "child_registration",
        "foreign_registration",
        "nonterminal",
    ],
)
async def test_uncertain_or_foreign_history_is_not_replayed(invalid: str) -> None:
    conversation, row = await fixture()
    user_id = "caller"
    if invalid == "caller":
        user_id = "foreign"
    elif invalid == "interaction_owner":
        row.user_id = "foreign"
    elif invalid == "session":
        row.session_id = "foreign"
    elif invalid == "conversation":
        row.conversation_id = "foreign"
    elif invalid in {
        "running",
        "pending_delivery",
        "delivery_unknown",
        "cancelled",
        "failed",
    }:
        row.native_run["status"] = invalid
    elif invalid == "open":
        row.closed = False
    elif invalid == "unemitted":
        row.has_emitted = lambda: False
    elif invalid == "old_receipt":
        row.native_run.pop("delivery")
    elif invalid == "message_id":
        row.native_run["delivery"]["message_id"] = "foreign"
    elif invalid == "missing_registration":
        row.native_steps["runs"] = []
    elif invalid == "child_registration":
        row.native_steps["runs"][0]["parent_run_id"] = "other"
    elif invalid == "foreign_registration":
        row.native_steps["runs"][0]["conversation_id"] = "foreign"
    elif invalid == "nonterminal":
        row.native_steps["events"] = []
    assert [
        x async for x in replay_completed_replies(conversation, user_id=user_id)
    ] == []


@pytest.mark.asyncio
async def test_graph_and_live_overlap_are_deduplicated_after_subscribing() -> None:
    conversation, _ = await fixture()
    frames = [x async for x in replay_completed_replies(conversation, user_id="caller")]
    subscribed = False

    async def subscribe(*args: Any, **kwargs: Any) -> None:
        nonlocal subscribed
        subscribed = True

    async def history() -> Any:
        assert subscribed
        for frame in frames:
            yield frame

    bus = SimpleNamespace(
        subscribe=subscribe,
        unsubscribe=AsyncMock(),
        get_messages=AsyncMock(
            return_value=[
                SimpleNamespace(**frame, to_dict=lambda value=frame: value)
                for frame in frames
            ]
        ),
    )
    source = stream_messages("session", bus, history=history(), keepalive_seconds=0.001)
    assert "o.ResponseMessage.tool" in await anext(source)
    assert "Approved answer" in await anext(source)
    assert "keepalive" in await anext(source)
    await source.aclose()
    bus.unsubscribe.assert_awaited_once()
