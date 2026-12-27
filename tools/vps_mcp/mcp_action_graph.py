from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import shlex
from typing import Any


WORK_SCOPE_ROOT = Path("/").resolve()
# Kompatibilitaetsname fuer den bestehenden Workflow-Code. Die aktuelle Arbeit
# gilt bewusst VPS-weit; PORTFOLIO_ROOT ist daher nicht mehr der alte Projektordner.
PORTFOLIO_ROOT = WORK_SCOPE_ROOT
CONTROL_PLANE_ROOT = Path("/root/werkraum/tools/vps_mcp").resolve()

STATE_MANUAL_DISCOVERY = "MANUAL_DISCOVERY"

NODE_READ = "READ"
NODE_NAVIGATE = "NAVIGATE"
NODE_SINGLE_EDIT = "SINGLE_EDIT"
NODE_SINGLE_WRITE = "SINGLE_WRITE"
NODE_SINGLE_DELETE = "SINGLE_DELETE"
NODE_SINGLE_MOVE = "SINGLE_MOVE"
NODE_SHELL_READ = "SHELL_READ"
# Historical node label retained for persisted traces; current file writes are
# classified by operation (single write/edit), not by filename suffix.
NODE_CREATE_SCRIPT = "CREATE_SCRIPT"
NODE_SHELL_AUTOMATION = "SHELL_AUTOMATION"
NODE_META_GENERATION = "META_GENERATION"
NODE_BULK_MUTATION = "BULK_MUTATION"
NODE_KNOWN_SIDE_EFFECT = "KNOWN_SIDE_EFFECT"
NODE_UNKNOWN_MUTATION = "UNKNOWN_MUTATION"
NODE_AUTOMATED_READING = "AUTOMATED_READING"
NODE_BACKGROUND_JOB = "BACKGROUND_JOB"
NODE_CONTROL_RESTART = "CONTROL_RESTART"

DECISION_ALLOW = "ALLOW"
DECISION_BLOCK = "BLOCK"

_POLICY_SOURCE = (
    "Der Aktionsgraph klassifiziert Risiken; er erfindet keine dauerhaften Nutzerverbote aus einem einzelnen Auftrag. "
    "Direktes Lesen ist nur dann Voraussetzung, wenn der konkrete Auftrag es verlangt oder eine vorhandene Datei "
    "bearbeitet wird. Suche/RAG kann beim Finden helfen, gilt aber nicht als direkter Lese- oder Belegnachweis. "
    "Ein einzelner Code-Datei-Write ist eine normale, zielgebundene Dateiaenderung; der Dateisuffix ist kein Verbot. "
    "Interpreter- und Shell-Ausfuehrung bleibt als eigene Risikoklasse sichtbar. Sie ist kein dauerhaftes "
    "Nutzerverbot: der Workflow entscheidet anhand von TASK-Scope, verifizierter Direktive, Reminder und weiteren Gates."
)

_SHELL_INTERPRETER_RE = re.compile(
    r"(^|[;&|]\s*|\s)(python(?:\d+(?:\.\d+)?)?|node|deno|perl|ruby|php|bash|sh|zsh|fish|lua|rscript)\b"
    r"|(?:^|\s)\./[^\s;&|]+\.(?:py|pyw|sh|bash|zsh|fish|js|mjs|cjs|ts|rb|pl|php|lua)\b",
    re.I,
)
_SHELL_LOOP_RE = re.compile(r"\b(for|while)\b|\bxargs\b|\bparallel\b|\bfind\b[^\n;]*\s-exec\b", re.I)
_SHELL_MUTATING_COMMAND_RE = re.compile(
    r"(^|[;&|]\s*|\s)(rm|mv|cp|mkdir|rmdir|touch|install|ln|chmod|chown|tee|truncate|patch|rsync|zip|tar|unzip|7z|dd|mount|umount|kill|pkill|crontab)\b"
    r"|\bsed\s+[^\n;]*\s-i(?:\s|$)"
    r"|\bgit\s+(?:checkout|switch|restore|reset|clean|commit|merge|rebase|pull|push|cherry-pick)\b"
    r"|\b(?:pip|pip3|npm|pnpm|yarn|apt|apt-get|dpkg)\s+(?:install|uninstall|remove|purge|update|upgrade|add)\b"
    r"|\b(?:psql|sqlite3|mysql|mariadb|redis-cli)\b"
    r"|\b(?:wget|docker|podman)\b"
    r"|\bsystemctl\s+(?:stop|reload|enable|disable|mask|unmask)\b"
    r"|\bservice\s+\S+\s+(?:stop|reload)\b",
    re.I,
)
_SHELL_INDIRECTION_RE = re.compile(r"\b(?:eval|source)\b|(?:^|[;&|]\s*)\.\s+\S|\$\(|`", re.I)
_SHELL_REDIRECTION_RE = re.compile(
    r"(?:^|\s)\d*(?:>>?|&>>?)\s*(['\"]?)([^\s'\";|&]+)\1"
)
_SHELL_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?[A-Za-z0-9_]+")
_SHELL_BACKGROUND_RE = re.compile(
    r"(?:^|\s)(nohup|systemd-run|setsid|daemonize|at|batch|tmux|screen)\b"
    r"|\bsystemctl\s+(?:start|restart|try-restart)\b"
    r"|\bservice\s+\S+\s+(?:start|restart)\b"
    r"|\bdocker\s+run\b[^\n;]*\s-d(?:\s|$)"
    r"|(?:^|[^&])&(?:[^&]|$)",
    re.I,
)
_SHELL_FILE_READER_RE = re.compile(r"(?:^|[;&|]\s*|\s)(cat|tac|head|tail|less|more|strings|nl|grep|egrep|fgrep|rg|ripgrep|awk|jq|yq|sed|mapfile|readarray|nc|netcat|socat)\b", re.I)
_AUTOMATED_READING_NAME_RE = re.compile(r"(?:reader|crawler|crawl|indexer|batch_read|bulk_read|autoscan|auto_scan)", re.I)
_SHELL_HARMLESS_REDIRECT_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
_SHELL_DIAGNOSTIC_COMMANDS = {"pwd", "ls", "stat", "file", "du", "df", "ps", "ss", "journalctl", "find"}


