"""Transport authority comes from persisted SDK host facts, not message metadata."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("pydantic_ai_harness")
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from pydantic_ai_harness import StepPersistence

from jvagent.action.response.message import ResponseMessage
from jvagent.action.whatsapp.whatsapp_adapter import WhatsAppAdapter
from jvagent.harness.step_store import InteractionStepStore
from jvagent.memory.interaction import Interaction
from jvagent.tooling.channel_identity import bind_verified_channel_sender
from jvagent.tooling.context import bind_dispatch_context


class Visitor(SimpleNamespace):
    """An authenticated in-process channel adapter fixture."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["", "unverified", "sender", "session", "agent", "missing"]
)
async def test_native_whatsapp_reply_requires_matching_sdk_sender_registration(
    failure: str,
) -> None:
    interaction = Interaction(
        user_id="15555550100", session_id="session", channel="whatsapp"
    )
    await interaction.save()
    interaction.native_run = {"run_id": "run", "status": "running"}
    host = Visitor(
        agent_id="agent",
        _agent=SimpleNamespace(id="agent"),
        user_id=interaction.user_id,
        session_id="session",
        channel="whatsapp",
        interaction=interaction,
    )
    if failure != "unverified":
        bind_verified_channel_sender(
            host, agent_id="agent", sender=host.user_id, channel="whatsapp"
        )
    store = InteractionStepStore(interaction, agent_id="agent")
    with bind_dispatch_context(host):
        facts = store.registration_metadata()
        agent = Agent(
            TestModel(call_tools=[]),
            capabilities=[StepPersistence(store=store, metadata=facts)],
        )
        await agent.run("Acknowledge", run_id="run", conversation_id="session")
    await interaction.save()
    api = SimpleNamespace(
        send_message=AsyncMock(return_value={"ok": True}),
        set_typing_status=AsyncMock(return_value={"ok": True}),
    )
    action = SimpleNamespace(
        agent_id="other" if failure == "agent" else "agent",
        chunk_length=1024,
        is_configured=lambda: True,
        api=AsyncMock(return_value=api),
    )
    message = ResponseMessage(
        user_id="other" if failure == "sender" else host.user_id,
        session_id="other" if failure == "session" else "session",
        interaction_id="missing" if failure == "missing" else interaction.id,
        content="Acknowledged",
        channel="whatsapp",
        message_type="adhoc",
        metadata={"native_replay": False, "jv_verified_channel_sender": host.user_id},
    )
    assert await WhatsAppAdapter(action=action).send(message) is (not failure)
    assert api.send_message.await_count == (0 if failure else 1)
    assert action.api.await_count == (0 if failure else 1)
    if not failure:
        assert facts["jv_verified_channel_sender"] == host.user_id
    elif failure == "unverified":
        assert "jv_verified_channel_sender" not in facts


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_local_native_publication_cannot_relay_to_an_adapter(local: bool) -> None:
    from jvagent.action.response.response_bus import ResponseBus

    adapter = SimpleNamespace(channel="whatsapp", send=AsyncMock(return_value=True))
    bus = ResponseBus()
    await bus.register_channel_adapter(adapter)
    await bus.publish(
        session_id="session",
        user_id="caller",
        channel="whatsapp",
        content="Hello",
        metadata={"native_local_only": local},
    )
    assert adapter.send.await_count == (0 if local else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "unstarted"])
