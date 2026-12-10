"""Official SDK capabilities shared by JV agent and model-service requests."""

from typing import Any


def model_run_capabilities(
    *,
    step_store: Any,
    spend_store: Any,
    spend_observer: Any,
    max_run_cost_usd: str,
    max_conversation_cost_usd: str,
    read_tools: frozenset[str] = frozenset(),
    mutation_tools: frozenset[str] = frozenset(),
    parent_run_id: str | None = None,
) -> list[Any]:
    from pydantic_ai import RunContext
    from pydantic_ai.capabilities import AbstractCapability

    from jvagent.harness.contracts import OutputTokenLimitReached

    class ReceiptContext(AbstractCapability[Any]):
        """Bind telemetry for ordinary, delegated and library-summary requests."""

        async def wrap_model_request(
            self, ctx: RunContext[Any], *, request_context: Any, handler: Any
        ) -> Any:
            if spend_observer is None:
                return await handler(request_context)
            with spend_observer.bind(ctx):
                return await handler(request_context)

    class CompleteOutput(AbstractCapability[Any]):
        """Reject a clipped final candidate after native request accounting."""

        async def before_output_process(
            self, ctx: RunContext[Any], *, output_context: Any, output: Any
        ) -> Any:
            from pydantic_ai.messages import ModelResponse

            if not ctx.partial_output:
                response = next(
                    (m for m in reversed(ctx.messages) if isinstance(m, ModelResponse)),
                    None,
                )
                if response is not None and response.finish_reason == "length":
                    raise OutputTokenLimitReached(
                        "Provider returned length-limited output"
                    )
            return output

    run_services: list[Any] = [ReceiptContext(), CompleteOutput()]
    if step_store is not None:
        from pydantic_ai_harness import StepPersistence

        from jvagent.core.execution_owner import native_worker_metadata
        from jvagent.harness.read_retries import ReadRetryReceipts
        from jvagent.harness.recovery import INPUT_CHECKPOINT_POLICY

        persistence = StepPersistence(
            store=step_store,
            parent_run_id=parent_run_id,
            capture_frontier=True,
            metadata={
                "jv_checkpoint_policy": INPUT_CHECKPOINT_POLICY,
                **native_worker_metadata(),
                **(
                    step_store.registration_metadata()
                    if hasattr(step_store, "registration_metadata")
                    else {}
                ),
            },
        )
        run_services.append(persistence)
        run_services.append(
            ReadRetryReceipts(
                persistence,
                read_tools,
                pre_intent_mutations=mutation_tools,
            )
        )
    if spend_store is not None:
        from pydantic_ai.capabilities import Hooks
        from pydantic_ai_harness.spend import SpendLimits

        from jvagent.harness.spend_store import native_budgets

        spend_limits = SpendLimits(
            store=spend_store,
            on_unpriced="raise",
            on_spend=spend_observer.record if spend_observer is not None else None,
            budgets=native_budgets(max_run_cost_usd, max_conversation_cost_usd),
        )

        async def budget_admission(ctx: Any, request_context: Any) -> Any:
            from pydantic_ai_harness.spend import SpendLimitExceeded

            try:
                return await spend_limits.before_model_request(ctx, request_context)
            except SpendLimitExceeded:
                if spend_observer is not None and step_store is not None:
                    await spend_observer.record_preflight_refusal(ctx, store=step_store)
                raise

        # Keep the SDK input checkpoint/start event. Its innermost budget hook
        # cannot mark a refusal as pre-provider; reuse that public hook here and
        # journal the observed refusal through existing host telemetry. Remove
        # when upstream distinguishes admission refusals in persisted events.
        run_services.append(Hooks(before_model_request=budget_admission))
        run_services.append(spend_limits)
    return run_services
