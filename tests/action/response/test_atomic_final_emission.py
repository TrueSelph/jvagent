"""Process-wide egress claim: one delivered user final per interaction."""

from __future__ import annotations

import pytest

from jvagent.action.response.response_bus import (
    ResponseBus,
    clear_interaction_egress,
)
from jvagent.memory.interaction import Interaction


@pytest.fixture(autouse=True)
def _clear_egress():
    clear_interaction_egress()
    yield
    clear_interaction_egress()


def _clone_interaction(src: Interaction) -> Interaction:
    """Fresh Python object with the same id and an unset emitted latch."""
    clone = Interaction()
    object.__setattr__(clone, "id", src.id)
    clone.emitted = False
    clone.response = ""
    return clone


@pytest.mark.asyncio
async def test_rematerialized_interaction_cannot_emit_a_second_hello():
    bus = ResponseBus()
    interaction = Interaction()
    seen = []

    async def on_message(message):
        seen.append(message)

    await bus.subscribe("s1", on_message, receive_chunks=True)
    await bus.publish(
        session_id="s1",
        content="Hello! I'm the workspace assistant.",
        channel="default",
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
    )
    twin = _clone_interaction(interaction)
    assert twin.has_emitted() is False
    await bus.publish(
        session_id="s1",
        content="Hello! I'm the workspace assistant.",
        channel="default",
        interaction=twin,
        interaction_id=interaction.id,
        category="user",
    )

    user_text = [
        m.content
        for m in seen
        if m.category == "user" and m.message_type != "final" and m.content
    ]
    assert user_text == ["Hello! I'm the workspace assistant."]


@pytest.mark.asyncio
async def test_two_buses_fresh_session_hello_one_final():
    """Fresh session Hello: two ResponseBus instances, one interaction.

    Exactly one persisted response and one delivered final across both
    subscriber lists.
    """
    bus_a = ResponseBus()
    bus_b = ResponseBus()
    interaction = Interaction()
    seen_a = []
    seen_b = []

    async def on_a(message):
        seen_a.append(message)

    async def on_b(message):
        seen_b.append(message)

    await bus_a.subscribe("s1", on_a, receive_chunks=True)
    await bus_b.subscribe("s1", on_b, receive_chunks=True)

    await bus_a.publish(
        session_id="s1",
        content="Hello! How can I help?",
        channel="default",
        stream=True,
        streaming_complete=False,
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
    )
    await bus_a.publish(
        session_id="s1",
        content="",
        channel="default",
        stream=True,
        streaming_complete=True,
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
    )
    twin = _clone_interaction(interaction)
    await bus_b.publish(
        session_id="s1",
        content="Hello! How can I help?",
        channel="default",
        interaction=twin,
        interaction_id=interaction.id,
        category="user",
    )
    await bus_a.finalize_interaction(
        interaction_id=interaction.id,
        interaction=interaction,
        session_id="s1",
        channel="default",
    )
    await bus_b.finalize_interaction(
        interaction_id=interaction.id,
        interaction=twin,
        session_id="s1",
        channel="default",
    )

    combined = seen_a + seen_b
    user_text = [
        m.content
        for m in combined
        if m.category == "user" and m.message_type == "stream_chunk" and m.content
    ]
    finals = [m for m in combined if m.category == "user" and m.message_type == "final"]
    adhoc = [
        m.content
        for m in combined
        if m.category == "user" and m.message_type == "adhoc" and m.content
    ]
    assert user_text == ["Hello! How can I help?"]
    assert adhoc == []
    assert len(finals) == 1
    assert interaction.response == "Hello! How can I help?"
    assert finals[0].id == seen_a[0].id


