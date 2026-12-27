from __future__ import annotations

import base64
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


TRACE_REGISTER_ROOT = Path(
    os.environ.get(
        "FLEXTRAWURST_TRACE_REGISTER_ROOT",
        "/root/werkraum/_gpt/Spurenregister",
    )
)
MAX_WINDOW_TURNS = 10
MAX_MESSAGE_CHARS = 250_000
MAX_TRACE_ITEMS = 40
MAX_QUESTIONS = 5
GATE_TTL_SECONDS = 1800
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}\Z")
_TRACE_ID_RE = re.compile(r"spur-[a-f0-9]{20}\Z")
_SHA256_RE = re.compile(r"[a-f0-9]{64}\Z")
_MARKER_RE = re.compile(r"<!-- trace-register-entry:([A-Za-z0-9_-]+) -->")
_QUOTE_CHARS = set('"“”„«»`')
_PENDING_GATES: dict[str, dict[str, Any]] = {}
_PENDING_GATES_LOCK = threading.Lock()


class TraceRegisterError(ValueError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_session_id(value: str) -> str:
    session_id = str(value or "").strip()
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise TraceRegisterError("Eine gültige session_id ist erforderlich.")
    return session_id


def _safe_text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise TraceRegisterError(f"{field} muss Text enthalten.")
    text = re.sub(r"\s+", " ", value).strip()
    if not text or len(text) > limit:
        raise TraceRegisterError(f"{field} muss zwischen 1 und {limit} Zeichen lang sein.")
    if any(char in text for char in _QUOTE_CHARS):
        raise TraceRegisterError(f"{field} darf keine wörtlichen Zitate enthalten.")
    return text


def _paths(session_id: str, root: Path | None) -> tuple[Path, Path]:
    base = Path(root) if root is not None else TRACE_REGISTER_ROOT
    return base / f"{session_id}.md", base / ".locks" / f"{session_id}.lock"


def _session_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = lock_path.open("a+", encoding="utf-8")
    os.chmod(lock_path, 0o600)
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _release_lock(handle) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _normalise(value: str) -> str:
    text = re.sub(r"\s+", " ", value.casefold()).strip()
    return re.sub(r"[^\w?]+", " ", text, flags=re.UNICODE).strip()


def _trace_id(item: dict[str, Any]) -> str:
    material = json.dumps(
        {
            "observation": _normalise(item["observation"]),
            "why_notable": _normalise(item["why_notable"]),
            "questions": [_normalise(value) for value in item["questions"]],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "spur-" + hashlib.sha256(material).hexdigest()[:20]


def _trace_marker(item: dict[str, Any]) -> str:
    compact = {
        "trace_id": item["trace_id"],
        "turn_id": item["turn_id"],
        "observation": item["observation"],
        "why_notable": item["why_notable"],
        "questions": item["questions"],
    }
    raw = json.dumps(compact, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _known_traces(markdown: str) -> list[dict[str, Any]]:
    traces: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _MARKER_RE.finditer(markdown):
        try:
            raw = base64.urlsafe_b64decode(match.group(1) + "=" * (-len(match.group(1)) % 4))
            item = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        trace_id = str(item.get("trace_id") or "")
        questions = item.get("questions")
        if (
            not _TRACE_ID_RE.fullmatch(trace_id)
            or trace_id in seen
            or not isinstance(questions, list)
            or not all(isinstance(value, str) for value in questions)
        ):
            continue
        seen.add(trace_id)
        traces.append(
            {
                "trace_id": trace_id,
                "turn_id": str(item.get("turn_id") or ""),
                "observation": str(item.get("observation") or ""),
                "why_notable": str(item.get("why_notable") or ""),
                "questions": questions,
            }
        )
    return traces[-80:]


def begin_trace_gate(
    session_id: str,
    current_input_sha256: str,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Bind a precomputed input hash; raw user text never enters this service."""
    sid = _validate_session_id(session_id)
    if not isinstance(current_input_sha256, str) or not _SHA256_RE.fullmatch(current_input_sha256):
        raise TraceRegisterError("current_input_sha256 muss ein SHA-256-Hash sein.")

    path, _ = _paths(sid, root)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    known = _known_traces(existing)
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    input_hash = current_input_sha256

    with _PENDING_GATES_LOCK:
        expired = [
            key
            for key, value in _PENDING_GATES.items()
            if now - float(value.get("created_monotonic", now)) > GATE_TTL_SECONDS
        ]
        for key in expired:
            _PENDING_GATES.pop(key, None)
        _PENDING_GATES[sid] = {
            "token": token,
            "created_monotonic": now,
            "current_input_sha256": input_hash,
        }

    return {
        "session_id": sid,
        "gate_token": token,
        "current_input_sha256": input_hash,
        "register_path": str(path),
        "register_exists": path.is_file(),
        "known_traces": known,
        "window_turn_limit": MAX_WINDOW_TURNS,
        "side_effects": "Nur Spurenregister gelesen; Eingabetext nicht gespeichert und keine Datei geschrieben.",
        "next_step": (
            "Nach dem Antwortentwurf trace_register_stop mit gate_token, current_input_sha256, "
            "reviewed_turns, trace_items, window_coverage und draft aufrufen. Keine Rohdialoge oder Zitate übergeben."
        ),
    }


def _validate_reviewed_turns(raw_turns: Any, coverage: Any) -> tuple[list[str], str]:
    if not isinstance(raw_turns, list) or not 1 <= len(raw_turns) <= MAX_WINDOW_TURNS:
        raise TraceRegisterError("reviewed_turns muss ein bis zehn Austausche enthalten.")
    turns: list[str] = []
    for raw in raw_turns:
        turn_id = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
        if not turn_id or len(turn_id) > 120 or turn_id in turns:
            raise TraceRegisterError("reviewed_turns braucht eindeutige, kurze turn_id-Werte.")
        turns.append(turn_id)
    expected = "last_10" if len(turns) == MAX_WINDOW_TURNS else "all_available_below_10"
    coverage = str(coverage or "")
    if coverage != expected:
        raise TraceRegisterError("window_coverage passt nicht zur Anzahl der geprüften Austausche.")
    return turns, coverage


def _validate_trace_items(raw_items: Any, reviewed_turns: list[str]) -> list[dict[str, Any]]:
    if raw_items is None:
        raw_items = []
    if not isinstance(raw_items, list) or len(raw_items) > MAX_TRACE_ITEMS:
        raise TraceRegisterError(f"trace_items muss eine Liste mit höchstens {MAX_TRACE_ITEMS} Einträgen sein.")

    allowed = {"turn_id", "observation", "why_notable", "questions"}
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise TraceRegisterError(f"trace_items[{index}] muss ein Objekt sein.")
        unknown = set(raw) - allowed
        if unknown:
            raise TraceRegisterError("Spureneinträge enthalten nur turn_id, observation, why_notable und questions.")
        turn_id = str(raw.get("turn_id") or "")
        if turn_id not in reviewed_turns:
            raise TraceRegisterError("Jede Spur muss auf einen geprüften Austausch zeigen.")
        observation = _safe_text(raw.get("observation"), "observation", 500)
        why_notable = _safe_text(raw.get("why_notable"), "why_notable", 400)
        questions = raw.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
            raise TraceRegisterError(f"Jede Spur braucht ein bis {MAX_QUESTIONS} offene Fragen.")
        clean_questions = []
        for question in questions:
            clean = _safe_text(question, "question", 300)
            if not clean.endswith("?"):
                raise TraceRegisterError("Jede offene Frage muss mit einem Fragezeichen enden.")
            clean_questions.append(clean)
        items.append(
            {
                "turn_id": turn_id,
                "observation": observation,
                "why_notable": why_notable,
                "questions": clean_questions,
            }
        )
    return items


def _consume_gate(session_id: str, gate_token: str, input_hash: str) -> dict[str, Any]:
    with _PENDING_GATES_LOCK:
        gate = _PENDING_GATES.get(session_id)
        if not gate:
            raise TraceRegisterError("Kein offenes Spuren-Gate. Zuerst trace_register_start aufrufen.")
        age = time.monotonic() - float(gate.get("created_monotonic", 0))
        if age > GATE_TTL_SECONDS:
            _PENDING_GATES.pop(session_id, None)
            raise TraceRegisterError("Das Spuren-Gate ist abgelaufen; Start erneut aufrufen.")
        if not secrets.compare_digest(str(gate.get("token") or ""), str(gate_token or "")):
            raise TraceRegisterError("gate_token stimmt nicht mit dem offenen Spuren-Gate überein.")
        if not secrets.compare_digest(str(gate.get("current_input_sha256") or ""), input_hash):
            raise TraceRegisterError("current_input_sha256 stimmt nicht mit dem Start-Gate überein.")
        _PENDING_GATES.pop(session_id, None)
        return dict(gate)


def _header(session_id: str, created_at: str) -> str:
    return (
        f"# Session-Spurenregister: {html.escape(session_id)}\n\n"
        f"- Erstellt (UTC): {created_at}\n"
        "- Prüfumfang: die letzten bis zu zehn Austausche; nur geprüfte Austausch-IDs werden übergeben.\n"
        "- Gespeichert werden paraphrasierte Beobachtungen, der Anlass für ihre Relevanz und offene Fragen.\n"
        "- Gesprächswortlaut, Zitate, Fehlerurteile und Verantwortungszuweisungen werden nicht gespeichert.\n\n"
        "## Spuren und Fragen\n"
    )


def _render_trace(item: dict[str, Any]) -> str:
    lines = [
        "",
        f"### {item['trace_id']} · Austausch {html.escape(item['turn_id'])}",
        f"- Beobachtung: {html.escape(item['observation'])}",
        f"- Warum auffällig: {html.escape(item['why_notable'])}",
        "- Offene Fragen:",
    ]
    lines.extend(f"  - {html.escape(question)}" for question in item["questions"])
    lines.append(f"<!-- trace-register-entry:{_trace_marker(item)} -->")
    return "\n".join(lines) + "\n"


def stop_trace_check(
    session_id: str,
    gate_token: str,
    current_input_sha256: str,
    reviewed_turns: Any,
    trace_items: Any,
    draft: Any,
    *,
    window_coverage: Any,
    root: Path | None = None,
    include_markdown: bool = False,
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    if not isinstance(current_input_sha256, str) or not _SHA256_RE.fullmatch(current_input_sha256):
        raise TraceRegisterError("current_input_sha256 muss ein SHA-256-Hash sein.")
    if not isinstance(draft, str) or not draft.strip():
        raise TraceRegisterError("draft muss den fertigen Antwortentwurf enthalten.")
    if len(draft) > MAX_MESSAGE_CHARS:
        raise TraceRegisterError("draft überschreitet die zulässige Länge.")

    turns, coverage = _validate_reviewed_turns(reviewed_turns, window_coverage)
    proposed = _validate_trace_items(trace_items, turns)
    gate = _consume_gate(sid, gate_token, current_input_sha256)
    path, lock_path = _paths(sid, root)
    checked_at = _utc_now()
    draft_sha256 = hashlib.sha256(draft.encode("utf-8")).hexdigest()

    lock = _session_lock(lock_path)
    try:
        before = path.read_text(encoding="utf-8") if path.is_file() else None
        current = before or ""
        known = _known_traces(current)
        known_ids = {item["trace_id"] for item in known}
        prepared: list[dict[str, Any]] = []
        for item in proposed:
            item["trace_id"] = _trace_id(item)
            if item["trace_id"] not in known_ids:
                prepared.append(item)
                known_ids.add(item["trace_id"])

        created = before is None and bool(prepared)
        if prepared:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if before is None:
                with path.open("x", encoding="utf-8") as handle:
                    os.chmod(path, 0o600)
                    handle.write(_header(sid, checked_at))
                    handle.flush()
                    os.fsync(handle.fileno())
            elif "## Spuren und Fragen" not in current:
                with path.open("a", encoding="utf-8") as handle:
                    handle.write("\n\n## Spuren und Fragen\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            with path.open("a", encoding="utf-8") as handle:
                for item in prepared:
                    handle.write(_render_trace(item))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(path, 0o600)

        updated = path.read_text(encoding="utf-8") if path.is_file() else ""
        changed = before != updated
        result: dict[str, Any] = {
            "session_id": sid,
            "register_path": str(path),
            "register_created": created,
            "register_changed": changed,
            "published_files": [{"path": str(path), "mime_type": "text/markdown"}] if changed else [],
            "gate_consumed": True,
            "current_input_matched_gate": True,
            "reviewed_turn_count": len(turns),
            "window_limit": MAX_WINDOW_TURNS,
            "window_coverage": coverage,
            "draft_sha256": draft_sha256,
            "checked_at_utc": checked_at,
            "trace_items_seen": len(proposed),
            "new_traces_written": len(prepared),
            "duplicates_or_already_logged": len(proposed) - len(prepared),
            "new_traces": [
                {
                    "trace_id": item["trace_id"],
                    "turn_id": item["turn_id"],
                    "observation": item["observation"],
                    "why_notable": item["why_notable"],
                    "questions": item["questions"],
                }
                for item in prepared
            ],
            "conversation_text_stored": False,
            "raw_user_text_in_stop_request": False,
            "draft_must_match_sha256": draft_sha256,
        }
        if include_markdown:
            result["register_markdown"] = updated
        return result
    finally:
        _release_lock(lock)
