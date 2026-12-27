from __future__ import annotations

import hashlib
import stat
import warnings
from pathlib import Path
from unittest import mock

import mcp_skill_script_runner as runner
import mcp_trace_register as trace
import pytest
import vps_mcp_server as srv


def test_public_skill_script_ids_match_the_advertised_catalog():
    schema_ids = srv.TOOLS["harness.run_skill_script"]["inputSchema"]["properties"]["script_id"]["enum"]
    assert schema_ids == ["trace_register_start", "trace_register_stop"]
    assert set(schema_ids).issubset(set(runner.registered_script_ids()))


def test_core_stream_tools_are_in_the_first_discovery_window():
    names = [srv._tool_name_normalisieren(name) for name in srv.TOOLS]
    required = ["atlas_stream_connect", "atlas_stream_write", "atlas_stream_search", "atlas_stream_status"]
    positions = {name: names.index(name) for name in required}
    assert max(positions.values()) < 10, positions


def test_atlas_session_binding_uses_request_session_without_breaking_explicit_override(monkeypatch):
    monkeypatch.setattr(srv._REQUEST_CONTEXT, "workflow_session_id", "synthetic-client-session", raising=False)
    assert srv._atlas_active_session_id({}) == "synthetic-client-session"
    assert srv._atlas_active_session_id({"session_id": "explicit-test-session"}) == "explicit-test-session"


def test_stream_tool_schemas_declare_the_session_arguments_used_by_the_handlers():
    for tool_name in (
        "atlas.stream_connect",
        "atlas.stream_write",
        "atlas.stream_search",
        "atlas.stream_status",
    ):
        properties = srv.TOOLS[tool_name]["inputSchema"]["properties"]
        assert "session_id" in properties, tool_name
    assert "session_id" in srv.TOOLS["atlas.stream_connect"]["inputSchema"]["properties"]
    assert "session_id" in srv.TOOLS["atlas.stream_write"]["inputSchema"]["properties"]
    assert "session_id" not in srv.TOOLS["atlas.stream_connect"]["inputSchema"].get("required", [])
    assert "session_id" not in srv.TOOLS["atlas.stream_write"]["inputSchema"].get("required", [])


def test_session_bound_tool_handlers_expose_session_id_in_their_schema():
    session_bound = {
        "atlas.session_state",
        "atlas.stream_connect",
        "atlas.stream_write",
        "atlas.stream_search",
        "atlas.stream_status",
        "atlas.pulse",
        "atlas.refresh",
        "atlas.idea_probe",
        "atlas.idea_marker",
        "atlas.record_consensus",
        "atlas.record_conflict",
        "harness.graph",
        "harness.directive_context",
    }
    for tool_name in session_bound:
        properties = srv.TOOLS[tool_name]["inputSchema"]["properties"]
        assert "session_id" in properties, tool_name


def test_stream_search_forwards_the_explicit_session_filter():
    with mock.patch.object(
        srv,
        "atlas_stream_search",
        return_value={"ok": True, "count": 0, "results": []},
    ) as search:
        result = srv.tool_atlas_stream_search({"query": "SYNTHETIC_MARKER", "session_id": "session-a"})
    assert result["ok"] is True
    assert search.call_args.kwargs["session_id"] == "session-a"


def test_public_dispatch_rejects_registered_but_non_public_error_scripts():
    with mock.patch.object(srv, "run_registered_script") as run_script:
        result = srv.tool_harness_run_skill_script({
            "script_id": "error_register_start",
            "arguments": {"session_id": "synthetic-session", "current_user_input": "synthetic input"},
        })
    assert result["ok"] is False
    assert "öffentlich" in result["error"].lower()
    run_script.assert_not_called()


def test_public_trace_scripts_round_trip_through_the_mcp_tool(tmp_path, monkeypatch):
    register_root = tmp_path / "synthetic-traces"
    monkeypatch.setattr(trace, "TRACE_REGISTER_ROOT", register_root)
    session_id = "public-mcp-trace-session"
    raw_user_text = "SYNTHETIC_RAW_INPUT_NOT_SENT_TO_THE_SERVER"
    draft = "SYNTHETIC_DRAFT_NOT_STORED"
    input_hash = hashlib.sha256(raw_user_text.encode("utf-8")).hexdigest()

    started = srv.tool_harness_run_skill_script({
        "script_id": "trace_register_start",
        "session_id": session_id,
        "arguments": {"current_input_sha256": input_hash},
    })
    assert started["ok"] is True, started
    gate = started["data"]["result"]
    assert gate["register_exists"] is False
    assert not register_root.exists()

    stopped = srv.tool_harness_run_skill_script({
        "script_id": "trace_register_stop",
        "session_id": session_id,
        "arguments": {
            "gate_token": gate["gate_token"],
            "current_input_sha256": input_hash,
            "reviewed_turns": ["turn-1"],
            "trace_items": [{
                "turn_id": "turn-1",
                "observation": "A synthetic status remains unresolved",
                "why_notable": "It changes the expected next step",
                "questions": ["Which local fixture controls this behavior?"],
            }],
            "window_coverage": "all_available_below_10",
            "draft": draft,
        },
    })
    assert stopped["ok"] is True, stopped
    result = stopped["data"]["result"]
    assert result["gate_consumed"] is True
    assert result["conversation_text_stored"] is False
    persisted = Path(result["register_path"]).read_text(encoding="utf-8")
    assert raw_user_text not in persisted
    assert draft not in persisted


