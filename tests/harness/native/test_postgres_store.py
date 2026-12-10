"""Opt-in real PostgreSQL qualification through public graph/Harness interfaces."""

import asyncio
import json
import multiprocessing
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextvars import Context
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic_ai_harness")
pytest.importorskip("asyncpg")
from jvspatial.core.context import (
    GraphContext,
    get_default_context,
    set_default_context,
)
from jvspatial.db.postgres import PostgresDB
from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RequestUsage
from pydantic_ai_harness import StepPersistence
from pydantic_ai_harness.spend import (
    Budget,
    BudgetStatus,
    SpendEntry,
    SpendSnapshot,
    Spent,
)
from pydantic_ai_harness.step_persistence import (
    ContinuableSnapshot,
    RunRecord,
    StepEvent,
    ToolEffectRecord,
)

from jvagent.harness.accounting import NativeSpendRecorder
from jvagent.harness.spend_store import ConversationSpendStore
from jvagent.harness.step_store import InteractionStepStore
from jvagent.memory.conversation import Conversation
from jvagent.memory.interaction import Interaction


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("embedded", [False, True])
async def test_http_cancellation_terminal_event_survives_postgres_flush(
    postgres_scope: "PostgresScope",
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
    reported: bool,
    embedded: bool,
) -> None:
    from tests.harness.native.test_cancellation import (
        test_http_disconnect_preserves_sdk_terminal_cleanup,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_http_disconnect_preserves_sdk_terminal_cleanup(
        monkeypatch,
        tmp_path,
        "responses",
        True,
        reported=reported,
        embedded=embedded,
    )
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 1
    assert rows[0]["context"]["native_steps"]["events"][-1]["kind"] == "run_failed"


@dataclass
class PostgresScope:
    database: PostgresDB
    admin: Any = field(repr=False)
    schema: str
    dsn: str = field(repr=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_offloaded_media_survives_fresh_postgres_context(
    postgres_scope: PostgresScope, tmp_path: Path, monkeypatch: Any, deferred: bool
) -> None:
    from jvagent.memory.native_media import NativeMedia
    from tests.harness.native.test_media_store import test_sdk_large_media_end_to_end

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_sdk_large_media_end_to_end(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 1
    blobs = await postgres_scope.database.find("node", {"entity": "NativeMedia"})
    assert len(blobs) == 2
    fresh_database = PostgresDB(
        dsn=postgres_scope.dsn,
        schema_name=postgres_scope.schema,
        min_size=1,
        max_size=2,
    )
    try:
        set_default_context(GraphContext(database=fresh_database))
        loaded = await Interaction.get(rows[0]["id"])
        snapshot = await InteractionStepStore(loaded).latest_snapshot(
            run_id=loaded.native_run["run_id"]
        )
        content = snapshot.messages[0].parts[0].content
        assert content[0].data == b"\x89PNG\r\n" + b"a" * 70000
        assert content[1].content.startswith("JUNIPER-28")
        assert len(await NativeMedia.find({})) == 2
    finally:
        set_default_context(GraphContext(database=postgres_scope.database))
        await fresh_database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_multimodal_bytes_survive_fresh_postgres_context(
    postgres_scope: PostgresScope, tmp_path: Path, monkeypatch: Any, deferred: bool
) -> None:
    from pydantic_ai.messages import BinaryContent, UserPromptPart
    from pydantic_ai_harness.step_persistence import continue_run

    from tests.harness.native.test_inputs import (
        test_sdk_multimodal_checkpoint_and_followup,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_sdk_multimodal_checkpoint_and_followup(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 1
    fresh_database = PostgresDB(
        dsn=postgres_scope.dsn,
        schema_name=postgres_scope.schema,
        min_size=1,
        max_size=2,
    )
    try:
        set_default_context(GraphContext(database=fresh_database))
        loaded = await Interaction.get(rows[0]["id"])
        messages = await continue_run(
            InteractionStepStore(loaded), run_id=loaded.native_run["run_id"]
        )
        binary = [
            item
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart) and isinstance(part.content, list)
            for item in part.content
            if isinstance(item, BinaryContent)
        ]
        assert len(binary) == 1 and binary[0].data == b"\x89PNG\r\n\xff"
    finally:
        set_default_context(GraphContext(database=postgres_scope.database))
        await fresh_database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_interview_cleanup_retains_durable_host_replay_protection(
    postgres_scope: PostgresScope,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from jvagent.core.host_context import HOST_CONTEXT_REPLAY_KEY
    from tests.action.interact.test_native_host_context import (
        test_interview_cleanup_does_not_reopen_consumed_host_nonce,
    )

    await test_interview_cleanup_does_not_reopen_consumed_host_nonce(
        monkeypatch, deferred
    )
    rows = await postgres_scope.database.find("node", {"entity": "Conversation"})
    assert len(rows) == 1
    assert len(rows[0]["context"]["context"][HOST_CONTEXT_REPLAY_KEY]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_interview_workflow_has_durable_domain_and_effect_state(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_interview import (
        test_native_interview_validation_review_and_later_confirmation,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_native_interview_validation_review_and_later_confirmation(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Conversation"})
    assert len(rows) == 1
    state = rows[0]["context"]
    assert "interview" not in state.get("context", {})
    assert state["tasks"][0]["status"] == "completed"
    assert "state" not in state["tasks"][0]["data"]
    interactions = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(interactions) == 2
    effects = [
        e for row in interactions for e in row["context"]["native_steps"]["effects"]
    ]
    assert len(effects) == 6
    assert all(e["status"] == "completed" for e in effects)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_branch_pivot_and_review_bindings_persist(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_interview_branches import (
        test_native_branch_pivot_preserves_shared_fields_and_rebinds_review,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_native_branch_pivot_preserves_shared_fields_and_rebinds_review(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Conversation"})
    assert len(rows) == 1
    assert rows[0]["context"]["tasks"][0]["status"] == "completed"
    assert "interview" not in rows[0]["context"].get("context", {})
    interactions = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(interactions) == 3
    effects = [
        effect
        for row in interactions
        for effect in row["context"]["native_steps"]["effects"]
    ]
    assert len(effects) == 7
    assert all(effect["status"] == "completed" for effect in effects)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_request_timing_has_fresh_persisted_readback(
    postgres_scope: PostgresScope,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_accounting import (
        test_native_request_events_restore_attempts_and_duration_once,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_native_request_events_restore_attempts_and_duration_once()
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 1
    usage = rows[0]["context"]["usage"]
    assert usage["model_attempt_count"] == 2
    assert usage["failed_model_attempt_count"] == 1
    assert usage["model_attempt_duration_seconds"] == 6
    assert usage["unknown_cost_call_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_usage_reserve_and_budget_have_fresh_pg_readback(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_reconciliation import (
        test_reserve_unblocks_input_without_erasing_unknowns,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_reserve_unblocks_input_without_erasing_unknowns(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 1
    state = rows[0]["context"]
    assert state["native_run"]["usage_reserve"]["status"] == "applied"
    assert state["usage"]["unknown_cost_call_count"] == 1
    assert state["usage"]["estimated_cost_usd"] == 0.5
    conversations = await postgres_scope.database.find(
        "node", {"entity": "Conversation"}
    )
    funded = [r for r in conversations if r["context"].get("user_id") == "caller"]
    assert len(funded) == 1
    assert all(
        float(v["spent"]["usd"]) == 0.5
        for v in funded[0]["context"]["native_spend"].values()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_notice_history_keeps_durable_root_and_scope(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_blocked_history import (
        test_reconciled_root_retains_ordered_blocked_inputs,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_reconciled_root_retains_ordered_blocked_inputs(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(rows) == 3
    root = next(
        r["context"] for r in rows if r["context"]["native_run"]["status"] == "failed"
    )
    assert root["native_run"]["usage_reserve"]["status"] == "applied"
    notices = [
        r["context"] for r in rows if r["context"]["native_run"]["status"] == "blocked"
    ]
    assert len(notices) == 2
    assert all(n["closed"] and n["emitted"] and not n["native_steps"] for n in notices)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_repeated_item_records_and_task_persist(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
) -> None:
    from tests.harness.native.test_interview_repeats import (
        test_native_repeated_item_reorder_validation_and_confirmation,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    await test_native_repeated_item_reorder_validation_and_confirmation(tmp_path)
    rows = await postgres_scope.database.find("node", {"entity": "Conversation"})
    assert len(rows) == 1
    assert rows[0]["context"]["tasks"][0]["status"] == "completed"
    assert "interview" not in rows[0]["context"].get("context", {})
    interactions = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(interactions) == 3
    effects = [
        effect
        for row in interactions
        for effect in row["context"]["native_steps"]["effects"]
    ]
    assert effects and all(effect["status"] == "completed" for effect in effects)


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_mode", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("failure", [False, True, "cancel"])
@pytest.mark.parametrize("fenced", [False, True])
async def test_native_proactive_outcome_persists_without_retry(
    postgres_scope: PostgresScope,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
    failure: bool | str,
    catalog_mode: bool,
    fenced: bool,
) -> None:
    from tests.harness.native.test_proactive import (
        test_native_task_sdk_output_and_failure_do_not_replay,
    )

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", str(fenced).lower())
    await test_native_task_sdk_output_and_failure_do_not_replay(
        tmp_path, monkeypatch, failure, deferred, catalog_mode
    )
    rows = await postgres_scope.database.find("node", {"entity": "Conversation"})
    assert rows[0]["context"]["tasks"][0]["status"] == (
        "failed" if failure else "completed"
    )
    interactions = await postgres_scope.database.find("node", {"entity": "Interaction"})
    assert len(interactions) == 1
    assert interactions[0]["context"]["utterance"] == ""
    assert interactions[0]["context"]["native_steps"]["events"]
    metadata = interactions[0]["context"]["native_steps"]["runs"][0]["metadata"]
    assert metadata.get("jv_worker_generation") == ("1" if fenced else None)
    if fenced:
        claim = await postgres_scope.database.get("native_turn_fences", rows[0]["id"])
        assert claim["owner"] is None


@pytest.fixture
async def postgres_scope(
    request: pytest.FixtureRequest,
) -> AsyncIterator[PostgresScope]:
    dsn = os.environ.get("JVAGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip(
            "Set JVAGENT_TEST_POSTGRES_DSN for disposable PostgreSQL qualification"
        )
    asyncpg = pytest.importorskip("asyncpg")
    admin = await asyncpg.connect(dsn, timeout=5)
    schema = "native_qualification_" + uuid.uuid4().hex
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    database = PostgresDB(
        dsn=dsn,
        schema_name=schema,
        min_size=1,
        max_size=2,
        command_timeout=getattr(request, "param", 10.0),
    )
    previous = get_default_context()
    set_default_context(GraphContext(database=database))
    try:
        yield PostgresScope(database=database, admin=admin, schema=schema, dsn=dsn)
    finally:
        set_default_context(previous)
        await database.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


@pytest.mark.asyncio
async def test_native_records_and_spend_survive_postgres_context_reload(
    postgres_scope: PostgresScope,
) -> None:
    assert postgres_scope.database.command_timeout == 10
    conversation = await Conversation.create(user_id="caller", session_id="session")
    interaction = await conversation.add_interaction(utterance="Hello")
    agent = Agent(
        TestModel(call_tools=[]),
        capabilities=[
            StepPersistence(
                store=InteractionStepStore(interaction), capture_frontier=True
            )
        ],
    )
    result = await agent.run("Hello", run_id="postgres-run", conversation_id="session")
    store = ConversationSpendStore(conversation)
    entry = SpendEntry(
        key="session",
        usd=Decimal("0.01"),
        tokens=10,
        requests=1,
        token="synthetic-fixture",
    )
    await store.add_many([entry, entry])
    await postgres_scope.database.close()
    fresh_database = PostgresDB(
        dsn=postgres_scope.dsn, schema_name=postgres_scope.schema, command_timeout=10
    )
    try:
        set_default_context(GraphContext(database=fresh_database))
        restored = await Interaction.get(interaction.id)
        snapshot = await InteractionStepStore(restored).latest_snapshot(
            run_id="postgres-run"
        )
        assert snapshot.messages == result.all_messages()
        assert (
            await InteractionStepStore(restored).list_events(run_id="postgres-run")
        )[-1].kind == "run_completed"
        restored_conversation = await Conversation.get(conversation.id)
        counters = await ConversationSpendStore(restored_conversation).get_many(
            ["session"]
        )
        assert counters["session"].usd == Decimal("0.01")
        assert counters["session"].requests == 1
    finally:
        await fresh_database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres_scope", [0.2], indirect=True)
@pytest.mark.parametrize(
    "kind", ["registration", "checkpoint", "snapshot", "effect", "spend_receipt"]
)
async def test_postgres_timeout_does_not_turn_retry_into_false_ack(
    postgres_scope: PostgresScope, kind: str
) -> None:
    assert postgres_scope.database.command_timeout == 0.2
    interaction = await Interaction.create(utterance="locked write")
    if kind in {"registration", "checkpoint", "snapshot", "effect"}:
        store = InteractionStepStore(interaction)
        event = StepEvent(
            run_id="run",
            kind="model_request_started",
            step_index=1,
            idempotency_key="start",
        )

        if kind == "registration":
            record = RunRecord(run_id="run", conversation_id="session")
            operation, key = store.register_run, "runs"
        elif kind == "snapshot":
            record = ContinuableSnapshot(
                run_id="run", step_index=1, messages=[], idempotency_key="snapshot"
            )
            operation, key = store.save_snapshot, "snapshots"
        elif kind == "effect":
            record = ToolEffectRecord(
                run_id="run", tool_call_id="call", tool_name="read", status="started"
            )
            operation, key = store.record_tool_effect, "effects"
        else:
            record, operation, key = event, store.append_event, "events"

        async def write() -> None:
            await operation(record)

        def values(raw: dict[str, Any]) -> list[Any]:
            return raw["context"].get("native_steps", {}).get(key, [])

    else:
        recorder = NativeSpendRecorder(interaction)
        event = SpendSnapshot(
            model="gpt-4.1",
            usage=RequestUsage(input_tokens=10, output_tokens=5),
            usd=Decimal("0.001"),
            priced=True,
            budgets=(
                BudgetStatus(
                    budget=Budget(window="run"),
                    key="run",
                    spent=Spent(requests=1),
                    remaining_usd=None,
                    remaining_tokens=None,
                    warning=False,
                    exhausted=False,
                ),
            ),
        )

        async def write() -> None:
            with recorder.bind(SimpleNamespace(run_id="run", run_step=1)):
                await recorder.record(event)

        def values(raw: dict[str, Any]) -> list[Any]:
            return raw["context"].get("observability_metrics", [])

    await postgres_scope.admin.execute("BEGIN")
    try:
        await postgres_scope.admin.execute(
            f'LOCK TABLE "{postgres_scope.schema}".node IN ACCESS EXCLUSIVE MODE'
        )
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await write()
        # A cached mutation is not a durable acknowledgement. Retrying while
        # the lock is still held must attempt storage and fail again.
        with pytest.raises(asyncio.TimeoutError):
            await write()
        assert time.monotonic() - started < 2
        raw = await postgres_scope.admin.fetchval(
            f'SELECT data FROM "{postgres_scope.schema}".node WHERE id = $1',
            interaction.id,
        )
        assert not values(json.loads(raw) if isinstance(raw, str) else raw)
    finally:
        await postgres_scope.admin.execute("ROLLBACK")
    # A client timeout does not prove a write cannot finish after unlock.
    # Require the explicit retry to acknowledge one durable record instead.
    await write()
    assert len(values(await postgres_scope.database.get("node", interaction.id))) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_graph_fence_excludes_a_late_sdk_writer(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    from jvspatial import flush_deferred_entities

    from jvagent.memory.native_fence import NativeFenceUnavailable, native_turn_fence

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    conversation = await Conversation.create(user_id="caller", session_id="session")
    old_action_writes = asyncio.Event()

    async def detached_save(interaction: Interaction) -> None:
        with pytest.raises(NativeFenceUnavailable, match="requires its turn scope"):
            await interaction.save()
            await flush_deferred_entities(interaction, strict=True)

    async def delayed_save(
        interaction: Interaction, step: InteractionStepStore
    ) -> None:
        await old_action_writes.wait()
        with pytest.raises(NativeFenceUnavailable, match="lost graph ownership"):
            await step.append_event(
                StepEvent(run_id="first", step_index=1, kind="model_request_started")
            )
        interaction.native_run = {"run_id": "first", "status": "delivered"}
        with pytest.raises(NativeFenceUnavailable, match="lost graph ownership"):
            await interaction.save()
            await flush_deferred_entities(interaction, strict=True)

    async with native_turn_fence(conversation.id) as first:
        assert first is not None
        interaction = await conversation.add_interaction(utterance="First")
        step = InteractionStepStore(interaction, agent_id="agent")
        await step.register_run(
            RunRecord(
                run_id="first",
                conversation_id="session",
                metadata=step.registration_metadata(),
            )
        )
        late = asyncio.create_task(delayed_save(interaction, step))
    async with native_turn_fence(conversation.id) as second:
        assert second is not None and second.generation > first.generation
        old_action_writes.set()
        await late
        await asyncio.create_task(detached_save(interaction), context=Context())

        current = await conversation.add_interaction(utterance="Second")
        current_steps = InteractionStepStore(current, agent_id="agent")
        await current_steps.register_run(
            RunRecord(run_id="second", conversation_id="session")
        )
        await ConversationSpendStore(conversation).add_many(
            [SpendEntry(key="conversation:test", usd=Decimal(".01"), requests=1)]
        )
    old = await postgres_scope.database.get("node", interaction.id)
    assert old["context"]["native_steps"]["runs"][0]["metadata"][
        "jv_worker_generation"
    ] == str(first.generation)
    assert not old["context"].get("native_run")
    assert not old["context"]["native_steps"].get("events")
    stored_conversation = await postgres_scope.database.get("node", conversation.id)
    assert stored_conversation["context"]["last_interaction_id"] == current.id
    assert (
        stored_conversation["context"]["native_spend"]["conversation:test"]["spent"][
            "requests"
        ]
        == 1
    )


@pytest.mark.asyncio
async def test_native_graph_fence_refuses_live_owner_across_connections(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jvagent.memory.native_fence import NativeFenceUnavailable, native_turn_fence

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    first_context = get_default_context()
    second_backend = PostgresDB(
        dsn=postgres_scope.dsn,
        schema_name=postgres_scope.schema,
        min_size=1,
        max_size=2,
    )

    async def contender(conversation_id: str) -> None:
        set_default_context(GraphContext(database=second_backend))
        with pytest.raises(NativeFenceUnavailable, match="previous native worker"):
            async with native_turn_fence(conversation_id):
                pytest.fail("A second connection acquired a live conversation")
        async with native_turn_fence("independent-session") as permit:
            assert permit is not None

    try:
        async with native_turn_fence("same-conversation"):
            await asyncio.create_task(contender("same-conversation"), context=Context())
    finally:
        set_default_context(first_context)
        await second_backend.close()


def _hold_native_effect(
    dsn: str, schema: str, conversation_id: str, ready: Path
) -> None:
    async def hold() -> None:
        from jvagent.memory.native_fence import native_turn_fence

        database = PostgresDB(dsn=dsn, schema_name=schema, min_size=1, max_size=2)
        set_default_context(GraphContext(database=database))
        async with native_turn_fence(conversation_id):
            conversation = await Conversation.get(conversation_id)
            interaction = await conversation.add_interaction(utterance="Pending effect")
            interaction.native_run = {"run_id": "first", "status": "running"}
            await interaction.save()
            store = InteractionStepStore(interaction, agent_id="agent")
            await store.register_run(
                RunRecord(
                    run_id="first",
                    conversation_id="session",
                    metadata=store.registration_metadata(),
                )
            )
            await store.record_tool_effect(
                ToolEffectRecord(
                    run_id="first",
                    tool_call_id="call",
                    tool_name="write",
                    status="started",
                )
            )
            ready.write_text(interaction.id)
            await asyncio.Event().wait()

    asyncio.run(hold())


@pytest.mark.asyncio
async def test_native_graph_fence_reclaims_dead_worker_without_replaying_effect(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from pydantic_ai_harness.step_persistence.recovery import inspect_recovery

    from jvagent.harness.recovery import NativeHistoryError, history_for_new_turn
    from jvagent.memory.native_fence import NativeFenceUnavailable, native_turn_fence

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    conversation = await Conversation.create(user_id="caller", session_id="session")
    ready = tmp_path / "worker-ready"
    worker = multiprocessing.get_context("spawn").Process(
        target=_hold_native_effect,
        args=(postgres_scope.dsn, postgres_scope.schema, conversation.id, ready),
    )
    worker.start()
    try:
        async with asyncio.timeout(30):
            while not ready.is_file() or not ready.stat().st_size:
                assert (
                    worker.is_alive()
                ), f"Worker exited before its effect ({worker.exitcode})"
                await asyncio.sleep(0.05)
        with pytest.raises(NativeFenceUnavailable, match="previous native worker"):
            async with native_turn_fence(conversation.id):
                pytest.fail("A replacement acquired ownership while the worker lived")
    finally:
        if worker.is_alive():
            worker.kill()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode is not None
        worker.close()

    async with native_turn_fence(conversation.id) as replacement:
        assert replacement is not None and replacement.generation == 2
        interaction = await Interaction.get(ready.read_text())
        inspection = await inspect_recovery(
            store=InteractionStepStore(interaction), run_id="first"
        )
        assert len(inspection.unresolved) == 1
        assert inspection.unresolved[0].tool_call_id == "call"
        with pytest.raises(NativeHistoryError, match="reconcil"):
            await history_for_new_turn(
                interaction,
                conversation_id=conversation.id,
                user_id=conversation.user_id,
                session_id=conversation.session_id,
                conversation=conversation,
            )


async def _operator_recovery_action(conversation: Conversation) -> str:
    from jvagent.action.actions import Actions
    from jvagent.action.native_harness import NativeHarnessAction
    from jvagent.core.agent import Agent as JVAgent
    from jvagent.memory.manager import Memory
    from jvagent.memory.user import User

    agent = await JVAgent.create(
        namespace="test",
        name="recovery",
        alias="Recovery",
        description="Recovery owner",
    )
    actions = await Actions.create()
    memory = await Memory.create(agent_id=agent.id)
    user = await User.create(memory_id=memory.id, user_id=conversation.user_id)
    action = await NativeHarnessAction.create(agent_id=agent.id, model="test")
    await agent.connect(actions)
    await actions.connect(action)
    await agent.connect(memory)
    await memory.connect(user)
    await user.connect(conversation)
    return action.id


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_native_tick_fences_maintenance_before_dispatch(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    from unittest.mock import AsyncMock

    from jvspatial import flush_deferred_entities

    from jvagent.action.task_monitor import task_monitor
    from jvagent.core import app
    from jvagent.memory.native_fence import current_native_fence, native_turn_fence
    from jvagent.memory.task_proactive import ProactiveTaskSpec
    from jvagent.memory.task_store import TaskStore

    monkeypatch.setenv("JVSPATIAL_ENABLE_DEFERRED_SAVES", str(deferred).lower())
    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    now = datetime.now(timezone.utc)
    conversation = await Conversation.create(user_id="caller", session_id="maintenance")
    store = TaskStore(conversation)
    due = await store.enqueue_proactive(ProactiveTaskSpec(directive="Due reminder"))
    expired = await store.enqueue_proactive(
        ProactiveTaskSpec(
            directive="Expired reminder",
            not_after=(now - timedelta(days=1)).isoformat(),
        )
    )
    old = await store.enqueue_proactive(ProactiveTaskSpec(directive="Old reminder"))
    await old.cancel()
    for task in conversation.tasks:
        if task["id"] == old.id:
            task["updated_at"] = (now - timedelta(days=31)).isoformat()
    await conversation.save()
    await flush_deferred_entities(conversation, strict=True)
    await _operator_recovery_action(conversation)
    agent = await conversation.get_agent()
    assert agent is not None

    monkeypatch.setattr(app.App, "get", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(app, "app_now_aware_utc", AsyncMock(return_value=now))
    monkeypatch.setattr(task_monitor, "_TICK_ACTIONS_INITIALIZED", True)
    dispatch_generations = []

    async def dispatch(
        self: task_monitor.TaskMonitor,
        owner: Any,
        candidate: Conversation,
        handle: Any,
        *,
        store: TaskStore,
        native: bool,
    ) -> bool:
        fence = current_native_fence()
        assert native and fence is not None
        assert owner.id == agent.id and fence.conversation_id == candidate.id
        assert handle.id == due.id
        assert store.get(expired.id).status == "cancelled"
        assert store.get(old.id) is None
        dispatch_generations.append(fence.generation)
        return True

    monkeypatch.setattr(task_monitor.TaskMonitor, "_dispatch_one", dispatch)
    monitor = task_monitor.TaskMonitor(agent_id=agent.id)
    before = await postgres_scope.database.get("node", conversation.id)
    assert (await monitor.tick(dry_run=True))["dispatched"] == 1
    assert await postgres_scope.database.get("node", conversation.id) == before
    assert (
        await postgres_scope.database.get("native_turn_fences", conversation.id) is None
    )

    async with native_turn_fence(conversation.id) as held:
        assert held is not None
        blocked = await asyncio.create_task(monitor.tick(), context=Context())
        assert blocked["dispatched"] == 0
        assert await postgres_scope.database.get("node", conversation.id) == before
        assert not dispatch_generations

    assert (await monitor.tick())["dispatched"] == 1
    claim = await postgres_scope.database.get("native_turn_fences", conversation.id)
    assert claim["owner"] is None
    assert dispatch_generations == [claim["generation"]] == [held.generation + 1]
    after = await postgres_scope.database.get("node", conversation.id)
    assert {task["id"]: task["status"] for task in after["context"]["tasks"]} == {
        due.id: "pending",
        expired.id: "cancelled",
    }


@pytest.mark.asyncio
async def test_operator_history_apply_and_rollback_share_the_graph_fence(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import Request
    from jvspatial.api.exceptions import ResourceConflictError, ResourceNotFoundError

    from jvagent.action.native_harness import NativeHarnessAction, endpoints
    from jvagent.memory.native_fence import native_turn_fence
    from tests.harness.native.test_history_import import legacy

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    conversation, interaction = await legacy()
    action_id = await _operator_recovery_action(conversation)
    original_turn = await postgres_scope.database.get("node", interaction.id)
    request = Request({"type": "http"})
    request.state.user = {"id": "operator"}
    inspected = await endpoints.inspect_historical_import(action_id, interaction.id)
    assert (
        await postgres_scope.database.get("native_turn_fences", conversation.id) is None
    )
    payload = {
        "digest": inspected["digest"],
        "usd": "0.25",
        "tokens": 30,
        "requests": 1,
        "evidence": "Retained transcript",
        "reason": "Historical import rehearsal",
    }

    owner = await NativeHarnessAction.get(action_id)
    detached = await NativeHarnessAction.create(agent_id=owner.agent_id, model="test")
    with pytest.raises(ResourceNotFoundError):
        await endpoints.apply_historical_import(
            request, detached.id, interaction.id, payload
        )

    original_conversation = await postgres_scope.database.get("node", conversation.id)
    async with native_turn_fence(conversation.id):
        # Enter without inherited ownership, as a separate request would.
        contender = asyncio.create_task(
            endpoints.apply_historical_import(
                request, action_id, interaction.id, payload
            ),
            context=Context(),
        )
        with pytest.raises(ResourceConflictError, match="ownership is unavailable"):
            await contender
        assert (
            await postgres_scope.database.get("node", conversation.id)
            == original_conversation
        )

    applied = await endpoints.apply_historical_import(
        request, action_id, interaction.id, payload
    )
    assert applied["status"] == "applied" and applied["actor"] == "operator"
    assert applied == await endpoints.apply_historical_import(
        request, action_id, interaction.id, payload
    )
    receipt = await endpoints.rollback_historical_import(
        request, action_id, interaction.id, {"digest": inspected["digest"]}
    )
    assert (
        receipt["status"] == "rolled_back" and receipt["rollback_actor"] == "operator"
    )
    assert await postgres_scope.database.get("node", interaction.id) == original_turn
    durable = await postgres_scope.database.get("node", conversation.id)
    assert durable["context"]["native_spend"] == {}
    assert durable["context"]["native_history_import"]["status"] == "rolled_back"
    fence = await postgres_scope.database.get("native_turn_fences", conversation.id)
    assert fence["generation"] == 4 and fence["owner"] is None


@pytest.mark.asyncio
async def test_operator_reserve_is_durable_and_idempotent_under_graph_fence(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fastapi import Request

    from jvagent.action.native_harness import endpoints
    from jvagent.harness.reconciliation import recovery_digest
    from tests.harness.native.test_reconciliation import pending

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    interaction, conversation = await pending(tmp_path)
    action_id = await _operator_recovery_action(conversation)
    request = Request({"type": "http"})
    request.state.user = {"id": "operator"}
    payload = {
        "digest": recovery_digest(interaction),
        "usd": "0.5",
        "evidence": "Retained failed request",
        "reason": "Provider usage remains unknown",
    }
    result = await endpoints.apply_usage_reserve(
        request, action_id, interaction.id, payload
    )
    assert result["receipt"]["status"] == "applied"
    assert result["receipt"]["actor"] == "operator"
    assert result["usage"]["unknown_cost_call_count"] == 1
    repeat = await endpoints.apply_usage_reserve(
        request, action_id, interaction.id, payload
    )
    assert repeat["receipt"] == result["receipt"]
    assert repeat["usage"]["unknown_cost_call_count"] == 1
    stored_turn = await postgres_scope.database.get("node", interaction.id)
    assert stored_turn["context"]["native_steps"] == interaction.native_steps
    stored_conversation = await postgres_scope.database.get("node", conversation.id)
    counters = stored_conversation["context"]["native_spend"]
    assert len(counters) == 2
    assert all(Decimal(v["spent"]["usd"]) == Decimal(".5") for v in counters.values())
    assert all(len(v["tokens"]) == 1 for v in counters.values())
    fence = await postgres_scope.database.get("native_turn_fences", conversation.id)
    assert fence["generation"] == 2 and fence["owner"] is None


@pytest.mark.asyncio
async def test_operator_effect_approval_fences_receipt_without_replay(
    postgres_scope: PostgresScope, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fastapi import Request

    from jvagent.action.native_harness import NativeHarnessAction, endpoints
    from tests.harness.native.test_effect_recovery import interrupted

    monkeypatch.setenv("JVAGENT_NATIVE_PG_FENCING", "true")
    fixture = await interrupted(tmp_path, monkeypatch)
    action = await NativeHarnessAction.create(agent_id=fixture.host.id, model="test")
    fixture.host.get_actions.return_value = [action, fixture.action]
    request = Request({"type": "http"})
    request.state.user = {"id": "operator"}
    facts = await endpoints.inspect_native_effect(action.id, fixture.interaction.id)
    payload = {
        "digest": facts["digest"],
        "evidence": "Verified caller file",
        "reason": "Approve continuation without replay",
    }
    response = await endpoints.apply_effect_approval(
        request, action.id, fixture.interaction.id, payload
    )
    assert response["receipt"]["status"] == "approved"
    assert response["receipt"]["actor"] == "operator"
    assert response == await endpoints.apply_effect_approval(
        request, action.id, fixture.interaction.id, payload
    )
    persisted = await postgres_scope.database.get("node", fixture.interaction.id)
    assert persisted["context"]["native_steps"] == fixture.interaction.native_steps
    assert fixture.bodies == [1] and fixture.path.read_text() == "VERIFIED"
    fence = await postgres_scope.database.get(
        "native_turn_fences", fixture.conversation.id
    )
    assert fence["generation"] == 2 and fence["owner"] is None
