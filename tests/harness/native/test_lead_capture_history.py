"""Qualify a legacy LeadGen write from scoped graph and destination evidence."""

import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("pydantic_ai_harness")

from jvspatial.storage.interfaces.local import LocalFileInterface
from pydantic_ai.models.test import TestModel

from jvagent.action.leadgen import native_storage, sync
from jvagent.action.leadgen.history_migration import CAPTURE_TOOL, LeadCaptureHistory
from jvagent.action.leadgen.store import LeadRecord
from jvagent.harness.history_import import (
    apply_history_import,
    imported_history,
    inspect_history_import,
)
from jvagent.memory.distributed_conversation_lock import conversation_mutation_lock
from jvagent.memory.user import User
from tests.harness.native.test_history_import import legacy


def provider_observations(provider: str, tools: list[str]) -> list[dict[str, Any]]:
    """Construct the known legacy attempt/usage pair."""
    source = "litellm_response_cost" if provider == "litellm" else "jv_cost_estimator"
    return [
        {
            "event_type": "model_attempt",
            "data": {
                "provider": provider,
                "model": "requested",
                "operation": "lm_query",
                "attempt_number": 1,
                "outcome": "succeeded",
                "duration": 0.1,
                "usage_status": "provider_unreported",
            },
        },
        {
            "event_type": "model_call",
            "data": {
                "provider": provider,
                "request_model": "requested",
                "cost_record": {
                    "amount": 0.12,
                    "currency": "USD",
                    "source": source,
                    "estimated": provider == "openai",
                },
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                },
                "tool_calls": [{"function": {"name": name}} for name in tools],
            },
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [None, "file", "caller", "unsupported_tool", "provider", "partial"]
)
async def test_capture_history_requires_confirmed_scoped_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str | None
) -> None:
    conversation, turn = await legacy()
    user = await User.create(user_id=conversation.user_id)
    profile = {"name": "Example Caller", "email": "lead@example.com"}
    lead = await LeadRecord.create(
        user_id=user.user_id,
        user_node_id=user.id,
        yaml_frontmatter=json.dumps(
            {**profile, sync.DIGEST_KEY: sync.compute_digest(profile)}
        ),
    )
    before_profile = lead.yaml_frontmatter
    directory = tmp_path / "product_inquiry_leads"
    directory.mkdir()
    action = SimpleNamespace(agent_id="agent")
    spec = SimpleNamespace(
        field_keys=lambda: list(profile),
        sync=SimpleNamespace(min_fields=["name"], require_any=["email"]),
    )
    fi = LocalFileInterface(root_dir=str(tmp_path / "files"))
    monkeypatch.setattr(native_storage, "qualify_spec", lambda action, directory: spec)
    monkeypatch.setattr(
        native_storage, "storage_binding", AsyncMock(return_value=(fi, ["local"]))
    )
    original_bytes = native_storage.file_payload(spec, profile)
    assert original_bytes is not None
    await native_storage.store_file(
        fi,
        action.agent_id,
        user.user_id,
        b"other" if bad == "file" else original_bytes,
    )
    sync_result = {"status": "stored", "results": {"leadfile": "ok"}}
    if bad == "partial":
        sync_result["results"]["leadfile"] = "failed"
    invocation = {
        "record": {"invocation_id": "capture", "tool_name": CAPTURE_TOOL, "attempt": 1},
        "result": json.dumps(
            {
                "status": "updated",
                "fields": profile,
                "fields_saved": list(profile),
                "sync_result": sync_result,
            }
        ),
    }
    events = provider_observations("litellm", [CAPTURE_TOOL])
    events += provider_observations(
        "openai", ["email_send" if bad == "unsupported_tool" else "reply"]
    )
    if bad == "provider":
        events[2]["data"]["model"] = "another model"
    turn.observability_metrics = events + [
        {
            "event_type": "orchestrator_activation",
            "data": {
                "ended_via": "reply",
                "tools_invoked": [CAPTURE_TOOL, "reply"],
                "skills_used": [directory.name],
            },
        },
        {
            "kind": "harness.turn_run",
            "payload": {
                "state": "completed",
                "interaction_id": turn.id,
                "caller": {
                    "agent_id": action.agent_id,
                    "session_id": conversation.session_id,
                    "user_id": "someone-else" if bad == "caller" else user.user_id,
                },
                "completed_invocation_ids": ["capture"],
                "invocations": [invocation],
            },
        },
        {"kind": "harness.trace", "spans": [{"tool_name": CAPTURE_TOOL}]},
    ]
    await turn.save()
    verifier = LeadCaptureHistory(action, (str(directory),), user)
    async with conversation_mutation_lock(conversation.id):
        with pytest.raises(ValueError):
            await inspect_history_import(conversation)
        if bad:
            with pytest.raises(ValueError):
                await inspect_history_import(conversation, lead_capture=verifier)
            assert conversation.native_spend == {}
            return
        plan = await inspect_history_import(conversation, lead_capture=verifier)
        assert (plan["model_events"], plan["reported_cost_usd_minimum"]) == (2, "0.24")
        receipt = await apply_history_import(
            conversation,
            source_digest=plan["digest"],
            usd=Decimal("0.24"),
            tokens=60,
            requests=2,
            actor="admin",
            evidence="read-back digest",
            reason="Retain published text",
            model=TestModel(),
            run_limit="2",
            conversation_limit="20",
            lead_capture=verifier,
        )
    assert receipt["effects"] == plan["effects"]
    messages, source = await imported_history(conversation, turn)
    assert source["frontier"] == "imported_published_text" and len(messages) == 2
    assert turn.response in str(messages)
    assert CAPTURE_TOOL not in str(messages)
    assert (await LeadRecord.get_for_user(user)).yaml_frontmatter == before_profile
    await native_storage.verify_file(fi, action.agent_id, user.user_id, original_bytes)
