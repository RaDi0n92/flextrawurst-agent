from __future__ import annotations

from typing import Any

from mcp_error_register import begin_reply_gate


def run(arguments: dict[str, Any]) -> dict[str, Any]:
    return begin_reply_gate(
        str(arguments.get("session_id") or ""),
        arguments.get("current_user_input"),
        source_surface=arguments.get("source_surface"),
    )