def test_public_trace_dispatch_rejects_conflicting_session_id_aliases():
    with mock.patch.object(srv, "run_registered_script") as run_script:
        result = srv.tool_harness_run_skill_script({
            "script_id": "trace_register_start",
            "session_id": "outer-session",
            "arguments": {
                "session_id": "different-inner-session",
                "current_input_sha256": "0" * 64,
            },
        })
    assert result["ok"] is False
    assert "übereinstimmen" in result["error"]
    run_script.assert_not_called()


def test_initialize_instructions_do_not_force_automatic_trace_calls():
    instructions = srv._INIT_INSTRUCTIONS
    assert "trace_register_start" not in instructions
    assert "trace_register_stop" not in instructions
    assert "verbindlicher Teil jeder Antwort" not in instructions
    assert "Vor JEDEM Versand" not in instructions


def test_server_module_compiles_without_syntax_warnings():
    source = Path(srv.__file__).read_text(encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        compile(source, str(srv.__file__), "exec")


def test_trace_register_gate_lifecycle_is_local_deduplicated_and_raw_text_free(tmp_path):
    register_root = tmp_path / "synthetic-traces"
    session_id = "synthetic-session-01"
    raw_user_text = "SYNTHETIC_RAW_USER_TEXT_MUST_NOT_BE_STORED"
    draft = "SYNTHETIC_DRAFT_MUST_NOT_BE_STORED"
    current_hash = hashlib.sha256(raw_user_text.encode("utf-8")).hexdigest()

    started = trace.begin_trace_gate(session_id, current_hash, root=register_root)
    register_path = Path(started["register_path"])
    assert started["register_exists"] is False
    assert started["known_traces"] == []
    assert not register_root.exists(), "start is read-only and must not create a register"

    stop_result = trace.stop_trace_check(
        session_id,
        started["gate_token"],
        current_hash,
        ["turn-1"],
        [{
            "turn_id": "turn-1",
            "observation": "A synthetic state differs from the expected result",
            "why_notable": "The mismatch remains unresolved",
            "questions": ["Which contract should govern this synthetic case?"],
        }],
        draft,
        window_coverage="all_available_below_10",
        root=register_root,
        include_markdown=True,
    )

    assert stop_result["gate_consumed"] is True
    assert stop_result["current_input_matched_gate"] is True
    assert stop_result["new_traces_written"] == 1
    assert stop_result["conversation_text_stored"] is False
    assert stat.S_IMODE(register_path.stat().st_mode) == 0o600
    persisted = register_path.read_text(encoding="utf-8")
    assert "A synthetic state differs" in persisted
    assert raw_user_text not in persisted
    assert draft not in persisted
    assert raw_user_text not in stop_result["register_markdown"]
    assert draft not in stop_result["register_markdown"]

    next_gate = trace.begin_trace_gate(session_id, current_hash, root=register_root)
    assert len(next_gate["known_traces"]) == 1
    duplicate = trace.stop_trace_check(
        session_id,
        next_gate["gate_token"],
        current_hash,
        ["turn-1"],
        [{
            "turn_id": "turn-1",
            "observation": "A synthetic state differs from the expected result",
            "why_notable": "The mismatch remains unresolved",
            "questions": ["Which contract should govern this synthetic case?"],
        }],
        draft,
        window_coverage="all_available_below_10",
        root=register_root,
    )
    assert duplicate["new_traces_written"] == 0
    assert duplicate["register_changed"] is False
    assert register_path.read_text(encoding="utf-8") == persisted


def test_trace_register_rejects_a_hash_that_does_not_match_the_start_gate(tmp_path):
    register_root = tmp_path / "synthetic-traces"
    started_hash = hashlib.sha256(b"synthetic start").hexdigest()
    changed_hash = hashlib.sha256(b"synthetic changed input").hexdigest()
    started = trace.begin_trace_gate("synthetic-session-02", started_hash, root=register_root)

    with pytest.raises(trace.TraceRegisterError, match="stimmt nicht"):
        trace.stop_trace_check(
            "synthetic-session-02",
            started["gate_token"],
            changed_hash,
            ["turn-1"],
            [],
            "synthetic answer draft",
            window_coverage="all_available_below_10",
            root=register_root,
        )

    assert not Path(started["register_path"]).exists()
