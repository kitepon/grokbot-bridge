"""MCP tool annotations served by the bridge (clients skip approval on read-only tools)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from call_bridge import server as call_server  # noqa: E402

# name: (readOnlyHint, destructiveHint, idempotentHint)
EXPECTED = {
    "call_directory": (True, False, True),
    "call_list": (True, False, True),
    "call_info": (True, False, True),
    "call_history": (True, False, True),
    "call_poll": (True, False, True),
    "call_open": (False, False, False),
    "call_send": (False, False, False),
    "call_hangup": (False, False, True),
    "call_receipt": (False, False, False),
}


def test_served_tool_annotations() -> None:
    tools = asyncio.run(call_server.mcp.list_tools())
    served = {
        t.name: (t.annotations.readOnlyHint, t.annotations.destructiveHint, t.annotations.idempotentHint)
        for t in tools
    }
    assert served == EXPECTED
    for t in tools:
        assert t.annotations.title is None and t.annotations.openWorldHint is None
