"""Native harness uses the standard authenticated interaction endpoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Literal

from fastapi import Request
from jvspatial.api import endpoint
from jvspatial.api.exceptions import (
    AuthenticationError,
    ResourceConflictError,
    ResourceNotFoundError,
    ValidationError,
)
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError


class UsageReserveRequest(BaseModel):
    """An admin-approved additive estimate, never a provider invoice."""

    model_config = ConfigDict(
        extra="forbid", allow_inf_nan=False, str_strip_whitespace=True
    )
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    usd: Decimal = Field(gt=0, max_digits=12, decimal_places=6)
    evidence: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=1000)


async def _scope(action_id: str, interaction_id: str) -> tuple[Any, Any, Any]:
    from jvagent.action.native_harness.native_harness_action import NativeHarnessAction
    from jvagent.core.execution_owner import (
        native_harness_action,
        require_native_local_ownership,
    )
    from jvagent.memory.conversation import Conversation
    from jvagent.memory.interaction import Interaction

    require_native_local_ownership()
    action = await NativeHarnessAction.get(action_id)
    rows = await Interaction.find({"id": interaction_id})
    if (
        not isinstance(action, NativeHarnessAction)
        or not action.enabled
        or len(rows) != 1
    ):
        raise ResourceNotFoundError("Native recovery scope not found")
    interaction = rows[0]
    conversations = await Conversation.find({"id": interaction.conversation_id})
    if len(conversations) != 1:
        raise ResourceNotFoundError("Native recovery scope not found")
    conversation = conversations[0]
    agent = await conversation.get_agent()
    if (
        agent is None
        or agent.id != action.agent_id
        or conversation.user_id != interaction.user_id
        or conversation.session_id != interaction.session_id
    ):
        raise ResourceNotFoundError("Native recovery scope not found")
    owner = await native_harness_action(agent)
    if owner is None or owner.id != action.id:
        raise ResourceNotFoundError("Native recovery scope not found")
    return action, interaction, conversation


@asynccontextmanager
async def _operator_mutation_scope(
    action_id: str, interaction_id: str
) -> AsyncIterator[tuple[Any, Any, Any]]:
    """Authorize and reread the recovery target under native graph ownership."""
    from jvagent.memory.distributed_conversation_lock import conversation_mutation_lock
    from jvagent.memory.native_fence import NativeFenceUnavailable, native_turn_fence

    _, _, conversation = await _scope(action_id, interaction_id)
    conversation_id = conversation.id
    try:
        async with (
            conversation_mutation_lock(conversation_id),
            native_turn_fence(conversation_id),
        ):
            scope = await _scope(action_id, interaction_id)
            if scope[2].id != conversation_id:
                raise ResourceNotFoundError("Native recovery scope not found")
            yield scope
    except NativeFenceUnavailable:
        raise ResourceConflictError(
            "Native conversation ownership is unavailable"
        ) from None


@endpoint(
    "/actions/{action_id}/native-recovery/{interaction_id}",
    methods=["GET"],
    auth=True,
    roles=["admin"],
    tags=["Native recovery"],
)
async def inspect_native_recovery(
    action_id: str, interaction_id: str
) -> dict[str, Any]:
    """Inspect facts without authorizing replay or returning model/tool content."""
    from jvagent.harness.reconciliation import recovery_digest
    from jvagent.harness.recovery import NativeHistoryError, resolve_history_predecessor
    from jvagent.harness.step_store import InteractionStepStore

    _, interaction, conversation = await _scope(action_id, interaction_id)
    store = InteractionStepStore(interaction)
    records = await store.list_runs()
    try:
        original, notices = await resolve_history_predecessor(
            interaction,
            conversation_id=conversation.id,
            user_id=conversation.user_id,
            session_id=conversation.session_id,
        )
        target = original.id if original is not None else None
        notice_ids = [item.id for item in notices]
        resolution_error = None
    except NativeHistoryError as error:
        target, notice_ids, resolution_error = None, [], str(error)
    return {
        "interaction_id": interaction.id,
        "status": interaction.native_run.get("status"),
        "run_id": interaction.native_run.get("run_id"),
        "digest": recovery_digest(interaction),
        "unknown_cost_call_count": interaction.usage.get("unknown_cost_call_count", 0),
        "recorded_runs": len(records),
        "unresolved_effects": sum(
            [
                len(await store.list_unresolved_tool_effects(run_id=r.run_id))
                for r in records
            ]
        ),
        "usage_reserve": interaction.native_run.get("usage_reserve"),
        "recovery_interaction_id": target,
        "blocked_interaction_ids": notice_ids,
        "resolution_error": resolution_error,
    }


@endpoint(
    "/actions/{action_id}/native-recovery/{interaction_id}/usage-reserve",
    methods=["POST"],
    auth=True,
    roles=["admin"],
    tags=["Native recovery"],
)
async def apply_usage_reserve(
    request: Request,
    action_id: str,
    interaction_id: str,
    reserve: UsageReserveRequest,
) -> dict[str, Any]:
    """Charge the shared budget before acknowledging a bounded usage reserve."""
    # jvspatial's public wrapper materializes nested models as dictionaries.
    # Revalidate here so direct/missing-body invocation has the same boundary.
    try:
        reserve = UsageReserveRequest.model_validate(reserve)
    except PydanticValidationError:
        raise ValidationError(
            "A complete valid usage reserve request is required"
        ) from None
    from pydantic_ai.models import infer_model

    from jvagent.harness.reconciliation import reserve_unknown_usage

    actor = _operator(request)
    async with _operator_mutation_scope(action_id, interaction_id) as (
        action,
        interaction,
        conversation,
    ):
        try:
            receipt = await reserve_unknown_usage(
                interaction,
                conversation,
                **reserve.model_dump(),
                actor=actor,
                model=infer_model(action.model),
                run_limit=action.max_run_cost_usd,
                conversation_limit=action.max_conversation_cost_usd,
            )
        except ValueError as error:
            raise ValidationError(str(error)) from error
    return {"receipt": receipt, "usage": interaction.usage}


class HistoricalImportRequest(UsageReserveRequest):
    """A reconciled historical estimate, never invented provider receipts."""

    usd: Decimal = Field(ge=0, max_digits=12, decimal_places=6)
    naive_timestamp_zone: Literal["UTC"] | None = None
    reconcile_lead_capture: bool = Field(default=False, strict=True)
    requests: int = Field(strict=True, ge=1, le=1_000_000_000)
    tokens: int = Field(strict=True, ge=0, le=1_000_000_000_000)


class HistoricalRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


def _operator(request: Request) -> str:
    principal = getattr(request.state, "user", None)
    actor = (
        principal.get("id")
        if isinstance(principal, dict)
        else getattr(principal, "id", None)
    )
    if not actor:
        raise AuthenticationError("An authenticated operator identity is required")
    return str(actor)


@endpoint(
    "/actions/{action_id}/native-history/{interaction_id}",
    methods=["GET"],
    auth=True,
    roles=["admin"],
    tags=["Native migration"],
)
async def inspect_historical_import(
    action_id: str,
    interaction_id: str,
    naive_timestamp_zone: str | None = None,
    reconcile_lead_capture: bool = False,
) -> dict[str, Any]:
    """Inspect a live bounded source; no transcript or operator authority returned."""
    from jvagent.harness.history_effects import scoped_lead_capture_history
    from jvagent.harness.history_import import inspect_history_import
    from jvagent.memory.distributed_conversation_lock import conversation_mutation_lock

    _, _, conversation = await _scope(action_id, interaction_id)
    async with conversation_mutation_lock(conversation.id):
        action, _, conversation = await _scope(action_id, interaction_id)
        try:
            async with scoped_lead_capture_history(
                action, conversation, enabled=reconcile_lead_capture
            ) as lead_capture:
                plan = await inspect_history_import(
                    conversation,
                    naive_timestamp_zone=naive_timestamp_zone,
                    lead_capture=lead_capture,
                )
        except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
            raise ValidationError(
                "Historical state requires separate migration or reconciliation"
            ) from None
    return {k: v for k, v in plan.items() if k != "messages"}


@endpoint(
    "/actions/{action_id}/native-history/{interaction_id}/apply",
    methods=["POST"],
    auth=True,
    roles=["admin"],
    tags=["Native migration"],
)
async def apply_historical_import(
    request: Request,
    action_id: str,
    interaction_id: str,
    approval: HistoricalImportRequest,
) -> dict[str, Any]:
    """Only server-established admin identity can approve a fixed historical copy."""
    try:
        approval = HistoricalImportRequest.model_validate(approval)
    except PydanticValidationError:
        raise ValidationError(
            "A complete historical import approval is required"
        ) from None
    from pydantic_ai.models import infer_model

    from jvagent.harness.history_effects import scoped_lead_capture_history
    from jvagent.harness.history_import import apply_history_import

    actor = _operator(request)
    async with _operator_mutation_scope(action_id, interaction_id) as (
        action,
        _,
        conversation,
    ):
        try:
            async with scoped_lead_capture_history(
                action, conversation, enabled=approval.reconcile_lead_capture
            ) as lead_capture:
                return await apply_history_import(
                    conversation,
                    source_digest=approval.digest,
                    usd=approval.usd,
                    tokens=approval.tokens,
                    requests=approval.requests,
                    actor=actor,
                    naive_timestamp_zone=approval.naive_timestamp_zone,
                    lead_capture=lead_capture,
                    evidence=approval.evidence,
                    reason=approval.reason,
                    model=infer_model(action.model),
                    run_limit=action.max_run_cost_usd,
                    conversation_limit=action.max_conversation_cost_usd,
                )
        except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
            raise ValidationError(
                "Historical source, baseline or import state requires reconciliation"
            ) from None


@endpoint(
    "/actions/{action_id}/native-history/{interaction_id}/rollback",
    methods=["POST"],
    auth=True,
    roles=["admin"],
    tags=["Native migration"],
)
async def rollback_historical_import(
    request: Request,
    action_id: str,
    interaction_id: str,
    approval: HistoricalRollbackRequest,
) -> dict[str, Any]:
    """Rollback only before any new native turn or spend; preserve the audit receipt."""
    try:
        approval = HistoricalRollbackRequest.model_validate(approval)
    except PydanticValidationError:
        raise ValidationError(
            "A valid historical rollback digest is required"
        ) from None
    from jvagent.harness.history_import import rollback_history_import

    actor = _operator(request)
    async with _operator_mutation_scope(action_id, interaction_id) as (
        _,
        _,
        conversation,
    ):
        try:
            return await rollback_history_import(
                conversation, source_digest=approval.digest, actor=actor
            )
        except (ValueError, KeyError, TypeError, ArithmeticError):
            raise ValidationError(
                "Historical rollback requires the unchanged pre-execution frontier"
            ) from None


class EffectApprovalRequest(BaseModel):
    """Approve inspected facts, without accepting caller-supplied tool results."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evidence: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=1000)


