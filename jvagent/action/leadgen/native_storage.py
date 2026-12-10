"""Native binding for LeadGen's reviewed caller-scoped text destination."""

import hashlib
import os
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jvagent.core.sandbox import local_user_storage, resolve_user_sandbox_relpath

from . import engine, sync
from .spec import LeadGenSpec, load_leadgen_spec_from_skill

if TYPE_CHECKING:
    from .leadgen_action import LeadGenAction

_TEMPLATE = "Lead profile: {profile_json}"
_DESTINATION: dict[str, Any] = {
    "server": "leadfile",
    "mode": "mcp",
    "tool": "write_file",
    "arguments": {"path": "lead.json", "content": _TEMPLATE},
}
_PATH = "lead.json"
_MAX_BYTES = 32_768
_REVIEWED_HOOKS = {
    "product_inquiry_leads": "sha256:7faa8bd190b7a5ea1218828c2d27cf28a78da2032a4d4b7e909a55ad19d0a39b",
    "example_leadgen": "sha256:a76ecb4a58e86a13b96ce87133301715e8d698dc175f05b7c0bd68970c038202",
}


def native_skill_bases() -> dict[str, Path]:
    return {"jvagent/leadgen": Path(__file__).parent / "native_skill"}


def qualify_spec(action: "LeadGenAction", directory: Path) -> LeadGenSpec:
    spec = load_leadgen_spec_from_skill(directory)
    if (
        spec is None
        or spec.name not in _REVIEWED_HOOKS
        or spec.channel_defaults is not None
        or spec.skill_tools
        or spec.handlers.post_capture != "enrich_from_channel"
        or spec.handlers.qualify
        or spec.handlers.on_sync
        or not {"name", "phone", "email"}.issubset(spec.field_keys())
        or len(spec.fields) != len(set(spec.field_keys()))
        or any(
            not f.key
            or f.key.startswith("_")
            or f.validator not in ("", "person_name", "email", "phone")
            or f.validator_args
            for f in spec.fields
        )
    ):
        raise ValueError("LeadGen requires a reviewed capture declaration")
    hook = directory / "scripts" / "custom_tools.py"
    if not hook.is_file() or hook.resolve() != hook.absolute():
        raise ValueError("LeadGen enrichment source requires review")
    with hook.open("rb") as stream:
        source = stream.read(8193)
    if "sha256:" + hashlib.sha256(source).hexdigest() != _REVIEWED_HOOKS[spec.name]:
        raise ValueError("LeadGen enrichment source requires review")
    effective = engine.merge_spec_with_action_defaults(action, deepcopy(spec))
    policy = effective.sync
    if (
        policy.mode != "on_capture"
        or not policy.storage_only
        or policy.min_fields != ["name"]
        or set(policy.require_any) != {"email", "phone"}
        or policy.destinations != [_DESTINATION]
    ):
        raise ValueError("LeadGen requires the reviewed scoped lead file destination")
    return effective


def validate_mcp_binding(config: dict[str, Any]) -> None:
    """Bind the old declaration to the same caller path on default local storage."""
    if (
        config.get("enabled", True) is not True
        or config.get("sandbox_mode") is not True
        or config.get("sandbox_user_scoped") is not True
        or config.get("sandbox_root")
        or not isinstance(config.get("servers"), list)
    ):
        raise ValueError("LeadGen requires the caller-scoped bundled MCP destination")
    matching = [
        s
        for s in config["servers"]
        if isinstance(s, dict) and s.get("name") == "leadfile"
    ]
    if len(matching) == 1:
        server = matching[0]
        if (
            server.get("type") == "jvspatial_fs"
            and server.get("transport") == "stdio"
            and server.get("enabled", True) is True
            and server.get("tools") == "-all"
            and not server.get("denied_tools")
            and not (
                server.keys()
                - {
                    "name",
                    "type",
                    "transport",
                    "enabled",
                    "tools",
                    "denied_tools",
                    "show_tools",
                    "mcp_connect_timeout",
                    "mcp_call_timeout",
                }
            )
        ):
            return
    raise ValueError("LeadGen requires the caller-scoped bundled MCP destination")


def file_payload(spec: LeadGenSpec, profile: dict[str, Any]) -> bytes | None:
    if not sync.sync_threshold_met(
        profile, spec.sync.min_fields, spec.sync.require_any
    ):
        return None
    content = sync.substitute(_TEMPLATE, profile, "")
    data = content.encode("utf-8")
    if len(data) > _MAX_BYTES:
        raise ValueError("Lead profile exceeds its scoped file limit")
    return data


async def storage_binding(action: "LeadGenAction") -> tuple[Any, list[Any]]:
    from jvspatial.env import env
    from jvspatial.storage.interfaces.local import LocalFileInterface

    from jvagent.action.mcp.mcp_action import MCPAction
    from jvagent.core.app import App
    from jvagent.core.sandbox import resolve_sandbox_root

    target = await action.get_action(MCPAction)
    if target is None or target.agent_id != action.agent_id:
        raise ValueError("LeadGen destination is unavailable on this agent")
    validate_mcp_binding(target.model_dump())
    app = await App.get()
    if app is None or not app.file_storage_enabled:
        raise ValueError("LeadGen requires enabled local file storage")
    fi = await app.get_file_interface()
    if (
        not isinstance(fi, LocalFileInterface)
        or fi.root_dir
        != Path(
            resolve_sandbox_root(str(env("MCP_FILESYSTEM_SANDBOX_ROOT") or ""))
        ).resolve()
    ):
        raise ValueError(
            "LeadGen requires the bundled destination's local storage root"
        )
    stat = fi.root_dir.stat()
    return fi, [str(fi.root_dir), stat.st_dev, stat.st_ino]


def require_canonical_caller(agent: str, user: str) -> None:
    if (
        not agent
        or not user
        or user
        in {"_default", os.getenv("MCP_FILESYSTEM_SANDBOX_DEFAULT_USER", "").strip()}
        or resolve_user_sandbox_relpath(agent, user) != f"{agent}/{user}"
    ):
        raise ValueError("LeadGen destination needs canonical caller scope")


def caller_storage(fi: Any, agent: str, user: str, *, create: bool = False) -> Any:
    require_canonical_caller(agent, user)
    result = local_user_storage(fi, agent, user, _PATH, create_root=create)
    if (result.root_dir / _PATH).is_symlink():
        raise ValueError("LeadGen destination cannot be a symbolic link")
    return result


async def store_file(fi: Any, agent: str, user: str, data: bytes) -> None:
    scoped = caller_storage(fi, agent, user, create=True)
    current = await scoped.get_metadata(_PATH)
    if (
        current is None
        or current.get("size") != len(data)
        or await scoped.get_file(_PATH) != data
    ):
        await scoped.save_file(_PATH, data)
    await verify_file(fi, agent, user, data)


async def verify_file(fi: Any, agent: str, user: str, data: bytes) -> None:
    scoped = caller_storage(fi, agent, user)
    before = await scoped.get_metadata(_PATH)
    if (
        before is None
        or before.get("size") != len(data)
        or await scoped.get_file(_PATH) != data
        or await scoped.get_metadata(_PATH) != before
    ):
        raise ValueError("Lead file differs from the recorded capture")
