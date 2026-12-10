"""The bundled filesystem service starts and reads over the pinned MCP SDK."""

import sys
from pathlib import Path

import pytest

from jvagent.action.mcp.client import MCPClientWrapper
from jvagent.action.mcp.mcp_action import normalize_call_result


@pytest.mark.asyncio
async def test_bundled_filesystem_reads_its_configured_prefix(tmp_path: Path) -> None:
    (tmp_path / "alice").mkdir()
    (tmp_path / "alice" / "note.txt").write_text("Alice-only protocol fixture")
    client = MCPClientWrapper(
        "stdio",
        command=sys.executable,
        args=["-m", "jvagent.action.mcp.jvspatial_fs_server", "--root-prefix", "alice"],
        env={
            "JVSPATIAL_FILES_ROOT_PATH": str(tmp_path),
            "JVSPATIAL_FILE_STORAGE_PROVIDER": "local",
        },
    )
    try:
        tools = await client.list_tools()
        assert "read_text_file" in {t.name for t in tools}
        result = normalize_call_result(
            await client.call_tool("read_text_file", {"path": "note.txt"}),
            "read_text_file",
        )
        assert not result.is_error
        assert result.text == "Alice-only protocol fixture"
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_reference_lead_destination_writes_each_callers_configured_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import yaml

    from jvagent.action.leadgen.leadgen_action import LeadGenAction
    from jvagent.action.leadgen.store import LeadRecord
    from jvagent.action.mcp.mcp_action import MCPAction
    from jvagent.memory.conversation import Conversation
    from jvagent.memory.user import User

    root = Path(__file__).resolve().parents[3]
    app_agent = root / "examples/jvagent_app/agents/jvagent/leadgen_agent"
    agent = yaml.safe_load((app_agent / "agent.yaml").read_text())
    declarations = {a["action"]: a["context"] for a in agent["actions"]}
    lead = LeadGenAction(**declarations["jvagent/leadgen"])
    monkeypatch.delenv("JVSPATIAL_FILES_ROOT_PATH", raising=False)
    monkeypatch.setenv("JVSPATIAL_FILE_STORAGE_PROVIDER", "local")
    mcp = MCPAction(
        agent_id="reference", sandbox_root=str(tmp_path), **declarations["jvagent/mcp"]
    )
    monkeypatch.setattr(LeadGenAction, "get_action", AsyncMock(return_value=mcp))
    monkeypatch.setattr(MCPAction, "get_agent", AsyncMock(return_value=None))

    lead._registry.discover([str(app_agent / "skills")])
    cases = {
        "12025550101": ("product_inquiry_leads", "Avery Vale"),
        "12025550102": ("example_leadgen", "Robin Vale"),
    }
    capture = next(t for t in await lead.get_tools() if t.name == "leadgen__capture")
    # Stop each subprocess before the next caller. A new gateway must see
    # both persisted writes in the host-configured store.
    for caller, (skill, name) in cases.items():
        user = await User.create(memory_id="reference", user_id=caller, name=name)
        conversation = await Conversation.create(user_id=caller, session_id=caller)
        await user.connect(conversation, direction="out")
        interaction = await conversation.add_interaction(
            utterance="Interested in a trial", channel="whatsapp", session_id=caller
        )
        await mcp.ensure_servers()
        client = await mcp.get_client_for_user("leadfile", caller)
        try:
            result = json.loads(
                await capture.execute(
                    skill=skill,
                    fields={"interested_products": "trial"},
                    visitor=SimpleNamespace(interaction=interaction),
                )
            )
            assert result["sync_result"] == {
                "status": "stored",
                "results": {"leadfile": "ok"},
            }
            assert "storage only" in result["response_directive"]
            assert "directive" not in result
            record = await LeadRecord.get_for_user(user)
            assert record and record.get_yaml()["phone"] == caller
        finally:
            await client.disconnect()
    assert sorted(
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("lead.json")
    ) == [f"reference/{caller}/lead.json" for caller in cases]
    fresh = MCPAction(
        agent_id="reference", sandbox_root=str(tmp_path), **declarations["jvagent/mcp"]
    )
    await fresh.ensure_servers()
    for caller, (_, name) in reversed(cases.items()):
        client = await fresh.get_client_for_user("leadfile", caller)
        try:
            result = normalize_call_result(
                await client.call_tool("read_text_file", {"path": "lead.json"}),
                "read_text_file",
            )
            assert not result.is_error and result.text.startswith("Lead profile: ")
            assert json.loads(result.text.removeprefix("Lead profile: ")) == {
                "name": name,
                "phone": caller,
                "interested_products": "trial",
            }
        finally:
            await client.disconnect()