@pytest.mark.parametrize("live", [False, True])
async def test_nonexecuting_notice_needs_live_origin_and_cannot_replay(
    status: str, live: bool
) -> None:
    interaction = Interaction(
        user_id="15555550100", session_id="session", channel="whatsapp"
    )
    interaction.native_run = {"status": "blocked"} if status == "blocked" else {}
    await interaction.save()
    host = Visitor(
        agent_id="agent",
        _agent=SimpleNamespace(id="agent"),
        user_id=interaction.user_id,
        session_id="session",
        channel="whatsapp",
        interaction=interaction,
    )
    bind_verified_channel_sender(
        host, agent_id="agent", sender=host.user_id, channel="whatsapp"
    )
    api = SimpleNamespace(
        send_message=AsyncMock(return_value={"ok": True}), set_typing_status=AsyncMock()
    )
    action = SimpleNamespace(
        agent_id="agent",
        chunk_length=1024,
        is_configured=lambda: True,
        api=AsyncMock(return_value=api),
    )
    adapter = WhatsAppAdapter(action=action)
    message = ResponseMessage(
        user_id=host.user_id,
        session_id="session",
        interaction_id=interaction.id,
        channel="whatsapp",
        content="Recovery is required",
        metadata={"native_replay": False},
    )
    with bind_dispatch_context(host if live else None):
        assert await adapter.send(message) is live
    assert await adapter.send(message) is False
    assert api.send_message.await_count == int(live)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    "outcome", ["accepted", "no_id", "duplicate_id", "provider_error"]
)
async def test_native_meta_reply_requires_and_records_every_chunk_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, deferred: bool, outcome: str
) -> None:
    from hashlib import sha256

    from jvspatial import flush_deferred_entities

    from jvagent.action.response.native_replay import replay_completed_replies
    from jvagent.action.response.response_bus import ChannelDeliveryError, ResponseBus
    from jvagent.action.whatsapp.modules.jvconnect_api import JvconnectWhatsAppAPI
    from jvagent.action.whatsapp.modules.meta_api import META_TEXT_MAX_LENGTH
    from jvagent.harness.recovery import NativeHistoryError, history_for_new_turn
    from jvagent.memory.conversation import Conversation

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    conversation = await Conversation.create(
        user_id="15555550100", session_id="session", channel="whatsapp"
    )
    turn = await conversation.create_interaction(
        utterance="Reply from the test fixture", session_id=conversation.session_id
    )
    visitor = Visitor(
        agent_id="agent",
        _agent=SimpleNamespace(id="agent"),
        user_id=conversation.user_id,
        session_id=conversation.session_id,
        channel="whatsapp",
        conversation=conversation,
        interaction=turn,
    )
    bind_verified_channel_sender(
        visitor, agent_id="agent", sender=visitor.user_id, channel="whatsapp"
    )
    expected_chunks = [
        "A" * META_TEXT_MAX_LENGTH,
        "\n" + "B" * (META_TEXT_MAX_LENGTH - 1),
        "tail",
    ]
    store = InteractionStepStore(turn, agent_id="agent")
    with bind_dispatch_context(visitor):
        agent = Agent(
            TestModel(custom_output_text="".join(expected_chunks)),
            capabilities=[
                StepPersistence(store=store, metadata=store.registration_metadata())
            ],
        )
        result = await agent.run(
            turn.utterance, run_id="whatsapp-reply", conversation_id="session"
        )
    turn.native_run = {
        "status": "pending_delivery",
        "run_id": "whatsapp-reply",
        "usage_complete": True,
        "output": result.output,
        "delivery": {
            "version": 1,
            "message_id": "o.ResponseMessage.whatsapp-reply",
            "channel": "whatsapp",
            "metadata": {},
        },
    }
    await turn.save()
    await flush_deferred_entities(turn, strict=True)

    api = JvconnectWhatsAppAPI(
        api_url="http://127.0.0.1:1",
        session="1234",
        token="fixture-only",
    )
    sent: list[str] = []

    async def gateway(
        method: str, path: str, *, json_body: dict[str, Any]
    ) -> dict[str, Any]:
        assert method == "POST" and path == "messages"
        envelope = json_body["message"]
        assert envelope["to"] == conversation.user_id and envelope["type"] == "text"
        sent.append(envelope["text"]["body"])
        provider_id = f"wamid.fixture-{len(sent)}"
        if len(sent) == 2 and outcome != "accepted":
            if outcome == "no_id":
                return {"ok": True}
            if outcome == "provider_error":
                return {"ok": False, "error": "Fixture rejected the second chunk"}
            provider_id = "wamid.fixture-1"
        return {"messaging_product": "whatsapp", "messages": [{"id": provider_id}]}

    monkeypatch.setattr(api, "_jvconnect_json", gateway)
    monkeypatch.setattr(api, "set_typing_status", AsyncMock(return_value={"ok": True}))
    action = SimpleNamespace(
        agent_id="agent",
        chunk_length=META_TEXT_MAX_LENGTH + 500,
        is_configured=lambda: True,
        api=AsyncMock(return_value=api),
    )
    bus = ResponseBus()
    await bus.register_channel_adapter(WhatsAppAdapter(action=action))

    async def interrupt_notification(message: ResponseMessage, session_id: str) -> None:
        assert "wamid.fixture" not in str(message.to_dict())
        raise ConnectionAbortedError("Interrupted after storing acceptance")

    notification = AsyncMock(side_effect=interrupt_notification)
    monkeypatch.setattr(bus, "_enqueue_and_notify", notification)
    error = ConnectionAbortedError if outcome == "accepted" else ChannelDeliveryError
    with pytest.raises(error):
        await bus.publish(
            session_id="session",
            content=result.output,
            channel="whatsapp",
            interaction=turn,
            interaction_id=turn.id,
            user_id=conversation.user_id,
            message_id="o.ResponseMessage.whatsapp-reply",
            require_adapter_ack=True,
        )

    restored = await Interaction.find_one({"id": turn.id})
    assert isinstance(restored, Interaction)
    receipt = restored.native_run["delivery"].get("transport_acceptance")
    arguments = {
        "conversation_id": conversation.id,
        "user_id": conversation.user_id,
        "session_id": "session",
        "conversation": conversation,
    }
    if outcome == "accepted":
        assert receipt == {
            "provider": "meta",
            "message_ids": ["wamid.fixture-1", "wamid.fixture-2", "wamid.fixture-3"],
            "chunk_size": META_TEXT_MAX_LENGTH,
            "content_sha256": sha256(result.output.encode()).hexdigest(),
        }
        assert restored.response == result.output and restored.has_emitted()
        assert restored.native_run["status"] == "pending_delivery"
        history = await history_for_new_turn(restored, **arguments)
        assert history.source == {
            "source_run_id": "whatsapp-reply",
            "frontier": "delivered",
        }
        assert sent == expected_chunks
        notification.assert_awaited_once()
        receipt["message_ids"].pop()
        with pytest.raises(NativeHistoryError, match="requires reconciliation"):
            await history_for_new_turn(restored, **arguments)
    else:
        assert receipt is None and not restored.response and not restored.has_emitted()
        with pytest.raises(NativeHistoryError, match="requires reconciliation"):
            await history_for_new_turn(restored, **arguments)
        assert sent == expected_chunks[:2]
        notification.assert_not_awaited()
    assert [
        frame
        async for frame in replay_completed_replies(
            conversation, user_id=conversation.user_id
        )
    ] == []
