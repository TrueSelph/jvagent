"""Local lead capture through the native SDK mutation contract."""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jvspatial import flush_deferred_entities

from jvagent.harness.mutation_tools import (
    MutationOutcomeUnknown,
    NativeMutationTool,
    require_mutation_effect,
)

from . import engine, native_storage, sync
from .spec import LeadGenSpec
from .store import LeadRecord, lead_profile_lock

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
        if record is None:
            raise ValueError("Lead capture has no matching durable receipt")
        receipt = _capture_receipt(user, interaction, fields, record.get_yaml())
        if record.get_native_capture_receipt() != receipt:
            raise ValueError("Lead capture has no matching durable receipt")
        return ToolReturn(
            return_value={"status": "verified", "fields_verified": sorted(fields)},
            metadata={"jv_resource_version": receipt},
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
        lock = await lead_profile_lock(user)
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
                or observed.get_native_capture_receipt() != receipt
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


@dataclass
class ScopedLeadCaptureTool(NativeMutationTool):
    effect_summary = "jv:mutation:leadgen-scoped-file-capture:v1"
    action: Any = None
    specs: dict[str, LeadGenSpec] = field(default_factory=dict)
    storage: Any = None
    scope: str = ""

    @property
    def skill_name_argument(self) -> str:
        return "skill"

    def required_skill(self, arguments: dict[str, Any]) -> str | None:
        from pydantic_ai import ModelRetry

        skill = arguments.get("skill")
        spec = self.specs.get(skill)
        if spec is not None:
            values, unknown = engine.canonicalize_fields(
                arguments.get("fields", {}), spec
            )
            if (
                unknown
                or not values
                or any(not value.strip() for value in values.values())
            ):
                raise ModelRetry(
                    "Supply only nonempty fields for the selected skill: "
                    + ", ".join(spec.field_keys())
                )
        return skill

    async def recovery_scope(self) -> str:
        return self.scope

    async def verify_recovery(self, *, visitor: Any, arguments: dict[str, Any]) -> Any:
        from pydantic_ai import ToolReturn

        spec = self.specs.get(arguments.get("skill"))
        fields = arguments.get("fields")
        if (
            spec is None
            or not isinstance(fields, dict)
            or not fields
            or set(arguments) != {"skill", "fields"}
        ):
            raise ValueError("Recorded LeadGen capture is malformed")
        user, interaction = await _capture_owner(visitor)
        record = await LeadRecord.get_for_user(user)
        if record is None:
            raise ValueError("LeadGen capture has no durable profile")
        profile = record.get_yaml()
        receipt = _scoped_receipt(spec, user.id, interaction.id, fields, profile)
        if record.get_native_capture_receipt() != receipt:
            raise ValueError("LeadGen capture has no matching durable receipt")
        data = native_storage.file_payload(spec, profile)
        if data is not None:
            await native_storage.verify_file(
                self.storage, self.action.agent_id, user.user_id, data
            )
        return ToolReturn(
            return_value={
                "status": "verified",
                "storage": "scoped-file" if data is not None else "profile",
            },
            metadata={"jv_resource_version": receipt},
        )


def _scoped_receipt(
    spec: LeadGenSpec,
    user_id: str,
    interaction_id: str,
    supplied: dict[str, str],
    profile: dict[str, Any],
) -> str:
    return _digest(
        [
            require_mutation_effect(),
            spec.name,
            user_id,
            interaction_id,
            supplied,
            sync.compute_digest(profile),
        ]
    )


async def scoped_capture_tool(action: "LeadGenAction") -> ScopedLeadCaptureTool:
    names = action.native_scoped_capture_skills
    if action.native_local_capture or not names or len(names) != len(set(names)):
        raise ValueError(
            "Configure one native LeadGen capture profile with unique skills"
        )
    specs = {}
    for name in names:
        member = action._registry.get(name)
        if member is None:
            raise ValueError("Native LeadGen capture skill is unavailable")
        specs[name.replace("_", "-")] = native_storage.qualify_spec(
            action, Path(member.source_dir).resolve(strict=True)
        )
    fi, binding = await native_storage.storage_binding(action)

    async def capture(*, visitor: Any, skill: str, fields: dict[str, str]) -> str:
        spec = specs[skill]
        supplied, unknown = engine.canonicalize_fields(fields, spec)
        if unknown or not supplied or any(not v.strip() for v in supplied.values()):
            return json.dumps(
                {
                    "status": "invalid-argument",
                    "error": "Provide the selected skill's declared fields",
                }
            )
        user, interaction = await _capture_owner(visitor)
        if visitor._agent.id != action.agent_id:
            raise ValueError("LeadGen capture belongs to another agent")
        native_storage.require_canonical_caller(action.agent_id, user.user_id)
        validated, errors = await engine.validate_fields(supplied, spec)
        if not validated or errors:
            return json.dumps(
                {"status": "invalid-argument", "validation_errors": errors}
            )
        if interaction.channel == "whatsapp":
            from jvagent.tooling.channel_identity import require_verified_channel_sender

            try:
                require_verified_channel_sender(channels=frozenset({"whatsapp"}))
            except ValueError:
                pass
            else:
                # The two shipped hooks fill the same fields from authenticated ingress.
                if user.user_id:
                    validated.setdefault("phone", user.user_id)
                if user.name:
                    validated.setdefault("name", user.name)
        lock = await lead_profile_lock(user)
        async with lock:
            current = await LeadRecord.get_for_user(user)
            profile = current.get_yaml() if current is not None else {}
            updates = engine.apply_merge_fields(validated, profile, spec.merge_fields())
            expected = {**profile, **updates}
            data = native_storage.file_payload(spec, expected)
            if (
                data is not None
                and current is not None
                and sync.has_unconfirmed_destination(
                    current.get_sync_receipts(), "leadfile"
                )
            ):
                return json.dumps(
                    {
                        "status": "needs-reconciliation",
                        "fields_saved": [],
                        "message": "Review the previous lead storage outcome before saving changes.",
                    }
                )
            receipt = _scoped_receipt(spec, user.id, interaction.id, fields, expected)
            record = await LeadRecord.get_or_create_for_user(
                user, spec.get_required_fields()
            )
            changed = await record.update_yaml(updates, native_capture_receipt=receipt)
            await flush_deferred_entities(record, strict=True)
            observed = await LeadRecord.get_for_user(user)
            if (
                observed is None
                or observed.get_native_capture_receipt() != receipt
                or (
                    receipt
                    != _scoped_receipt(
                        spec, user.id, interaction.id, fields, observed.get_yaml()
                    )
                )
            ):
                raise MutationOutcomeUnknown("Lead profile requires reconciliation")
            response = {
                "status": "updated" if changed else "no-op",
                "fields_saved": list(updates) if changed else [],
                **engine.capture_state(observed, spec),
            }
            if data is not None:
                try:
                    await native_storage.store_file(
                        fi, action.agent_id, user.user_id, data
                    )
                except Exception as exc:
                    raise MutationOutcomeUnknown(
                        "Lead file requires reconciliation"
                    ) from exc
                response["sync_result"] = {
                    "status": "stored",
                    "results": {"leadfile": "ok"},
                }
                engine.attach_reply_directives(
                    response, "Confirm the details were saved for this request."
                )
        return json.dumps(response)

    keys = {key for spec in specs.values() for key in spec.alias_map()}
    return ScopedLeadCaptureTool(
        name="leadgen__capture",
        description=(
            "Save the visitor's supplied fields in one call. Use the selected skill's "
            "canonical field names: "
            + "; ".join(
                f"{name}: {', '.join(spec.field_keys())}"
                for name, spec in specs.items()
            )
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "skill": {"type": "string", "enum": sorted(specs)},
                "fields": {
                    "type": "object",
                    "properties": {
                        key: {"type": "string", "maxLength": 2048}
                        for key in sorted(keys)
                    },
                    "additionalProperties": False,
                    "minProperties": 1,
                },
            },
            "required": ["skill", "fields"],
            "additionalProperties": False,
        },
        execute=capture,
        effect_class="write",
        binds_visitor=True,
        requires_tool_permission=True,
        action=action,
        specs=specs,
        storage=fi,
        scope="sha256:"
        + _digest(
            [
                action.agent_id,
                action.id,
                binding,
                {name: asdict(spec) for name, spec in specs.items()},
            ]
        ),
    )