def _shell_is_read_only_loopback_curl(tokens: list[str]) -> bool:
    """Allow one bounded, read-only probe of the local harness state endpoint."""
    if not tokens or Path(tokens[0]).name != "curl":
        return False

    method = "GET"
    method_selected = False
    urls: list[str] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in {"-s", "-S", "-sS", "--silent", "--show-error", "-i", "--include"}:
            index += 1
            continue
        if token in {"-I", "--head"}:
            if method_selected:
                return False
            method = "HEAD"
            method_selected = True
            index += 1
            continue
        if token in {"-X", "--request"}:
            if method_selected or index + 1 >= len(tokens):
                return False
            requested = tokens[index + 1].upper()
            if requested not in {"GET", "HEAD"}:
                return False
            method = requested
            method_selected = True
            index += 2
            continue
        if token in {"--max-time", "-m", "--connect-timeout"}:
            if index + 1 >= len(tokens):
                return False
            try:
                timeout = float(tokens[index + 1])
            except (TypeError, ValueError):
                return False
            if not 0 < timeout <= 30:
                return False
            index += 2
            continue
        if token.startswith("-"):
            return False
        urls.append(token)
        index += 1

    if method not in {"GET", "HEAD"} or len(urls) != 1:
        return False
    return bool(
        re.fullmatch(
            r"http://127\.0\.0\.1:8091/chatgptharness/api/state",
            urls[0],
            re.I,
        )
    )


def _shell_is_read_only_archive_listing(command: str) -> bool:
    """Archive listing is observation, not an extraction or batch mutation."""
    if any(char in command for char in ";&|<>\n\r`$"):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if len(tokens) == 3 and Path(tokens[0]).name == "unzip" and tokens[1] == "-l":
        return tokens[2].lower().endswith(".zip")
    if len(tokens) == 4 and Path(tokens[0]).name == "unzip" and tokens[1:3] == ["-Z", "-1"]:
        return tokens[3].lower().endswith(".zip")
    if len(tokens) == 3 and Path(tokens[0]).name == "zipinfo" and tokens[1] == "-1":
        return tokens[2].lower().endswith(".zip")
    if len(tokens) == 3 and Path(tokens[0]).name == "tar" and tokens[1] in {"-tf", "-tzf", "-tjf", "-tJf"}:
        return True
    return False


def _shell_is_allowed_diagnostic(command: str) -> bool:
    """Positive Allowlist fuer Shell-Navigation/Diagnose.

    Kein Pipe-/Redirect-/Subshell-/Mehrfachbefehl. Alles, was nicht explizit als
    Diagnose bekannt ist, bleibt draussen und soll ueber ein passendes MCP-Tool laufen.
    """
    if any(token in command for token in ("|", ";", "&&", "||", ">", "<", "`", "$(")):
        return False
    try:
        tokens = shlex.split(command)
    except Exception:
        return False
    if not tokens:
        return False
    cmd = Path(tokens[0]).name
    if cmd == "curl":
        return _shell_is_read_only_loopback_curl(tokens)
    if cmd in _SHELL_DIAGNOSTIC_COMMANDS:
        return True
    if cmd == "systemctl" and len(tokens) >= 2 and tokens[1] in {"status", "is-active", "show"}:
        return True
    return False


def _shell_has_mutation(command: str) -> bool:
    if _SHELL_MUTATING_COMMAND_RE.search(command):
        return True
    for match in _SHELL_REDIRECTION_RE.finditer(command):
        target = match.group(2)
        if target not in _SHELL_HARMLESS_REDIRECT_TARGETS:
            return True
    return False


