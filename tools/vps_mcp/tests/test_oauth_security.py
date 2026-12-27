from __future__ import annotations

import io
import unittest
from unittest import mock

import vps_mcp_server as srv


class _Handler:
    _oauth_authorize = srv.VPSHandler._oauth_authorize

    def __init__(self, *, origin="https://example.test", referer="https://example.test/consent"):
        self.headers = {"Origin": origin, "Referer": referer}
        self.status = None
        self.headers_out = []
        self.body = b""
        self.wfile = io.BytesIO()

    def _json(self, status: int, obj: dict):
        self.status = status
        self.body = repr(obj).encode("utf-8")

    def send_response(self, status: int):
        self.status = status

    def send_header(self, name: str, value: str):
        self.headers_out.append((name, value))

    def end_headers(self):
        pass


class OAuthSecurityTests(unittest.TestCase):
    def setUp(self):
        self.patchers = [
            mock.patch.object(srv, "PUBLIC_BASE_URL", "https://example.test"),
            mock.patch.object(srv, "_OAUTH_RESOURCE", "https://example.test/mcp"),
            mock.patch.object(srv, "API_KEY", "server-key"),
            mock.patch.object(srv, "OAUTH_CLIENT_ID", "legacy-client"),
            mock.patch.object(srv, "OAUTH_CLIENT_SECRET", "legacy-secret"),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        srv._OAUTH_CLIENTS.clear()
        srv._AUTH_CODES.clear()
        self.addCleanup(srv._OAUTH_CLIENTS.clear)
        self.addCleanup(srv._AUTH_CODES.clear)

    @staticmethod
    def _base(**extra):
        data = {
            "client_id": "registered-client",
            "redirect_uri": "https://client.example/callback",
            "state": "state-1",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "resource": "https://example.test/mcp",
            "scope": "tools",
        }
        data.update(extra)
        return data

    def _register(self):
        srv._OAUTH_CLIENTS["registered-client"] = {
            "redirect_uris": ["https://client.example/callback"],
            "token_endpoint_auth_method": "none",
            "created_at": 1,
        }

    def test_unbekannter_client_wird_blockiert(self):
        handler = _Handler()
        handler._oauth_authorize(self._base(), prompt=True)
        self.assertEqual(handler.status, 400)
        self.assertIn(b"invalid_client", handler.body)

    def test_falscher_redirect_eines_registrierten_clients_wird_blockiert(self):
        self._register()
        handler = _Handler()
        handler._oauth_authorize(
            self._base(redirect_uri="https://evil.example/callback"),
            prompt=True,
        )
        self.assertEqual(handler.status, 400)
        self.assertIn(b"invalid_redirect_uri", handler.body)

    def test_get_consent_lehnt_freigabeschluessel_in_url_ab(self):
        self._register()
        handler = _Handler()
        handler._oauth_authorize(self._base(key="server-key"), prompt=True)
        self.assertEqual(handler.status, 400)
        self.assertIn(b"darf nicht in der URL", handler.body)

    def test_get_consent_zeigt_post_formular_ohne_secret(self):
        self._register()
        handler = _Handler()
        handler._oauth_authorize(self._base(), prompt=True)
        html = handler.wfile.getvalue().decode("utf-8")
        self.assertEqual(handler.status, 200)
        self.assertIn('method="POST"', html)
        self.assertIn('name="client_id" value="registered-client"', html)
        self.assertNotIn("server-key", html)
        self.assertEqual(srv._AUTH_CODES, {})

    def test_post_consent_bindet_code_an_client_redirect_resource_scope_und_pkce(self):
        self._register()
        handler = _Handler()
        handler._oauth_authorize(self._base(key="server-key"), prompt=False)
        self.assertEqual(handler.status, 303)
        self.assertEqual(len(srv._AUTH_CODES), 1)
        record = next(iter(srv._AUTH_CODES.values()))
        self.assertEqual(record["client_id"], "registered-client")
        self.assertEqual(record["redirect_uri"], "https://client.example/callback")
        self.assertEqual(record["resource"], "https://example.test/mcp")
        self.assertEqual(record["scope"], ["tools"])
        self.assertEqual(record["code_challenge"], "challenge")
        self.assertEqual(record["code_challenge_method"], "S256")
        self.assertEqual(record["client_auth_method"], "none")

    def test_post_consent_mit_fremder_origin_wird_blockiert(self):
        self._register()
        handler = _Handler(origin="https://evil.example", referer="https://evil.example/x")
        handler._oauth_authorize(self._base(key="server-key"), prompt=False)
        self.assertEqual(handler.status, 403)
        self.assertEqual(srv._AUTH_CODES, {})


if __name__ == "__main__":
    unittest.main()