@pytest.mark.parametrize("provider", ["local", "s3"])
def test_bundled_stdio_configuration_is_storage_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    from jvagent.action.mcp.fs_server_factory import build_jvfs_client

    monkeypatch.setenv("JVSPATIAL_FILE_STORAGE_PROVIDER", provider)
    monkeypatch.setenv("JVSPATIAL_S3_BUCKET_NAME", "qa-bucket")
    monkeypatch.setenv("UNRELATED_SERVICE_TOKEN", "fixture")
    _, _, client = build_jvfs_client("reference/alice", 5, 5, files_root=str(tmp_path))
    config = client._env or {}
    assert config["JVSPATIAL_FILE_STORAGE_PROVIDER"] == provider
    assert "UNRELATED_SERVICE_TOKEN" not in config
    if provider == "local":
        assert config == {
            "JVSPATIAL_FILES_ROOT_PATH": str(tmp_path),
            "JVSPATIAL_FILE_STORAGE_PROVIDER": "local",
        }
    else:
        assert config["JVSPATIAL_S3_BUCKET_NAME"] == "qa-bucket"
        assert "JVSPATIAL_FILES_ROOT_PATH" not in config


@pytest.mark.asyncio
async def test_verified_write_checks_persisted_bytes_and_rejects_stale_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    from unittest.mock import AsyncMock

    from jvagent.action.mcp import jvspatial_fs_server as server

    store = AsyncMock()
    monkeypatch.setattr(server, "_get_storage", lambda: store)
    content = " résumé\n"
    data = content.encode("utf-8")
    store.get_file.return_value = data
    assert await server._write_file("lead.json", content, verify=True) == (
        "sha256:" + hashlib.sha256(data).hexdigest()
    )
    store.save_file.assert_awaited_once_with("lead.json", data)
    store.get_file.assert_awaited_once_with("lead.json")
    store.get_file.return_value = data.strip()
    with pytest.raises(ValueError, match="differs"):
        await server._write_file("lead.json", content, verify=True)


@pytest.mark.asyncio
async def test_reference_sync_rejects_positive_ack_without_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from jvagent.action.leadgen import sync
    from jvagent.action.mcp.mcp_action import MCPAction

    mcp = MCPAction()
    client = AsyncMock()
    client.call_tool.return_value = SimpleNamespace(
        isError=False, content=[{"type": "text", "text": "Wrote lead.json"}]
    )
    monkeypatch.setattr(MCPAction, "ensure_servers", AsyncMock())
    monkeypatch.setattr(
        MCPAction, "get_client_for_user", AsyncMock(return_value=client)
    )
    monkeypatch.setattr(MCPAction, "uses_caller_scoped_jvfs", lambda self, name: True)
    entry = {
        "server": "leadfile",
        "tool": "write_file",
        "arguments": {"path": "lead.json", "content": "Lead: {name}"},
    }
    ok, message = await sync._sync_mcp(mcp, entry, {"name": "Avery"}, "fixture")
    assert not ok and message == "Stored lead file could not be verified"
    client.call_tool.assert_awaited_once_with(
        "write_file", {"path": "lead.json", "content": "Lead: Avery", "verify": True}
    )