def _shell_is_single_file_reader(command: str) -> bool:
    """Konservativ: genau ein sichtbarer Dateipfad, keine Pipe/Verkettung/Umleitung."""
    if any(token in command for token in ("|", ";", "&&", "||", ">", "<", "`", "$(")):
        return False
    try:
        tokens = shlex.split(command)
    except Exception:
        return False
    if not tokens:
        return False
    cmd = Path(tokens[0]).name
    if cmd not in {"cat", "tac", "head", "tail", "less", "more", "strings", "nl", "sed"}:
        return False

    candidates: list[str] = []
    for token in tokens[1:]:
        if not token or token.startswith("-") or token.isdigit():
            continue
        path = Path(token)
        if path.is_absolute() or "/" in token or token.startswith(".") or bool(path.suffix):
            candidates.append(token)
    return len(candidates) == 1

_CONTENT_READ_NAMES = {
    "vps.read_file",
    "git.diff",
    "git.show",
}
_NAVIGATION_NAMES = {
    "assets.get_file",
    "vps.list_files",
    "vps.list_roots",
    "vps.search_text",
    "vps.find_recent_files",
    "vps.file_metadata",
    "git.status",
    "git.log",
    "database.query_readonly",
    "database.list_tables",
    "database.describe_table",
    "network.status",
    "services.status",
    "services.logs",
    "containers.list",
    "containers.inspect",
    "containers.logs",
    "webapps.health",
    "atomicmail.guenther_status",
    "webapps.list",
    "system.snapshot",
    "provenance.trace",
    "tests.list",
    "agents.list_sessions",
    "agents.read_session",
    "agents.search_sessions",
    "agents.compare_sessions",
    # Reine Atlas-/Omega-Diagnose: auch ohne zuvor abgeschlossene Vollinventur lesbar.
    "atlas.changed_since",
    "atlas.project_state",
    "atlas.ai_stream_state",
    "atlas.consensus",
    "atlas.conflicts",
    "atlas.handoffs",
    "atlas.health",
    "atlas.idea_probe",
    "atlas.omega_object",
    "atlas.omega_read_original",
    "atlas.omega_timeline",
    "atlas.omega_health",
    "atlas.omega_machine",
    "atlas.find",
    "atlas.hybrid_search",
    "atlas.omega_search",
    "atlas.stream_search",
    "atlas.stream_status",
    "atlas.session_state",
    "atlas.map",
    "atlas.where_is",
    "atlas.relationships",
    "atlas.provenance",
    "assets.list",
    "assets.list_renders",
    "assets.search",
    "assets.inspect",
    "assets.inspect_audio",
    "assets.inspect_image",
    "assets.read_manifest",
    "assets.trace_source",
    "assets.extract_3d_metadata",
    "assets.validate_3d_model",
    "assets.find_duplicates",
    "zensi.list_wesen",
    "zensi.list_tasks",
    "zensi.list_versions",
    "zensi.list_sessions",
    "zensi.get_session",
    "zensi.physiology_status",
    "zensi.vault_tree",
    "zensi.vault_file",
    "zensi.vault_search",
    "zensi.diff_vergleiche",
    "zensi.diff_historie",
    "zensi.memory_get",
    "zensi.container_get",
    "zensi.aufgabe_session_get",
    "zensi.schichten_get",
    "zensi.symposium_liste",
    "zensi.traum_liste",
    "zensi.export_session_md",
    "zensi.export_langgraph_db",
    "zensi.spiegeln",
}
_CONTROL_NAMES = {
    "harness.graph",
    "harness.check_action",
    "harness.set_mode",
    "harness.note",
    "harness.link",
    "harness.resolve",
    "harness.next",
    "harness.wander",
    "harness.directive_context",
    "harness.directive_reminder",
    "harness.output_check",
    "harness.path_scan",
    "harness.path_inventory",
    "harness.path_check",
    "harness.path_checklist",
    "harness.path_fund",
    "portfolio.arbeitsrahmen_context",
    "portfolio.archaeology_context",
    "session.id",
}

_EXECUTION_NAMES = {
    "assets.render_3d_preview",
    "assets.preview",
    "tests.run",
    "tests.run_all",
}

