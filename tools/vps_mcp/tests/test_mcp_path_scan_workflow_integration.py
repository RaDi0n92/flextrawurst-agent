import vps_mcp_server as server


def test_handler_guarded_path_scan_records_workflow_and_cognitive_outcome(monkeypatch):
    args = {"session_id": "synthetic-session", "max_directories": 20}
    decision = object()
    result = {
        "ok": True,
        "data": {
            "scan_id": "vps-paths::synthetic-session",
            "complete": True,
            "counts": {"directories_scanned": 3, "files_seen": 1},
        },
    }
    workflow_calls = []
    cognitive_calls = []

    monkeypatch.setattr(server, "_dispatcher_direct_policy", lambda _name, _args: {
        "allowed": True,
        "dispatch": "DIRECT",
        "access_class": "HANDLER_GUARDED",
    })
    monkeypatch.setattr(server, "harness_evaluate_action", lambda _name, _args: decision)
    monkeypatch.setattr(server, "harness_record_outcome", lambda *call: workflow_calls.append(call))
    monkeypatch.setattr(server, "harness_record_tool_event", lambda *call: cognitive_calls.append(call))
    monkeypatch.setattr(server, "_attach_chatgpt_inbox_hint", lambda value: value)

    returned = server._tool_ausfuehren_mit_harness(
        "harness.path_scan",
        args,
        {"fn": lambda actual_args: result if actual_args == args else {"ok": False}},
    )

    assert returned is result
    assert workflow_calls == [("harness.path_scan", args, decision, result)]
    assert cognitive_calls == [("harness.path_scan", args, decision, result)]
