from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mcp_error_register
from mcp_error_register import ErrorRegisterError
from mcp_skill_script_runner import SkillScriptRunnerError, run_registered_script


class SkillScriptRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = TemporaryDirectory()
        self._previous_root = mcp_error_register.ERROR_REGISTER_ROOT
        mcp_error_register.ERROR_REGISTER_ROOT = Path(self._temporary.name)

    def tearDown(self) -> None:
        mcp_error_register.ERROR_REGISTER_ROOT = self._previous_root
        self._temporary.cleanup()

    def test_registered_start_and_stop_scripts_share_the_same_gate_state(self) -> None:
        session_id = "runner-test"
        current_input = "Aktuelle Testeingabe"
        draft = "Geprüfter Testentwurf"

        started = run_registered_script(
            "error_register_start",
            {
                "session_id": session_id,
                "current_user_input": current_input,
                "source_surface": "runner-test",
            },
        )
        gate = started["result"]
        self.assertTrue(gate["gate_token"])
        self.assertFalse(gate["register_exists"])

        stopped = run_registered_script(
            "error_register_stop",
            {
                "session_id": session_id,
                "gate_token": gate["gate_token"],
                "conversation_window": [
                    {
                        "turn_id": "turn-1",
                        "user_input": current_input,
                        "assistant_output": draft,
                    }
                ],
                "window_coverage": "all_available_below_10",
                "findings": [],
                "reviewed_categories": ["error"],
                "source_surface": "runner-test",
                "include_markdown": True,
            },
        )
        result = stopped["result"]
        self.assertTrue(result["gate_consumed"])
        self.assertTrue(result["current_input_matched_gate"])
        self.assertEqual(result["draft_sha256"], hashlib.sha256(draft.encode()).hexdigest())
        self.assertIn("## Feststellungen", result["register_markdown"])
        self.assertNotIn(current_input, result["register_markdown"])

    def test_stop_rejects_an_input_that_changed_after_start(self) -> None:
        gate = run_registered_script(
            "error_register_start",
            {
                "session_id": "runner-mismatch",
                "current_user_input": "Start-Eingabe",
            },
        )["result"]

        with self.assertRaisesRegex(ErrorRegisterError, "stimmt nicht"):
            run_registered_script(
                "error_register_stop",
                {
                    "session_id": "runner-mismatch",
                    "gate_token": gate["gate_token"],
                    "conversation_window": [
                        {
                            "turn_id": "turn-1",
                            "user_input": "Andere Eingabe",
                            "assistant_output": "Entwurf",
                        }
                    ],
                    "window_coverage": "all_available_below_10",
                    "findings": [],
                    "reviewed_categories": ["error"],
                },
            )

    def test_unknown_script_id_is_rejected(self) -> None:
        with self.assertRaisesRegex(SkillScriptRunnerError, "Unbekanntes Skript"):
            run_registered_script("arbitrary", {})

    def test_unregistered_arguments_are_rejected_before_script_execution(self) -> None:
        with self.assertRaisesRegex(SkillScriptRunnerError, "nicht freigegeben"):
            run_registered_script(
                "error_register_start",
                {
                    "session_id": "runner-extra",
                    "current_user_input": "Eingabe",
                    "command": "echo unsafe",
                },
            )

    def test_non_object_arguments_are_rejected(self) -> None:
        with self.assertRaisesRegex(SkillScriptRunnerError, "JSON-Objekt"):
            run_registered_script("error_register_start", [])