@pytest.mark.asyncio
async def test_publish_many_delivers_every_message_and_latches_on_last():
    """A multi-egress batch delivers all cards and ends the turn on the last."""
    bus = ResponseBus()
    interaction = Interaction()
    seen = []

    async def on_message(message):
        seen.append(message)

    await bus.subscribe("s1", on_message, receive_chunks=True)

    await bus.publish_many(
        interaction,
        [
            {
                "content": "Card one",
                "metadata": {
                    "media_url": "https://cdn.example/1.jpg",
                    "media_type": "image",
                },
            },
            {
                "content": "Card two",
                "metadata": {
                    "media_url": "https://cdn.example/2.jpg",
                    "media_type": "image",
                },
            },
            {
                "content": "Card three — which one?",
                "metadata": {
                    "media_url": "https://cdn.example/3.jpg",
                    "media_type": "image",
                },
            },
        ],
        session_id="s1",
        channel="default",
    )

    adhoc = [
        m.content
        for m in seen
        if m.category == "user" and m.message_type == "adhoc" and m.content
    ]
    assert adhoc == ["Card one", "Card two", "Card three — which one?"]
    # Only the final message latches; the turn can now end and reply is suppressed.
    assert interaction.has_emitted() is True
    # Every message is persisted to interaction.response (combined history).
    assert "Card one" in (interaction.response or "")
    assert "Card three" in (interaction.response or "")


@pytest.mark.asyncio
async def test_default_publish_still_suppresses_a_second_message():
    """Existing single-egress default is unchanged for callers that do not opt in."""
    bus = ResponseBus()
    interaction = Interaction()
    seen = []

    async def on_message(message):
        seen.append(message)

    await bus.subscribe("s1", on_message, receive_chunks=True)

    await bus.publish(
        session_id="s1",
        content="first",
        channel="default",
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
    )
    await bus.publish(
        session_id="s1",
        content="second",
        channel="default",
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
    )

    adhoc = [
        m.content
        for m in seen
        if m.category == "user" and m.message_type == "adhoc" and m.content
    ]
    assert adhoc == ["first"]


@pytest.mark.asyncio
async def test_card_delivery_does_not_latch_until_complete_turn():
    bus = ResponseBus()
    interaction = Interaction()
    seen = []

    async def on_message(message):
        seen.append(message)

    await bus.subscribe("s1", on_message, receive_chunks=True)

    await bus.publish(
        session_id="s1",
        content="card one",
        channel="default",
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
        delivery="card",
    )

    assert interaction.has_emitted() is False
    assert "card one" in (interaction.response or "")

    assert bus.complete_turn(interaction) is True
    assert interaction.has_emitted() is True


@pytest.mark.asyncio
async def test_publish_many_without_finalize_leaves_turn_open():
    bus = ResponseBus()
    interaction = Interaction()

    await bus.publish_many(
        interaction,
        [{"content": "a"}, {"content": "b"}],
        session_id="s1",
        channel="default",
        finalize=False,
    )

    assert interaction.has_emitted() is False
    bus.complete_turn(interaction)
    assert interaction.has_emitted() is True


@pytest.mark.asyncio
async def test_duplicate_card_id_is_skipped():
    bus = ResponseBus()
    interaction = Interaction()
    seen = []

    async def on_message(message):
        seen.append(message)

    await bus.subscribe("s1", on_message, receive_chunks=True)

    for content in ("once", "twice"):
        await bus.publish(
            session_id="s1",
            content=content,
            channel="default",
            interaction=interaction,
            interaction_id=interaction.id,
            category="user",
            delivery="card",
            message_id="o.ResponseMessage.cardtest",
        )

    adhoc = [
        m.content
        for m in seen
        if m.category == "user" and m.message_type == "adhoc" and m.content
    ]
    assert adhoc == ["once"]


@pytest.mark.asyncio
async def test_card_with_stream_true_does_not_open_an_accumulator():
    bus = ResponseBus()
    interaction = Interaction()

    await bus.publish(
        session_id="s1",
        content="card",
        channel="default",
        stream=True,
        streaming_complete=True,
        interaction=interaction,
        interaction_id=interaction.id,
        category="user",
        delivery="card",
    )

    assert interaction.id not in bus._adhoc_accumulation


@pytest.mark.asyncio
async def test_independent_batches_and_concurrent_retry() -> None:
    import asyncio

    bus = ResponseBus()
    interaction = Interaction()

    async def send(batch: str, content: str) -> None:
        await bus.publish_many(
            interaction,
            [{"content": content}],
            session_id="session",
            batch_id=batch,
            finalize=False,
        )

    await asyncio.gather(send("first", "alpha"), send("first", "alpha"))
    await send("second", "beta")
    assert interaction.response.count("alpha") == 1
    assert interaction.response.count("beta") == 1
    bus.complete_turn(interaction)
    await send("late", "after final")
    assert "after final" not in interaction.response
