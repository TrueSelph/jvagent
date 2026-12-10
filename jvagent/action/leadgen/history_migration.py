"""Readback of a legacy capture using the reviewed local LeadGen binding."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jvagent.memory.user import User

from . import native_storage, sync
from .store import LeadRecord

if TYPE_CHECKING:

    from .leadgen_action import LeadGenAction


CAPTURE_TOOL = "leadgen__capture"


def validate_capture_attempts(metrics: list[Any]) -> None:
    """Reconcile each original provider attempt with its audited cost and usage."""
    events = [
        event
        for event in metrics
        if event.get("event_type") in {"model_attempt", "model_call"}
    ]
    if not events or len(events) % 2:
        raise ValueError("Historical capture provider observations are incomplete")
    for observed, billed in zip(events[::2], events[1::2], strict=True):
        attempt, call = observed["data"], billed["data"]
        usage = call["usage"]
        cost = call["cost_record"]
        provider = attempt["provider"]
        if (
            observed["event_type"] != "model_attempt"
            or billed["event_type"] != "model_call"
            or type(attempt["attempt_number"]) is not int
            or attempt["attempt_number"] != 1
            or attempt["outcome"] != "succeeded"
            or attempt["operation"] not in ("lm_query", "lm_query_stream")
            or attempt["usage_status"] != "provider_unreported"
            or type(attempt["duration"]) not in (int, float)
            or not math.isfinite(attempt["duration"])
            or attempt["duration"] < 0
            or provider != call["provider"]
            or not isinstance(attempt["model"], str)
            or not attempt["model"]
            or attempt["model"] != call["request_model"]
            or (provider, cost["source"], cost["estimated"])
            not in (
                ("litellm", "litellm_response_cost", False),
                ("openai", "jv_cost_estimator", True),
            )
            or type(cost["estimated"]) is not bool
            or cost.get("amount") is None
            or not isinstance(usage, dict)
            or not all(
                type(usage.get(key)) is int and usage[key] >= 0
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            )
            or not usage["total_tokens"]
            or usage["total_tokens"]
            != usage["prompt_tokens"] + usage["completion_tokens"]
        ):
            raise ValueError("Historical capture provider observations conflict")


@dataclass(frozen=True)
class LeadCaptureHistory:
    """Resolve one historical write against the live caller-scoped destination."""

    action: LeadGenAction
    skill_directories: tuple[str, ...]
    user: User

    async def inspect(self, row: dict[str, Any], metrics: list[Any]) -> dict[str, str]:
        """Read the completed capture and verify the matching profile and file."""
        validate_capture_attempts(metrics)
        (activation,) = [
            event["data"]
            for event in metrics
            if event.get("event_type") == "orchestrator_activation"
        ]
        (skill_name,) = activation["skills_used"]
        from jvagent.harness.skill_assets import resolve_skill_directory

        matching = [
            resolve_skill_directory(path)
            for path in self.skill_directories
            if path and Path(path).name == skill_name
        ]
        (directory,) = matching
        spec = native_storage.qualify_spec(self.action, directory)

        (completed,) = [
            event["payload"]
            for event in metrics
            if event.get("kind") == "harness.turn_run"
        ]
        (invocation,) = [
            item
            for item in completed["invocations"]
            if item["record"]["tool_name"] == CAPTURE_TOOL
        ]
        record = invocation["record"]
        invocation_id = record["invocation_id"]
        completed_ids = completed["completed_invocation_ids"]
        if (
            not isinstance(invocation_id, str)
            or not invocation_id
            or completed["interaction_id"] != row["id"]
            or completed["caller"]
            != {
                "agent_id": self.action.agent_id,
                "user_id": self.user.user_id,
                "session_id": row["context"]["session_id"],
            }
            or not isinstance(completed_ids, list)
            or completed_ids.count(invocation_id) != 1
            or record.get("outcome") not in (None, "success")
            or type(record.get("attempt")) is not int
            or record["attempt"] != 1
            or len(
                [
                    invocation_record
                    for event in metrics
                    if event.get("event_type") == "model_call"
                    for invocation_record in (event["data"].get("tool_calls") or [])
                    if invocation_record["function"]["name"] == CAPTURE_TOOL
                ]
            )
            != 1
            or activation["tools_invoked"].count(CAPTURE_TOOL) != 1
        ):
            raise ValueError("Historical capture identity or completion is unverified")
        outcome = json.loads(invocation["result"])
        fields = outcome["fields"]
        saved = outcome["fields_saved"]
        if (
            outcome["status"] != "updated"
            or outcome["sync_result"]
            != {"status": "stored", "results": {"leadfile": "ok"}}
            or not isinstance(fields, dict)
            or not isinstance(saved, list)
            or not saved
            or any(not isinstance(key, str) or key not in fields for key in saved)
            or set(fields) - set(spec.field_keys())
        ):
            raise ValueError("Historical capture acknowledgement is unverified")

        lead = await LeadRecord.get_for_user(self.user)
        if (
            lead is None
            or lead.user_id != self.user.user_id
            or lead.user_node_id != self.user.id
            or lead.status != "active"
            or lead.native_capture_receipt
            or lead.get_sync_receipts() != {}
            or lead.get_native_capture_receipt() is not None
        ):
            raise ValueError(
                "Historical lead profile is no longer at the legacy revision"
            )
        profile = lead.get_yaml()
        public = {
            key: value for key, value in profile.items() if not key.startswith("_")
        }
        fingerprint = sync.compute_digest(public)
        if public != fields or sync.get_stored_digest(profile) != fingerprint:
            raise ValueError("Historical lead profile differs from the capture")
        file_bytes = native_storage.file_payload(spec, public)
        if file_bytes is None:
            raise ValueError("Historical capture did not qualify for local storage")
        filesystem, binding = await native_storage.storage_binding(self.action)
        await native_storage.verify_file(
            filesystem, self.action.agent_id, self.user.user_id, file_bytes
        )
        return {
            "kind": "verified_legacy_lead_capture",
            "interaction_id": row["id"],
            "invocation_id": invocation_id,
            "lead_profile_id": lead.id,
            "profile_digest": fingerprint,
            "destination_digest": sha256(file_bytes).hexdigest(),
            "binding_digest": sha256(json.dumps(binding).encode()).hexdigest(),
        }
