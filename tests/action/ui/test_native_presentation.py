from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic_ai_harness")
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from jvagent.action.parameters import reply_core_parameters
from jvagent.action.response.components import (
    final_components,
    validated_component,
)
from jvagent.action.ui.ui_action import UiAction
from jvagent.harness.native import build_native_agent
from jvagent.tooling.context import bind_dispatch_context


@pytest.mark.asyncio
@pytest.mark.parametrize("public", [True, False])
async def test_prepared_ui_only_appears_for_public_browser(
    tmp_path: Path, public: bool
) -> None:
    skill = tmp_path / "display"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: display\ndescription: Display a choice.\n"
        "allowed-tools: [ui__render]\n---\nUse the Action tool.\n"
    )
    visitor = SimpleNamespace(
        channel="default",
        stream=True,
        _agent=SimpleNamespace(id="agent"),
        user_id="caller",
        session_id="session",
        interaction=SimpleNamespace(
            id="interaction", user_id="caller", session_id="session", parameters=[]
        ),
        _public_identity=object() if public else None,
    )
    tool = await UiAction().get_native_presentation_tool()

    async def allow(_: Any) -> bool:
        return True

    def model(messages: Any, _: Any) -> ModelResponse:
        if not any(
            isinstance(part, ToolReturnPart) and part.tool_name == "ui__render"
            for message in messages
            for part in message.parts
        ):
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "ui__render",
                        {
                            "component": "choices",
                            "fallback": "Oak or Maple",
                            "props": {
                                "options": [{"label": "Oak"}, {"label": "Maple"}]
                            },
                        },
                        tool_call_id="cards",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("Choose an option.")])

    sdk = build_native_agent(
        FunctionModel(model),
        skill_directory=skill,
        tools=[tool],
        access_check=allow,
        tool_access_check=allow,
        instructions="Choose a display.",
    )
    with bind_dispatch_context(visitor):
        result = await sdk.run("Show my choices")
    proposals = final_components(
        result.new_messages(), interaction=visitor.interaction, limit=1
    )
    assert bool(proposals) is public
    assert result.output == "Choose an option."
    if proposals:
        assert proposals[0]["props"] == {
            "options": [{"label": "Oak"}, {"label": "Maple"}]
        }


def test_component_cannot_forward_text_removed_by_declared_rules() -> None:
    component = {
        "v": 1,
        "component": "card",
        "id": "ui_" + "1" * 24,
        "fallback": "About this service.",
        "props": {"title": "I am an AI language model."},
    }
    assert validated_component(component, []) == component
    assert validated_component(component, reply_core_parameters()) is None
