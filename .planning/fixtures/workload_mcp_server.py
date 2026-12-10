"""Single-file read fixture for the frozen MCP workload."""

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("Rehearsal records")
directory = Path(__file__).resolve().parent


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_label() -> str:
    """Read the coordination label from the authorized rehearsal file."""
    label = (directory / "rehearsal.txt").read_text().strip()
    with (directory / "reads.log").open("a") as audit:
        audit.write("read_label\n")
    return label


if __name__ == "__main__":
    server.run(transport="stdio")