_EXPLICIT_SIDE_EFFECT_NAMES = {
    "assets.convert_3d_model",
    # Side-Effects bekommen KEINE implizite Read-only-Freigabe.
    "atlas.stream_file_write",
    "atlas.stream_connect",
    "atlas.stream_write",
    "atlas.refresh",
    "atlas.idea_marker",
    "atlas.record_consensus",
    "atlas.record_conflict",
    "zensi.session_create",
    "zensi.session_append",
    "zensi.session_soft_delete",
    "zensi.session_restore",
    "zensi.aufgabe_start",
    "zensi.aufgabe_tick",
    "zensi.aufgabe_stop",
    "zensi.sandbox_pause",
    "zensi.sandbox_snapshot",
    "zensi.diff_kommentar",
    "zensi.feedback",
    "zensi.session_hard_delete",
    "zensi.sandbox_uebernehmen",
    "zensi.vault_save",
    "zensi.memory_save",
    "zensi.container_save",
    "zensi.traum_start",
    "zensi.symposium_start",
    "zensi.symposium_tick",
    "zensi.schichten_update",
    "zensi.versionen_speichern",
    "zensi.versionen_laden",
    "zensi.mutationskammer_verschmelze",
    "zensi.chrono_branch",
    "zensi.biopsie_scan",
    "zensi.import_session_md",
    "zensi.import_langgraph_db",
    "zensi.chat",
    "services.install_unit",
    "services.daemon_reload",
    "services.enable",
    "services.start",
    "services.stop",
}


@dataclass(frozen=True)
class GraphDecision:
    decision: str
    state: str
    action_node: str
    tool_name: str
    project_scoped: bool
    reason: str
    policy_source: str = _POLICY_SOURCE
    allowed_neighbors: tuple[str, ...] = (
        "vps.read_file",
        "vps.list_files",
        "vps.search_text",
        "vps.edit_file",
        "vps.write_file (einzelnes, auftragsgebundenes Ziel)",
        "vps.delete (eine Datei)",
        "vps.move (eine Datei)",
    )

    @property
    def allowed(self) -> bool:
        return self.decision == DECISION_ALLOW

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["allowed"] = self.allowed
        data["allowed_neighbors"] = list(self.allowed_neighbors)
        return data


def _inside_portfolio(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            return False
        p = p.resolve(strict=False)
    except Exception:
        return False
    return p == PORTFOLIO_ROOT or PORTFOLIO_ROOT in p.parents


def _path_values(args: dict[str, Any]) -> list[str]:
    """Sammelt rekursiv absolute Pfad-Strings aus Argumenten.

    Absichtlich nicht an Feldnamen gebunden: sonst waere jedes neue Tool mit
    output_path/source_path/etc. sofort ein Bypass am Arbeitsgraphen vorbei.
    """
    values: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            if value.startswith("/"):
                values.append(value)
            return
        if isinstance(value, dict):
            for nested in value.values():
                walk(nested)
            return
        if isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)

    walk(args)
    return values


def _shell_project_scoped(args: dict[str, Any]) -> bool:
    cwd = args.get("cwd")
    command = args.get("command", args.get("cmd", ""))
    if _inside_portfolio(cwd):
        return True
    if isinstance(command, str):
        if str(PORTFOLIO_ROOT) in command or "job-portfolio-try" in command:
            return True
    return False


def _project_scoped(tool_name: str, args: dict[str, Any]) -> bool:
    # Aktueller Arbeitsvertrag gilt fuer JEDE MCP-Aktion dieser Durchleuchtungsreise.
    # Kein Tool faellt nur deshalb aus dem Graphen, weil es seinen Zielpfad serverseitig ableitet.
    return True


def _resolve_absolute_path(raw: Any) -> Path | None:
    try:
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            return None
        return path.resolve(strict=False)
    except Exception:
        return None


def _shell_is_explicit_archive_export(command: str, cwd_raw: Any) -> bool:
    """Allow a single new ZIP from explicit local files, never a generic shell batch.

    Only quiet ZIP creation is supported: zip -q <new-archive.zip> <file>...
    No recursion, wildcards, shell expressions, update of an existing archive,
    symlink inputs, or source files outside the selected workspace.
    """
    if not isinstance(cwd_raw, str) or not cwd_raw.startswith("/"):
        return False
    if any(char in command for char in ";&|<>\n\r`$"):
        return False
    try:
        cwd = Path(cwd_raw).resolve(strict=True)
        root = Path("/root/werkraum").resolve(strict=True)
        if not (cwd == root or root in cwd.parents):
            return False
        tokens = shlex.split(command)
        if not 4 <= len(tokens) <= 104 or tokens[:2] != ["zip", "-q"]:
            return False
        archive = Path(tokens[2])
        if not archive.is_absolute() or archive.suffix.lower() != ".zip":
            return False
        archive = archive.resolve(strict=False)
        if root not in archive.parents or not archive.parent.is_dir() or archive.exists():
            return False
        sources = tokens[3:]
        if not sources or len(sources) != len(set(sources)):
            return False
        total_size = 0
        for raw in sources:
            if not raw or raw.startswith("-") or any(ch in raw for ch in "*?[]"):
                return False
            path = Path(raw)
            if path.is_absolute():
                return False
            source = cwd / path
            if source.is_symlink():
                return False
            resolved = source.resolve(strict=True)
            if root not in resolved.parents or not resolved.is_file():
                return False
            if any(part in {".git", ".ssh", ".agent", ".env", "secrets", "credentials"} for part in resolved.parts):
                return False
            total_size += resolved.stat().st_size
            if total_size > 20_000_000:
                return False
        return True
    except (OSError, ValueError):
        return False


