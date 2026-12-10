"""Discover active owned web sessions without creating state or reading transcripts."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jvspatial.api.exceptions import (
    AuthenticationError,
    AuthorizationError,
    ValidationError,
)

from jvagent.core.agent import Agent
from jvagent.core.endpoints import conversation as endpoints
from jvagent.memory.conversation import Conversation
from jvagent.memory.user import User


async def _conversation(
    user: User,
    session: str,
    *,
    age: int,
    channel: str = "default",
    identity: str = "bearer",
    owner: str | None = None,
    approved: bool = False,
) -> Conversation:
    timestamp = datetime(2026, 12, 10, tzinfo=timezone.utc) - timedelta(days=age)
    row = await Conversation.create(
        session_id=session,
        user_id=owner or user.user_id,
        channel=channel,
        public_identity_kind=identity,
        interaction_count=1,
        created_at=timestamp,
        last_interaction_at=timestamp,
    )
    if approved:
        object.__setattr__(row, "native_history_import", {"status": "applied"})
        await row.save()
    await user.connect(row, direction="out")
    return row


@pytest.fixture
def native_agent(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    agent = SimpleNamespace(
        id="agent",
        name="reference",
        alias="Reference app",
        get_memory=AsyncMock(return_value=SimpleNamespace(id="selected-memory")),
    )
    monkeypatch.setattr(Agent, "get", AsyncMock(return_value=agent))
    monkeypatch.setattr(endpoints, "uses_native_harness", AsyncMock(return_value=True))
    monkeypatch.setattr(endpoints, "is_tool_allowed", AsyncMock(return_value=True))
    return agent


@pytest.mark.asyncio
async def test_discovery_pages_owned_native_and_imported_conversations(
    native_agent: SimpleNamespace,
) -> None:
    owner = await User.create(memory_id="selected-memory", user_id="owner")
    foreign = await User.create(memory_id="selected-memory", user_id="foreign")
    other_app = await User.create(memory_id="other-memory", user_id="owner")
    await _conversation(owner, "recent", age=2)
    await _conversation(owner, "imported", age=4, identity="unbound", approved=True)
    await _conversation(owner, "unqualified", age=1, identity="unbound")
    await _conversation(owner, "anonymous", age=1, identity="anonymous")
    await _conversation(owner, "whatsapp", age=1, channel="whatsapp")
    await _conversation(owner, "orphan-edge", age=1, owner="foreign")
    await _conversation(foreign, "foreign", age=0)
    await _conversation(other_app, "other-app", age=0)

    principal = SimpleNamespace(id="owner")
    first = await endpoints.list_my_conversations(
        native_agent.id, limit=1, current_user=principal
    )
    assert [r["session_id"] for r in first["conversations"]] == ["recent"]
    assert first["next_cursor"]
    assert set(first["conversations"][0]) == {
        "session_id",
        "agent_id",
        "agent_name",
        "created_at",
        "last_message_at",
    }
    second = await endpoints.list_my_conversations(
        native_agent.id, limit=1, cursor=first["next_cursor"], current_user=principal
    )
    assert [r["session_id"] for r in second["conversations"]] == ["imported"]
    assert second["next_cursor"] is None
    assert (await User.get(owner.id)).last_seen == owner.last_seen


@pytest.mark.asyncio
async def test_discovery_validates_authentication_permissions_and_cursor(
    native_agent: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = SimpleNamespace(id="unknown-local-user")
    with pytest.raises(AuthenticationError):
        await endpoints.list_my_conversations(native_agent.id)
    with pytest.raises(ValidationError):
        await endpoints.list_my_conversations(
            native_agent.id, cursor="bad", current_user=principal
        )
    assert await endpoints.list_my_conversations(
        native_agent.id, current_user=principal
    ) == {
        "conversations": [],
        "next_cursor": None,
    }
    assert not await User.find_one(memory_id="selected-memory", user_id=principal.id)
    monkeypatch.setattr(endpoints, "is_tool_allowed", AsyncMock(return_value=False))
    with pytest.raises(AuthorizationError):
        await endpoints.list_my_conversations(native_agent.id, current_user=principal)