@endpoint(
    "/actions/{action_id}/native-recovery/{interaction_id}/effect",
    methods=["GET"],
    auth=True,
    roles=["admin"],
    tags=["Native recovery"],
)
async def inspect_native_effect(action_id: str, interaction_id: str) -> dict[str, Any]:
    """Inspect domain evidence; never execute or repair the original mutation."""
    from jvagent.harness.effect_recovery import inspect_effect_recovery
    from jvagent.memory.distributed_conversation_lock import conversation_mutation_lock

    _, _, conversation = await _scope(action_id, interaction_id)
    async with conversation_mutation_lock(conversation.id):
        _, interaction, conversation = await _scope(action_id, interaction_id)
        try:
            inspection = await inspect_effect_recovery(interaction, conversation)
        except (ValueError, TypeError, KeyError, ArithmeticError):
            raise ValidationError(
                "Effect state requires separate reconciliation"
            ) from None
    return inspection.facts


@endpoint(
    "/actions/{action_id}/native-recovery/{interaction_id}/effect-approval",
    methods=["POST"],
    auth=True,
    roles=["admin"],
    tags=["Native recovery"],
)
async def apply_effect_approval(
    request: Request,
    action_id: str,
    interaction_id: str,
    approval: EffectApprovalRequest,
) -> dict[str, Any]:
    """Persist a server-bound decision; the next explicit user turn resumes."""
    try:
        approval = EffectApprovalRequest.model_validate(approval)
    except PydanticValidationError:
        raise ValidationError("A complete effect approval is required") from None
    from jvagent.harness.effect_recovery import approve_effect_recovery

    actor = _operator(request)
    async with _operator_mutation_scope(action_id, interaction_id) as (
        _,
        interaction,
        conversation,
    ):
        try:
            receipt = await approve_effect_recovery(
                interaction, conversation, actor=actor, **approval.model_dump()
            )
        except (ValueError, TypeError, KeyError, ArithmeticError):
            raise ValidationError(
                "Effect facts changed or require separate reconciliation"
            ) from None
    return {"receipt": receipt}