def _classify_portfolio_action(tool_name: str, args: dict[str, Any]) -> tuple[str, str]:
    if tool_name in _CONTENT_READ_NAMES:
        return NODE_READ, "Direktes Lesen genau einer Quelle ist im manuellen Discovery-State erlaubt."
    if tool_name == "atlas.pulse":
        # Der Default consume=True verschiebt den Sitzungs-Cursor. Das ist eine
        # bekannte, argumentabhaengige Nebenwirkung und keine unbekannte Mutation.
        if bool(args.get("consume", True)):
            return NODE_KNOWN_SIDE_EFFECT, "atlas.pulse consume=true verschiebt den bekannten Sitzungs-Cursor; der Effekt bleibt als Mutation sichtbar."
        return NODE_NAVIGATE, "atlas.pulse consume=false liest nur und veraendert keinen Cursor."
    if tool_name in _NAVIGATION_NAMES:
        return NODE_NAVIGATE, "Navigation/Suche/Diagnose darf Wege zeigen, zaehlt aber nicht als echtes Lesen."
    if tool_name in _CONTROL_NAMES or tool_name.startswith("history."):
        return NODE_NAVIGATE, "Expliziter Steuer-/Historienzugriff ist erlaubt, zaehlt aber nicht als Quellenlektüre."

    if tool_name == "network.http_probe":
        method = str(args.get("method") or "GET").strip().upper()
        url = str(args.get("url") or "").strip()
        if method in {"GET", "HEAD"}:
            return NODE_NAVIGATE, "Read-only HTTP-Probe ist Navigation/Diagnose."
        if method == "POST" and url == "http://127.0.0.1:8091/chatgptharness/api/set-directive-status":
            return NODE_NAVIGATE, "Lokaler Harness-Direktivenstatus ist ein expliziter Control-Pfad."
        if method == "POST" and url == "http://127.0.0.1:8091/mcp":
            raw_body = args.get("body")
            if isinstance(raw_body, str) and len(raw_body) <= 4096:
                try:
                    rpc_request = json.loads(raw_body)
                except (json.JSONDecodeError, TypeError):
                    rpc_request = None
                if (
                    isinstance(rpc_request, dict)
                    and rpc_request.get("jsonrpc") == "2.0"
                    and rpc_request.get("method") == "tools/list"
                    and rpc_request.get("id") is not None
                    and rpc_request.get("params", {}) == {}
                ):
                    return NODE_NAVIGATE, "Lokaler MCP tools/list-Aufruf liest nur die Werkzeugregistrierung."
        return NODE_UNKNOWN_MUTATION, "HTTP-Mutationen ausserhalb expliziter lokaler Read-/Control-Pfade bleiben fail-closed."

    if tool_name == "services.restart":
        service = str(args.get("name") or args.get("service") or "").strip()
        if not service:
            return NODE_UNKNOWN_MUTATION, "Ein Dienstneustart braucht einen expliziten Dienstnamen."
        return NODE_CONTROL_RESTART, "Einzeln benannter Dienstneustart; das Tool validiert den Dienstnamen und fuehrt systemctl aus."

    if tool_name in _EXECUTION_NAMES:
        return (
            NODE_SHELL_AUTOMATION,
            "Explizit katalogisierte Ausfuehrungsaktion; keine stille Read-only-Hochstufung. "
            "Workflow- und Tool-Sandbox muessen eine konkrete Ausfuehrung separat erlauben.",
        )

    if tool_name == "atlas.refresh":
        return (
            NODE_BULK_MUTATION,
            "Atlas-Refresh ist eine bekannte globale Indexmutation; Umfang und Tool-Parameter bleiben sichtbar.",
        )

    if tool_name in _EXPLICIT_SIDE_EFFECT_NAMES:
        return (
            NODE_KNOWN_SIDE_EFFECT,
            "Explizit katalogisierte Nebenwirkung: bekannt und beobachtbar, aber nicht read-only. "
            "Tool-Pruefungen und verifizierte Workflow-Direktiven bleiben zustaendig.",
        )

    if tool_name == "vps.exec_allowlisted":
        return (
            NODE_SHELL_AUTOMATION,
            "Einzelne Ausfuehrung ueber das vorhandene allowlisted-Tool; dessen Kommando- und Arbeitsordnerpruefung bleibt zustaendig.",
        )

    if tool_name == "vps.shell":
        command = str(args.get("command", args.get("cmd", "")))
        if _shell_is_read_only_archive_listing(command):
            return NODE_SHELL_READ, "Archiv-Inhaltsverzeichnis lesen; keine Extraktion und keine Dateiaenderung."
        if _shell_is_explicit_archive_export(command, args.get("cwd")):
            return NODE_SINGLE_WRITE, "Gezielter ZIP-Export: neue Archivdatei aus explizit benannten, unveraenderten Quelldateien."
        playwright_command = command.lower()
        if (
            (
                playwright_command.startswith("node -e ")
                or playwright_command.startswith("tmpdir=/root/werkraum/tools/vps_mcp/tests node -e ")
            )
            and "/root/werkraum_deps/node_modules/playwright" in playwright_command
            and "connectovercdp" in playwright_command
            and "127.0.0.1:9222" in playwright_command
            and not any(
                token in playwright_command
                for token in (
                    "require('fs",
                    'require("fs',
                    "child_process",
                    "process.env",
                    "writefile",
                    "appendfile",
                    "unlink(",
                    "rm(",
                    "exec(",
                    "spawn(",
                )
            )
        ):
            return NODE_NAVIGATE, "Manueller Playwright-CDP-Einzelschritt am lokalen Chromium; kein Runner und keine Datei-/Shellautomation."
        if _SHELL_BACKGROUND_RE.search(command):
            return (
                NODE_BACKGROUND_JOB,
                "Hintergrund-/Detached-Lauf als Risiko erkannt; Auftrag, Ausfuehrungsgrenzen und spaetere Beobachtbarkeit beachten.",
            )
        if _SHELL_INDIRECTION_RE.search(command):
            return (
                NODE_SHELL_AUTOMATION,
                "Shell-Indirection wird als Automationsrisiko klassifiziert; der explizite Befehl laeuft durch die echte Tool-Sandbox und Pfadpruefung.",
            )
        if (
            _SHELL_INTERPRETER_RE.search(command)
            or _SHELL_LOOP_RE.search(command)
            or _SHELL_HEREDOC_RE.search(command)
        ):
            return (
                NODE_SHELL_AUTOMATION,
                "Interpreter-/Shell-Ausfuehrung ist eine Risikoklasse; Pfad-, Zeit-, Ausgabe- und Mount-Sandbox-Pruefungen des Tools entscheiden ueber die Ausfuehrung.",
            )
        if _shell_has_mutation(command):
            return (
                NODE_BULK_MUTATION,
                "Breitere Shell-Mutation erkannt: Risiko dokumentieren, Ausfuehrung unter Tool-Sandbox und aktuellen Auftragsgrenzen.",
            )
        if _shell_is_single_file_reader(command):
            return NODE_SHELL_READ, "Direkter Shell-Read bleibt beobachtbar, zaehlt aber nicht als belastbarer Datei-Lesebeleg."
        if _SHELL_FILE_READER_RE.search(command):
            return NODE_SHELL_READ, "Read-only Shell-Suche/Navigation darf Wege zeigen, zaehlt aber nicht als Lesebeweis."
        if _shell_is_allowed_diagnostic(command):
            return NODE_SHELL_READ, "Explizit erlaubte read-only Shell-Navigation/Diagnose ohne Dateiinhalt."
        return (
            NODE_SHELL_AUTOMATION,
            "Ein explizit angeforderter Shell-Befehl wird durch die serverseitige Pfad-, Zeit-, Ausgabe- und Mount-Sandbox geprueft.",
        )

    if tool_name == "vps.edit_file":
        raw_path = args.get("path", "")
        path = _resolve_absolute_path(raw_path)
        if path is None:
            return NODE_UNKNOWN_MUTATION, "Mutationen brauchen einen expliziten absoluten Zielpfad."
        if bool(args.get("replace_all", False)):
            return NODE_BULK_MUTATION, "Gezielter replace_all-Eingriff an genau einer Datei; Umfang beobachten, Versions- und Dateigrenzen pruefen."
        return NODE_SINGLE_EDIT, "Gezielte Aenderung genau einer bestehenden Datei ist erlaubt."

    if tool_name == "vps.write_file":
        raw_path = args.get("path", "")
        path = _resolve_absolute_path(raw_path)
        if path is None:
            return NODE_UNKNOWN_MUTATION, "Mutationen brauchen einen expliziten absoluten Zielpfad."
        return NODE_SINGLE_WRITE, "Eine einzelne Datei darf gezielt neu angelegt werden."

    if tool_name == "vps.delete":
        raw_path = args.get("path", "")
        try:
            raw_obj = Path(str(raw_path)).expanduser()
        except Exception:
            raw_obj = None
        if raw_obj is not None and raw_obj.is_symlink():
            if not raw_obj.is_absolute():
                return NODE_UNKNOWN_MUTATION, "Mutationen brauchen einen expliziten absoluten Zielpfad."
            return NODE_SINGLE_DELETE, "Ein expliziter Symlink darf nur als Link-Objekt selbst geloescht werden; sein Ziel bleibt unangetastet."
        path = _resolve_absolute_path(raw_path)
        if path is None:
            return NODE_UNKNOWN_MUTATION, "Mutationen brauchen einen expliziten absoluten Zielpfad."
        if path.is_dir():
            return NODE_BULK_MUTATION, "Ordner-Loeschung erkannt: Groessere Mutation; konkrete Werkzeuggrenzen und Auftragsfreigabe bleiben zustaendig."
        return NODE_SINGLE_DELETE, "Eine einzelne explizite Datei darf geloescht werden."

    if tool_name == "vps.move":
        raw_path = args.get("source", args.get("path", ""))
        path = _resolve_absolute_path(raw_path)
        if path is None:
            return NODE_UNKNOWN_MUTATION, "Mutationen brauchen einen expliziten absoluten Quellpfad."
        if path.is_dir():
            return NODE_BULK_MUTATION, "Ordner-Verschiebung erkannt: Umfang beobachten, konkrete Werkzeuggrenzen und Auftragsfreigabe pruefen."
        return NODE_SINGLE_MOVE, "Eine einzelne explizite Datei darf verschoben werden."

    if _AUTOMATED_READING_NAME_RE.search(tool_name):
        return (
            NODE_AUTOMATED_READING,
            "Automatischer Reader/Crawler/Indexer ist erlaubt; Reichweite und tatsaechliche Lektuere bleiben getrennt nachzuweisen.",
        )

    if tool_name.startswith("vps."):
        return NODE_UNKNOWN_MUTATION, "Unbekanntes vps.*-Werkzeug ist fail-closed, bis es explizit in den Arbeitsgraphen eingeordnet wurde."

    mutation_words = (
        "write", "edit", "delete", "move", "append", "create", "build", "generate",
        "import", "export", "convert", "save", "run", "exec", "install", "start",
        "stop", "restart", "update",
    )
    if any(word in tool_name.lower() for word in mutation_words):
        return NODE_UNKNOWN_MUTATION, "Unbekannte mutierende Aktion im geschuetzten Portfolio-State."

    return NODE_UNKNOWN_MUTATION, "Unbekanntes MCP-Werkzeug ist in dieser Reise fail-closed, bis wir es bewusst als Lesen, Navigation, Steuerung oder verbotene Aktion eingeordnet haben."


