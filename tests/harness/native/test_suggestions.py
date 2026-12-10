"""Post-delivery suggestions retain their parent's delivery, scope and budget."""

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("pydantic_ai_harness")
from pydantic_ai.messages import ModelResponse, RequestUsage, TextPart
from pydantic_ai.models.function import FunctionModel

from jvagent.action.suggestions import SuggestionsInteractAction
from jvagent.harness import native_model
from jvagent.harness.accounting import NativeSpendRecorder, recover_native_usage
from jvagent.harness.model_services import model_run_capabilities
from jvagent.harness.recovery import NativeHistoryError, history_for_new_turn
from jvagent.harness.spend_store import ConversationSpendStore
from jvagent.harness.step_store import InteractionStepStore
from jvagent.harness.suggestions import NativeSuggestionTurn, suggestion_run_id
from jvagent.memory.conversation import Conversation
from jvagent.memory.interaction import Interaction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "requests",
        "cost",
        "deadline",
        "scope",
        "nonstream",
        "provider_failure",
    ],
)
async def test_post_delivery_service(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic_ai import Agent

    conversation = Conversation(user_id="caller", session_id="session")
    await conversation.save()
    interaction = Interaction(
        utterance="Compare plans",
        user_id="caller",
        session_id="session",
        conversation_id=conversation.id,
    )
    await interaction.save()
    store = InteractionStepStore(interaction, agent_id="agent")
    spend = ConversationSpendStore(conversation)
    seen = []

    def respond(messages: Any, info: Any) -> ModelResponse:
        seen.append(str(messages))
        if len(seen) == 2:
            assert (
                "Published answer" in seen[-1]
                and "private root instructions" not in seen[-1]
            )
            assert not info.function_tools and info.model_settings["max_tokens"] == 12
            assert info.model_settings["max_retries"] == 0
            assert (
                "extra_headers" not in info.model_settings
                and info.model_settings["timeout"] == 10
            )
            if case == "provider_failure":
                raise RuntimeError("provider unavailable")
        return ModelResponse(
            parts=[
                TextPart(
                    "Published answer"
                    if len(seen) == 1
                    else '["Compare prices", "See features"]'
                )
            ],
            usage=RequestUsage(input_tokens=10, output_tokens=5, cost=Decimal("0.001")),
        )

    root = Agent(
        FunctionModel(respond, model_name="gpt-4.1"),
        capabilities=model_run_capabilities(
            step_store=store,
            spend_store=spend,
            spend_observer=NativeSpendRecorder(interaction, lock=store.lock),
            max_run_cost_usd="2",
            max_conversation_cost_usd="3",
        ),
    )
    parent = await root.run(
        "private root instructions", run_id="root", conversation_id="session"
    )
    await recover_native_usage(interaction, run_id="root", model="gpt-4.1")
    interaction.native_run = {
        "run_id": "root",
        "status": "delivered",
        "output": parent.output,
    }
    interaction.response = parent.output
    action = SuggestionsInteractAction(
        native_model="openai-chat:gpt-4o-mini", max_tokens=12
    )
    turn = NativeSuggestionTurn(
        interaction=interaction,
        step_store=store,
        spend_store=spend,
        parent_run_id="root",
        action_id=action.id,
        session_id="session",
        user_id="caller",
        settings={"extra_headers": {"x-root-only": "root"}, "timeout": 10},
        limits={
            "max_requests": 1 if case == "requests" else 3,
            "max_run_cost_usd": "0.001" if case == "cost" else "2",
            "max_tokens": 1000,
            "max_output_tokens": 100,
        },
        usage=parent.usage,
        conversation_limit="3",
        deadline=asyncio.get_running_loop().time() + (-1 if case == "deadline" else 60),
    )
    monkeypatch.setattr(
        native_model,
        "qualified_model",
        lambda name: FunctionModel(respond, model_name="gpt-4o-mini"),
    )
    visitor = SimpleNamespace(
        _native_execution=True,
        _native_suggestion_turn=turn,
        session_id="session",
        user_id="stranger" if case == "scope" else "caller",
        interaction=interaction,
        channel="default",
        stream=case != "nonstream",
        data={"suggestions": ["Injected metadata"]},
        response_bus=SimpleNamespace(publish=AsyncMock()),
        unrecord_action_execution=AsyncMock(),
    )
    await action.execute(visitor)
    await action.execute(visitor)
    assert (
        interaction.response == "Published answer"
        and interaction.native_run["status"] == "delivered"
    )
    ran = case in ("success", "provider_failure")
    assert len(seen) == 1 + int(ran)
    record = await store.get_run(run_id=suggestion_run_id("root"))
    if ran:
        assert (
            record
            and record.parent_run_id == "root"
            and record.metadata["jv_user_id"] == "caller"
        )
    if case == "success":
        visitor.response_bus.publish.assert_awaited_once()
        payload = visitor.response_bus.publish.await_args.kwargs
        assert payload["content"] == "" and payload["metadata"] == {
            "suggestions": ["Compare prices", "See features"]
        }
        assert interaction.usage["model_call_count"] == parent.usage.requests == 2
        assert interaction.native_run["usage"]["requests"] == 2
    else:
        visitor.response_bus.publish.assert_not_awaited()

    async def history() -> Any:
        return await history_for_new_turn(
            interaction,
            conversation_id=conversation.id,
            user_id="caller",
            session_id="session",
        )

    if case == "provider_failure":
        assert interaction.usage["unknown_cost_call_count"] == 1
        # Simulate restart after SDK journaling but before the host saves its projection.
        interaction.observability_metrics = [
            e
            for e in interaction.observability_metrics
            if e.get("data", {}).get("native_run_id") != record.run_id
        ]
        interaction.compute_usage()
        assert interaction.usage["unknown_cost_call_count"] == 0
        with pytest.raises(NativeHistoryError, match="usage requires reconciliation"):
            await history()
        from jvagent.harness.reconciliation import (
            recovery_digest,
            reserve_unknown_usage,
        )

        await reserve_unknown_usage(
            interaction,
            conversation,
            digest=recovery_digest(interaction),
            usd=Decimal("0.04"),
            actor="operator",
            evidence="provider incident",
            reason="reserve service usage",
            model=root.model,
            run_limit="2",
            conversation_limit="3",
        )
    history_messages, _ = await history()
    assert "Published answer" in str(history_messages) and "See features" not in str(
        history_messages
    )
