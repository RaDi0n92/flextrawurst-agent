import json

import pytest

import mcp_workflow_graph as g


def _set_runtime(monkeypatch, tmp_path):
    path = tmp_path / "workflow.json"
    monkeypatch.setattr(g, "_RUNTIME_PATH", path)
    monkeypatch.setattr(g, "_ALLOW_JSON_RUNTIME_FALLBACK", True)
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)
    monkeypatch.setattr(
        g,
        "harness_runtime_snapshot",
        lambda session_id=None: g.harness_layers_snapshot(session_id),
    )
    # Nur im isolierten Testmodus: leeren Runtime-Zustand explizit anlegen.
    # Produktion bleibt ausschliesslich PostgreSQL-autoritativ.
    path.write_text(
        json.dumps({"schema": g._RUNTIME_SCHEMA, "sessions": {}, "revisions": {}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(g, "_directive_guard", lambda *args, **kwargs: {"allowed": True})
    # Diese Tests pruefen Workflow-Zustaende anhand synthetischer Read-Ereignisse.
    # Echte Hash-/Versionspruefungen werden gesondert mit realen Dateien getestet.
    monkeypatch.setattr(
        g, "mutation_preconditions",
        lambda *args, **kwargs: {"allowed": True, "preconditions": {}},
    )
    original_default = g._default_session

    def completed_inventory_session():
        state = original_default()
        state["path_inventory_complete"] = True
        state["state"] = g.STATE_MANUAL_DISCOVERY
        return state

    monkeypatch.setattr(g, "_default_session", completed_inventory_session)
    return path


def _read(path):
    return {"path": str(path)}


def _ok():
    return {"ok": True, "data": {}}


@pytest.mark.parametrize(
    ("tool_name", "args", "expected_node"),
    [
        (
            "atlas.stream_file_write",
            {
                "kategorie": "notizen",
                "dateiname": "workflow-known-side-effect-test.md",
                "inhalt": "test",
            },
            "KNOWN_SIDE_EFFECT",
        ),
        (
            "atlas.refresh",
            {"mode": "light", "reason": "workflow-classification-test"},
            "BULK_MUTATION",
        ),
    ],
)
def test_catalogued_side_effect_passes_workflow_and_is_recorded(
    monkeypatch, tmp_path, tool_name, args, expected_node
):
    runtime = _set_runtime(monkeypatch, tmp_path)

    decision = g.preflight_action(tool_name, args)

    assert decision.allowed is True
    assert decision.action_node == expected_node
    assert decision.next_state_on_success == g.STATE_VERIFY
    g.record_outcome(tool_name, args, decision, _ok())

    persisted = json.loads(runtime.read_text(encoding="utf-8"))
    session = persisted["sessions"]["default"]
    assert session["state"] == g.STATE_VERIFY
    assert session["pending_verification"] == []
    assert session["recent_events"][-1]["node"] == expected_node
    assert session["recent_events"][-1]["ok"] is True


def test_mutation_without_prior_read_is_observed_not_blocked(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    g.set_mode(g.MODE_SURGICAL, "Nutzer will diesen Bereich gezielt manuell aufraeumen.")
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    d = g.preflight_action("vps.edit_file", {
        "path": str(target),
        "old_string": "a",
        "new_string": "b",
    })
    assert d.allowed is True
    assert d.state == g.STATE_MANUAL_DISCOVERY
    assert any("LESESTATUS_OFFEN" in hint for hint in d.guidance)


def test_read_read_mutate_verify_cycle(monkeypatch, tmp_path):
    runtime = _set_runtime(monkeypatch, tmp_path)
    g.set_mode(g.MODE_SURGICAL, "Nutzer will diesen Bereich gezielt manuell aufraeumen.")
    a = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    b = g.PORTFOLIO_ROOT / "PORTFOLIO" / "03_ENTWICKLUNGSLINIEN.md"

    d1 = g.preflight_action("vps.read_file", _read(a))
    assert d1.allowed
    g.record_outcome("vps.read_file", _read(a), d1, _ok())

    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_FOCUSED_READING
    assert state["reads_since_mutation"] == 1

    d2 = g.preflight_action("vps.read_file", _read(b))
    assert d2.allowed
    g.record_outcome("vps.read_file", _read(b), d2, _ok())

    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_CHANGE_READY
    assert len(state["distinct_read_paths"]) == 2

    edit_args = {
        "path": str(a),
        "old_string": "a",
        "new_string": "b",
    }
    d3 = g.preflight_action("vps.edit_file", edit_args)
    assert d3.allowed
    assert d3.next_state_on_success == g.STATE_VERIFY
    g.record_outcome("vps.edit_file", edit_args, d3, _ok())

    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_VERIFY
    assert state["reads_since_mutation"] == 0
    assert state["pending_verification"] == [str(a)]

    new_note = g.PORTFOLIO_ROOT / "PORTFOLIO" / "new_note.md"
    d4 = g.preflight_action("vps.write_file", {
        "path": str(new_note),
        "content": "x",
    })
    assert d4.allowed
    assert d4.state == g.STATE_VERIFY
    g.record_outcome(
        "vps.write_file",
        {"path": str(new_note), "content": "x"},
        d4,
        _ok(),
    )
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_VERIFY
    assert set(state["pending_verification"]) == {str(a), str(new_note)}

    d5 = g.preflight_action("vps.read_file", _read(a))
    assert d5.allowed
    g.record_outcome("vps.read_file", _read(a), d5, _ok())
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_VERIFY
    assert state["pending_verification"] == [str(new_note)]

    d6 = g.preflight_action("vps.read_file", _read(new_note))
    assert d6.allowed
    g.record_outcome("vps.read_file", _read(new_note), d6, _ok())
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_FOCUSED_READING

    assert json.loads(runtime.read_text())["sessions"]["default"]["recent_events"]


def test_failed_shell_execution_is_observed_and_read_recovers(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    command_args = {
        "cwd": str(g.PORTFOLIO_ROOT),
        "command": "python3 -c 'print(1)'",
    }
    d1 = g.preflight_action("vps.shell", command_args)
    assert d1.allowed
    g.record_outcome("vps.shell", command_args, d1, {"ok": False})
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_RECOVER

    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    d2 = g.preflight_action("vps.read_file", _read(target))
    assert d2.allowed
    g.record_outcome("vps.read_file", _read(target), d2, _ok())
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_FOCUSED_READING


def test_repeated_read_guidance_is_soft_not_blocking(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    args = _read(target)

    for _ in range(3):
        d = g.preflight_action("vps.read_file", args)
        assert d.allowed
        g.record_outcome("vps.read_file", args, d, _ok())

    d = g.preflight_action("vps.read_file", args)
    assert d.allowed
    assert any("kreist" in hint for hint in d.guidance)


def test_failed_allowed_action_goes_to_recover(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    args = _read(target)
    d = g.preflight_action("vps.read_file", args)
    assert d.allowed
    g.record_outcome("vps.read_file", args, d, {"ok": False})
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_RECOVER


def test_shell_relative_reads_do_not_count_as_direct_file_evidence(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)

    args_a = {
        "cwd": str(g.PORTFOLIO_ROOT),
        "command": "sed -n '1,5p' PORTFOLIO/README.md",
    }
    d1 = g.preflight_action("vps.shell", args_a)
    g.record_outcome("vps.shell", args_a, d1, _ok())

    args_b = {
        "cwd": str(g.PORTFOLIO_ROOT),
        "command": "sed -n '1,5p' PORTFOLIO/03_ENTWICKLUNGSLINIEN.md",
    }
    d2 = g.preflight_action("vps.shell", args_b)
    g.record_outcome("vps.shell", args_b, d2, _ok())

    state = g.graph_snapshot()["runtime"]
    assert state["distinct_read_paths"] == []
    assert state["reads_since_mutation"] == 0
    assert state["state"] == g.STATE_MANUAL_DISCOVERY


def test_edit_of_unread_target_keeps_observer_warning(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    g.set_mode(g.MODE_SURGICAL, "Nutzer will diesen Bereich gezielt manuell aufraeumen.")
    a = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    b = g.PORTFOLIO_ROOT / "PORTFOLIO" / "03_ENTWICKLUNGSLINIEN.md"

    read_b = _read(b)
    d1 = g.preflight_action("vps.read_file", read_b)
    g.record_outcome("vps.read_file", read_b, d1, _ok())

    edit_a = {"path": str(a), "old_string": "x", "new_string": "y"}
    d2 = g.preflight_action("vps.edit_file", edit_a)
    assert d2.allowed
    assert any("LESESTATUS_OFFEN" in hint for hint in d2.guidance)


def test_verify_survives_block_and_unrelated_read(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    g.set_mode(g.MODE_SURGICAL, "Nutzer will diesen Bereich gezielt manuell aufraeumen.")
    a = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    b = g.PORTFOLIO_ROOT / "PORTFOLIO" / "03_ENTWICKLUNGSLINIEN.md"

    read_a = _read(a)
    d1 = g.preflight_action("vps.read_file", read_a)
    g.record_outcome("vps.read_file", read_a, d1, _ok())

    edit_a = {"path": str(a), "old_string": "x", "new_string": "y"}
    d2 = g.preflight_action("vps.edit_file", edit_a)
    assert d2.allowed
    g.record_outcome("vps.edit_file", edit_a, d2, _ok())
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_VERIFY

    d3 = g.preflight_action("vps.edit_file", edit_a)
    assert d3.allowed
    assert any("OFFENE_VERIFIKATION" in hint for hint in d3.guidance)
    g.record_outcome("vps.edit_file", edit_a, d3, {"ok": False})
    assert g.graph_snapshot()["runtime"]["state"] == g.STATE_VERIFY

    read_b = _read(b)
    d4 = g.preflight_action("vps.read_file", read_b)
    g.record_outcome("vps.read_file", read_b, d4, _ok())
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_VERIFY
    assert state["pending_verification"] == [str(a)]

    d5 = g.preflight_action("vps.read_file", read_a)
    g.record_outcome("vps.read_file", read_a, d5, _ok())
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_FOCUSED_READING
    assert state["pending_verification"] == []


def test_verify_and_recover_do_not_spam_unrelated_actions(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    source = g.PORTFOLIO_ROOT / "PORTFOLIO" / "target.md"
    other = g.PORTFOLIO_ROOT / "PORTFOLIO" / "unrelated.md"
    edit = {"path": str(source), "old_string": "a", "new_string": "b"}
    d = g.preflight_action("vps.edit_file", edit)
    assert d.allowed
    g.record_outcome("vps.edit_file", edit, d, _ok())
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == g.STATE_VERIFY
    assert state["pending_verification"] == [str(source)]

    independent = g.preflight_action("vps.read_file", _read(other))
    assert independent.allowed
    assert not any("Voriger Eingriff" in v or "OFFENE_VERIFIKATION" in v for v in independent.guidance)
    assert g.graph_snapshot()["runtime"]["pending_verification"] == [str(source)]

    same_target = g.preflight_action("vps.edit_file", edit)
    assert same_target.allowed
    assert any("OFFENE_VERIFIKATION" in v for v in same_target.guidance)

    g.record_outcome("vps.edit_file", edit, same_target, {"ok": False})
    independent_after_failure = g.preflight_action("vps.read_file", _read(other))
    assert independent_after_failure.allowed
    assert not any("Bodenhaftung" in v or "Voriger Eingriff" in v for v in independent_after_failure.guidance)


def test_new_file_does_not_require_fake_target_read(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    g.set_mode(g.MODE_SURGICAL, "Nutzer will diesen Bereich gezielt manuell aufraeumen.")
    new_file = g.PORTFOLIO_ROOT / "PORTFOLIO" / "new_unique_note.md"

    decision = g.preflight_action(
        "vps.write_file",
        {"path": str(new_file), "content": "x"},
    )

    assert decision.allowed
    assert decision.action_node == g.NODE_SINGLE_WRITE
    assert decision.next_state_on_success == g.STATE_VERIFY


def test_explicit_directive_can_mutate_without_a_second_mode_switch(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    d1 = g.preflight_action("vps.read_file", _read(target))
    g.record_outcome("vps.read_file", _read(target), d1, _ok())

    edit_args = {"path": str(target), "old_string": "x", "new_string": "y"}
    d2 = g.preflight_action("vps.edit_file", edit_args)
    assert d2.allowed


def test_mode_change_allows_short_visible_reason(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    changed = g.set_mode(g.MODE_SURGICAL, "mach")
    assert changed["mode"] == g.MODE_SURGICAL
    assert changed["user_instruction"] == "mach"


def test_mode_change_preserves_work_evidence(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    d1 = g.preflight_action("vps.read_file", _read(target))
    g.record_outcome("vps.read_file", _read(target), d1, _ok())
    before = g.graph_snapshot()["runtime"]
    assert before["state"] == g.STATE_FOCUSED_READING
    assert before["reads_since_mutation"] == 1
    assert str(target) in before["distinct_read_paths"]

    changed = g.set_mode(
        g.MODE_SURGICAL,
        "Nutzer verlangt jetzt explizit gezielte Einzelkorrekturen.",
    )
    assert changed["mode"] == g.MODE_SURGICAL
    state = g.graph_snapshot()["runtime"]
    assert state["state"] == before["state"]
    assert state["reads_since_mutation"] == before["reads_since_mutation"]
    assert state["distinct_read_paths"] == before["distinct_read_paths"]
    assert "gezielte Einzelkorrekturen" in state["mode_user_instruction"]


def test_path_scan_reset_is_not_gated_by_visible_mode(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    decision = g.preflight_action("harness.path_scan", {"reset": True})
    assert decision.allowed


def test_legacy_build_mode_label_is_only_a_surgical_intent_alias(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    changed = g.set_mode(
        g.MODE_BUILD_ALLOWED,
        "Legacy-Modus wird ohne zweite Codebau-Freigabe weitergefuehrt.",
    )
    assert changed["mode"] == g.MODE_SURGICAL


def test_control_plane_can_observe_explicit_broad_shell_actions(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    g.set_mode(
        g.MODE_CONTROL_PLANE,
        "Der Aktionsgraph bewertet Risiken, ohne generell Shell-Aufrufe zu sperren.",
    )
    d = g.preflight_action(
        "vps.shell",
        {"cwd": str(g.CONTROL_PLANE_ROOT), "command": "python3 build_everything.py"},
    )
    assert d.allowed
    assert d.action_node == g.NODE_SHELL_AUTOMATION


def test_learning_rule_stays_advisory_when_trace_supports_it():
    status, reason = g._decide_reassessed_rule_status(
        {},
        {
            "source_covered": True,
            "success_collisions": 0,
            "passed_for_activation": True,
        },
    )
    assert status == "WEAKENED"
    assert "keine ausdrueckliche Nutzerfreigabe" in reason


@pytest.mark.parametrize(
    ("feedback", "regression"),
    [
        (
            {},
            {
                "source_covered": True,
                "success_collisions": 1,
                "passed_for_activation": False,
            },
        ),
        (
            {"HARMFUL": 1},
            {
                "source_covered": True,
                "success_collisions": 0,
                "passed_for_activation": True,
            },
        ),
        (
            {},
            {
                "source_covered": False,
                "success_collisions": 0,
                "passed_for_activation": False,
            },
        ),
    ],
)
def test_learning_rule_can_be_weakened_by_new_experience(feedback, regression):
    status, _reason = g._decide_reassessed_rule_status(feedback, regression)
    assert status == "WEAKENED"


@pytest.mark.parametrize(
    ("feedback", "regression"),
    [
        (
            {},
            {
                "source_covered": True,
                "success_collisions": 2,
                "passed_for_activation": False,
            },
        ),
        (
            {"HARMFUL": 1, "CONTRADICTED": 1},
            {
                "source_covered": True,
                "success_collisions": 0,
                "passed_for_activation": True,
            },
        ),
    ],
)
def test_learning_rule_can_be_retired_after_repeated_negative_evidence(feedback, regression):
    status, _reason = g._decide_reassessed_rule_status(feedback, regression)
    assert status == "RETIRED"


def test_manual_learning_rule_status_rejects_direct_active():
    with pytest.raises(ValueError, match="RETIRED oder TESTING"):
        g.set_learning_rule_status(
            "lr-example",
            "ACTIVE",
            actor="DANIEL_DASHBOARD",
            reason="Direkte Aktivierung darf diesen Weg nicht benutzen.",
        )


def test_manual_learning_rule_status_reopens_retired_to_testing(monkeypatch):
    calls = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=None):
            calls.append((str(query), params))

        def fetchone(self):
            return (1,)

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_learning_tables", lambda conn: None)
    monkeypatch.setattr(g, "_latest_learning_rule_status", lambda conn, rule_id: ("RETIRED", {"old": True}))

    result = g.set_learning_rule_status(
        "lr-example",
        "TESTING",
        actor="DANIEL_DASHBOARD",
        reason="Regel soll erneut geprüft werden.",
    )

    assert result["previous_status"] == "RETIRED"
    assert result["status"] == "TESTING"
    assert result["changed"] is True
    inserts = [(query, params) for query, params in calls if "INSERT INTO" in query]
    assert len(inserts) == 1
    assert inserts[0][1][2] == "TESTING"


def test_known_drift_only_creates_candidate_shape_not_direct_activation():
    candidate = g._default_candidate_for_drift("MUTATION_NOT_REREAD", {})
    assert candidate is not None
    assert candidate["rule_kind"] == "REQUIRE_REREAD_AFTER_MUTATION"
    assert candidate["enforcement"]["type"] == "REQUIRE_REREAD_SAME_TARGET"


def test_unknown_drift_has_no_automatic_candidate_rule():
    assert g._default_candidate_for_drift("SEMANTIC_MYSTERY", {}) is None


def test_experience_timestamp_freshness_has_real_age_window():
    assert g._experience_timestamp_is_fresh(950, max_age_seconds=60, now_epoch=1000)
    assert g._experience_timestamp_is_fresh(940, max_age_seconds=60, now_epoch=1000)
    assert not g._experience_timestamp_is_fresh(939, max_age_seconds=60, now_epoch=1000)
    assert not g._experience_timestamp_is_fresh(None, max_age_seconds=60, now_epoch=1000)


def test_auto_experience_evaluation_only_on_terminal_technical_events():
    class Decision:
        def __init__(self, decision):
            self.decision = decision

    allowed = Decision(g.DECISION_ALLOW)
    blocked = Decision(g.DECISION_BLOCK)

    assert g._should_auto_evaluate_experience_action(
        "vps.read_file",
        {"path": "/tmp/x"},
        allowed,
        {"ok": True},
    )
    assert not g._should_auto_evaluate_experience_action(
        "vps.read_file",
        {"path": "/tmp/x", "start_line": 1, "end_line": 5},
        allowed,
        {"ok": True},
    )
    assert not g._should_auto_evaluate_experience_action(
        "vps.edit_file",
        {"path": "/tmp/x"},
        allowed,
        {"ok": True},
    )
    assert g._should_auto_evaluate_experience_action(
        "vps.edit_file",
        {"path": "/tmp/x"},
        allowed,
        {"ok": False},
    )
    assert g._should_auto_evaluate_experience_action(
        "vps.edit_file",
        {"path": "/tmp/x"},
        blocked,
        {"ok": False},
    )


def test_learning_cycle_runs_regression_without_self_activation(monkeypatch):
    calls = []

    def fake_test(rule_id):
        calls.append(("test", rule_id))
        return {
            "rule_id": rule_id,
            "status": "TESTING",
            "source_covered": True,
            "success_collisions": 0,
            "passed_for_activation": True,
        }

    def forbidden_activate(rule_id):
        raise AssertionError(f"model learning cycle must not activate {rule_id}")

    monkeypatch.setattr(g, "test_candidate_rule", fake_test)
    monkeypatch.setattr(g, "activate_tested_rule", forbidden_activate)

    result = g.run_learning_cycle("lr-test")

    assert calls == [("test", "lr-test")]
    assert result["regression_test"]["passed_for_activation"] is True
    assert result["activation"]["activated"] is False
    assert result["activation"]["status"] == "CANDIDATE"



def _task_scope_layer_snapshot(
    *,
    verified=True,
    tool_patterns=None,
    target_patterns=None,
    core_status="ACTIVE",
    created_actor=None,
    provenance=None,
):
    if created_actor is None:
        created_actor = "DANIEL_DASHBOARD" if verified else "CHATGPT"
    if provenance is None:
        provenance = (
            {"source": "CHATGPTHARNESS", "authority_verified": True}
            if verified
            else {"source": "MODEL_NOTE", "authority_verified": False}
        )
    return {
        "ok": True,
        "master": {"effective_status": "ACTIVE"},
        "layers": [
            {
                "layer_id": "core.task_scope",
                "kind": "CORE",
                "effective_status": core_status,
                "scope": {"type": "GLOBAL"},
                "provenance": {"source": "mcp_workflow_graph", "builtin": True},
                "created_at": 1.0,
                "last_event_at": None,
            },
            {
                "layer_id": "task.current",
                "kind": "TASK",
                "effective_status": "ACTIVE",
                "scope": {
                    "task_id": "task-current",
                    "raw_goal": "Aktuellen Fix bis zum Abschluss fertigstellen.",
                    "allowed_tool_patterns": list(tool_patterns or ["vps.read_file"]),
                    "allowed_target_patterns": list(target_patterns or []),
                    "completion_criteria": ["Tests gruen", "Gegenpruefung bestanden"],
                    "sidequest_policy": "park_only",
                },
                "provenance": provenance,
                "created_actor": created_actor,
                "created_event_at": 2.0,
                "created_at": 2.0,
                "last_event_at": 2.0,
            },
        ],
        "leases": [],
    }


def _verified_task_create_kwargs(scope):
    return {
        "layer_id": "task.validation",
        "kind": "TASK",
        "title": "Validierungs-Task",
        "purpose": "Prueft die TASK-Invariante.",
        "does_text": "Grenzt einen verifizierten Auftrag ein.",
        "pause_effect": "Der Auftragsscope greift nicht.",
        "actor": "DANIEL_DASHBOARD",
        "reason": "Regressionstest.",
        "scope": scope,
        "provenance": {"source": "CHATGPTHARNESS", "authority_verified": True},
    }


def test_verified_task_create_requires_goal_before_db():
    with pytest.raises(ValueError, match="klares Ziel"):
        g.harness_create_layer(**_verified_task_create_kwargs({
            "allowed_tool_patterns": ["vps.read_file"],
        }))


def test_verified_task_create_requires_tool_pattern_before_db():
    with pytest.raises(ValueError, match="allowed_tool_pattern"):
        g.harness_create_layer(**_verified_task_create_kwargs({
            "raw_goal": "Gezielten Auftrag fertigstellen.",
        }))


def test_verified_task_create_rejects_unbounded_target_pattern_before_db():
    with pytest.raises(ValueError, match="begrenzte absolute VPS-Pfade"):
        g.harness_create_layer(**_verified_task_create_kwargs({
            "raw_goal": "Gezielten Auftrag fertigstellen.",
            "allowed_tool_patterns": ["vps.read_file"],
            "allowed_target_patterns": ["/root/*"],
        }))


def test_task_scope_blocks_before_other_gates(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )

    decision = g.preflight_action("agents.list_sessions", {"provider": "codex"})

    assert not decision.allowed
    assert decision.action_node == g.NODE_TASK_SCOPE
    assert decision.reason.startswith("TASK_SCOPE_BLOCK:")


def test_chatgpt_cannot_forge_task_scope_authority(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=False,
            tool_patterns=["vps.read_file"],
            created_actor="CHATGPT",
            provenance={"source": "CHATGPTHARNESS", "authority_verified": True},
        ),
    )

    snapshot = g.task_scope_snapshot()
    decision = g._task_scope_preflight(
        "agents.list_sessions",
        {"provider": "codex"},
        session_id="default",
        current_state=g.STATE_MANUAL_DISCOVERY,
    )

    assert snapshot["visible_layer_id"] == "task.current"
    assert snapshot["authority_verified"] is False
    assert snapshot["hard_enforced"] is False
    assert decision is None


def test_unverified_task_scope_never_hard_blocks(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=False,
            tool_patterns=["vps.read_file"],
        ),
    )

    snapshot = g.task_scope_snapshot()
    decision = g._task_scope_preflight(
        "agents.list_sessions",
        {"provider": "codex"},
        session_id="default",
        current_state=g.STATE_MANUAL_DISCOVERY,
    )

    assert snapshot["visible_layer_id"] == "task.current"
    assert snapshot["authority_verified"] is False
    assert snapshot["hard_enforced"] is False
    assert decision is None


def test_task_scope_target_mismatch_is_blocked(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    allowed = str(g.PORTFOLIO_ROOT / "PORTFOLIO" / "*")
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
            target_patterns=[allowed],
        ),
    )

    decision = g.preflight_action(
        "vps.read_file",
        {"path": str(g.PORTFOLIO_ROOT / "tools" / "outside.md")},
    )

    assert not decision.allowed
    assert decision.action_node == g.NODE_TASK_SCOPE
    assert "Ziel liegt ausserhalb" in decision.reason


def test_in_scope_action_still_passes_through_existing_gates(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.edit_file"],
            target_patterns=[str(target)],
        ),
    )
    monkeypatch.setattr(g, "_learned_rule_guard", lambda *args, **kwargs: {"allowed": True})

    decision = g.preflight_action(
        "vps.edit_file",
        {"path": str(target), "old_string": "x", "new_string": "y"},
    )

    assert decision.allowed
    assert decision.action_node == g.NODE_SINGLE_EDIT
    assert any("LESESTATUS_OFFEN" in hint for hint in decision.guidance)


def test_preinventory_observation_does_not_build_read_state(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    state = g._default_session()
    state["path_inventory_complete"] = False
    state["path_scan_id"] = "scan-test"
    state["state"] = g.STATE_PATH_INVENTORY
    g._save_all({"schema": g._RUNTIME_SCHEMA, "sessions": {"default": state}})

    args = {"provider": "codex"}
    decision = g.preflight_action("agents.list_sessions", args)

    assert decision.allowed
    assert decision.action_node == g.NODE_NAVIGATE
    g.record_outcome("agents.list_sessions", args, decision, _ok())
    runtime = g.graph_snapshot()["runtime"]
    assert runtime["state"] == g.STATE_PATH_INVENTORY
    assert runtime["reads_since_mutation"] == 0
    assert runtime["distinct_read_paths"] == []


def test_task_scope_block_does_not_enter_recover(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )

    args = {"provider": "codex"}
    decision = g.preflight_action("agents.list_sessions", args)
    g.record_outcome("agents.list_sessions", args, decision, {"ok": False})

    runtime = g.graph_snapshot()["runtime"]
    assert runtime["state"] == g.STATE_MANUAL_DISCOVERY
    assert runtime["blocked_streak"] == 0


def test_task_scope_block_has_no_automatic_learning_candidate():
    assert g._default_candidate_for_drift("TASK_SCOPE_BLOCK", {}) is None


def test_graph_exposes_task_scope_and_control_channel_bypasses_scope(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )

    snapshot = g.graph_snapshot()
    control = g._task_scope_preflight(
        "harness.graph",
        {},
        session_id="default",
        current_state=g.STATE_MANUAL_DISCOVERY,
    )

    assert snapshot["task_scope"]["task_id"] == "task-current"
    assert snapshot["task_scope"]["hard_enforced"] is True
    assert control is None


def test_non_control_harness_tool_is_still_task_scoped(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )
    decision = g._task_scope_preflight(
        "harness.wander",
        {},
        session_id="default",
        current_state=g.STATE_MANUAL_DISCOVERY,
    )
    assert decision is not None
    assert not decision.allowed
    assert decision.action_node == g.NODE_TASK_SCOPE
    assert "ausserhalb" in decision.reason



def test_chatgpt_cannot_pause_or_archive_layer_without_dashboard_lease(monkeypatch):
    import vps_mcp_server as srv

    monkeypatch.setattr(
        srv,
        "harness_control_allowed",
        lambda grantee, layer_id, desired_status=None: False,
    )
    calls = []
    monkeypatch.setattr(srv, "harness_layer_set", lambda *args, **kwargs: calls.append((args, kwargs)) or {})

    for desired_status in ("PAUSED", "ARCHIVED"):
        result = srv.tool_harness_layer_set({
            "layer_id": "core.task_scope",
            "desired_status": desired_status,
            "reason": "red-team probe",
        })
        assert result["ok"] is False
        assert "keine aktive Control-Lease" in result["error"]

    assert calls == []


def test_chatgpt_can_reactivate_layer_without_dashboard_lease(monkeypatch):
    import vps_mcp_server as srv

    monkeypatch.setattr(
        srv,
        "harness_control_allowed",
        lambda grantee, layer_id, desired_status=None: False,
    )
    captured = {}

    def fake_set(layer_id, desired_status, *, actor, reason, ttl_seconds=None):
        captured.update({
            "layer_id": layer_id,
            "desired_status": desired_status,
            "actor": actor,
            "reason": reason,
            "ttl_seconds": ttl_seconds,
        })
        return {"layer_id": layer_id, "effective_status": desired_status}

    monkeypatch.setattr(srv, "harness_layer_set", fake_set)
    result = srv.tool_harness_layer_set({
        "layer_id": "core.task_scope",
        "desired_status": "ACTIVE",
        "reason": "Schutz wieder aktivieren",
    })

    assert result["ok"] is True
    assert captured["actor"] == "CHATGPT"
    assert captured["desired_status"] == "ACTIVE"


def test_control_lease_grant_and_revoke_are_not_public_chatgpt_tools():
    import vps_mcp_server as srv

    assert "harness.control_lease_grant" not in srv.TOOLS
    assert "harness.control_lease_revoke" not in srv.TOOLS


def test_chatgpt_nondelegable_core_layers_ignore_control_leases(monkeypatch):
    def fail_if_db_is_touched():
        raise AssertionError("nondelegable core must fail before lease lookup")

    monkeypatch.setattr(g, "_workflow_connection", fail_if_db_is_touched)

    for layer_id in g._NONDELEGABLE_CHATGPT_LAYERS:
        assert g.harness_control_allowed(
            "CHATGPT",
            layer_id,
            desired_status="PAUSED",
        ) is False


def test_control_lease_scope_allowed_statuses_is_enforced(monkeypatch):
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, *_args, **_kwargs):
            return None

        def fetchall(self):
            return [("*", {"allowed_statuses": ["PAUSED"]})]

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            return None

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_harness_layer_tables", lambda _conn: None)

    assert g.harness_control_allowed(
        "CHATGPT",
        "core.read_before_mutate",
        desired_status="PAUSED",
    ) is True
    assert g.harness_control_allowed(
        "CHATGPT",
        "core.read_before_mutate",
        desired_status="ARCHIVED",
    ) is False


def test_control_lease_grant_rejects_non_enforceable_scope_before_db(monkeypatch):
    def fail_if_db_is_touched():
        raise AssertionError("invalid scope must fail before DB access")

    monkeypatch.setattr(g, "_workflow_connection", fail_if_db_is_touched)

    with pytest.raises(ValueError, match="nicht enforcebare Felder"):
        g.harness_control_lease_grant(
            actor="DANIEL_DASHBOARD",
            grantee="CHATGPT",
            reason="test",
            layer_pattern="core.*",
            scope={"session_id": "fake-session"},
        )


def test_control_lease_grant_persists_explicit_default_status_scope(monkeypatch):
    captured = {}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=()):
            if "INSERT INTO" in query and "harness_control_leases" in query:
                captured["params"] = params

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            return None

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_harness_layer_tables", lambda _conn: None)
    monkeypatch.setattr(g, "harness_layers_snapshot", lambda *args, **kwargs: {"ok": True})

    g.harness_control_lease_grant(
        actor="DANIEL_DASHBOARD",
        grantee="CHATGPT",
        reason="test",
        layer_pattern="core.verify_recover",
        scope={},
    )

    stored_scope = json.loads(captured["params"][4])
    assert stored_scope == {"allowed_statuses": ["PAUSED", "ARCHIVED"]}


def test_chatgpt_create_layer_actor_is_server_fixed(monkeypatch):
    import vps_mcp_server as srv

    captured = {}

    def fake_create_layer(**kwargs):
        captured.update(kwargs)
        return {"layer_id": kwargs["layer_id"]}

    monkeypatch.setattr(srv, "harness_create_layer", fake_create_layer)
    result = srv.tool_harness_create_layer({
        "layer_id": "task.forgery-probe",
        "kind": "TASK",
        "title": "Probe",
        "purpose": "Probe",
        "does": "Probe",
        "pause_effect": "Probe",
        "reason": "red-team",
        "actor": "DANIEL_DASHBOARD",
        "scope": {"allowed_tool_patterns": ["*"]},
        "provenance": {"source": "CHATGPTHARNESS", "authority_verified": True},
    })

    assert result["ok"] is True
    assert captured["actor"] == "CHATGPT"



def test_additional_harness_sidequest_tools_are_task_scoped(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )

    for tool_name, args in (
        ("harness.path_scan", {"session_id": "sidequest"}),
        ("harness.note", {"node_type": "OBSERVATION", "text": "Nebenpfad"}),
        ("harness.create_layer", {"layer_id": "task.sidequest"}),
    ):
        decision = g._task_scope_preflight(
            tool_name,
            args,
            session_id="default",
            current_state=g.STATE_MANUAL_DISCOVERY,
        )
        assert decision is not None
        assert not decision.allowed
        assert decision.action_node == g.NODE_TASK_SCOPE


def test_task_scope_keeps_control_safety_corridor_reachable(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        g,
        "harness_layers_snapshot",
        lambda session_id=None: _task_scope_layer_snapshot(
            verified=True,
            tool_patterns=["vps.read_file"],
        ),
    )

    for tool_name in sorted(g._TASK_SCOPE_CONTROL_TOOLS):
        assert g._task_scope_preflight(
            tool_name,
            {},
            session_id="default",
            current_state=g.STATE_MANUAL_DISCOVERY,
        ) is None


def test_multiple_verified_task_scopes_fail_closed(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    snap = _task_scope_layer_snapshot(verified=True, tool_patterns=["vps.read_file"])
    second = dict(snap["layers"][-1])
    second["layer_id"] = "task.second"
    second["scope"] = {**second["scope"], "task_id": "task-second"}
    second["last_event_at"] = 3.0
    snap["layers"].append(second)
    monkeypatch.setattr(g, "harness_layers_snapshot", lambda session_id=None: snap)
    scope = g.task_scope_snapshot()
    decision = g._task_scope_preflight(
        "vps.read_file", {}, session_id="default", current_state=g.STATE_MANUAL_DISCOVERY
    )
    assert scope["scope_conflict"] is True
    assert not decision.allowed
    assert decision.action_node == g.NODE_TASK_SCOPE


def test_directive_status_exposes_raw_authority_rules_and_history(monkeypatch):
    class FakeCursor:
        def __init__(self):
            self.query = ""

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=None):
            self.query = str(query)

        def fetchall(self):
            if ".directive_events" in self.query:
                return [
                    ("d-new", "SESSION", "neuer originalwortlaut", "DASHBOARD_VERIFIED_CAPTURE", {"origin": "dashboard"}, None),
                    ("d-old", "SESSION", "alter originalwortlaut", "DASHBOARD_VERIFIED_CAPTURE", {}, None),
                    ("d-note", "SESSION", "nur erinnerung", "UNVERIFIED_MODEL_CLAIM", {}, None),
                ]
            if ".directive_constraints" in self.query:
                return [
                    ("d-new", "dc-1", "DENY", "vps.delete", "/root/wichtig/*", "Nicht loeschen.", {}, None),
                ]
            if ".directive_invariants" in self.query:
                return [
                    ("d-new", "di-1", "MUST_EXIST", "/root/wichtig", None, {}, None),
                ]
            if ".directive_relations" in self.query:
                return [
                    ("d-new", "d-old", "SUPERSEDES", "spaeter ersetzt", None),
                ]
            if ".directive_status_events" in self.query:
                return [
                    ("d-note", "dse-1", "ARCHIVED", "DANIEL_DASHBOARD", "Nicht mehr wirksam.", None),
                ]
            raise AssertionError(self.query)

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_directive_tables", lambda conn: None)

    status = g.directive_status(session_id="default", limit=200)

    assert status["counts"] == {
        "total": 3,
        "active_verified": 1,
        "active_unverified": 0,
        "archived": 1,
        "superseded": 1,
    }
    new = next(item for item in status["directives"] if item["event_id"] == "d-new")
    old = next(item for item in status["directives"] if item["event_id"] == "d-old")
    note = next(item for item in status["directives"] if item["event_id"] == "d-note")
    assert new["raw_text"] == "neuer originalwortlaut"
    assert new["authority_verified"] is True
    assert new["status"] == "ACTIVE"
    assert new["constraints"][0]["effect"] == "DENY"
    assert new["invariants"][0]["type"] == "MUST_EXIST"
    assert new["supersedes"] == ["d-old"]
    assert old["status"] == "SUPERSEDED"
    assert old["superseded_by"] == ["d-new"]
    assert note["authority_verified"] is False
    assert note["status"] == "ARCHIVED"
    assert note["status_actor"] == "DANIEL_DASHBOARD"
    assert note["status_reason"] == "Nicht mehr wirksam."
    assert len(note["status_history"]) == 1


def test_set_directive_status_appends_status_event(monkeypatch):
    calls = []

    class FakeCursor:
        def __init__(self):
            self.query = ""

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, query, params=None):
            self.query = str(query)
            calls.append((self.query, params))

        def fetchone(self):
            if "SELECT session_id" in self.query:
                return ("default",)
            raise AssertionError(self.query)

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            pass

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_directive_tables", lambda conn: None)
    monkeypatch.setattr(
        g,
        "directive_status",
        lambda session_id=None, limit=200: {
            "directives": [{"event_id": "d-1", "status": "ARCHIVED"}]
        },
    )

    result = g.set_directive_status(
        "d-1",
        "ARCHIVED",
        actor="DANIEL_DASHBOARD",
        reason="Nicht mehr wirksam.",
    )

    insert = next(
        (params for query, params in calls if "INSERT INTO" in query and ".directive_status_events" in query),
        None,
    )
    assert insert is not None
    assert insert[1:] == ("d-1", "ARCHIVED", "DANIEL_DASHBOARD", "Nicht mehr wirksam.")
    assert result["status"] == "ARCHIVED"
    assert result["directive"]["status"] == "ARCHIVED"


def test_dashboard_definition_proposal_applies_as_authenticated_dashboard_actor(monkeypatch):
    import vps_mcp_server as srv

    monkeypatch.setattr(
        srv,
        "harness_feedback_entry",
        lambda entry_id: {
            "entry_id": entry_id,
            "entry_type": "PROPOSAL",
            "status": "OPEN",
            "layer_id": "core.path_inventory",
            "payload": {
                "action": "UPDATE_LAYER_DEFINITION",
                "layer_id": "core.path_inventory",
                "changes": {
                    "purpose": "Verständlicher neuer Zweck.",
                    "pause_effect": "Nur die Pfadorientierung pausiert.",
                },
                "reason": "Definition präzisieren.",
            },
        },
    )
    captured = {}

    def fake_update(layer_id, **kwargs):
        captured["layer_id"] = layer_id
        captured.update(kwargs)
        return {
            "changed": True,
            "event_id": "hld-test",
            "before": {"purpose": "alt"},
            "after": {"purpose": "Verständlicher neuer Zweck."},
        }

    monkeypatch.setattr(srv, "harness_update_layer_definition", fake_update)
    result = srv._harness_dashboard_apply_proposal("proposal-1")

    assert result["applied"] is True
    assert result["action"] == "UPDATE_LAYER_DEFINITION"
    assert result["layer_id"] == "core.path_inventory"
    assert captured["actor"] == "DANIEL_DASHBOARD"
    assert captured["purpose"] == "Verständlicher neuer Zweck."
    assert captured["pause_effect"] == "Nur die Pfadorientierung pausiert."


def test_dashboard_html_contains_definition_editor():
    import vps_mcp_server as srv

    html_text = srv._harness_dashboard_html()
    assert "Definition bearbeiten / Verlauf" in html_text
    assert "/chatgptharness/api/update-layer-definition" in html_text


def test_dashboard_layer_search_includes_bau_wissenskontext():
    import vps_mcp_server as srv

    html_text = srv._harness_dashboard_html()
    assert "var contextHay=(x.context||[])" in html_text
    assert "c.context_type,c.title,c.summary,c.reference" in html_text


def test_shell_command_text_is_not_guessed_as_mutation_targets():
    cwd = g.PORTFOLIO_ROOT / "tools" / "vps_mcp"

    paths = g._portfolio_paths(
        {
            "cwd": str(cwd),
            "command": "python3 -m pytest -q tests/test_mcp_workflow_graph.py",
        },
        "vps.shell",
    )

    assert paths == []


def test_stale_directory_pending_verification_self_heals(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    state = g._default_session()
    state["state"] = g.STATE_VERIFY
    state["pending_verification"] = [str(tmp_path)]
    data = {"schema": g._RUNTIME_SCHEMA, "sessions": {"default": state}}

    healed = g._get_session(data, "default")

    assert healed["pending_verification"] == []
    assert healed["state"] == g.STATE_FOCUSED_READING


def test_shell_parser_artifacts_are_removed_but_real_missing_target_survives():
    fake_list = str(g.CONTROL_PLANE_ROOT / "[mcp_action_graph.py,mcp_workflow_graph.py]:")
    fake_code = str(g.CONTROL_PLANE_ROOT / "ast.parse(Path(name).read_text(encoding=utf-8),")
    real_missing = str(g.CONTROL_PLANE_ROOT / "__real_missing_verify_target__.txt")
    state = g._default_session()
    state["state"] = g.STATE_VERIFY
    state["pending_verification"] = [fake_list, fake_code, real_missing]
    data = {"schema": g._RUNTIME_SCHEMA, "sessions": {"default": state}}

    healed = g._get_session(data, "default")

    assert healed["pending_verification"] == [real_missing]
    assert healed["state"] == g.STATE_VERIFY


def test_http_probe_get_is_preinventory_observation_but_post_is_not(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    state = g._default_session()
    state["path_inventory_complete"] = False
    state["state"] = g.STATE_PATH_INVENTORY
    g._save_all({"schema": g._RUNTIME_SCHEMA, "sessions": {"default": state}})

    get_decision = g.preflight_action(
        "network.http_probe",
        {"url": "http://127.0.0.1:8091/health", "method": "GET"},
    )
    post_decision = g.preflight_action(
        "network.http_probe",
        {
            "url": "http://127.0.0.1:8091/chatgptharness/api/set-layer",
            "method": "POST",
            "body": "{}",
        },
    )

    assert get_decision.allowed
    assert get_decision.action_node == g.NODE_NAVIGATE
    assert not (post_decision.allowed and post_decision.action_node == g.NODE_NAVIGATE)


def test_verify_recover_layer_can_pause_verify_gate(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = g.PORTFOLIO_ROOT / "PORTFOLIO" / "README.md"
    state = g._default_session()
    state["path_inventory_complete"] = True
    state["state"] = g.STATE_VERIFY
    state["mode"] = g.MODE_SURGICAL
    state["pending_verification"] = [str(target)]
    state["distinct_read_paths"] = [str(target)]
    state["reads_since_mutation"] = 1
    g._save_all({"schema": g._RUNTIME_SCHEMA, "sessions": {"default": state}})
    monkeypatch.setattr(g, "_learned_rule_guard", lambda *args, **kwargs: {"allowed": True})
    monkeypatch.setattr(g, "_directive_guard", lambda *args, **kwargs: {"allowed": True})

    def snapshot(status):
        return {
            "ok": True,
            "master": {"effective_status": "ACTIVE"},
            "layers": [
                {
                    "layer_id": "core.path_inventory",
                    "kind": "CORE",
                    "effective_status": "ACTIVE",
                    "scope": {"type": "GLOBAL"},
                    "provenance": {"builtin": True},
                },
                {
                    "layer_id": "core.verify_recover",
                    "kind": "CORE",
                    "effective_status": status,
                    "scope": {"type": "GLOBAL"},
                    "provenance": {"builtin": True},
                },
            ],
            "leases": [],
        }

    monkeypatch.setattr(g, "harness_layers_snapshot", lambda session_id=None: snapshot("ACTIVE"))
    observed = g.preflight_action(
        "vps.edit_file",
        {"path": str(target), "old_string": "x", "new_string": "y"},
    )
    assert observed.allowed
    assert any("OFFENE_VERIFIKATION" in msg for msg in observed.guidance)

    monkeypatch.setattr(g, "harness_layers_snapshot", lambda session_id=None: snapshot("PAUSED"))
    allowed = g.preflight_action(
        "vps.edit_file",
        {"path": str(target), "old_string": "x", "new_string": "y"},
    )
    assert allowed.allowed
    assert allowed.action_node == g.NODE_SINGLE_EDIT


def test_core_layer_cannot_be_archived():
    with pytest.raises(ValueError, match="CORE-Bausteine duerfen nicht archiviert"):
        g._validate_layer_status_transition("CORE", "ARCHIVED")


def test_dynamic_layer_can_be_archived():
    g._validate_layer_status_transition("TASK", "ARCHIVED")
    g._validate_layer_status_transition("PROJECT", "ARCHIVED")
    g._validate_layer_status_transition("EPHEMERAL", "ARCHIVED")


@pytest.mark.parametrize(
    ("field_name", "overrides", "missing_label"),
    [
        ("title", {"title": ""}, "Titel"),
        ("purpose", {"purpose": ""}, "Zweck"),
        ("does_text", {"does_text": ""}, "Wirkung"),
        ("pause_effect", {"pause_effect": ""}, "Pausewirkung"),
    ],
)
def test_dynamic_layer_requires_human_description_before_db(field_name, overrides, missing_label):
    kwargs = {
        "layer_id": "project.explainable",
        "kind": "PROJECT",
        "title": "Erklaerbare Schicht",
        "purpose": "Zeigt, warum es die Schicht gibt.",
        "does_text": "Beschreibt ihre konkrete Wirkung.",
        "pause_effect": "Erklaert, was eine Pause veraendert.",
        "actor": "DANIEL_DASHBOARD",
        "reason": "Regressionstest.",
    }
    kwargs.update(overrides)
    with pytest.raises(ValueError, match=missing_label):
        g.harness_create_layer(**kwargs)


def test_full_activate_skips_archived_and_expired(monkeypatch):
    snapshot = {
        "layers": [
            {"layer_id": "core.master", "effective_status": "ACTIVE"},
            {"layer_id": "core.path_inventory", "effective_status": "PAUSED"},
            {"layer_id": "project.archived", "effective_status": "ARCHIVED"},
            {"layer_id": "task.expired", "effective_status": "EXPIRED"},
        ]
    }
    calls = []
    monkeypatch.setattr(g, "harness_layers_snapshot", lambda: snapshot)
    monkeypatch.setattr(
        g,
        "harness_layer_set",
        lambda layer_id, desired_status, **kwargs: calls.append((layer_id, desired_status, kwargs)) or snapshot,
    )

    g.harness_full_activate(actor="DANIEL_DASHBOARD", reason="Regressionstest.")

    assert [call[0] for call in calls] == ["core.master", "core.path_inventory"]
    assert all(call[1] == "ACTIVE" for call in calls)


def test_master_pause_disables_child_layer_effectively():
    snapshot = {
        "layers": [
            {"layer_id": "core.master", "effective_status": "PAUSED"},
            {"layer_id": "core.directives", "effective_status": "ACTIVE"},
        ]
    }
    assert g._layer_effectively_active(snapshot, "core.master") is False
    assert g._layer_effectively_active(snapshot, "core.directives") is False


@pytest.mark.parametrize(
    ("master_status", "action_graph_status"),
    [("PAUSED", "ACTIVE"), ("ACTIVE", "PAUSED")],
)
def test_paused_master_or_action_graph_makes_custom_classifier_advisory(
    monkeypatch, tmp_path, master_status, action_graph_status
):
    _set_runtime(monkeypatch, tmp_path)
    snapshot = {
        "layers": [
            {"layer_id": "core.master", "effective_status": master_status},
            {"layer_id": "core.action_graph", "effective_status": action_graph_status},
        ]
    }
    monkeypatch.setattr(g, "harness_layers_snapshot", lambda session_id=None: snapshot)

    decision = g.preflight_action(
        "something.convert",
        {"options": {"output_path": str(tmp_path / "unknown.bin")}},
    )

    assert decision.allowed is True
    assert decision.action_node == g.NODE_UNKNOWN_MUTATION


def test_experience_audit_redacts_secrets_and_payloads():
    original = {
        "path": "/root/werkraum/example.txt",
        "Authorization": "Bearer super-secret-token",
        "content": "private file body",
        "nested": {"access_token": "abc123", "reason": "kept"},
    }

    redacted = g._experience_audit_redact(original)
    encoded = json.dumps(redacted, ensure_ascii=False)

    assert redacted["path"] == original["path"]
    assert redacted["nested"]["reason"] == "kept"
    assert redacted["Authorization"]["reason"] == "secret_field"
    assert redacted["content"]["reason"] == "payload_field"
    assert redacted["nested"]["access_token"]["reason"] == "secret_field"
    assert "super-secret-token" not in encoded
    assert "private file body" not in encoded
    assert "abc123" not in encoded


def test_experience_audit_hashes_command_argv_and_large_strings():
    redacted = g._experience_audit_redact({
        "command": "python3 script.py --password hunter2",
        "argv": ["python3", "script.py", "--token", "abc"],
        "note": "x" * 1200,
    })

    assert redacted["command"]["reason"] == "payload_field"
    assert redacted["argv"]["reason"] == "command_argv"
    assert redacted["argv"]["items"] == 4
    assert redacted["note"]["reason"] == "large_string"


def test_directive_idempotency_serializes_same_session_key_before_lookup(monkeypatch):
    class FakeCursor:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params=None):
            self.calls.append((str(sql), params))

        def fetchone(self):
            raw_sha = g.hashlib.sha256(b"same").hexdigest()
            return ("d-existing", raw_sha, "SESSION")

    class FakeConnection:
        def __init__(self):
            self.autocommit = True
            self.cursor_obj = FakeCursor()
            self.committed = False
            self.closed = False

        def cursor(self):
            return self.cursor_obj

        def commit(self):
            self.committed = True

        def rollback(self):
            pass

        def close(self):
            self.closed = True

    conn = FakeConnection()
    monkeypatch.setattr(g, "_workflow_connection", lambda: conn)
    monkeypatch.setattr(g, "_ensure_directive_tables", lambda _conn: None)

    result = g._directive_persist_atomic({
        "raw_text": "same",
        "session_id": "session-a",
        "source_kind": "UNVERIFIED_MODEL_CLAIM",
        "idempotency_key": "retry-1",
    })

    assert result["deduplicated"] is True
    assert conn.committed is True
    assert "pg_advisory_xact_lock" in conn.cursor_obj.calls[0][0]
    assert "SELECT event_id,raw_sha256" in conn.cursor_obj.calls[1][0]


def test_workflow_runtime_fails_closed_without_postgres_even_if_json_exists(monkeypatch, tmp_path):
    runtime = tmp_path / "workflow.json"
    runtime.write_text(
        json.dumps({
            "schema": g._RUNTIME_SCHEMA,
            "sessions": {"default": g._default_session()},
            "revisions": {"default": 7},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(g, "_RUNTIME_PATH", runtime)
    monkeypatch.setattr(g, "_ALLOW_JSON_RUNTIME_FALLBACK", False)
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)

    with pytest.raises(RuntimeError, match="JSON-Spiegel ist keine Autoritaetsquelle"):
        g._load_all()


def test_workflow_runtime_json_fallback_requires_explicit_test_switch(monkeypatch, tmp_path):
    runtime = tmp_path / "workflow.json"
    expected = {
        "schema": g._RUNTIME_SCHEMA,
        "sessions": {"test": g._default_session()},
        "revisions": {"test": 3},
    }
    runtime.write_text(json.dumps(expected), encoding="utf-8")
    monkeypatch.setattr(g, "_RUNTIME_PATH", runtime)
    monkeypatch.setattr(g, "_ALLOW_JSON_RUNTIME_FALLBACK", True)
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)

    assert g._load_all() == expected


def test_workflow_runtime_save_fails_closed_without_postgres(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "_RUNTIME_PATH", tmp_path / "workflow.json")
    monkeypatch.setattr(g, "_ALLOW_JSON_RUNTIME_FALLBACK", False)
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)

    with pytest.raises(RuntimeError, match="JSON-Spiegel darf Produktions-State nicht ersetzen"):
        g._save_all({
            "schema": g._RUNTIME_SCHEMA,
            "sessions": {"default": g._default_session()},
            "revisions": {"default": 0},
        })


def test_directive_guard_fails_closed_when_database_is_unavailable(monkeypatch):
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)
    result = g._directive_guard("vps.edit_file", {"path": "/root/example.txt"}, "test-session")
    assert result["allowed"] is False
    assert result["policy_error"] == "database_unavailable"


def _directive_guard_reminder_probe(monkeypatch, reminder_rows):
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, *_args, **_kwargs):
            return None

        def fetchall(self):
            return list(reminder_rows)

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            return None

    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_directive_tables", lambda _conn: None)
    monkeypatch.setattr(
        g,
        "_matching_trusted_constraints",
        lambda *_args, **_kwargs: [{
            "directive_event_id": "d-required",
            "effect": "REQUIRE_REMINDER",
            "statement": "Vorher erinnern.",
            "action_pattern": "vps.edit_file",
            "target_pattern": "*",
        }],
    )
    monkeypatch.setattr(
        g,
        "_check_active_invariants",
        lambda *_args, **_kwargs: {"allowed": True, "violations": []},
    )
    return g._directive_guard(
        "vps.edit_file",
        {"path": "/root/example.txt"},
        "test-session",
    )


def test_directive_guard_require_reminder_blocks_without_matching_reminder(monkeypatch):
    result = _directive_guard_reminder_probe(monkeypatch, [])
    assert result["allowed"] is False
    assert result["policy_error"] == "required_reminder_missing"
    assert result["directives"] == ["d-required"]


def test_directive_guard_require_reminder_accepts_exact_matching_reminder(monkeypatch):
    result = _directive_guard_reminder_probe(
        monkeypatch,
        [("dr-ok", ["d-required"])],
    )
    assert result["allowed"] is True
    assert result["reminder_id"] == "dr-ok"


def test_directive_guard_require_reminder_rejects_wrong_directive_id(monkeypatch):
    result = _directive_guard_reminder_probe(
        monkeypatch,
        [("dr-wrong", ["d-something-else"])],
    )
    assert result["allowed"] is False
    assert result["policy_error"] == "required_reminder_missing"


def test_directive_reminder_surfaces_deterministic_remind_when_rag_fails(monkeypatch):
    captured = {}

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, _query, params=()):
            captured["params"] = params

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

        def close(self):
            return None

    monkeypatch.setattr(
        g,
        "directive_context",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("rag kaputt")),
    )
    monkeypatch.setattr(g, "_workflow_connection", lambda: FakeConnection())
    monkeypatch.setattr(g, "_ensure_directive_tables", lambda _conn: None)
    monkeypatch.setattr(
        g,
        "_matching_trusted_constraints",
        lambda *_args, **_kwargs: [{
            "directive_event_id": "d-remind",
            "effect": "REMIND",
            "statement": "Daran denken.",
            "action_pattern": "vps.edit_file",
            "target_pattern": "*",
        }],
    )

    result = g.directive_reminder(
        "vps.edit_file",
        {"path": "/root/example.txt"},
        session_id="test-session",
    )

    assert result["matched_constraints"][0]["directive_event_id"] == "d-remind"
    assert result["matched_constraints"][0]["effect"] == "REMIND"
    assert "rag kaputt" in result["rag_warning"]
    assert "d-remind" in json.loads(captured["params"][4])


def test_output_check_fails_closed_when_database_is_unavailable(monkeypatch):
    monkeypatch.setattr(g, "_workflow_connection", lambda: None)
    result = g.output_check("test", session_id="test-session")
    assert result["allowed"] is False
    assert result["policy_error"] == "database_unavailable"


def test_inline_interpreter_code_is_not_recorded_as_a_path():
    paths = g._portfolio_paths(
        {
            "cwd": str(g.CONTROL_PLANE_ROOT),
            "command": "python3 -c \"import pathlib; pathlib.Path('mcp_workflow_graph.py').read_text()\"",
        },
        "vps.shell",
    )
    assert paths == []


def test_live_version_binding_without_prior_full_read_and_stale_version_block(monkeypatch, tmp_path):
    real_guard = g.mutation_preconditions
    runtime = _set_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(g, "mutation_preconditions", real_guard)
    target = tmp_path / "fresh-target.txt"
    target.write_text("original", encoding="utf-8")
    layers = {"layers": [
        {"layer_id": "core.master", "effective_status": "ACTIVE"},
        {"layer_id": "core.read_before_mutate", "effective_status": "ACTIVE"},
    ]}
    monkeypatch.setattr(g, "harness_runtime_snapshot", lambda session_id=None: layers)

    no_prior_read = g.mutation_preconditions("vps.write_file", {"path": str(target)})
    assert no_prior_read["allowed"] is True
    assert no_prior_read["preconditions"]["target"]["sha256"] == g._file_sha256(str(target))

    state = json.loads(runtime.read_text(encoding="utf-8"))
    session = g._default_session()
    session["read_versions"] = {str(target): "0" * 64}
    state["sessions"]["default"] = session
    runtime.write_text(json.dumps(state), encoding="utf-8")

    stale = g.mutation_preconditions("vps.write_file", {"path": str(target)})
    assert stale["allowed"] is False
    assert "veraendert" in stale["reason"]


def test_paused_read_before_mutate_layer_removes_only_read_prerequisite(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    target = tmp_path / "existing.txt"
    target.write_text("a", encoding="utf-8")
    snapshot = {
        "layers": [
            {"layer_id": "core.master", "effective_status": "ACTIVE"},
            {"layer_id": "core.read_before_mutate", "effective_status": "PAUSED"},
            {"layer_id": "core.directives", "effective_status": "ACTIVE"},
            {"layer_id": "core.verify_recover", "effective_status": "ACTIVE"},
            {"layer_id": "core.path_inventory", "effective_status": "ACTIVE"},
            {"layer_id": "core.intent_mode", "effective_status": "ACTIVE"},
        ]
    }
    monkeypatch.setattr(g, "harness_layers_snapshot", lambda session_id=None: snapshot)

    decision = g.preflight_action(
        "vps.edit_file",
        {"path": str(target), "old_string": "a", "new_string": "b"},
    )
    assert decision.allowed is True
    assert decision.action_node == g.NODE_SINGLE_EDIT


def test_server_stale_sha_blocks_edit_at_mutation_edge(monkeypatch, tmp_path):
    import vps_mcp_server as srv

    target = tmp_path / "edge.txt"
    target.write_text("a", encoding="utf-8")
    monkeypatch.setattr(srv, "_vps_dateipfad_erlaubt", lambda _raw: target)

    result = srv.tool_edit_file({
        "path": str(target),
        "old_string": "a",
        "new_string": "b",
        "_harness_preconditions": {
            "target": {
                "path": str(target),
                "sha256": "0" * 64,
                "must_be_absent": False,
            }
        },
    })

    assert result["ok"] is False
    assert "HARNESS_PRECONDITION_BLOCK" in result["error"]
    assert target.read_text(encoding="utf-8") == "a"


def test_server_matching_sha_allows_atomic_edit(monkeypatch, tmp_path):
    import vps_mcp_server as srv

    target = tmp_path / "edge.txt"
    target.write_text("a", encoding="utf-8")
    monkeypatch.setattr(srv, "_vps_dateipfad_erlaubt", lambda _raw: target)
    expected_sha = srv._sha256_datei(target)

    result = srv.tool_edit_file({
        "path": str(target),
        "old_string": "a",
        "new_string": "b",
        "_harness_preconditions": {
            "target": {
                "path": str(target),
                "sha256": expected_sha,
                "must_be_absent": False,
            }
        },
    })

    assert result["ok"] is True
    assert result["data"]["atomic_replace"] is True
    assert target.read_text(encoding="utf-8") == "b"


def test_server_must_be_absent_blocks_raced_write(monkeypatch, tmp_path):
    import vps_mcp_server as srv

    target = tmp_path / "new.txt"
    target.write_text("someone-else", encoding="utf-8")
    monkeypatch.setattr(srv, "_vps_dateipfad_erlaubt", lambda _raw: target)

    result = srv.tool_write_file({
        "path": str(target),
        "content": "mine",
        "_harness_preconditions": {
            "target": {
                "path": str(target),
                "must_be_absent": True,
            }
        },
    })

    assert result["ok"] is False
    assert "HARNESS_PRECONDITION_BLOCK" in result["error"]
    assert target.read_text(encoding="utf-8") == "someone-else"


def test_server_stale_sha_blocks_delete_at_mutation_edge(monkeypatch, tmp_path):
    import vps_mcp_server as srv

    target = tmp_path / "delete.txt"
    target.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(srv, "_vps_dateiloeschpfad_erlaubt", lambda _raw: target)

    result = srv.tool_delete_path({
        "path": str(target),
        "_harness_preconditions": {
            "target": {
                "path": str(target),
                "sha256": "0" * 64,
                "must_be_absent": False,
            }
        },
    })

    assert result["ok"] is False
    assert "HARNESS_PRECONDITION_BLOCK" in result["error"]
    assert target.exists()


def test_runtime_build_snapshot_detects_disk_drift(monkeypatch, tmp_path):
    import vps_mcp_server as srv

    source = tmp_path / "loaded.py"
    source.write_text("version-one\n", encoding="utf-8")
    loaded_sha = srv._runtime_source_sha256(source)

    monkeypatch.setattr(srv, "_RUNTIME_SOURCE_PATHS", {"loaded.py": source})
    monkeypatch.setattr(srv, "_RUNTIME_LOADED_SOURCE_SHA256", {"loaded.py": loaded_sha})
    monkeypatch.setattr(srv, "_RUNTIME_BUILD_ID", "test-build")

    fresh = srv._runtime_build_snapshot()
    assert fresh["stale"] is False
    assert fresh["stale_sources"] == []
    assert fresh["loaded_source_sha256"]["loaded.py"] == loaded_sha

    source.write_text("version-two\n", encoding="utf-8")
    stale = srv._runtime_build_snapshot()
    assert stale["stale"] is True
    assert stale["stale_sources"] == ["loaded.py"]
    assert stale["disk_source_sha256"]["loaded.py"] != loaded_sha


def test_explicit_mcp_pytest_without_control_plane_is_narrowly_scoped(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    cwd = str(g.CONTROL_PLANE_ROOT)
    safe = "python3 -m pytest -q tests/test_mcp_action_graph.py"
    assert g._explicit_mcp_regression_test("vps.shell", {"cwd": cwd, "command": safe})
    assert not g._explicit_mcp_regression_test("vps.shell", {
        "cwd": "/root/werkraum", "command": safe,
    })

    for unsafe in (
        "python3 -m pytest -q tests/test_mcp_action_graph.py tests/test_mcp_workflow_graph.py",
        "python3 -m pytest -q tests/test_mcp_action_graph.py; touch /tmp/unsafe",
        "python3 -m pytest -q tests/does_not_exist.py",
        "python3 -m pytest -q tests/test_mcp_action_graph.py --capture=no",
        "python3 -c 'print(1)'",
        "python3 -m pytest -q tests/test_$(touch /tmp/unsafe).py",
    ):
        assert not g._explicit_mcp_regression_test(
            "vps.shell", {"cwd": cwd, "command": unsafe}
        ), unsafe


def test_scoped_mcp_pytest_and_general_shell_are_both_allowed(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    cwd = str(g.CONTROL_PLANE_ROOT)
    allowed = g.preflight_action(
        "vps.shell",
        {"cwd": cwd, "command": "python3 -m pytest -q tests/test_mcp_action_graph.py"},
    )
    assert allowed.allowed is True
    assert allowed.action_node == g.NODE_SHELL_AUTOMATION

    general = g.preflight_action(
        "vps.shell",
        {"cwd": cwd, "command": "python3 -c 'print(1)'"},
    )
    assert general.allowed is True
    assert general.action_node == g.NODE_SHELL_AUTOMATION


def test_archive_inspection_and_bulk_shell_use_different_observable_nodes(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    cwd = str(g.CONTROL_PLANE_ROOT)
    listing = g.preflight_action(
        "vps.shell", {"cwd": cwd, "command": "unzip -l archive.zip"}
    )
    bulk = g.preflight_action(
        "vps.shell", {"cwd": cwd, "command": "unzip -o archive.zip"}
    )
    assert listing.allowed
    assert listing.action_node == g.NODE_SHELL_READ
    assert bulk.allowed
    assert bulk.action_node == g.NODE_BULK_MUTATION


def test_mcp_pytest_does_not_mark_test_source_as_modified(monkeypatch, tmp_path):
    _set_runtime(monkeypatch, tmp_path)
    args = {
        "cwd": str(g.CONTROL_PLANE_ROOT),
        "command": "python3 -m pytest -q tests/test_mcp_action_graph.py",
    }
    decision = g.preflight_action("vps.shell", args)
    assert decision.allowed is True
    g.record_outcome("vps.shell", args, decision, {"ok": True, "data": {"returncode": 0}})
    state = g.graph_snapshot()["runtime"]
    assert state["pending_verification"] == []
    assert state["state"] == g.STATE_MANUAL_DISCOVERY