def capability_profile(tool_name: str) -> dict[str, Any]:
    """Kanonische, namensbasierte Grundfaehigkeit eines Tools.

    Diese Metadaten erteilen niemals eine Freigabe. Argumentabhaengige Denier und
    Workflow-/Directive-Gates bleiben zusaetzlich wirksam.
    """
    name = str(tool_name or "").strip()
    source = "explicit_catalog"

    if name in _CONTENT_READ_NAMES:
        effect = "CONTENT_READ"
        read_only = True
    elif name == "atlas.pulse":
        effect = "CONDITIONAL_CURSOR"
        read_only = False
        source = "argument_dependent"
    elif name in _NAVIGATION_NAMES or name.startswith("history."):
        effect = "READ_ONLY_NAVIGATION"
        read_only = True
    elif name.startswith("harness.") or name in _CONTROL_NAMES:
        effect = "CONTROL"
        read_only = False
        source = "server_direct_policy" if name.startswith("harness.") else source
    elif name in _EXECUTION_NAMES or name in {"vps.shell", "vps.exec_allowlisted"}:
        effect = "EXECUTION"
        read_only = False
    elif name in _EXPLICIT_SIDE_EFFECT_NAMES or name in {
        "vps.edit_file",
        "vps.write_file",
        "vps.delete",
        "vps.move",
        "services.restart",
    }:
        effect = "SIDE_EFFECT"
        read_only = False
    elif name == "network.http_probe":
        effect = "CONDITIONAL_NETWORK"
        read_only = False
    else:
        effect = "UNCLASSIFIED"
        read_only = False
        source = "unclassified_fail_closed"

    may_be_destructive = effect in {"SIDE_EFFECT", "EXECUTION", "CONDITIONAL_NETWORK", "CONDITIONAL_CURSOR"}
    return {
        "tool_name": name,
        "effect": effect,
        "read_only": read_only,
        "may_be_destructive": may_be_destructive,
        "idempotent_hint": read_only,
        "open_world": name in {"network.http_probe", "atomicmail.guenther_status"},
        "authority_mutating": effect == "CONTROL",
        "classification_source": source,
    }


