#!/usr/bin/env python3
"""Flummi-Ableger des Gesamtatlas-MCP (Daniel, 2026-12-25).

Klon wie angeordnet: exakt derselbe Werkzeugsatz wie das Original
(vps_mcp_server.py), inklusive Schreibwerkzeuge und stream_search.
Eigene Identitaet: eigener Dienst, Port 8101, eigener OAuth-Client.
Keine Allowlist, keine Filterung -- Korrektur 2026-12-25 01:20 CET:
"Ja, alle Tools wie das Original, auch Schreiben".
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import vps_mcp_server as srv


class FlummiHandler(srv.VPSHandler):
    pass


if __name__ == "__main__":
    port = int(os.environ.get("VPS_MCP_PORT", "8101"))
    server = srv.ReusableHTTPServer(("127.0.0.1", port), FlummiHandler)
    print(f"vps-mcp-flummi laeuft auf 127.0.0.1:{port}, Tools: {len(srv.TOOLS)}", flush=True)
    server.serve_forever()
