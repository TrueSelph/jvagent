"""Shared response contract for the messenger component envelope."""

import re
import uuid
from hashlib import sha256
from typing import Any

from jvagent.action.egress_gate import scrub_text
from jvagent.action.response.policy import egress_parameters
from jvagent.tooling.tool import Tool

#: Components the messenger can render. Anything else is refused at the tool
#: boundary so a typo degrades to plain text instead of a silent no-op.
UI_CATALOG = ("card", "choices")

#: Envelope version the client understands.
UI_ENVELOPE_VERSION = 1

#: Ceiling on a serialized envelope, so a runaway tool call can't blow an SSE
#: frame or the session queue.
MAX_ENVELOPE_CHARS = 32_000


def build_envelope(
    component: str,
    props: dict[str, Any] | None,
    fallback: str,
    envelope_id: str | None = None,
) -> dict[str, Any]:
    """Assemble a validated envelope, or raise ``ValueError`` with the reason."""
    comp = (component or "").strip().lower()
    if comp not in UI_CATALOG:
        raise ValueError(
            f"unknown component {component!r}; choose one of {', '.join(UI_CATALOG)}"
        )
    if not isinstance(props, dict):
        raise ValueError("props must be an object")
    # Reject an empty shell: without real props the component renders as its
    # fallback text, which is indistinguishable from just replying. Naming the
    # missing key lets the model retry correctly instead of silently degrading.
    if comp == "choices" and not props.get("options"):
        raise ValueError(
            "choices requires props.options: [{label, value, description?}]"
        )
    if comp == "card" and not any(
        props.get(k) for k in ("title", "body", "fields", "image")
    ):
        raise ValueError("card requires at least props.title, body, fields or image")
    text = (fallback or "").strip()
    if not text:
        # Without this the component is invisible on non-web channels, in the
        # transcript, and to screen readers.
        raise ValueError("fallback text is required")

    env = {
        "v": UI_ENVELOPE_VERSION,
        "component": comp,
        "id": envelope_id or f"ui_{uuid.uuid4().hex[:10]}",
        "props": props,
        "fallback": text,
    }
    if len(str(env)) > MAX_ENVELOPE_CHARS:
        raise ValueError("component payload is too large")
    return env


UI_TOOL_NAME = "ui__render"
_UI_METADATA_KEY = "jv_ui_component"


def _passes_response_rules(value: Any, rules: list[Any] | None) -> bool:
    if isinstance(value, str):
        return scrub_text(value, rules, allow_empty=True) == value
    if isinstance(value, dict):
        return all(_passes_response_rules(item, rules) for item in value.values())
    if isinstance(value, list):
        return all(_passes_response_rules(item, rules) for item in value)
    return True


class PreparedUiTool(Tool):
    """Validate presentation data without publishing from inside the SDK run."""

    def __init__(self, template: Tool, *, limit: int) -> None:
        self.limit = max(1, limit)
        super().__init__(
            name=UI_TOOL_NAME,
            description=(
                "Propose a card or choices below the final reply. Use only when "
                "a structured result helps. Include a concise plain-text summary "
                "in the reply so all clients receive the information."
            ),
            parameters_schema=template.parameters_schema,
            execute=self.prepare_component,
            binds_visitor=True,
            effect_class="read",
            requires_tool_permission=True,
        )

    async def prepare_component(
        self,
        *,
        visitor: Any,
        component: str,
        fallback: str,
        props: dict[str, Any] | None = None,
    ) -> Any:
        from jvagent.tooling.tool_result import ToolResult

        if not (
            getattr(visitor, "stream", False)
            and getattr(visitor, "channel", None) == "default"
            and getattr(visitor, "_public_identity", None) is not None
        ):
            return ToolResult(
                content="Components are unavailable here. Include the information in your reply."
            )

        try:
            envelope = build_envelope(component, props, fallback)
        except ValueError as exc:
            return ToolResult.error(str(exc))

        rules = egress_parameters(visitor.interaction)
        if not _passes_response_rules(envelope["props"], rules) or not (
            _passes_response_rules(envelope["fallback"], rules)
        ):
            return ToolResult(
                content="The component cannot be displayed under the reply policy. Include the permitted information in your reply."
            )

        return ToolResult(
            content="The component is ready to display under your reply.",
            metadata={_UI_METADATA_KEY: envelope},
        )

    @staticmethod
    def sdk_result(tool_result: Any, *, run_id: str, call_id: str | None) -> Any:
        from pydantic_ai import ToolReturn

        envelope = tool_result.metadata.get(_UI_METADATA_KEY)
        if not envelope or not call_id:
            return tool_result.content
        stable_id = "ui_" + sha256(f"{run_id}:{call_id}".encode()).hexdigest()[:24]
        return ToolReturn(
            return_value=tool_result.content,
            metadata={_UI_METADATA_KEY: {**envelope, "id": stable_id}},
        )


def final_components(
    messages: list[Any], *, interaction: Any, limit: int
) -> list[dict[str, Any]]:
    """Lift only successful UI tool proposals from the completing SDK run."""
    from pydantic_ai.messages import ToolReturnPart

    components = []
    seen = set()
    rules = egress_parameters(interaction)
    for message in messages:
        for part in message.parts:
            if (
                not isinstance(part, ToolReturnPart)
                or part.tool_name != UI_TOOL_NAME
                or part.outcome != "success"
                or not isinstance(part.metadata, dict)
            ):
                continue
            envelope = validated_component(part.metadata.get(_UI_METADATA_KEY), rules)
            if envelope is None or envelope["id"] in seen:
                continue
            seen.add(envelope["id"])
            components.append(envelope)
            if len(components) >= limit:
                return components
    return components


def validated_component(raw: Any, rules: list[Any] | None) -> dict[str, Any] | None:
    if (
        not isinstance(raw, dict)
        or raw.get("v") != UI_ENVELOPE_VERSION
        or not isinstance(raw.get("id"), str)
        or not re.fullmatch(r"ui_[0-9a-f]{24}", raw["id"])
        or not isinstance(raw.get("component"), str)
        or not isinstance(raw.get("fallback"), str)
    ):
        return None
    try:
        envelope = build_envelope(
            raw["component"], raw.get("props"), raw["fallback"], raw["id"]
        )
    except ValueError:
        return None
    return envelope if _passes_response_rules(envelope, rules) else None