_ALLOWED_NODES = {
    NODE_READ,
    NODE_NAVIGATE,
    NODE_SINGLE_EDIT,
    NODE_SINGLE_WRITE,
    NODE_SINGLE_DELETE,
    NODE_SINGLE_MOVE,
    NODE_SHELL_READ,
    NODE_CONTROL_RESTART,
    NODE_SHELL_AUTOMATION,
    NODE_BULK_MUTATION,
    NODE_KNOWN_SIDE_EFFECT,
    NODE_AUTOMATED_READING,
    NODE_BACKGROUND_JOB,
}

_BLOCKED_NODES = {
    NODE_UNKNOWN_MUTATION,
}


def evaluate_action(
    tool_name: str,
    args: dict[str, Any] | None,
    *,
    allow_direct_execution: bool = False,
) -> GraphDecision:
    args = args if isinstance(args, dict) else {}
    scoped = _project_scoped(tool_name, args)
    if not scoped:
        return GraphDecision(
            decision=DECISION_ALLOW,
            state="OUTSIDE_PORTFOLIO_POLICY",
            action_node=NODE_NAVIGATE,
            tool_name=tool_name,
            project_scoped=False,
            reason="Diese Aktion beruehrt den geschuetzten Portfolio-Arbeitsraum nicht.",
        )

    node, reason = _classify_portfolio_action(tool_name, args)
    direct_execution_allowed = allow_direct_execution and node == NODE_SHELL_AUTOMATION
    if node in _BLOCKED_NODES and not direct_execution_allowed:
        decision = DECISION_BLOCK
    elif node in _ALLOWED_NODES or direct_execution_allowed:
        decision = DECISION_ALLOW
    else:
        decision = DECISION_BLOCK

    return GraphDecision(
        decision=decision,
        state=STATE_MANUAL_DISCOVERY,
        action_node=node,
        tool_name=tool_name,
        project_scoped=True,
        reason=reason,
    )


