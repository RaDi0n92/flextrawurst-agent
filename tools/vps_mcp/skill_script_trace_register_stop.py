from __future__ import annotations

from typing import Any

from mcp_trace_register import stop_trace_check


def run(arguments: dict[str, Any]) -> dict[str, Any]:
    return stop_trace_check(
        str(arguments.get("session_id") or ""),
        str(arguments.get("gate_token") or ""),
        str(arguments.get("current_input_sha256") or ""),
        arguments.get("reviewed_turns"),
        arguments.get("trace_items", []),
        arguments.get("draft"),
        window_coverage=arguments.get("window_coverage"),
        include_markdown=bool(arguments.get("include_markdown", False)),
    )
