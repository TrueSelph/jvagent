"""Per-agent conversation routes."""

from __future__ import annotations

from typing import Any, Dict, Optional, cast

from jvspatial.api import endpoint
from jvspatial.api.endpoints.response import ResponseField, success_response
from jvspatial.api.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ResourceNotFoundError,
    ValidationError,
)

from jvagent.core.agent import Agent
from jvagent.core.execution_owner import uses_native_harness
from jvagent.memory.conversation import Conversation
from jvagent.memory.user import User
from jvagent.tooling.access import is_tool_allowed


@endpoint(
    "/agents/{agent_id}/conversations",
    methods=["GET"],
    auth=True,
    tags=["Agent"],
    response=success_response(
        data={
            "conversations": ResponseField(
                field_type=list,
                description="Web conversation metadata for the signed-in caller",
            ),
            "next_cursor": ResponseField(
                field_type=Optional[str],
                default=None,
                description="Cursor for the next page, when one exists",
            ),
        }
    ),
)
async def list_my_conversations(
    agent_id: str,
    limit: int = 30,
    cursor: str | None = None,
    current_user: Any = None,
) -> dict[str, Any]:
    """Discover owned web conversations without replaying or materializing them."""
    from jvspatial.core.pager import decode_keyset_cursor, keyset_sort_fields

    sort = keyset_sort_fields([("context.last_interaction_at", -1)])

    caller = getattr(current_user, "id", None)
    if not isinstance(caller, str) or not caller:
        raise AuthenticationError(message="Sign in to list conversations.")
    if not 1 <= limit <= 50:
        raise ValidationError(
            message="Conversation page size must be between 1 and 50."
        )
    if cursor is not None:
        page_key = decode_keyset_cursor(cursor) if len(cursor) <= 2048 else None
        if (
            page_key is None
            or not isinstance(page_key.get("id"), str)
            or not isinstance(page_key.get("sort"), (str, type(None)))
            or page_key.get("values") != [page_key.get("sort"), page_key["id"]]
            or page_key.get("fields") != [list(item) for item in sort]
        ):
            raise ValidationError(message="Invalid conversation cursor.")

    agent = await Agent.get(agent_id)
    if agent is None:
        raise ResourceNotFoundError(message="Agent not found.")
    if not await is_tool_allowed(
        agent, label="interact", user_id=caller, channel="default"
    ):
        raise AuthorizationError(message="Conversation access is no longer permitted.")
    empty: dict[str, Any] = {"conversations": [], "next_cursor": None}
    if not await uses_native_harness(agent):
        return empty

    memory = await agent.get_memory()
    if memory is None:
        return empty
    user = await User.find_one(
        {"context.memory_id": memory.id, "context.user_id": caller}
    )
    if user is None or user.memory_id != memory.id or user.user_id != caller:
        return empty

    published = {
        "context.user_id": caller,
        "context.channel": "default",
        "context.status": "active",
        "context.interaction_count": {"$gt": 0},
        "$or": [
            {"context.public_identity_kind": "bearer"},
            {
                "context.public_identity_kind": {"$in": [None, "unbound"]},
                "context.native_history_import.status": "applied",
            },
        ],
    }
    page, next_cursor = await user.nodes_page(
        node=[{"Conversation": published}],
        sort=sort,
        limit=limit,
        cursor=cursor,
    )
    rows = []
    for conversation in cast(list[Conversation], page):
        if (
            conversation.user_id != caller
            or conversation.channel != "default"
            or not conversation.session_id
            or not (
                conversation.public_identity_kind == "bearer"
                or (
                    conversation.public_identity_kind == "unbound"
                    and conversation.native_history_import.get("status") == "applied"
                )
            )
        ):
            continue
        rows.append(
            {
                "session_id": conversation.session_id,
                "agent_id": agent.id,
                "agent_name": agent.alias or agent.name,
                "created_at": conversation.created_at.isoformat(),
                "last_message_at": (
                    conversation.last_interaction_at or conversation.created_at
                ).isoformat(),
            }
        )
    return {"conversations": rows, "next_cursor": next_cursor}


@endpoint(
    "/agents/{agent_id}/conversations/{user_id}/{session_id}",
    methods=["DELETE"],
    auth=True,
    roles=["admin"],
    tags=["Agent"],
    response=success_response(
        data={
            "message": ResponseField(
                field_type=str,
                description="Success message",
                example="Conversation deleted successfully",
            ),
        }
    ),
)
async def delete_conversation(
    agent_id: str,
    user_id: str,
    session_id: str,
) -> Dict[str, Any]:
    """Delete a conversation (and all interactions via cascade) after ownership check."""
    agent = await Agent.get(agent_id)
    if not agent:
        raise ResourceNotFoundError(
            message=f"Agent with ID '{agent_id}' not found",
            details={"agent_id": agent_id},
        )

    memory = await agent.get_memory()
    if not memory:
        raise ResourceNotFoundError(
            message=f"Memory node not found for agent '{agent_id}'",
            details={"agent_id": agent_id},
        )

    conversation = await memory.get_conversation_by_session(session_id)
    if not conversation:
        raise ResourceNotFoundError(
            message=f"Conversation with session_id '{session_id}' not found",
            details={"session_id": session_id, "agent_id": agent_id},
        )

    if conversation.user_id != user_id:
        raise ValidationError(
            message=(
                f"Conversation with session_id '{session_id}' does not belong to "
                f"user '{user_id}'"
            ),
            details={
                "session_id": session_id,
                "user_id": user_id,
                "conversation_user_id": conversation.user_id,
            },
        )

    # AUDIT-core L-5: refuse the delete when an InteractWalker is likely
    # mid-flight on this conversation. Heuristic: the most recent
    # interaction was added in the last 30 seconds. The walker holds a
    # ``conversation_mutation_lock`` but that lock is not visible from
    # this endpoint; a recency check is the cheap defense-in-depth that
    # keeps cascade-delete from racing the walker.
    try:
        last_at = getattr(conversation, "last_interaction_at", None)
        if last_at is not None:
            from datetime import datetime, timezone

            now = datetime.now(timezone.utc)
            ref = last_at if last_at.tzinfo else last_at.replace(tzinfo=timezone.utc)
            age_seconds = (now - ref).total_seconds()
            if 0 <= age_seconds < 30:
                raise ValidationError(
                    message=(
                        "Conversation has activity within the last 30 seconds; "
                        "refusing delete to avoid racing an active walker. "
                        "Wait briefly or close the session first."
                    ),
                    details={
                        "session_id": session_id,
                        "last_interaction_at": last_at.isoformat(),
                        "age_seconds": age_seconds,
                    },
                )
    except ValidationError:
        raise
    except Exception:
        # Recency check is advisory; never block delete on a clock or
        # attribute glitch.
        pass

    # Cascade delete: removes connected Interaction nodes and decrements
    # Memory.total_conversations via Conversation.delete override.
    await conversation.delete(cascade=True)
    return {"message": "Conversation deleted successfully"}
