from __future__ import annotations

from typing import Any

from mcp_trace_register import begin_trace_gate


def run(arguments: dict[str, Any]) -> dict[str, Any]:
    return begin_trace_gate(
        str(arguments.get("session_id") or ""),
        arguments.get("current_input_sha256"),
    )
