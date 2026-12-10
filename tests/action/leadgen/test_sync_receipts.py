"""Persist one receipt per caller and destination through the Action tool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from jvagent.action.leadgen import sync
from jvagent.action.leadgen.leadgen_action import LeadGenAction
from jvagent.action.leadgen.spec import FieldDef, HandlersDef, LeadGenSpec
from jvagent.action.leadgen.store import LeadRecord
from jvagent.action.mcp.mcp_action import MCPAction
from jvagent.memory.user import User


async def _lead_setup(
    servers: dict[str, AsyncMock], *names: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[LeadGenAction, User, Any]:
    action = LeadGenAction(
        sync_destinations=[
            {"server": name, "tool": "store", "arguments": {"name": "{name}"}}
            for name in names
        ]
    )
    user = await User.create(memory_id="lead-sync-fixture", user_id="lead-test-caller")
    record = await LeadRecord.get_or_create_for_user(user)
    await record.set_yaml({"name": "Casey"})

    async def get_client(server: str, user_id: str) -> Any:
        assert user_id == user.user_id
        return SimpleNamespace(call_tool=servers[server])

    mcp = SimpleNamespace(
        get_server_names=lambda: list(servers), get_client_for_user=get_client
    )
    monkeypatch.setattr(LeadGenAction, "get_action", AsyncMock(return_value=mcp))
    visitor = SimpleNamespace(
        interaction=SimpleNamespace(get_user=AsyncMock(return_value=user))
    )
    return action, user, visitor


async def _sync(action: LeadGenAction, visitor: Any) -> dict[str, Any]:
    tool = next(
        tool for tool in await action.get_tools() if tool.name == "leadgen__sync"
    )
    return json.loads((await tool.call(visitor=visitor)).content)


@pytest.mark.asyncio
async def test_retry_only_sends_to_unattempted_destination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ack = {"isError": False, "content": []}
    first = AsyncMock(return_value=ack)
    second = AsyncMock(return_value=ack)
    servers = {"first": first}
    action, user, visitor = await _lead_setup(
        servers, "first", "second", monkeypatch=monkeypatch
    )
    incomplete = await _sync(action, visitor)
    assert incomplete == {
        "status": "partial",
        "results": {"first": "ok", "second": "skipped: connector not configured"},
    }
    fresh = await LeadRecord.get_for_user(user)
    assert fresh is not None and sync.DIGEST_KEY not in fresh.get_yaml()
    assert [receipt["status"] for receipt in fresh.get_sync_receipts().values()] == [
        "acknowledged"
    ]

    servers["second"] = second
    completed = await _sync(action, visitor)
    assert completed == {
        "status": "sync-complete",
        "results": {"first": sync.ACKNOWLEDGED, "second": "ok"},
    }
    assert (await _sync(action, visitor))["status"] == "no-op"
    for server in servers.values():
        server.assert_awaited_once_with("store", {"name": "Casey"})


@pytest.mark.asyncio
async def test_partial_auto_capture_does_not_claim_handoff_or_call_on_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = AsyncMock(return_value={"isError": False, "content": []})
    action, _, visitor = await _lead_setup(
        {"first": connector}, "first", "unavailable", monkeypatch=monkeypatch
    )
    action.sync_mode = "on_capture"
    spec = LeadGenSpec(
        name="fixture",
        fields=[FieldDef(key="name", required=True)],
        handlers=HandlersDef(on_sync="notify_team"),
    )
    action._registry._specs[spec.name] = spec
    hook = AsyncMock()
    monkeypatch.setattr("jvagent.action.leadgen.engine.call_hook", hook)
    capture = next(t for t in await action.get_tools() if t.name == "leadgen__capture")
    result = json.loads(
        (
            await capture.call(
                skill=spec.name, fields={"name": "Jordan"}, visitor=visitor
            )
        ).content
    )
    assert result["sync_result"]["status"] == "partial"
    assert "hand-off is unconfirmed" in result["response_directive"]
    assert "directive" not in result
    hook.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["timeout", "malformed", "cancelled"])
async def test_pending_destination_is_durable_and_never_resent(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    uncertain = AsyncMock()
    available = AsyncMock(return_value={"isError": False, "content": []})
    action, user, visitor = await _lead_setup(
        {"uncertain": uncertain, "available": available},
        "uncertain",
        "available",
        monkeypatch=monkeypatch,
    )

    async def dispatch(*_: Any) -> None:
        fresh = await LeadRecord.get_for_user(user)
        assert fresh is not None
        receipts = fresh.get_sync_receipts()
        assert list(receipts.values())[0]["status"] == "pending"
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        if outcome == "timeout":
            raise TimeoutError("the connector may have accepted the write")
        # A malformed reply must never be counted as acknowledgement.

    uncertain.side_effect = dispatch
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await _sync(action, visitor)
    else:
        assert (await _sync(action, visitor))["status"] == "needs-reconciliation"

    fresh = await LeadRecord.get_for_user(user)
    assert fresh is not None
    await fresh.set_yaml({"name": "Jordan", "_leadgen_destination_receipts": {}})
    assert fresh.get_yaml() == {"name": "Jordan"}
    result = await _sync(action, visitor)
    assert result["status"] == "needs-reconciliation"
    assert result["results"]["uncertain"] == sync.RECONCILE
    assert result["results"]["available"] == "ok"
    uncertain.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_syncs_share_one_connector_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch(*_: Any) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"isError": False, "content": []}

    connector = AsyncMock(side_effect=dispatch)
    action, _, visitor = await _lead_setup(
        {"shared": connector}, "shared", monkeypatch=monkeypatch
    )
    first = asyncio.create_task(_sync(action, visitor))
    await asyncio.wait_for(started.wait(), timeout=3)
    second = asyncio.create_task(_sync(action, visitor))
    await asyncio.sleep(0)
    release.set()
    assert [result["status"] for result in await asyncio.gather(first, second)] == [
        "sync-complete",
        "no-op",
    ]
    connector.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_sync_preserves_legacy_digest_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = AsyncMock()
    action, user, visitor = await _lead_setup(
        {"first": connector}, "first", "second", monkeypatch=monkeypatch
    )
    record = await LeadRecord.get_for_user(user)
    assert record is not None
    digest = sync.compute_digest(record.get_yaml())
    await record.update_state({sync.LEGACY_DIGEST_KEY: digest})
    assert await _sync(action, visitor) == {
        "status": "no-op",
        "results": {"_digest": "unchanged"},
    }
    connector.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_bundled_filesystem_destinations_resume_with_new_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def server(name: str) -> dict[str, Any]:
        return {"name": name, "type": "jvspatial_fs", "transport": "stdio"}

    action = LeadGenAction(
        sync_mode="manual",
        sync_destinations=[
            {
                "server": name,
                "tool": "write_file",
                "arguments": {"path": f"{name}.txt", "content": "Lead: {name}"},
            }
            for name in ("primary", "backup")
        ],
    )
    user = await User.create(memory_id="lead-files", user_id="caller")
    record = await LeadRecord.get_or_create_for_user(user)
    await record.set_yaml({"name": "Casey"})
    visitor = SimpleNamespace(
        interaction=SimpleNamespace(get_user=AsyncMock(return_value=user))
    )
    monkeypatch.delenv("JVSPATIAL_FILES_ROOT_PATH", raising=False)
    monkeypatch.setenv("JVSPATIAL_FILE_STORAGE_PROVIDER", "local")
    monkeypatch.setattr(MCPAction, "get_agent", AsyncMock(return_value=None))

    first = MCPAction(
        agent_id="test", sandbox_root=str(tmp_path), servers=[server("primary")]
    )
    monkeypatch.setattr(LeadGenAction, "get_action", AsyncMock(return_value=first))
    await first.ensure_servers()
    first_client = await first.get_client_for_user("primary", user.user_id)
    try:
        assert (await _sync(action, visitor))["status"] == "partial"
    finally:
        await first_client.disconnect()

    directory = tmp_path / "test" / user.user_id
    primary = directory / "primary.txt"
    assert primary.read_bytes() == b"Lead: Casey"
    primary_mtime = primary.stat().st_mtime_ns
    assert not (directory / "backup.txt").exists()

    second = MCPAction(
        agent_id="test",
        sandbox_root=str(tmp_path),
        servers=[server("primary"), server("backup")],
    )
    monkeypatch.setattr(LeadGenAction, "get_action", AsyncMock(return_value=second))
    await second.ensure_servers()
    backup_client = await second.get_client_for_user("backup", user.user_id)
    try:
        assert await _sync(action, visitor) == {
            "status": "sync-complete",
            "results": {"primary": sync.ACKNOWLEDGED, "backup": "ok"},
        }
        assert (directory / "backup.txt").read_bytes() == b"Lead: Casey"
        assert primary.read_bytes() == b"Lead: Casey"
        assert primary.stat().st_mtime_ns == primary_mtime
    finally:
        await backup_client.disconnect()

    rebound = MCPAction(
        agent_id="test",
        sandbox_root=str(tmp_path / "rebound"),
        servers=[server("primary"), server("backup")],
    )
    monkeypatch.setattr(LeadGenAction, "get_action", AsyncMock(return_value=rebound))
    await rebound.ensure_servers()
    clients = [
        await rebound.get_client_for_user(name, user.user_id)
        for name in ("primary", "backup")
    ]
    try:
        assert await _sync(action, visitor) == {
            "status": "sync-complete",
            "results": {"primary": "ok", "backup": "ok"},
        }
        rebound_dir = tmp_path / "rebound" / "test" / user.user_id
        assert (rebound_dir / "primary.txt").read_bytes() == b"Lead: Casey"
        assert (rebound_dir / "backup.txt").read_bytes() == b"Lead: Casey"
    finally:
        for client in clients:
            await client.disconnect()
