"""Caller-scoped web reminders persisted in the existing proactive task queue."""

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from jvagent.core.app import app_now_aware_utc
from jvagent.core.task_dispatch import (
    configured_task_skill,
    require_native_task_callbacks_disabled,
)
from jvagent.harness.contracts import IdempotencyClass
from jvagent.harness.mutation_tools import (
    NativeMutationTool,
    require_mutation_effect,
)
from jvagent.harness.skill_assets import project_skill, resolve_skill_directory
from jvagent.memory.conversation import Conversation
from jvagent.memory.task_proactive import PROACTIVE_TASK_TYPE, ProactiveTaskSpec
from jvagent.memory.task_store import TaskHandle, TaskStore
from jvagent.tooling.context import require_tool_visitor

TOOL_NAME = "task_monitor__schedule_reminder"
_REMINDER_DIRECTIVE = "Deliver the exact text of the scheduled web reminder."


def _digest(values: list[Any]) -> str:
    return hashlib.sha256(
        json.dumps(values, separators=(",", ":")).encode()
    ).hexdigest()


def _inputs(arguments: dict[str, Any]) -> tuple[str, int]:
    text, delay = arguments.get("message"), arguments.get("delay_minutes")
    if (
        set(arguments) != {"message", "delay_minutes"}
        or not isinstance(text, str)
        or not 1 <= len(text.strip()) <= 1000
        or type(delay) is not int
        or not 1 <= delay <= 1440
    ):
        raise ValueError("Specify reminder text and a delay of 1 to 1440 minutes")
    return text.strip(), delay


def _owner(visitor: Any) -> Conversation:
    conversation = visitor.conversation
    if (
        visitor.channel != "default"
        or getattr(visitor, "_native_task_dispatch", None) is not None
        or not isinstance(conversation, Conversation)
        or conversation.channel not in ("", "default")
        or conversation.user_id != visitor.user_id
        or conversation.session_id != visitor.session_id
    ):
        raise ValueError("Reminders require the current web conversation")
    return conversation


async def _qualify_delivery_skill(agent: Any, spec: ProactiveTaskSpec) -> None:
    action = await agent.get_action_by_type("NativeHarnessAction")
    if action is None:
        raise ValueError("Web reminders require the native execution owner")
    primary = getattr(action, "skill_directory", "")
    catalog = getattr(action, "skill_directories", [])
    if primary and catalog:
        raise ValueError("Configure one primary skill or an explicit skill catalog")
    directory = configured_task_skill(
        resolve_skill_directory(primary) if primary else None,
        [resolve_skill_directory(path) for path in catalog],
        spec,
    )
    metadata, _ = project_skill(directory)
    if (
        metadata.get("allowed-tools")
        or metadata.get("requires-tools")
        or "default" in metadata.get("denied-channels", [])
        or (
            metadata.get("allowed-channels")
            and "default" not in metadata["allowed-channels"]
        )
    ):
        raise ValueError("A web reminder requires a tool-free delivery skill")


