"""Fixed research sources for the browser workload. No outbound fetches."""

import json
from pathlib import Path
from typing import Any

from jvagent.action.base import Action
from jvagent.tooling.tool import Tool
from jvagent.tooling.tool_result import ToolResult

_SOURCES = json.loads(Path(__file__).with_name("sources.json").read_text())


class ResearchFixtureAction(Action):
    async def get_tools(self) -> list[Tool]:
        async def fetch(*, url: str) -> ToolResult:
            source = _SOURCES.get(url)
            if source is None:
                return ToolResult.error("Fixture URL unavailable")
            with Path("fetch-audit.log").open("a", encoding="utf-8") as audit:
                audit.write(url + "\n")
            return ToolResult(
                content=f"# Source: {url}\n# Title: {source['title']}\n\n{source['excerpt']}",
                metadata={
                    "web_fetch_result": {
                        "outcome": "success",
                        "http_status": 200,
                        "requested_url": url,
                        "final_url": url,
                        "content_type": "text/plain",
                        "text_excerpt": source["excerpt"],
                    }
                },
            )

        settings: dict[str, Any] = {}
        if "effect_class" in Tool.__dataclass_fields__:
            settings["effect_class"] = "read"
        return [
            Tool(
                "web_fetch__fetch",
                "Fetch one exact URL from the rehearsal source catalogue.",
                {
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                    "additionalProperties": False,
                },
                fetch,
                **settings,
            )
        ]
