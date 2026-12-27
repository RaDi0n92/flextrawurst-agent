from __future__ import annotations

import os
import stat
import sys
from pathlib import Path


SCRATCH_ROOT = Path(os.environ.get("MCP1_SCRATCH_ROOT", "/config/.hermes/cache/scratch")).resolve()
ROOT = Path(os.environ.get("MCP1_ISOLATED_ROOT", "")).expanduser().resolve()
PORT = int(os.environ.get("VPS_MCP_PORT", "0"))
if not ROOT.is_relative_to(SCRATCH_ROOT) or ROOT == SCRATCH_ROOT:
    raise SystemExit("MCP1_ISOLATED_ROOT must be a dedicated child of the configured scratch root")
if PORT < 1024 or PORT > 65535:
    raise SystemExit("VPS_MCP_PORT must be a non-privileged test port")
if not os.environ.get("VPS_MCP_KEY"):
    raise SystemExit("VPS_MCP_KEY is required for the isolated runtime")

RUNTIME = ROOT / "runtime"
SOURCES = ROOT / "sources"
ATLAS_ROOT = ROOT / "atlas"
STREAM_ROOT = ROOT / "streams"
DB_ENV = RUNTIME / "flextrawurst-db.env"
for directory in (RUNTIME, SOURCES, ATLAS_ROOT, STREAM_ROOT):
    directory.mkdir(parents=True, exist_ok=True)
if not DB_ENV.is_file() or stat.S_IMODE(DB_ENV.stat().st_mode) != 0o600:
    raise SystemExit("isolated PostgreSQL env file must exist under runtime/ with mode 0600")

SERVER_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SERVER_DIR))
os.environ["FLEXTRAWURST_ATLAS_STREAM_LOG_ROOT"] = str(STREAM_ROOT)
os.environ["FLEXTRAWURST_TRACE_REGISTER_ROOT"] = str(ROOT / "trace-register")
os.environ["FLEXTRAWURST_ERROR_REGISTER_ROOT"] = str(ROOT / "error-register")
os.environ.setdefault("FLEXTRAWURST_ACTION_ACTOR", "GPT-5.6-sol-hoch")
os.environ["VPS_MCP_PORT"] = str(PORT)
os.environ["VPS_MCP_PUBLIC_URL"] = os.environ.get("VPS_MCP_PUBLIC_URL", f"http://127.0.0.1:{PORT}")

import mcp_action_graph as action_graph  # noqa: E402

action_graph.WORK_SCOPE_ROOT = ROOT
action_graph.PORTFOLIO_ROOT = ROOT
action_graph.CONTROL_PLANE_ROOT = ROOT

import mcp_workflow_graph as workflow_graph  # noqa: E402
import mcp_cognitive_graph as cognitive_graph  # noqa: E402
import mcp_atlas_stream_log as stream_log  # noqa: E402
import mcp_trace_register as trace_register  # noqa: E402
import mcp_error_register as error_register  # noqa: E402
import mcp_atlas_hybrid_search as hybrid_search  # noqa: E402
import mcp_atlas as atlas  # noqa: E402
import mcp_atlas_entities as atlas_entities  # noqa: E402
import mcp_atlas_relations as atlas_relations  # noqa: E402

workflow_graph._MEMORY_ENV_PATH = DB_ENV
workflow_graph._RUNTIME_PATH = RUNTIME / "workflow-fallback.json"
workflow_graph._ALLOW_JSON_RUNTIME_FALLBACK = False
cognitive_graph._MEMORY_ENV_PATH = DB_ENV
cognitive_graph._RUNTIME_PATH = RUNTIME / "cognitive-fallback.json"
stream_log.ROOT = STREAM_ROOT
trace_register.TRACE_REGISTER_ROOT = ROOT / "trace-register"
error_register.ERROR_REGISTER_ROOT = ROOT / "error-register"
hybrid_search.CONCEPT_DB = ATLAS_ROOT / "BEGRIFFSINDEX.sqlite"
hybrid_search.VEKTOR_INDEX_PFAD = ROOT / "vectors"
hybrid_search._chroma_client = None
hybrid_search._chroma_collection = None
hybrid_search._manual_read_collection = None

