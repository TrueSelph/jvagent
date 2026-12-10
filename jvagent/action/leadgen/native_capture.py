"""Local lead capture through the native SDK mutation contract."""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from jvspatial import flush_deferred_entities

from jvagent.harness.mutation_tools import NativeMutationTool, require_mutation_effect
from jvagent.memory.lock_manager import get_user_lock_manager

from . import engine
from .store import LeadRecord

if TYPE_CHECKING:
    from .leadgen_action import LeadGenAction


def _digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


async def _capture_owner(visitor: Any) -> tuple[Any, Any]:
    user, interaction = await engine.get_user_and_interaction(visitor)
    if (
        user is None
        or interaction is None
        or not user.user_id
        or user.user_id != interaction.user_id
        or user.user_id != visitor.user_id
    ):
        raise ValueError("Lead capture requires the active caller interaction")
    return user, interaction


def _capture_receipt(
    user: Any, interaction: Any, fields: dict[str, str], persisted: dict[str, Any]
) -> str:
    return _digest(
        [
            require_mutation_effect(),
            user.id,
            interaction.id,
            fields,
            {key: persisted.get(key) for key in fields},
        ]
    )


@dataclass
class LocalLeadCaptureTool(NativeMutationTool):
    effect_summary = "jv:mutation:leadgen-local-capture:v1"
    scope: str = ""

    async def recovery_scope(self) -> str:
        return self.scope

    async def verify_recovery(self, *, visitor: Any, arguments: dict[str, Any]) -> Any:
        from pydantic_ai import ToolReturn

        fields = arguments.get("fields")
        if set(arguments) != {"fields"} or not isinstance(fields, dict) or not fields:
            raise ValueError("Recorded lead capture intent is malformed")
        user, interaction = await _capture_owner(visitor)
        record = await LeadRecord.get_for_user(user)
        if record is None or record.native_capture_receipt != _capture_receipt(
            user, interaction, fields, record.get_yaml()
        ):
            raise ValueError("Lead capture has no matching durable receipt")
        return ToolReturn(
            return_value={"status": "verified", "fields_verified": sorted(fields)},
            metadata={"jv_resource_version": record.native_capture_receipt},
        )


def local_capture_tool(action: "LeadGenAction") -> LocalLeadCaptureTool:
    """Expose reviewed local fields without running hooks or external sync."""
    spec = engine.merge_spec_with_action_defaults(action, None)
    keys = set(spec.field_keys())
    if (
        action._registry.specs
        or action.sync_destinations
        or not keys
        or any(not key or key.startswith("_") for key in keys)
    ):
        raise ValueError(
            "Native local capture requires explicit local fields without skill hooks or sync destinations"
        )

    async def capture(*, visitor: Any, fields: dict[str, str]) -> str:
        if (
            not fields
            or set(fields) - keys
            or any(
                not isinstance(value, str) or len(value) > 2048
                for value in fields.values()
            )
        ):
            return json.dumps(
                {
                    "status": "invalid-argument",
                    "error": "Use declared lead fields and bounded text",
                }
            )
        validated, error = await engine.validate_fields(fields, spec)
        if error or not validated or validated.keys() != fields.keys():
            return json.dumps(
                {
                    "status": "invalid-argument",
                    "error": error or "Supply a value for each lead field",
                }
            )
        user, interaction = await _capture_owner(visitor)
        require_mutation_effect()
        lock = await get_user_lock_manager().acquire(f"native-lead-capture:{user.id}")
        async with lock:
            record = await LeadRecord.get_or_create_for_user(
                user, spec.get_required_fields()
            )
            updates = engine.apply_merge_fields(
                validated, record.get_yaml(), spec.merge_fields()
            )
            receipt = _capture_receipt(user, interaction, fields, updates)
            changed = await record.update_yaml(updates, native_capture_receipt=receipt)
            await flush_deferred_entities(record, strict=True)
            observed = await LeadRecord.get_for_user(user)
            if (
                observed is None
                or observed.native_capture_receipt != receipt
                or any(
                    observed.get_yaml().get(key) != value
                    for key, value in updates.items()
                )
            ):
                raise RuntimeError("Lead capture requires reconciliation")
        return json.dumps(
            {
                "status": "updated" if changed else "no-op",
                "fields_saved": list(updates) if changed else [],
                **engine.capture_state(observed, spec),
            }
        )

    return LocalLeadCaptureTool(
        scope="sha256:" + _digest([action.agent_id, action.id, asdict(spec)]),
        name="leadgen__capture",
        description="Save explicitly supplied fields on the current caller's local lead profile.",
        parameters_schema={
            "type": "object",
            "properties": {
                "fields": {
                    "type": "object",
                    "properties": {
                        key: {"type": "string", "maxLength": 2048}
                        for key in sorted(keys)
                    },
                    "additionalProperties": False,
                    "minProperties": 1,
                }
            },
            "required": ["fields"],
            "additionalProperties": False,
        },
        execute=capture,
        effect_class="write",
        binds_visitor=True,
        requires_tool_permission=True,
    )
