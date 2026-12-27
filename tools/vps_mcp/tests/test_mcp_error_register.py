from __future__ import annotations

import stat
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_error_register import (  # noqa: E402
    ErrorRegisterError,
    begin_reply_gate,
    stop_check,
)


class ErrorRegisterTests(unittest.TestCase):
    REVIEWED = ["error"]
    COVERAGE_10 = "last_10"
    COVERAGE_SHORT = "all_available_below_10"

    def _window(self):
        window = [
            {
                "turn_id": f"turn-{index}",
                "user_input": f"Testeingabe {index}",
                "assistant_output": f"Testantwort {index}",
            }
            for index in range(1, 11)
        ]
        window[8] = {
            "turn_id": "turn-9",
            "user_input": "Du hast den zweiten Punkt übersehen.",
            "assistant_output": "Antwort ohne den angeforderten zweiten Punkt.",
        }
        window[9] = {
            "turn_id": "turn-10",
            "user_input": "Das irritiert mich, weil der Fehler wiederholt wurde.",
            "assistant_output": (
                "Das war mein Fehler. Hier ist der korrigierte Inhalt."
            ),
        }
        return window

    def _findings(self):
        return [
            {
                "category": "error",
                "source": "von ChatGPT",
                "summary": "Die Antwort ließ den ausdrücklich verlangten zweiten Punkt aus.",
                "status": "resolved",
                "turn_id": "turn-10",
                "evidence": [
                    {
                        "turn_id": "turn-9",
                        "speaker": "user",
                        "excerpt": "Du hast den zweiten Punkt übersehen.",
                    },
                    {
                        "turn_id": "turn-10",
                        "speaker": "assistant",
                        "excerpt": "Das war mein Fehler.",
                    },
                ],
            }
        ]

    def test_start_gate_is_read_only_and_returns_one_use_token(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / "register"
            result = begin_reply_gate(
                "session-1",
                "Die aktuelle Eingabe",
                source_surface="ChatGPT",
                root=root,
            )
            self.assertFalse(root.exists())
            self.assertTrue(result["gate_token"])
            self.assertEqual(result["window_turn_limit"], 10)
            self.assertFalse(result["register_exists"])
            self.assertEqual(result["known_findings"], [])
            self.assertIn("keine Datei geschrieben", result["side_effects"])

    def test_stop_checks_ten_pairs_and_deduplicates_existing_findings(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            window = self._window()
            gate = begin_reply_gate(
                "session-2",
                window[-1]["user_input"],
                root=root,
            )
            with self.assertRaisesRegex(ErrorRegisterError, "window_coverage"):
                stop_check(
                    "session-2",
                    gate["gate_token"],
                    window,
                    [],
                    window_coverage=self.COVERAGE_SHORT,
                    reviewed_categories=self.REVIEWED,
                    root=root,
                )
            first = stop_check(
                "session-2",
                gate["gate_token"],
                window,
                self._findings(),
                reviewed_categories=self.REVIEWED,
                window_coverage=self.COVERAGE_10,
                root=root,
                include_markdown=True,
            )
            path = Path(first["register_path"])
            markdown = first["register_markdown"]
            self.assertEqual(first["window_turn_count"], 10)
            self.assertEqual(first["window_coverage"], self.COVERAGE_10)
            self.assertTrue(first["gate_consumed"])
            self.assertTrue(first["current_input_matched_gate"])
            self.assertEqual(first["new_findings_written"], 1)
            self.assertEqual(first["reviewed_categories"], ["error"])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertIn("Fehlerquelle: von ChatGPT", markdown or "")
            self.assertNotIn("Irritation", markdown or "")
            self.assertNotIn("- Belegstellen:", markdown or "")
            self.assertNotIn("Das war mein Fehler.", markdown or "")
            self.assertNotIn("Testeingabe 1", markdown or "")

            known_gate = begin_reply_gate(
                "session-2",
                window[-1]["user_input"],
                root=root,
            )
            self.assertEqual(len(known_gate["known_findings"]), 1)
            duplicate = stop_check(
                "session-2",
                known_gate["gate_token"],
                window,
                self._findings(),
                reviewed_categories=self.REVIEWED,
                window_coverage=self.COVERAGE_10,
                root=root,
            )
            self.assertEqual(duplicate["new_findings_written"], 0)
            self.assertEqual(duplicate["duplicates_or_already_logged"], 1)
            final_markdown = path.read_text(encoding="utf-8")
            self.assertEqual(final_markdown.count("<!-- error-register-finding:"), 1)

    def test_stop_rejects_a_different_current_input(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            gate = begin_reply_gate("session-3", "Eingabe A", root=root)
            with self.assertRaisesRegex(ErrorRegisterError, "stimmt nicht"):
                stop_check(
                    "session-3",
                    gate["gate_token"],
                    [
                        {
                            "turn_id": "turn-1",
                            "user_input": "Eingabe B",
                            "assistant_output": "Antwortentwurf",
                        }
                    ],
                    [],
                    reviewed_categories=self.REVIEWED,
                    window_coverage=self.COVERAGE_SHORT,
                    root=root,
                )

    def test_stop_rejects_missing_gate_and_nonverbatim_evidence(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            window = [
                {
                    "turn_id": "turn-1",
                    "user_input": "Aktuelle Eingabe",
                    "assistant_output": "Das war mein Fehler.",
                }
            ]
            with self.assertRaisesRegex(ErrorRegisterError, "Kein offenes Antwort-Gate"):
                stop_check("session-4", "missing", window, [], reviewed_categories=self.REVIEWED, window_coverage=self.COVERAGE_SHORT, root=root)

            gate = begin_reply_gate("session-4", window[0]["user_input"], root=root)
            bad = [
                {
                    "category": "error",
                    "source": "Tool: VPS MCP",
                    "summary": "Beleg fehlt.",
                    "evidence": [
                        {
                            "turn_id": "turn-1",
                            "speaker": "user",
                            "excerpt": "Dieser Wortlaut steht nicht in der Eingabe.",
                        }
                    ],
                }
            ]
            with self.assertRaisesRegex(ErrorRegisterError, "kommt nicht wortgetreu"):
                stop_check("session-4", gate["gate_token"], window, bad, reviewed_categories=self.REVIEWED, window_coverage=self.COVERAGE_SHORT, root=root)

    def test_gate_token_is_single_use(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            window = [
                {
                    "turn_id": "turn-1",
                    "user_input": "Aktuelle Eingabe",
                    "assistant_output": "Kurzer Entwurf.",
                }
            ]
            gate = begin_reply_gate("session-5", window[0]["user_input"], root=root)
            stop_check("session-5", gate["gate_token"], window, [], reviewed_categories=self.REVIEWED, window_coverage=self.COVERAGE_SHORT, root=root)
            with self.assertRaisesRegex(ErrorRegisterError, "Kein offenes Antwort-Gate"):
                stop_check("session-5", gate["gate_token"], window, [], reviewed_categories=self.REVIEWED, window_coverage=self.COVERAGE_SHORT, root=root)


if __name__ == "__main__":
    unittest.main()
