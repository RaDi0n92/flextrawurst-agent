import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atomicmail_guenther as a

class TestGuenther(unittest.TestCase):
    def setUp(self):
        self.discovery = {"endpoint": a.ENDPOINT, "provider_reachable": True, "scopes": ["mail.read"]}
    def test_missing_credential(self):
        with patch.object(a, "discover", return_value=self.discovery), patch.object(a, "_credential", return_value=None), patch.object(a, "Upstream") as upstream:
            result = a.status()
            self.assertEqual(result["state"], "awaiting_operator_credential")
            self.assertFalse(result["authenticated"])
            upstream.assert_not_called()
    def test_identity_fail_closed(self):
        for identity in [{"structuredContent": {"email": "schorschel@atomicmail.ai"}}, {"content": []}, {"structuredContent": [{"email": a.INBOX}, {"email": "schorschel@atomicmail.ai"}]}]:
            with patch.object(a, "discover", return_value=self.discovery), patch.object(a, "_credential", return_value="test-not-real"), patch.object(a, "Upstream") as upstream:
                client = upstream.return_value
                client.rpc.side_effect = [{"tools": [{"name": "list_agents"}]}, identity]
                self.assertEqual(a.status()["state"], "blocked")
                client.close.assert_called_once()
    def test_bound_identity_and_catalog(self):
        with patch.object(a, "discover", return_value=self.discovery), patch.object(a, "_credential", return_value="test-not-real"), patch.object(a, "Upstream") as upstream:
            client = upstream.return_value
            client.rpc.side_effect = [{"tools": [{"name": "list_agents"}, {"name": "read_inbox"}, {"name": "unexpected"}]}, {"content": [{"text": json.dumps({"agents": [{"email": a.INBOX}]})}]}]
            result = a.status()
            self.assertTrue(result["authenticated"])
            self.assertEqual(result["provider_tools"], ["list_agents", "read_inbox"])
            self.assertNotIn("test-not-real", json.dumps(result))
    def test_errors_do_not_disclose(self):
        with patch.object(a, "discover", side_effect=RuntimeError("test-not-real")):
            result = a.status()
            self.assertEqual(result["state"], "blocked")
            self.assertNotIn("test-not-real", json.dumps(result))
    def test_sse_payload(self):
        response = Mock()
        response.content = b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'
        response.headers = {"Content-Type": "text/event-stream"}
        self.assertEqual(a._payload(response)["id"], 1)
if __name__ == "__main__":
    unittest.main()