atlas.ATLAS_ROOT = ATLAS_ROOT
atlas.HISTORY_PATH = RUNTIME / "synthetic-action-history.jsonl"
atlas.STATUS_PATH = ATLAS_ROOT / "ATLAS_STATUS.json"
atlas.PATH_DB = ATLAS_ROOT / "PFADINDEX.sqlite"
atlas.CONCEPT_DB = ATLAS_ROOT / "BEGRIFFSINDEX.sqlite"
atlas.CHANGE_LOG = ATLAS_ROOT / "AENDERUNGSSTROM.jsonl"
atlas.CONSENSUS_LOG = ATLAS_ROOT / "KONSENSREGISTER.jsonl"
atlas.CONFLICT_LOG = ATLAS_ROOT / "KONFLIKTREGISTER.jsonl"
atlas.IDEA_LOG = ATLAS_ROOT / "EINGEBUNGSPROVENIENZ.jsonl"
atlas.PROJECT_REVISION_PATH = ATLAS_ROOT / "PROJEKTREVISIONEN.json"
atlas.CLAIM_REGISTER_PATH = ATLAS_ROOT / "CLAIMREGISTER.json"
atlas.VALIDATION_REGISTER_PATH = ATLAS_ROOT / "VALIDIERUNGSREGISTER.json"
atlas.HANDOFF_REGISTER_PATH = ATLAS_ROOT / "UEBERGABEREGISTER.json"
atlas.HANDOFF_ROOT = ATLAS_ROOT / "uebergaben"
atlas.AI_BRIDGE_PATH = ATLAS_ROOT / "AI_STROM_BRUECKEN.json"
atlas.RELATION_DB = ATLAS_ROOT / "BEZIEHUNGSREGISTER.sqlite"
atlas.RELATION_JSON = ATLAS_ROOT / "BEZIEHUNGSREGISTER.json"
atlas.CURSOR_ROOT = ATLAS_ROOT / "session_cursors"
atlas.LOCK_PATH = ATLAS_ROOT / ".atlas.lock"
atlas.SCAN_ROOTS = (
    {"name": "synthetic-source", "path": str(SOURCES), "kind": "test"},
    {"name": "synthetic-stream-logs", "path": str(STREAM_ROOT), "kind": "test"},
)
atlas.ROOT_LETTERS = ()
atlas.AI_STREAMS = ()
atlas._service_registry = lambda: []


def _synthetic_entity_snapshot(generated_utc, refresh_mode, *, atlas_root=None):
    rows = [
        {
            "canonical_id": name,
            "display_name": name,
            "kind": "synthetic_test_entity",
            "aliases": [],
            "renamed_at": None,
            "identity_source": None,
            "facets": [],
            "facet_count": 0,
            "nonempty_facet_count": 0,
            "current": {},
            "file_sources": [],
            "source_state": "empty",
        }
        for name in atlas_entities.CANONICAL_ENTITIES
    ]
    snapshot = {
        "schema_version": "1.0",
        "generated_utc": generated_utc,
        "truth_boundary": "Synthetic isolated Playwright fixture; no production databases read.",
        "canonical_count": len(rows),
        "canonical_ids": list(atlas_entities.CANONICAL_ENTITIES),
        "postgres": {"ok": False, "discovered_source_pairs": []},
        "geni": {"ok": True, "facets": [], "latest_memory_pointer": None},
        "entities": rows,
        "completeness": {
            "postgres_available": False,
            "geni_available": True,
            "postgres_source_pairs": 0,
            "all_eight_present": len(rows) == 8,
            "all_entities_have_facets": False,
            "complete": False,
        },
    }
    return snapshot, "synthetic_isolated_playwright_fixture"


def _empty_geni_writer(*, schnappschuss=None, **_kwargs):
    if schnappschuss is not None:
        schnappschuss.update({"anzahl": 0, "id_summe": 0, "max_mtime": None, "typ_zaehler": {}})
    return {"geni_nodes": 0, "truncated_nodes": 0, "type_counts": {}}


def _empty_thoughts(**_kwargs):
    return {
        "thought_nodes": 0,
        "target_edges": 0,
        "target_files": 0,
        "target_threads": 0,
        "decision_prefix_counts": {},
    }


def _no_live_weg2(*_args, **_kwargs):
    raise atlas_relations.weg2.NachziehenNichtMoeglich("isolated Playwright tests do not access live GENI")


atlas_entities.snapshot_for_refresh = _synthetic_entity_snapshot
atlas_entities._add_thoughts_and_targets = _empty_thoughts
atlas_entities._add_sleep_phases = lambda **_kwargs: 0
atlas_relations.enrich_services = lambda services: services
atlas_relations.load_claims = lambda *_args, **_kwargs: []
atlas_relations.ZUSATZ_HISTORIEN = ()
atlas_relations.schreibe_geni_stueckweise = _empty_geni_writer
atlas_relations.weg2.nachziehen = _no_live_weg2

import vps_mcp_server as server  # noqa: E402

server.ALLOWED_ROOTS = [ROOT]
server.SCHREIB_ERLAUBTE_WURZELN = [ROOT]
server._MCP_RESOURCE_ROOT = ROOT
server._DB_ENV_PFAD = DB_ENV
server._FLEXTRAWURST_TESTS_DIR = ROOT / "tests"
server._AI_STREAM_EINGANG_ROOT = ROOT / "AI_STROEME"
server._TOKEN_SPEICHER_PFAD = RUNTIME / "access_tokens.json"
server._OAUTH_CLIENT_SPEICHER_PFAD = RUNTIME / "oauth_clients.json"
server._MCP_PUBLISHED_RESOURCES.clear()
server._tokens_laden()
server._oauth_clients_laden()

server_http = server.ReusableHTTPServer(("127.0.0.1", PORT), server.VPSHandler)
print(f"MCP1_ISOLATED_READY port={PORT} root={ROOT}", flush=True)
try:
    server_http.serve_forever(poll_interval=0.2)
finally:
    server_http.server_close()
