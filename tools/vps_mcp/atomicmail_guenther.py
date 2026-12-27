"""Dedicated Atomic Mail upstream for Günther. No verification messages or secrets in tool output."""
import json
import os
from pathlib import Path
import requests

ENDPOINT = "https://mcp.atomicmail.ai/mcp"
DISCOVERY = "https://mcp.atomicmail.ai/.well-known/oauth-protected-resource/mcp"
INBOX = "guenther@atomicmail.ai"
CREDENTIAL_NAME = "atomicmail_guenther"
MAX_BYTES = 262144

class BridgeError(Exception):
    pass

def _session():
    session = requests.Session()
    session.trust_env = False
    return session

def _payload(response):
    raw = response.content
    if len(raw) > MAX_BYTES:
        raise BridgeError("Upstream response exceeds limit")
    if "text/event-stream" in response.headers.get("Content-Type", ""):
        for line in raw.decode("utf-8").splitlines():
            if line.startswith("data:"):
                value = json.loads(line[5:].strip())
                if isinstance(value, dict) and ("result" in value or "error" in value):
                    return value
        raise BridgeError("No JSON-RPC result")
    return response.json()

def discover():
    with _session() as session:
        response = session.get(DISCOVERY, timeout=8, allow_redirects=False)
        if response.status_code != 200:
            raise BridgeError("Discovery HTTP " + str(response.status_code))
        data = _payload(response)
    if data.get("resource") != ENDPOINT or "mail.read" not in data.get("scopes_supported", []):
        raise BridgeError("Unexpected upstream metadata")
    return {"endpoint": ENDPOINT, "scopes": data["scopes_supported"], "provider_reachable": True}

def _credential():
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    path = Path(directory) / CREDENTIAL_NAME
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8").strip()
    if not value or len(value) > 1024 or any(c.isspace() for c in value):
        raise BridgeError("Invalid credential format")
    return value

class Upstream:
    def __init__(self, credential):
        self.session = _session()
        self.headers = {"Authorization": "Bearer " + credential,
                        "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json"}
        self.counter = 0

    def close(self):
        self.session.close()

    def rpc(self, method, params=None, notification=False):
        self.counter += 1
        data = {"jsonrpc": "2.0", "method": method}
        if not notification:
            data["id"] = self.counter
        if params is not None:
            data["params"] = params
        response = self.session.post(ENDPOINT, json=data, headers=self.headers,
                                     timeout=10, allow_redirects=False)
        if response.status_code not in (200, 202, 204):
            raise BridgeError("Upstream HTTP " + str(response.status_code))
        sid = response.headers.get("Mcp-Session-Id")
        if sid:
            self.headers["Mcp-Session-Id"] = sid
        if notification:
            return {}
        answer = _payload(response)
        if answer.get("id") != self.counter or "error" in answer:
            raise BridgeError("Upstream RPC failed")
        if not isinstance(answer.get("result"), dict):
            raise BridgeError("Unexpected result")
        return answer["result"]

    def initialize(self):
        result = self.rpc("initialize", {"protocolVersion": "2025-03-26",
            "capabilities": {}, "clientInfo": {"name": "flextraxtreme-guenther", "version": "0.1.0"}})
        version = result.get("protocolVersion")
        if version not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}:
            raise BridgeError("Unsupported MCP protocol")
        self.headers["MCP-Protocol-Version"] = version
        self.rpc("notifications/initialized", notification=True)

def _mail_addresses(value):
    """Only parse structured fields; never emit upstream body, tokens or error text."""
    import re
    found = set()
    def visit(v):
        if isinstance(v, dict):
            for k, item in v.items():
                if k.lower() in {"email", "address", "inbox", "emailaddress", "mailaddress"} and isinstance(item, str):
                    if re.fullmatch(r"[a-zA-Z0-9._+%-]+@[a-zA-Z0-9.-]+", item):
                        found.add(item.lower())
                else:
                    visit(item)
        elif isinstance(v, list):
            for item in v:
                visit(item)
        elif isinstance(v, str) and v.lstrip().startswith(("{", "[")):
            try:
                visit(json.loads(v))
            except (ValueError, RecursionError):
                pass
    visit(value)
    return found

def status():
    result = {"inbox": INBOX, "authenticated": False, "credential_configured": False,
              "provider_reachable": False, "mail_access": "not enabled"}
    client = None
    try:
        result.update(discover())
        credential = _credential()
        result["credential_configured"] = bool(credential)
        if not credential:
            result["state"] = "awaiting_operator_credential"
            return result
        client = Upstream(credential)
        client.initialize()
        catalog = client.rpc("tools/list")
        names = {t.get("name") for t in catalog.get("tools", []) if isinstance(t, dict)}
        if "list_agents" not in names:
            raise BridgeError("Missing identity discovery tool")
        identity = client.rpc("tools/call", {"name": "list_agents", "arguments": {}})
        if identity.get("isError") or _mail_addresses(identity) != {INBOX}:
            raise BridgeError("Could not verify dedicated inbox identity")
        result["authenticated"] = True
        result["state"] = "verified"
        result["provider_tools"] = sorted(n for n in names if isinstance(n, str) and n in {
            "read_inbox", "read_message", "search_messages", "send_email", "reply_to_message",
            "list_agents", "jmap_request", "run_preset"})
    except BridgeError as exc:
        result["state"] = "blocked"
        result["reason"] = str(exc)
    except Exception:
        result["state"] = "blocked"
        result["reason"] = "Connection or credential error; no secret returned"
    finally:
        if client:
            client.close()
    return result

if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False))
