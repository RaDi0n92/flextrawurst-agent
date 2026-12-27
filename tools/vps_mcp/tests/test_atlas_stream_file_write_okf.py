from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

import vps_mcp_server as srv


class AtlasStreamFileWriteOkfTest(unittest.TestCase):
    """Prueft OKF-Frontmatter ausschliesslich in einem temporaeren Mitschrift-Root."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="mcp1-okf-")
        self.addCleanup(self._temporary.cleanup)
        self._actor = mock.patch.dict(os.environ, {"FLEXTRAWURST_ACTION_ACTOR": "claude-code"})
        self._actor.start()
        self.addCleanup(self._actor.stop)
        self._root = mock.patch.object(srv, "_AI_STREAM_EINGANG_ROOT", Path(self._temporary.name))
        self._root.start()
        self.addCleanup(self._root.stop)
        self._vector = mock.patch.object(srv, "atlas_vektor_index_aktualisieren")
        self._vector.start()
        self.addCleanup(self._vector.stop)

    def _schreibe(self, **kwargs) -> dict:
        return srv.tool_atlas_stream_file_write(kwargs)

    def test_frontmatter_pflichtfelder_vorhanden(self) -> None:
        r = self._schreibe(kategorie="notizen", dateiname="okf_pflichttest.md", inhalt="Inhalt.\n")
        self.assertTrue(r["ok"])
        text = Path(r["data"]["pfad"]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter_text = text.split("---\n", 2)[1]
        frontmatter = yaml.safe_load(frontmatter_text)
        self.assertEqual(frontmatter["type"], "Notiz")
        self.assertIn("claude", frontmatter["tags"])
        self.assertEqual(frontmatter["generated"]["by"], "claude")
        self.assertEqual(frontmatter["status"], "draft")
        self.assertTrue(text.endswith("Inhalt.\n"))

    def test_optionale_felder_uebernommen(self) -> None:
        r = self._schreibe(
            kategorie="konzepte", dateiname="okf_optionaltest.md", inhalt="X\n",
            titel="Mein Titel", beschreibung="Meine Beschreibung", tags=["extra"],
            status="stable", ressource="https://example.org", verlaeuft_am="2027-01-01",
        )
        self.assertTrue(r["ok"])
        frontmatter = yaml.safe_load(Path(r["data"]["pfad"]).read_text(encoding="utf-8").split("---\n", 2)[1])
        self.assertEqual(frontmatter["title"], "Mein Titel")
        self.assertEqual(frontmatter["description"], "Meine Beschreibung")
        self.assertIn("extra", frontmatter["tags"])
        self.assertEqual(frontmatter["status"], "stable")
        self.assertEqual(frontmatter["resource"], "https://example.org")
        self.assertEqual(frontmatter["stale_after"], "2027-01-01")

    def test_ungueltiger_status_abgelehnt(self) -> None:
        r = self._schreibe(kategorie="notizen", dateiname="okf_statustest.md", inhalt="X\n", status="erfunden")
        self.assertFalse(r["ok"])
        self.assertIn("status", r["error"])

    def test_generated_by_kann_nicht_gefaelscht_werden(self) -> None:
        r = self._schreibe(
            kategorie="notizen", dateiname="okf_faelschtest.md", inhalt="X\n",
            **{"generated": {"by": "chatgpt"}},  # kein echtes Feld, wird ignoriert
        )
        self.assertTrue(r["ok"])
        frontmatter = yaml.safe_load(Path(r["data"]["pfad"]).read_text(encoding="utf-8").split("---\n", 2)[1])
        self.assertEqual(frontmatter["generated"]["by"], "claude")


if __name__ == "__main__":
    unittest.main()
