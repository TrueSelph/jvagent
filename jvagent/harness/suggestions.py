"""Optional quick replies after a confirmed native delivery."""

import asyncio
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


def qualified_declaration(
    model: Any,
    legacy_model: Any,
    legacy_service: Any,
    background: Any,
    weight: Any,
    owner_weight: Any,
) -> bool:
    return bool(
        model == "openai-chat:gpt-4o-mini"
        and legacy_model == legacy_service == ""
        and background is False
        and type(weight) is int
        and type(owner_weight) is int
        and weight > owner_weight
    )


def suggestion_run_id(parent_run_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"jvagent/suggestions/{parent_run_id}"))


async def settle_delivered_suggestions(
    interaction: Any, store: Any, parent: Any
) -> None:
    """Admit continued history only after a tool-free child has settled or its worker has stopped."""
    from jvspatial import flush_deferred_entities

    from jvagent.core.execution_owner import require_dead_native_owner
    from jvagent.harness.accounting import project_native_usage
    from jvagent.harness.reconciliation import has_usage_reserve
    from jvagent.harness.recovery import NativeHistoryError

    child = await store.get_run(run_id=suggestion_run_id(parent.run_id))
    if child is None:
        return
    scope = {
        "jv_agent_id": parent.metadata.get("jv_agent_id"),
        "jv_interaction_id": interaction.id,
        "jv_user_id": interaction.user_id,
        "jv_conversation_id": interaction.conversation_id,
        "jv_session_id": interaction.session_id,
    }
    if (
        child.parent_run_id != parent.run_id
        or child.agent_name != "suggestions"
        or child.conversation_id != interaction.session_id
        or any(
            not value
            or parent.metadata.get(key) != value
            or child.metadata.get(key) != value
            for key, value in scope.items()
        )
    ):
        raise NativeHistoryError("Suggestion registration has invalid scope")
    events = await store.list_events(run_id=child.run_id)
    if any(event.kind == "tool_call_started" for event in events):
        raise NativeHistoryError("Unexpected post-delivery tool execution")
    if not events or events[-1].kind not in {"run_completed", "run_failed"}:
        try:
            require_dead_native_owner(child.metadata)
        except ValueError as error:
            raise NativeHistoryError(
                "Suggestion worker requires reconciliation"
            ) from error
    projected = await project_native_usage(
        interaction, run_id=child.run_id, model="openai-chat:gpt-4o-mini"
    )

    def service_facts(metrics: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            event
            for event in metrics
            if event.get("data", {}).get("native_run_id") == child.run_id
        ]

    if service_facts(projected.observability_metrics) != service_facts(
        interaction.observability_metrics
    ):
        interaction.observability_metrics = projected.observability_metrics
        usage = interaction.compute_usage()
        interaction.native_run = {
            **interaction.native_run,
            "usage_complete": not usage["unknown_cost_call_count"],
            "usage": {
                "requests": max(
                    usage["model_attempt_count"], usage["model_call_count"]
                ),
                "input_tokens": usage["prompt_tokens"],
                "output_tokens": usage["completion_tokens"],
            },
        }
        await interaction.save()
        await flush_deferred_entities(interaction, strict=True)
    if projected.usage["unknown_cost_call_count"] and not has_usage_reserve(
        interaction
    ):
        raise NativeHistoryError("Previous provider usage requires reconciliation")


@dataclass
class NativeSuggestionTurn:
    """Single-use admission from the foreground parent, bound to its graph records."""

    interaction: Any
    step_store: Any
    spend_store: Any
    parent_run_id: str
    action_id: str
    session_id: str
    user_id: str
    limits: dict[str, Any]
    conversation_limit: str
    settings: dict[str, Any]
    usage: Any
    deadline: float
    consumed: bool = False

    async def complete(
        self, visitor: Any, action: Any, *, prompt: str, instructions: str
    ) -> str:
        from jvspatial import flush_deferred_entities
        from pydantic_ai import Agent
        from pydantic_ai.usage import UsageLimits

        from jvagent.harness.accounting import NativeSpendRecorder, recover_native_usage
        from jvagent.harness.model_services import model_run_capabilities
        from jvagent.harness.model_settings import service_model_settings
        from jvagent.harness.native_model import qualified_model

        interaction = self.interaction
        receipt = interaction.native_run
        if (
            self.consumed
            or action.id != self.action_id
            or visitor.interaction is not interaction
            or visitor.session_id != self.session_id
            or visitor.user_id != self.user_id
            or interaction.user_id != self.user_id
            or interaction.session_id != self.session_id
            or receipt.get("status") != "delivered"
            or receipt.get("run_id") != self.parent_run_id
            or not interaction.response
        ):
            return ""
        self.consumed = True
        usage = interaction.usage
        if (
            not usage.get("model_call_count")
            or usage.get("unknown_cost_call_count") != 0
            or self.usage.unmeasured_requests
            or self.usage.cost is None
        ):
            return ""
        remaining_cost = Decimal(self.limits["max_run_cost_usd"]) - self.usage.cost
        remaining_tokens = self.limits["max_tokens"] - self.usage.total_tokens
        output_ceiling = self.limits["max_output_tokens"]
        if output_ceiling is not None:
            remaining_tokens = min(
                remaining_tokens, output_ceiling - self.usage.output_tokens
            )
        if (
            remaining_cost <= 0
            or remaining_tokens <= 0
            or self.usage.requests >= self.limits["max_requests"]
            or asyncio.get_running_loop().time() >= self.deadline
        ):
            return ""
        child_id = suggestion_run_id(self.parent_run_id)
        if await self.step_store.get_run(run_id=child_id) is not None:
            return ""
        service_settings = {
            key: self.settings[key]
            for key in ("max_tokens", "timeout", "request_timeout")
            if key in self.settings
        }
        service_settings["max_retries"] = 0
        child = Agent(
            qualified_model(action.native_model),
            name="suggestions",
            instructions=instructions,
            model_settings=service_model_settings(
                service_settings,
                {
                    "temperature": action.temperature,
                    "max_tokens": min(action.max_tokens, remaining_tokens),
                },
            ),
            retries=0,
            capabilities=model_run_capabilities(
                step_store=self.step_store,
                spend_store=self.spend_store,
                spend_observer=NativeSpendRecorder(
                    interaction, lock=self.step_store.lock
                ),
                max_run_cost_usd=str(remaining_cost),
                max_conversation_cost_usd=self.conversation_limit,
                parent_run_id=self.parent_run_id,
            ),
        )
        remaining_time = self.deadline - asyncio.get_running_loop().time()
        if remaining_time <= 0:
            return ""
        try:
            result = await child.run(
                prompt,
                run_id=child_id,
                conversation_id=self.session_id,
                usage=self.usage,
                usage_limits=UsageLimits(
                    request_limit=min(
                        self.usage.requests + 1, self.limits["max_requests"]
                    ),
                    total_tokens_limit=self.limits["max_tokens"],
                    output_tokens_limit=output_ceiling,
                    cost_limit=Decimal(self.limits["max_run_cost_usd"]),
                ),
                timeout=remaining_time,
            )
            return result.output
        finally:
            await recover_native_usage(
                interaction, run_id=child_id, model=action.native_model
            )
            interaction.native_run = {
                **interaction.native_run,
                "usage_complete": not interaction.usage["unknown_cost_call_count"],
                "usage": {
                    "requests": self.usage.requests,
                    "input_tokens": self.usage.input_tokens,
                    "output_tokens": self.usage.output_tokens,
                },
            }
            await interaction.save()
            await flush_deferred_entities(interaction, strict=True)
