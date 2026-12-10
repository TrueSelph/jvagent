"""LeadGenAction — conversational lead capture with auto-sync."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any, Dict, List

from jvspatial.core.annotations import attribute
from pydantic import PrivateAttr

from jvagent.action.base import Action
from jvagent.tooling.tool import Tool

from . import engine
from .hooks import clear_module_cache, load_hook_function
from .spec import LeadGenRegistry, LeadGenSpec
from .tools import build_tools

logger = logging.getLogger(__name__)


class LeadGenAction(Action):
    """Opportunistic lead capture + MCP sync for orchestrator agents."""

    description: str = (
        "Lead generation action: capture lead fields conversationally and "
        "sync to external systems via MCP when configured."
    )
    binds_tools_to_visitor: bool = True

    native_local_capture: bool = attribute(default=False)
    native_scoped_capture_skills: list[str] = attribute(default_factory=list)

    default_fields: Dict[str, Dict[str, Any]] = attribute(
        default_factory=dict,
        description=(
            "Action-level field defaults when no skill spec is loaded. "
            "Each key is a field name; value may include required, guidance, aliases."
        ),
    )
    sync_destinations: List[Dict[str, Any]] = attribute(
        default_factory=list,
        description=(
            "Action-level MCP sync destinations (used when the skill spec "
            "declares none). Each entry: {server, mode, tool, arguments}. When "
            "set, the action-level sync_mode / sync_min_fields / sync_require_any "
            "below govern the whole sync."
        ),
    )
    sync_mode: str = attribute(
        default="on_capture",
        description=(
            "Action-level sync mode (on_capture | on_complete | manual), applied "
            "when the sync is driven by sync_destinations above."
        ),
    )
    sync_storage_only: bool = attribute(
        default=False,
        description="Acknowledge successful sync as storage without promising a hand-off.",
    )
    sync_min_fields: List[str] = attribute(
        default_factory=list,
        description=(
            "Fields that must all be present before an action-level sync fires. "
            "Empty means no min-field gate (skills declare their own)."
        ),
    )
    sync_require_any: List[str] = attribute(
        default_factory=list,
        description=(
            "At least one of these must be present before an action-level sync "
            "fires. Empty means no require-any gate."
        ),
    )
    sales_contact: str = attribute(
        default="",
        description=(
            "Optional contact named when a hand-off did not run. Empty omits "
            "the offer. A skill sync.sales_contact overrides this."
        ),
    )

    _registry: LeadGenRegistry = PrivateAttr(default_factory=LeadGenRegistry)

    async def on_register(self):
        await super().on_register()
        await self._discover_specs()

    async def on_reload(self):
        await super().on_reload()
        clear_module_cache()
        skills_dirs = await self.resolve_skill_scan_dirs()
        if skills_dirs:
            self._registry.reload(skills_dirs)

    async def on_startup(self):
        await super().on_startup()
        if not self._registry.specs:
            await self._discover_specs()

    async def _discover_specs(self) -> None:
        skills_dirs = await self.resolve_skill_scan_dirs()
        if skills_dirs:
            self._registry.discover(skills_dirs)
            logger.info(
                "LeadGenAction discovered specs: %s", list(self._registry.specs.keys())
            )

    async def get_tools(self) -> List[Any]:
        if not self._registry.specs:
            await self._discover_specs()
        return build_tools(self)

    async def get_native_skill_bases(self) -> dict[str, Any]:
        from .native_storage import native_skill_bases

        return native_skill_bases() if self.native_scoped_capture_skills else {}

    async def get_native_tools(self) -> list[Tool]:
        """Admit reads and the operator-selected capture profile."""
        tools = {tool.name: tool for tool in await self.get_tools()}
        retrieve = tools["leadgen__retrieve"]
        scoped_aliases = {
            name.replace("_", "-") for name in self.native_scoped_capture_skills
        }

        async def read_profile(*, visitor: Any, skill: str | None = None) -> str:
            return await engine.handle_retrieve(
                self,
                skill=skill.replace("-", "_") if skill in scoped_aliases else skill,
                visitor=visitor,
                read_only=True,
            )

        reads = [
            tools["leadgen__status"],
            replace(
                retrieve,
                execute=read_profile,
                parameters_schema={
                    **retrieve.parameters_schema,
                    "additionalProperties": False,
                },
                effect_class="read",
                binds_visitor=True,
                requires_tool_permission=True,
            ),
        ]

        if self.native_scoped_capture_skills:
            from .native_capture import scoped_capture_tool

            return [*reads, await scoped_capture_tool(self)]
        if not self.native_local_capture:
            return reads
        from .native_capture import local_capture_tool

        return [*reads, local_capture_tool(self)]

    async def _handle_capture(self, **kwargs: Any) -> str:
        return await engine.handle_capture(self, **kwargs)

    async def _handle_retrieve(self, **kwargs: Any) -> str:
        return await engine.handle_retrieve(self, **kwargs)

    async def _handle_status(self, **kwargs: Any) -> str:
        return await engine.handle_status(self, **kwargs)

    async def _handle_sync(self, **kwargs: Any) -> str:
        return await engine.handle_sync(self, **kwargs)

    async def _handle_custom_tool(
        self, tdef: Any, spec: LeadGenSpec, **kwargs: Any
    ) -> str:
        from .hooks import HookExecutionContext

        visitor = kwargs.pop("visitor", None)
        user, interaction = await engine.get_user_and_interaction(visitor)
        if not user:
            return json.dumps({"error": "no user found"})

        from .store import LeadRecord

        record = await LeadRecord.get_or_create_for_user(
            user, required_fields=spec.get_required_fields()
        )
        fn = load_hook_function(spec, tdef.function or tdef.name)
        if fn is None:
            return json.dumps({"error": f"hook {tdef.function} not found"})

        ctx = HookExecutionContext(
            spec=spec,
            record=record,
            profile_data=record.get_yaml() or {},
            fields=kwargs,
            visitor=visitor,
            user=user,
            args=kwargs,
        )
        import inspect

        if inspect.iscoroutinefunction(fn):
            result = await fn(ctx)
        else:
            result = fn(ctx)
        if isinstance(result, HookExecutionContext):
            return json.dumps(
                {"ok": True, "messages": result.messages, "extra": result.extra}
            )
        # A dict result is the tool's own payload (e.g. handle_sync_to_sheet
        # returns {"ok": False, "error": ...}). Surface it verbatim so a failure
        # reaches the model instead of being hidden under an outer "ok": true.
        if isinstance(result, dict):
            return json.dumps(result, default=str)
        return json.dumps({"ok": True, "result": str(result)})