def graph_snapshot() -> dict[str, Any]:
    edges = []
    for node in sorted(_ALLOWED_NODES):
        edges.append({"from": STATE_MANUAL_DISCOVERY, "to": node, "decision": DECISION_ALLOW})
    for node in sorted(_BLOCKED_NODES):
        edges.append({"from": STATE_MANUAL_DISCOVERY, "to": node, "decision": DECISION_BLOCK})
    edges.append({
        "from": "EXPLICIT_SHELL_EXECUTION + WORKFLOW_AUTHORITY_GATES",
        "to": NODE_SHELL_AUTOMATION,
        "decision": DECISION_ALLOW,
        "conditions": [
            "the concrete command is explicit",
            "an explicitly active task scope permits it, if one exists",
            "the underlying tool's command, path, timeout and mount-sandbox checks pass",
        ],
    })

    return {
        "active": True,
        "scope": str(PORTFOLIO_ROOT),
        "state": STATE_MANUAL_DISCOVERY,
        "policy_source": _POLICY_SOURCE,
        "nodes": [
            STATE_MANUAL_DISCOVERY,
            *sorted(_ALLOWED_NODES | _BLOCKED_NODES),
        ],
        "edges": edges,
        "principles": [
            "Der aktuelle Auftrag entscheidet, ob direktes Einzel-Lesen erforderlich ist; ein Auftrag kann auch Bauen oder Texten verlangen",
            "direkte Einzelaktionen und neugierige Navigation bleiben maximal moeglich",
            "RAG/Suche ist Kompass und Abenteuerraum, niemals Lesebeweis, Wahrheit oder Vollstaendigkeitsgarantie",
            "Einzelne Code-Dateien koennen wie andere Dateien im ausdruecklich autorisierten Zielscope geschrieben werden; der Suffix allein sperrt nichts",
            "Direkte einzelne Script-Aufrufe laufen durch die vorhandenen Tool- und Workflow-Pruefungen; dafuer wird kein zusaetzlicher TASK-Scope verlangt",
            "Dateinamen wie START.md oder MANIFEST.json begruenden fuer sich keine Sperre",
            "Risiken und Abweichungen beobachten und melden; nur echte Auftrags-, Berechtigungs- und Sicherheitsgrenzen duerfen hart blockieren",
            "ein Aktionsrisiko ist eine Klassifikation; die konkrete Tool-Sandbox und der aktuelle Auftrag entscheiden ueber die Ausfuehrung",
        ],
    }


def server_instructions() -> str:
    return (
        "Der ausdrueckliche Nutzerauftrag ist die Arbeitsgrundlage. Beobachtungen, Kritik, Zweifel und Gedanken sind kein automatischer Arbeitsauftrag; ohne eindeutige Anweisung keine Mutation. "
        "Lesen, Suche und RAG werden nur genutzt, wenn sie fuer den aktuellen Auftrag gebraucht werden; eine bestehende Datei wird vor ihrer Aenderung direkt gelesen. "
        "Nur echte Tool-, Pfad-, Secret-, Sandbox- oder Berechtigungsgrenzen sowie ausdruecklich dashboard-verifizierte DENY-Regeln duerfen hart blockieren. "
        "Bei einem echten BLOCK sofort die konkrete blockierte Aktion und den angezeigten Grund melden und die Sperre nicht ueber einen anderen Tool-Weg umgehen. Ist die Harness-Regel selbst veraltet, zu breit oder fehlerhaft, wird genau diese Ursache geprueft und korrigiert. "
        "Risikoklassen, Arbeitsmodi, Reminder, Protokollierung und Beobachtung duerfen Orientierung geben, erzeugen aber fuer sich keine zusaetzliche Arbeitsfreigabe."
    )