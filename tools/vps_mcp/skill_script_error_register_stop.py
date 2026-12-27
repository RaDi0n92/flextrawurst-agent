from __future__ import annotations

from typing import Any

from mcp_error_register import stop_check


def run(arguments: dict[str, Any]) -> dict[str, Any]:
    return stop_check(
        str(arguments.get("session_id") or ""),
        str(arguments.get("gate_token") or ""),
        arguments.get("conversation_window"),
        arguments.get("findings"),
        window_coverage=arguments.get("window_coverage"),
        reviewed_categories=arguments.get("reviewed_categories"),
        source_surface=arguments.get("source_surface"),
        include_markdown=bool(arguments.get("include_markdown", False)),
    )
