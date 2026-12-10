"""Host scope for operator-approved historical effect verification."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jvagent.action.leadgen.history_migration import LeadCaptureHistory
    from jvagent.action.native_harness.native_harness_action import NativeHarnessAction
    from jvagent.memory.conversation import Conversation


@asynccontextmanager
async def scoped_lead_capture_history(
    native_action: NativeHarnessAction, conversation: Conversation, *, enabled: bool
) -> AsyncIterator[LeadCaptureHistory | None]:
    """Hold the caller's lead lock through verification and import settlement."""
    if not enabled:
        yield None
        return

    from jvagent.action.leadgen import LeadGenAction
    from jvagent.action.leadgen.history_migration import LeadCaptureHistory
    from jvagent.action.leadgen.store import lead_profile_lock
    from jvagent.memory.user import User

    user = await conversation.node(direction="in", node=User)
    agent = await native_action.get_agent()
    if user is None or user.user_id != conversation.user_id or agent is None:
        raise ValueError("Historical LeadGen scope is unavailable")
    actions = [
        action
        for action in await agent.get_actions(enabled_only=True)
        if isinstance(action, LeadGenAction)
    ]
    if len(actions) != 1 or actions[0].agent_id != native_action.agent_id:
        raise ValueError("Historical LeadGen belongs to an unavailable scope")

    directories = native_action.skill_directories or [native_action.skill_directory]
    async with await lead_profile_lock(user):
        yield LeadCaptureHistory(actions[0], tuple(directories), user)