@dataclass
class NativeReminderTool(NativeMutationTool):
    """Queue one reminder per operation and verify the durable task on recovery."""

    effect_summary = "jv:mutation:web-reminder:v1"
    monitor_id: str = ""
    delivery_skill: str = ""
    _schedule_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def recovery_scope(self) -> str:
        return "sha256:" + _digest([self.monitor_id, self.delivery_skill, "default"])

    async def effect_identity(
        self, *, run_id: str, tool_call_id: str, arguments: dict[str, Any]
    ) -> str:
        visitor = require_tool_visitor()
        conversation = _owner(visitor)
        return "sha256:" + _digest(
            [run_id, conversation.id, await self.recovery_scope(), *_inputs(arguments)]
        )

    def _expected_receipt(self, message: str, delay_minutes: int) -> str:
        return "sha256:" + _digest([require_mutation_effect(), message, delay_minutes])

    def _verified_task(
        self, task: TaskHandle | None, *, message: str, delay_minutes: int
    ) -> dict[str, Any]:
        if task is None or task.task_type != PROACTIVE_TASK_TYPE:
            raise ValueError("No matching durable reminder task")
        intent = task.seed.get("native_reminder")
        if (
            not isinstance(intent, dict)
            or intent.get("digest") != self._expected_receipt(message, delay_minutes)
            or task.data.get("channel") != "default"
            or task.data.get("skill") != self.delivery_skill
            or task.data.get("context") != message
            or task.data.get("directive") != _REMINDER_DIRECTIVE
            or task.data.get("trigger_on") != "schedule"
            or task.data.get("pinned_tools")
            or not task.data.get("not_before")
            or task.data["not_before"] != intent.get("not_before")
        ):
            raise ValueError("Stored reminder does not match its recorded intent")
        return {
            "task_id": task.id,
            "status": task.status,
            "not_before": task.data["not_before"],
        }

    async def schedule(self, *, visitor: Any, message: str, delay_minutes: int) -> str:
        from jvspatial import flush_deferred_entities

        message, delay_minutes = _inputs(
            {"message": message, "delay_minutes": delay_minutes}
        )
        conversation = _owner(visitor)
        agent = await conversation.get_agent()
        if agent is None or agent.id != visitor.agent_id:
            raise ValueError("Reminder conversation owner changed")
        await require_native_task_callbacks_disabled(agent)
        task_id = "task_" + _digest([require_mutation_effect()])[:24]
        # The waiting InteractWalker owns the conversation lock. The SDK runs
        # tools in child tasks, so re-acquiring that lock would deadlock the turn.
        async with self._schedule_lock:
            current = await Conversation.get(conversation.id)
            if (
                current is None
                or current.user_id != conversation.user_id
                or current.session_id != conversation.session_id
                or current.channel != conversation.channel
            ):
                raise ValueError("Reminder conversation became unavailable")
            conversation.tasks = list(current.tasks or [])
            store = TaskStore(conversation)
            existing = store.get(task_id)
            if existing is None:
                due = (
                    await app_now_aware_utc(None) + timedelta(minutes=delay_minutes)
                ).isoformat()
                spec = ProactiveTaskSpec(
                    directive=_REMINDER_DIRECTIVE,
                    context=message,
                    channel="default",
                    skill=self.delivery_skill,
                    not_before=due,
                    max_attempts=1,
                )
                await _qualify_delivery_skill(agent, spec)
                await store.create(
                    title="Web reminder",
                    description="Caller-scoped scheduled reminder",
                    owner_action="TaskMonitor",
                    task_type=PROACTIVE_TASK_TYPE,
                    task_id=task_id,
                    data=spec.to_data(),
                    seed={
                        "native_reminder": {
                            "digest": self._expected_receipt(message, delay_minutes),
                            "not_before": due,
                        }
                    },
                )
                await flush_deferred_entities(conversation, strict=True)
            stored = await Conversation.get(conversation.id)
            if stored is None:
                raise ValueError("Reminder could not be verified after saving")
            verified = self._verified_task(
                TaskStore(stored).get(task_id),
                message=message,
                delay_minutes=delay_minutes,
            )
        return json.dumps(verified)

    async def verify_recovery(self, *, visitor: Any, arguments: dict[str, Any]) -> Any:
        from pydantic_ai import ToolReturn

        message, delay = _inputs(arguments)
        conversation = _owner(visitor)
        task_id = "task_" + _digest([require_mutation_effect()])[:24]
        verified = self._verified_task(
            TaskStore(conversation).get(task_id), message=message, delay_minutes=delay
        )
        return ToolReturn(return_value={**verified, "operator_verified": True})


def native_reminder_tool(monitor_id: str, skill: str) -> NativeReminderTool:
    result = NativeReminderTool(
        name=TOOL_NAME,
        description="Schedule one reminder to this web conversation at the requested delay.",
        parameters_schema={
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Exact reminder text."},
                "delay_minutes": {
                    "type": "integer",
                    "description": "Number of minutes to wait.",
                },
            },
            "required": ["message", "delay_minutes"],
            "additionalProperties": False,
        },
        binds_visitor=True,
        requires_tool_permission=True,
        idempotency_class=IdempotencyClass.IDEMPOTENT,
        effect_class="write",
        monitor_id=monitor_id,
        delivery_skill=skill,
    )
    result.execute = result.schedule
    return result
