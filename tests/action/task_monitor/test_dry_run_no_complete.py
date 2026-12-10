"""TaskMonitor dry-run must not complete() the picked task (AUDIT-memory M13).

pick_next_proactive_task returns a PENDING handle. The old dry-run path called
handle.complete() on it, which Task.transition rejects (pending -> completed);
the error was swallowed as "dispatch failed" so dry-run never counted anything
and logged an error every tick. This guards the state-machine invariant the fix
relies on: a pending proactive task is not directly completable, so the dry-run
path must leave it untouched."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from jvagent.action.task_monitor import task_monitor
from jvagent.memory.task_eligibility import pick_next_proactive_task
from jvagent.memory.task_proactive import ProactiveTaskSpec
from jvagent.memory.task_store import TaskStore

pytestmark = pytest.mark.asyncio


async def _store_with_pending_proactive():
    conv = MagicMock()
    conv.tasks = []
    conv.save = AsyncMock()
    store = TaskStore(conv)
    await store.enqueue_proactive(ProactiveTaskSpec(directive="ping"), title="ping")
    return store


async def test_picked_task_is_pending():
    store = await _store_with_pending_proactive()
    picked = pick_next_proactive_task(
        store, now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    )
    assert picked is not None
    assert picked.status == "pending"


async def test_completing_pending_proactive_raises():
    """The exact failure the old dry-run hit: pending -> completed is rejected."""
    store = await _store_with_pending_proactive()
    picked = pick_next_proactive_task(
        store, now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    )
    assert picked is not None
    with pytest.raises(Exception):
        await picked.complete(result="dry-run")

    # The task remains pending — the dry-run path (no complete) leaves it so it
    # is still dispatchable on a real tick.
    assert picked.status == "pending"


async def test_dry_run_previews_eligible_work_without_maintenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jvagent.core import app, cache
    from jvagent.logging import retention

    store = await _store_with_pending_proactive()
    conversation = store._conversation
    await store.enqueue_proactive(
        ProactiveTaskSpec(directive="expired", not_after="2026-06-01T11:00:00Z")
    )
    terminal = await store.enqueue_proactive(ProactiveTaskSpec(directive="terminal"))
    await terminal.cancel()
    for task in conversation.tasks:
        if task["id"] == terminal.id:
            task["updated_at"] = "2026-05-01T12:00:00Z"
    before = deepcopy(conversation.tasks)
    conversation.save.reset_mock()

    conversation.node = AsyncMock(return_value=MagicMock(memory_id="memory"))
    agent = MagicMock()
    agent.get_actions = AsyncMock(return_value=[])
    agent.get_memory = AsyncMock(return_value=MagicMock(id="memory"))
    agent.get_action_by_type = AsyncMock()
    application = MagicMock(initialize_actions=AsyncMock())
    purge = AsyncMock()
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(app.App, "get", AsyncMock(return_value=application))
    monkeypatch.setattr(app, "app_now_aware_utc", AsyncMock(return_value=now))
    monkeypatch.setattr(cache, "get_cached_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(retention, "purge_logs_past_retention", purge)
    monkeypatch.setattr(task_monitor, "_TICK_ACTIONS_INITIALIZED", False)
    monkeypatch.setattr(
        task_monitor.Conversation, "find", AsyncMock(return_value=[conversation])
    )

    monitor = task_monitor.TaskMonitor(agent_id="agent", terminal_ttl_days=7)
    assert await monitor.tick(dry_run=True) == {
        "dispatched": 1,
        "timestamp": now.isoformat(),
    }
    assert conversation.tasks == before
    conversation.save.assert_not_awaited()
    agent.get_action_by_type.assert_not_awaited()
    application.initialize_actions.assert_not_awaited()
    purge.assert_not_awaited()
    assert not task_monitor._TICK_ACTIONS_INITIALIZED
