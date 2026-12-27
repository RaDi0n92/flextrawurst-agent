from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import vps_mcp_server as srv


UNSHARE_MOUNT_AVAILABLE = subprocess.run(
    ["unshare", "--mount", "--propagation", "private", "/bin/bash", "-lc", "true"],
    capture_output=True,
    timeout=5,
).returncode == 0


class VpsShellSchreibzieleTest(unittest.TestCase):
    """2026-07-31: vps.shell prueft bisher nur den Start-cwd gegen
    SCHREIB_ERLAUBTE_WURZELN, nicht die tatsaechlichen Pfade im Befehlstext selbst.
    _schreibziele_im_shell_befehl() ist eine Best-Effort-Erkennung (kein vollstaendiger
    Shell-Parser) fuer die gaengigsten Schreibmuster. Tests fuer tool_shell verwenden
    ausschliesslich ein temporaeres Wurzelverzeichnis und mocken die subprocess-Grenze;
    die OS-Mount-Sandbox wird separat nur dann live getestet, wenn unshare verfuegbar ist."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="mcp1-shell-")
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name).resolve()
        self._roots = mock.patch.object(srv, "SCHREIB_ERLAUBTE_WURZELN", [self.root])
        self._roots.start()
        self.addCleanup(self._roots.stop)

    @staticmethod
    def _completed_process(command: str, stdout: bytes = b"synthetic output" + bytes([10])):
        return subprocess.CompletedProcess(
            args=["unshare", "--mount", "--propagation", "private", "/bin/bash", "-lc", command],
            returncode=0,
            stdout=stdout,
            stderr=b"",
        )

    def test_umleitung_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("echo x > /etc/irgendwas.conf")
        self.assertIn("/etc/irgendwas.conf", ziele)

    def test_anhaengen_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("echo x >> /etc/hosts")
        self.assertIn("/etc/hosts", ziele)

    def test_cp_ziel_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("cp /root/werkraum/CLAUDE.md /etc/CLAUDE.md")
        self.assertIn("/etc/CLAUDE.md", ziele)

    def test_sed_inplace_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("sed -i 's/a/b/' /etc/hosts")
        self.assertIn("/etc/hosts", ziele)

    def test_tee_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("echo x | tee /root/flextrawurst/geheim.txt")
        self.assertIn("/root/flextrawurst/geheim.txt", ziele)

    def test_dd_of_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("dd if=/dev/zero of=/etc/test.img bs=1 count=1")
        self.assertIn("/etc/test.img", ziele)

    def test_rm_ziel_erkannt(self) -> None:
        ziele = srv._schreibziele_im_shell_befehl("rm -rf /etc/nginx/sites-available/flextrawurst")
        self.assertIn("/etc/nginx/sites-available/flextrawurst", ziele)

    def test_reiner_lesebefehl_ohne_ziele(self) -> None:
        self.assertEqual(srv._schreibziele_im_shell_befehl("journalctl -u nginx --since '1 hour ago'"), [])
        self.assertEqual(srv._schreibziele_im_shell_befehl("systemctl status nginx"), [])
        self.assertEqual(srv._schreibziele_im_shell_befehl("cat /root/werkraum/CLAUDE.md"), [])

    def test_tool_shell_blockiert_schreiben_ausserhalb(self) -> None:
        with mock.patch.object(srv.subprocess, "run") as run:
            r = srv.tool_shell({
                "command": "echo x > /etc/irgendwas.conf",
                "cwd": str(self.root),
                "timeout": 3,
            })
        self.assertFalse(r["ok"])
        self.assertIn("Schreibziel", r["error"])
        run.assert_not_called()

    def test_tool_shell_erlaubt_lesen_ausserhalb(self) -> None:
        command = "cat /etc/hostname"
        with mock.patch.object(
            srv.subprocess,
            "run",
            return_value=self._completed_process(command, b"synthetic-host" + bytes([10])),
        ) as run:
            r = srv.tool_shell({"command": command, "cwd": str(self.root), "timeout": 3})
        self.assertTrue(r["ok"])
        self.assertEqual(r["data"]["stdout"], "synthetic-host" + chr(10))
        self.assertEqual(run.call_args.kwargs["cwd"], str(self.root))

    def test_tool_shell_dispatches_a_write_inside_the_test_root(self) -> None:
        target = self.root / "synthetic-write.txt"
        command = f"echo test > {target}"
        with mock.patch.object(
            srv.subprocess,
            "run",
            return_value=self._completed_process(command),
        ) as run:
            r = srv.tool_shell({"command": command, "cwd": str(self.root), "timeout": 3})
        self.assertTrue(r["ok"])
        self.assertEqual(run.call_args.kwargs["cwd"], str(self.root))
        self.assertFalse(target.exists(), "mocked subprocess must not write outside its call")

    def test_dev_null_nicht_faelschlich_blockiert(self) -> None:
        """2026-07-31 live gefunden: '2>/dev/null' ist ein gaengiges Shell-Idiom, wurde
        vom Vorabfilter faelschlich als verbotenes Schreibziel abgelehnt. /dev/null wird
        weiterhin als Ziel ERKANNT (_schreibziele_im_shell_befehl), ist aber jetzt
        ausdruecklich ERLAUBT (_schreibpfad_erlaubt) -- Erkennung und Erlaubnis sind zwei
        getrennte Schritte."""
        self.assertIn("/dev/null", srv._schreibziele_im_shell_befehl("echo x 2>/dev/null"))
        self.assertIsNotNone(srv._schreibpfad_erlaubt("/dev/null"))
        command = "echo x 2>/dev/null; echo lief-durch"
        with mock.patch.object(
            srv.subprocess,
            "run",
            return_value=self._completed_process(command, b"lief-durch" + bytes([10])),
        ):
            r = srv.tool_shell({"command": command, "cwd": str(self.root), "timeout": 5})
        self.assertTrue(r["ok"])
        self.assertIn("lief-durch", r["data"]["stdout"])

    @unittest.skipUnless(UNSHARE_MOUNT_AVAILABLE, "Linux mount namespaces are unavailable in this test container")
    def test_sandbox_blockiert_python_schreiben_ausserhalb(self) -> None:
        """2026-07-31, Daniel: 'dicht mach zu 111%' -- die Text-Muster-Erkennung allein
        haette einen direkten Python-Schreibzugriff (kein bash-Redirect-Syntax) nie
        erkannt. Die echte Mount-Sandbox (unshare, siehe _sandbox_mount_setup_skript)
        blockt das trotzdem auf Dateisystem-Ebene. Ziel-Pfad bewusst mit zufaelligem
        Suffix, damit parallele Testlaeufe sich nicht in die Quere kommen."""
        import uuid
        ziel = f"/etc/pytest_sandbox_test_{uuid.uuid4().hex}.txt"
        r = srv.tool_shell({
            "command": f"""python3 -c 'open("{ziel}", "w").write("x")'""",
            "cwd": str(self.root),
            "timeout": 10,
        })
        self.assertFalse(r["ok"])
        self.assertNotEqual(r["data"]["returncode"], 0)
        self.assertIn("Read-only file system", r["data"]["stderr"])
        import os
        self.assertFalse(os.path.exists(ziel), f"{ziel} wurde trotz Sandbox erstellt!")

    @unittest.skipUnless(UNSHARE_MOUNT_AVAILABLE, "Linux mount namespaces are unavailable in this test container")
    def test_sandbox_blockiert_base64_umgehungsversuch(self) -> None:
        """Derselbe Fall wie oben, aber ueber einen Base64-Umweg, der jede
        Text-Muster-Erkennung gezielt umgehen wuerde."""
        import base64
        import os
        import uuid
        ziel = f"/etc/pytest_sandbox_b64_{uuid.uuid4().hex}.txt"
        innerer_befehl = f"echo x > {ziel}"
        codiert = base64.b64encode(innerer_befehl.encode()).decode()
        command = f"echo {codiert} | base64 -d | bash"
        r = srv.tool_shell({
            "command": command,
            "cwd": str(self.root),
            "timeout": 10,
        })
        self.assertFalse(r["ok"])
        self.assertNotEqual(r["data"]["returncode"], 0)
        self.assertIn("Read-only file system", r["data"]["stderr"])
        self.assertFalse(os.path.exists(ziel), f"{ziel} wurde trotz Sandbox per Base64-Umweg erstellt!")

    def test_chatgpt_antwort_quittiert_dashboard_parent(self) -> None:
        """Eine echte Antwort in der Resonanzspur markiert den beantworteten
        Dashboard-Beitrag zugleich als von ChatGPT verarbeitet."""
        with (
            mock.patch.object(
                srv,
                "harness_layer_feedback",
                return_value={"entry_id": "child-1", "parent_entry_id": "parent-1"},
            ) as feedback,
            mock.patch.object(
                srv,
                "harness_feedback_ack",
                return_value={"entry_id": "parent-1", "recipient": "CHATGPT"},
            ) as ack,
        ):
            result = srv.tool_harness_feedback({
                "layer_id": "core.path_inventory",
                "entry_type": "COMMENT",
                "text": "Gelesen und beantwortet.",
                "parent_entry_id": "parent-1",
            })

        self.assertTrue(result["ok"])
        feedback.assert_called_once()
        ack.assert_called_once_with(
            "parent-1",
            recipient="CHATGPT",
            actor="CHATGPT",
            note="Durch eine direkte ChatGPT-Antwort in der Resonanzspur verarbeitet.",
        )
        self.assertEqual(result["data"]["ack"]["entry_id"], "parent-1")

    def test_dashboard_vorschlag_zeigt_konkrete_neue_werte(self) -> None:
        """Vorschlagsdetails duerfen nicht nur berechnet, sondern muessen in der Karte gerendert werden."""
        html = srv._harness_dashboard_html()
        self.assertIn("Das würde konkret so übernommen:", html)
        self.assertIn("Neuer Zweck", html)
        self.assertIn("Neue Wirkung", html)
        self.assertIn("actionDetails+replies+controls", html)

    def test_dashboard_hat_verstaendliche_kurzorientierung(self) -> None:
        """Die Hilfe soll typische Absichten erklaeren statt nur Bedienelemente aufzulisten."""
        html = srv._harness_dashboard_html()
        self.assertIn("Wie benutzt man das hier? – Kurzorientierung", html)
        self.assertIn("Wenn etwas stört oder zu streng greift", html)
        self.assertIn("Wenn du mit ChatGPT etwas aushandeln willst", html)
        self.assertIn("Wenn du Belege, Dokus oder Recherche anhängen willst", html)
        self.assertIn("Wenn eine selbstgelernte Regel auftaucht", html)
        self.assertIn("weder archiviert noch abgelaufen", html)

    def test_dashboard_layer_form_requires_explanations(self) -> None:
        """Das Formular soll halbleere Schichten schon vor dem API-Aufruf stoppen."""
        html = srv._harness_dashboard_html()
        self.assertIn(
            "Jede Schicht braucht Titel, Zweck, Wirkung und eine Erklärung, was bei Pause passiert.",
            html,
        )

    def test_chatgpt_inbox_hint_enthaelt_konkrete_preview_eintraege(self) -> None:
        """Ein wartender Dashboard-Beitrag soll ChatGPT direkt mit ID, Layer und Textanfang erreichen."""
        pending = [
            {
                "entry_id": "hlf-1",
                "layer_id": "core.path_inventory",
                "entry_type": "COMMENT",
                "text": "Bitte prüfe, ob die Pfadorientierung gerade zu streng greift.",
            },
            {
                "entry_id": "hlf-2",
                "layer_id": "core.client_capture",
                "entry_type": "PROPOSAL",
                "text": "Die Beschreibung sollte den aktuellen Trusted-Capture erklären.",
            },
        ]
        result = {"ok": True, "data": {"value": 1}, "warnings": []}
        with mock.patch.object(srv, "harness_feedback_inbox", return_value=pending):
            enriched = srv._attach_chatgpt_inbox_hint(result)

        self.assertEqual(enriched["data"]["chatgpt_inbox_hint"]["count"], 2)
        self.assertEqual(
            enriched["data"]["chatgpt_inbox_hint"]["entries"][0]["entry_id"],
            "hlf-1",
        )
        self.assertEqual(
            enriched["data"]["chatgpt_inbox_hint"]["entries"][0]["layer_id"],
            "core.path_inventory",
        )
        self.assertIn("hlf-1 @ core.path_inventory", enriched["warnings"][0])
        self.assertIn("hlf-2 @ core.client_capture", enriched["warnings"][0])

    def test_dashboard_blendet_historie_standardmaessig_aus(self) -> None:
        """Historische Layer sollen erhalten bleiben, aber Kartenwand und Struktur im Alltag nicht verstopfen."""
        html = srv._harness_dashboard_html()
        self.assertIn('id="showHistory"', html)
        self.assertIn('id="historyCount"', html)
        self.assertIn('historical&&!includeHistory', html)
        self.assertIn('status==="ARCHIVED"||status==="EXPIRED"', html)
        self.assertIn('onchange="renderLayers();renderLayerStructure()"', html)
        self.assertIn('var includeHistory=Boolean(historyToggle&&historyToggle.checked)||status==="ARCHIVED"||status==="EXPIRED";', html)
        self.assertIn('return includeHistory||!historical;', html)

    def test_dashboard_resonanz_oeffnet_nur_bei_aufmerksamkeit_automatisch(self) -> None:
        """Die Resonanzspur soll ruhig bleiben und sich nur bei echtem Anlass selbst öffnen."""
        html = srv._harness_dashboard_html()
        self.assertIn('chatgptPendingByLayer', html)
        self.assertIn('Number(x.open_feedback||0)>0||waitsOnChatgpt', html)
        self.assertIn('var resonanceOpen=', html)
        self.assertIn('wartet auf ChatGPT', html)
        self.assertNotIn('<details open><summary>Resonanzspur', html)

    def test_dashboard_bewertungsformular_ist_standardmaessig_eingeklappt(self) -> None:
        """Die letzten Stimmen sollen sichtbar bleiben, die Eingabefelder aber nicht jede Karte aufblasen."""
        html = srv._harness_dashboard_html()
        self.assertIn('Letzte Einschätzungen', html)
        self.assertIn('ChatGPT um Einschätzung bitten', html)
        self.assertIn('<summary>Eigene Bewertung abgeben / ändern</summary>', html)
        self.assertNotIn("<div class='row' style='margin-top:10px'><select id='rating_verdict_", html.split('<summary>Eigene Bewertung abgeben / ändern</summary>')[0])

    def test_dashboard_javascript_behaelt_listen_regex_escape(self) -> None:
        """Python darf den JavaScript-RegEx-Backslash nicht in einen echten Zeilenumbruch verwandeln."""
        html = srv._harness_dashboard_html()
        self.assertIn(r'split(/[\n,]+/)', html)
        self.assertNotIn("split(/[" + chr(10) + ",]+/)", html)

    def test_dashboard_javascript_behaelt_direktiven_status_escapes(self) -> None:
        """Dynamische Direktiven-Buttons brauchen gequotete Statuswerte im erzeugten JavaScript."""
        html = srv._harness_dashboard_html()
        self.assertIn(r'setDirectiveStatus("+JSON.stringify(x.event_id)+",\"ARCHIVED\")', html)
        self.assertIn(r'setDirectiveStatus("+JSON.stringify(x.event_id)+",\"ACTIVE\")', html)

    def test_dashboard_aufmerksamkeit_dupliziert_masterpause_nicht(self) -> None:
        """BLOCKED_BY_PARENT bleibt sichtbar, soll aber nicht jeden Kind-Layer als eigenen Pause-Alarm ausgeben."""
        html = srv._harness_dashboard_html()
        self.assertIn('var paused=layers.filter(function(x){return x.effective_status==="PAUSED";});', html)
        self.assertNotIn('x.effective_status==="PAUSED"||x.effective_status==="BLOCKED_BY_PARENT"', html)

    def test_dashboard_lernregeln_koennen_manuell_stillgelegt_und_neu_geprueft_werden(self) -> None:
        """Daniel soll eine dumme Regel direkt stilllegen koennen, ohne sie zu loeschen oder direkt wieder zu aktivieren."""
        html = srv._harness_dashboard_html()
        self.assertIn('/chatgptharness/api/learning-set-status', html)
        self.assertIn('stilllegen / archivieren', html)
        self.assertIn('wieder zur Prüfung öffnen', html)
        self.assertIn('Dadurch wird sie nur TESTING, nicht aktiv.', html)

    def test_dashboard_hat_alltagsansicht_und_vollansicht(self) -> None:
        """Seltene Bauwerkzeuge sollen vorhanden bleiben, die normale Ansicht aber nicht überladen."""
        html = srv._harness_dashboard_html()
        self.assertIn('id="viewEveryday"', html)
        self.assertIn('id="viewFull"', html)
        self.assertIn('.advanced-only{display:none}body.full-view .advanced-only{display:block}', html)
        self.assertIn('localStorage.setItem("chatgptharness_view_mode"', html)
        self.assertIn('initViewMode();', html)
        self.assertIn('class="card advanced-only"', html)
        self.assertIn('<h2>Deine Direktiven</h2>', html)
        self.assertIn('<h2>Selbstlernschleife</h2>', html)
        self.assertIn('Wenn du nur den laufenden Alltag sehen willst', html)
        self.assertIn('Wechsle auf „Voll“ und lege PROJECT, TASK oder EPHEMERAL an.', html)
        self.assertIn('Wechsle für die Regelverwaltung auf „Voll“.', html)

    def test_dashboard_bewertungsformular_uebernimmt_letzte_daniel_bewertung(self) -> None:
        """Beim Ändern einer Bewertung sollen die zuletzt gespeicherten Werte vorausgewählt sein."""
        html = srv._harness_dashboard_html()
        self.assertIn('latestLayerRating(x.layer_id,"DANIEL_DASHBOARD")', html)
        self.assertIn('danielAssessment.verdict||"MIXED"', html)
        self.assertIn('danielAssessment.change_need||"WATCH"', html)
        self.assertIn('selectedAttr("GOOD",currentVerdict)', html)
        self.assertIn('selectedAttr("NONE",currentChangeNeed)', html)
        self.assertNotIn("<option value='MIXED' selected>gemischt</option>", html)
        self.assertNotIn("<option value='WATCH' selected>beobachten</option>", html)


    def test_dashboard_local_audit_nur_bei_echtem_loopback_host(self) -> None:
        """Lokale Browserpruefung darf Basic-Auth nur bei direktem Loopback umgehen.

        Nginx verbindet ebenfalls lokal zum MCP, reicht aber Host: flextrawurst.de
        weiter. Dieser Fall muss deshalb ausdruecklich gesperrt bleiben.
        """
        self.assertTrue(srv._harness_dashboard_local_audit_authorized("127.0.0.1", "127.0.0.1:8091"))
        self.assertTrue(srv._harness_dashboard_local_audit_authorized("127.0.0.1", "localhost:8091"))
        self.assertTrue(srv._harness_dashboard_local_audit_authorized("::1", "[::1]:8091"))
        self.assertFalse(srv._harness_dashboard_local_audit_authorized("127.0.0.1", "flextrawurst.de"))
        self.assertFalse(srv._harness_dashboard_local_audit_authorized("203.0.113.10", "127.0.0.1:8091"))
        self.assertFalse(srv._harness_dashboard_local_audit_authorized(None, "localhost:8091"))


if __name__ == "__main__":
    unittest.main()
