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


ERROR_REGISTER_ROOT = Path(
    os.environ.get(
        "FLEXTRAWURST_ERROR_REGISTER_ROOT",
        "/root/werkraum/_gpt/Fehlerregister",
    )
)
MAX_WINDOW_TURNS = 10
MAX_MESSAGE_CHARS = 250_000
MAX_WINDOW_CHARS = 1_000_000
MAX_FINDINGS = 40
MAX_EVIDENCE_CHARS = 900
REQUIRED_REVIEW_CATEGORIES = ("error",)
GATE_TTL_SECONDS = 1800
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}\Z")
_FINDING_ID_RE = re.compile(r"(?:erf-[a-f0-9]{20}|legacy-[a-f0-9]{32})\Z")
_CATEGORY_LABELS = {"error": "Fehler"}
_MARKER_RE = re.compile(r"<!-- error-register-finding:([A-Za-z0-9_-]+) -->")
_LEGACY_EVENT_RE = re.compile(r"<!-- error-register-event:([a-f0-9]{32}) -->")
_PENDING_GATES: dict[str, dict[str, Any]] = {}
_PENDING_GATES_LOCK = threading.Lock()

_SELF_ADMISSION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "DE_SELF_WRONG",
        re.compile(
            r"\bich\s+(?:lag|liege)\s+(?:komplett\s+)?falsch\b"
            r"|\bich\s+habe\s+mich\s+(?:geirrt|getäuscht)\b"
            r"|\bich\s+(?:habe|hatte)\s+einen\s+fehler\s+gemacht\b",
            re.IGNORECASE,
        ),
    ),
    (
        "DE_SELF_MISSED_OR_MISSTATED",
        re.compile(
            r"\bich\s+(?:habe|hatte)\s+(?:das|die|den|der|einen|eines|eine|"
            r"meine|meinen|meiner|mein)\b.{0,140}\b"
            r"(?:falsch|fehlerhaft|unzutreffend|übersehen|verwechselt|"
            r"missverstanden|verdreht)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "DE_SELF_CORRECTION",
        re.compile(
            r"\bich\s+(?:muss|möchte|werde)\s+(?:das|meine\s+"
            r"(?:aussage|antwort|behauptung|formulierung))\s+korrigieren\b"
            r"|\b(?:meine|mein)\s+(?:vorige|frühere|vorherige)\s+"
            r"(?:aussage|antwort|behauptung|formulierung)\s+(?:war|ist)\s+"
            r"(?:falsch|unzutreffend|fehlerhaft)\b"
            r"|\b(?:das|dies)\s+war\s+mein\s+fehler\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "EN_SELF_ADMISSION",
        re.compile(
            r"\bI\s+(?:was|got)\s+(?:completely\s+)?wrong\b"
            r"|\bI\s+(?:made|committed)\s+(?:an?\s+)?(?:error|mistake)\b"
            r"|\bI\s+(?:misread|misunderstood|misstated|overstated|"
            r"overlooked|missed|confused)\b"
            r"|\bThat\s+was\s+my\s+mistake\b",
            re.IGNORECASE,
        ),
    ),
)


class ErrorRegisterError(ValueError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_session_id(value: str) -> str:
    session_id = str(value or "").strip()
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ErrorRegisterError("Eine gültige session_id ist erforderlich.")
    return session_id


def _safe_label(value: str | None, default: str) -> str:
    text = str(value or default).strip()
    text = re.sub(r"[\r\n\t]+", " ", text)
    return text[:240] or default


def _paths(session_id: str, root: Path | None) -> tuple[Path, Path]:
    base = Path(root) if root is not None else ERROR_REGISTER_ROOT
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


def _header(session_id: str, created_at: str, source_surface: str) -> str:
    return (
        f"# Session-Fehlerregister: {html.escape(session_id)}\n\n"
        f"- Erstellt (UTC): {created_at}\n"
        f"- Oberfläche: {html.escape(source_surface)}\n"
        "- Prüfumfang: die letzten bis zu zehn vollständigen Eingabe-/Antwort-Paare "
        "einschließlich des aktuellen Antwortentwurfs.\n"
        "- Gespeichert werden ausschließlich belegte Fehler mit benannter Fehlerquelle; "
        "der übergebene Gesprächsverlauf wird nicht als Rohtext gespeichert.\n\n"
        "## Feststellungen\n"
    )


def _normalise_summary(value: str) -> str:
    text = re.sub(r"\s+", " ", value.casefold()).strip()
    return re.sub(r"[^\w]+", " ", text, flags=re.UNICODE).strip()


def _finding_id(
    category: str, source: str, summary: str, related_finding_id: str | None
) -> str:
    material = "\0".join(
        (category, _normalise_summary(source), _normalise_summary(summary), related_finding_id or "")
    )
    return "erf-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]


def _evidence_signatures(evidence: list[dict[str, str]]) -> list[str]:
    signatures: set[str] = set()
    for item in evidence:
        material = "\0".join(
            (item["speaker"], _normalise_summary(item["excerpt"]))
        )
        signatures.add(hashlib.sha256(material.encode("utf-8")).hexdigest()[:20])
    return sorted(signatures)


def _finding_marker(finding: dict[str, Any]) -> str:
    compact = {
        "finding_id": finding["finding_id"],
        "category": finding["category"],
        "source": finding.get("source", "unbekannt"),
        "summary": finding["summary"],
        "status": finding["status"],
        "related_finding_id": finding.get("related_finding_id"),
        "turn_id": finding["turn_id"],
        "evidence_signatures": finding.get("evidence_signatures", []),
    }
    raw = json.dumps(compact, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _known_findings(markdown: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _MARKER_RE.finditer(markdown):
        encoded = match.group(1)
        try:
            raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            item = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        finding_id = str(item.get("finding_id") or "")
        if not _FINDING_ID_RE.fullmatch(finding_id) or finding_id in seen:
            continue
        raw_category = str(item.get("category") or "")
        if raw_category not in {"error", "assistant_error", "legacy_self_admission"}:
            continue
        category = "error"
        default_source = (
            "von ChatGPT"
            if raw_category in {"assistant_error", "legacy_self_admission"}
            else "unbekannt"
        )
        source = _safe_label(item.get("source"), default_source)
        seen.add(finding_id)
        findings.append(
            {
                "finding_id": finding_id,
                "category": category,
                "source": source,
                "summary": str(item.get("summary") or ""),
                "status": str(item.get("status") or ""),
                "related_finding_id": item.get("related_finding_id"),
                "turn_id": str(item.get("turn_id") or ""),
                "evidence_signatures": [
                    str(value)
                    for value in item.get("evidence_signatures", [])
                    if isinstance(value, str)
                ],
            }
        )
    for match in _LEGACY_EVENT_RE.finditer(markdown):
        finding_id = "legacy-" + match.group(1)
        if finding_id in seen:
            continue
        seen.add(finding_id)
        findings.append(
            {
                "finding_id": finding_id,
                "category": "error",
                "source": "von ChatGPT",
                "summary": "Eine frühere Fehlerfeststellung ist bereits im Register belegt.",
                "status": "logged",
                "related_finding_id": None,
                "turn_id": "",
            }
        )
    return findings[-80:]


def begin_reply_gate(
    session_id: str,
    current_user_input: str,
    *,
    source_surface: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Read-only per-answer trigger; binds one current user input to the next stop check."""
    sid = _validate_session_id(session_id)
    if not isinstance(current_user_input, str) or not current_user_input.strip():
        raise ErrorRegisterError("current_user_input muss die aktuelle Nutzereingabe enthalten.")
    if len(current_user_input) > MAX_MESSAGE_CHARS:
        raise ErrorRegisterError("current_user_input überschreitet die zulässige Länge.")

    path, _ = _paths(sid, root)
    existing_markdown = path.read_text(encoding="utf-8") if path.is_file() else ""
    known = _known_findings(existing_markdown)
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    input_hash = hashlib.sha256(current_user_input.encode("utf-8")).hexdigest()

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
            "current_user_input_sha256": input_hash,
            "source_surface": _safe_label(source_surface, "MCP Antwort-Gate"),
        }

    return {
        "session_id": sid,
        "gate_token": token,
        "current_user_input_sha256": input_hash,
        "register_path": str(path),
        "register_exists": path.is_file(),
        "known_findings": known,
        "window_turn_limit": MAX_WINDOW_TURNS,
        "side_effects": "Nur Sessionregister gelesen; keine Datei geschrieben und kein VPS-Auftrag ausgeführt.",
        "next_step": (
            "Nach dem Antwortentwurf error_register_stop_hook mit genau diesem gate_token, "
            "der aktuellen Eingabe, dem Entwurf und bis zu zehn vollständigen Austauschen aufrufen."
        ),
    }


def detect_self_admissions(output: str) -> list[dict[str, str]]:
    if not isinstance(output, str):
        raise ErrorRegisterError("Assistant-Ausgaben müssen Text sein.")
    if len(output) > MAX_MESSAGE_CHARS:
        raise ErrorRegisterError("Assistant-Ausgabe überschreitet die zulässige Länge.")

    without_fences = re.sub(
        r"(?ms)^[ \t]*(?:\x60{3}|~~~)[^\n]*\n.*?^[ \t]*(?:\x60{3}|~~~)[ \t]*$",
        " ",
        output,
    )
    prose = "\n".join(line for line in without_fences.splitlines() if not re.match(r"^\s*>", line))
    matches: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for code, pattern in _SELF_ADMISSION_RULES:
        for match in pattern.finditer(prose):
            left = max(
                prose.rfind("\n", 0, match.start()),
                prose.rfind(".", 0, match.start()),
                prose.rfind("!", 0, match.start()),
                prose.rfind("?", 0, match.start()),
            ) + 1
            endings = [
                pos
                for marker in ("\n", ".", "!", "?")
                if (pos := prose.find(marker, match.end())) >= 0
            ]
            right = min(endings) + 1 if endings else len(prose)
            evidence = re.sub(r"\s+", " ", prose[left:right]).strip()[:MAX_EVIDENCE_CHARS]
            key = (code, evidence.casefold())
            if evidence and key not in seen:
                seen.add(key)
                matches.append({"code": code, "evidence": evidence})
                if len(matches) >= MAX_FINDINGS:
                    return matches
    return matches


def _normalise_window(raw_window: Any) -> list[dict[str, str]]:
    if not isinstance(raw_window, list) or not raw_window:
        raise ErrorRegisterError("conversation_window muss mindestens den aktuellen Austausch enthalten.")
    if len(raw_window) > MAX_WINDOW_TURNS:
        raise ErrorRegisterError(f"conversation_window darf höchstens {MAX_WINDOW_TURNS} Austausche enthalten.")

    window: list[dict[str, str]] = []
    total_chars = 0
    for index, raw_turn in enumerate(raw_window, start=1):
        if not isinstance(raw_turn, dict):
            raise ErrorRegisterError(f"conversation_window[{index - 1}] muss ein Objekt sein.")
        turn_id = _safe_label(str(raw_turn.get("turn_id") or f"turn-{index}"), f"turn-{index}")
        user_input = raw_turn.get("user_input")
        assistant_output = raw_turn.get("assistant_output")
        if not isinstance(user_input, str) or not isinstance(assistant_output, str):
            raise ErrorRegisterError("Jeder Austausch braucht user_input und assistant_output als Text.")
        if len(user_input) > MAX_MESSAGE_CHARS or len(assistant_output) > MAX_MESSAGE_CHARS:
            raise ErrorRegisterError("Ein Beitrag im Prüffenster überschreitet die zulässige Länge.")
        total_chars += len(user_input) + len(assistant_output)
        window.append(
            {
                "turn_id": turn_id,
                "user_input": user_input,
                "assistant_output": assistant_output,
            }
        )
    if total_chars > MAX_WINDOW_CHARS:
        raise ErrorRegisterError("conversation_window überschreitet die zulässige Gesamtgröße.")
    if not window[-1]["user_input"].strip() or not window[-1]["assistant_output"].strip():
        raise ErrorRegisterError("Der letzte Austausch muss aktuelle Eingabe und Antwortentwurf enthalten.")
    return window


def _validate_window_coverage(raw_coverage: Any, window: list[dict[str, str]]) -> str:
    coverage = str(raw_coverage or "")
    expected = "last_10" if len(window) == MAX_WINDOW_TURNS else "all_available_below_10"
    if coverage != expected:
        raise ErrorRegisterError(
            "window_coverage muss last_10 sein, wenn zehn Austausche übergeben werden, "
            "sonst all_available_below_10."
        )
    return coverage


def _validate_reviewed_categories(raw_categories: Any) -> list[str]:
    if raw_categories != ["error"]:
        raise ErrorRegisterError(
            "reviewed_categories darf ausschließlich die Fehlerprüfung enthalten."
        )
    return ["error"]


def _validate_findings(raw_findings: Any, window: list[dict[str, str]]) -> list[dict[str, Any]]:
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list) or len(raw_findings) > MAX_FINDINGS:
        raise ErrorRegisterError(f"findings muss eine Liste mit höchstens {MAX_FINDINGS} Einträgen sein.")

    turns = {item["turn_id"]: item for item in window}
    validated: list[dict[str, Any]] = []
    for index, raw_item in enumerate(raw_findings):
        if not isinstance(raw_item, dict):
            raise ErrorRegisterError(f"findings[{index}] muss ein Objekt sein.")
        category = str(raw_item.get("category") or "").strip()
        if category != "error":
            raise ErrorRegisterError(
                "category muss error sein; dieses Register nimmt ausschließlich Fehler auf."
            )
        source = re.sub(r"\s+", " ", str(raw_item.get("source") or "")).strip()
        if not source or len(source) > 120:
            raise ErrorRegisterError(
                "source muss die Fehlerquelle mit 1 bis 120 Zeichen benennen."
            )
        summary = re.sub(r"\s+", " ", str(raw_item.get("summary") or "")).strip()
        if not summary or len(summary) > 600:
            raise ErrorRegisterError("Jede Fehlerfeststellung braucht eine Zusammenfassung bis 600 Zeichen.")
        status = str(raw_item.get("status") or "open")
        if status not in {"open", "resolved", "unresolved", "unclear"}:
            raise ErrorRegisterError("status muss open, resolved, unresolved oder unclear sein.")
        related_id = raw_item.get("related_finding_id")
        already_logged_id = raw_item.get("already_logged_id")
        if related_id is not None:
            related_id = str(related_id)
            if not _FINDING_ID_RE.fullmatch(related_id):
                raise ErrorRegisterError("related_finding_id hat kein gültiges Register-ID-Format.")
        if already_logged_id is not None:
            already_logged_id = str(already_logged_id)
            if not _FINDING_ID_RE.fullmatch(already_logged_id):
                raise ErrorRegisterError("already_logged_id hat kein gültiges Register-ID-Format.")

        raw_evidence = raw_item.get("evidence")
        if not isinstance(raw_evidence, list) or not 1 <= len(raw_evidence) <= 3:
            raise ErrorRegisterError("Jede Feststellung braucht ein bis drei genaue Belegstellen.")
        evidence: list[dict[str, str]] = []
        for evidence_item in raw_evidence:
            if not isinstance(evidence_item, dict):
                raise ErrorRegisterError("Eine Belegstelle muss ein Objekt sein.")
            evidence_turn = str(evidence_item.get("turn_id") or "")
            speaker = str(evidence_item.get("speaker") or "")
            excerpt = re.sub(r"\s+", " ", str(evidence_item.get("excerpt") or "")).strip()
            if speaker not in {"user", "assistant"} or evidence_turn not in turns:
                raise ErrorRegisterError("Belegstellen brauchen eine gültige turn_id und speaker.")
            if not excerpt or len(excerpt) > MAX_EVIDENCE_CHARS:
                raise ErrorRegisterError("Belegstellen müssen zwischen 1 und 900 Zeichen lang sein.")
            source_text = turns[evidence_turn]["user_input" if speaker == "user" else "assistant_output"]
            if excerpt not in re.sub(r"\s+", " ", source_text):
                raise ErrorRegisterError(
                    f"Belegstelle für {evidence_turn} ({speaker}) kommt nicht wortgetreu im Prüffenster vor."
                )
            evidence.append({"turn_id": evidence_turn, "speaker": speaker, "excerpt": excerpt})

        turn_id = _safe_label(str(raw_item.get("turn_id") or evidence[0]["turn_id"]), evidence[0]["turn_id"])
        validated.append(
            {
                "category": category,
                "source": source,
                "summary": summary,
                "status": status,
                "turn_id": turn_id,
                "related_finding_id": related_id,
                "already_logged_id": already_logged_id,
                "evidence": evidence,
            }
        )
    return validated


def _auto_findings(window: list[dict[str, str]]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for turn in window:
        for item in detect_self_admissions(turn["assistant_output"]):
            results.append(
                {
                    "category": "error",
                    "source": "von ChatGPT",
                    "summary": f"ChatGPT benennt einen eigenen Fehler: {item['evidence']}",
                    "status": "open",
                    "turn_id": turn["turn_id"],
                    "related_finding_id": None,
                    "already_logged_id": None,
                    "evidence": [
                        {
                            "turn_id": turn["turn_id"],
                            "speaker": "assistant",
                            "excerpt": item["evidence"],
                        }
                    ],
                    "detector": item["code"],
                }
            )
    return results


def _render_finding(finding: dict[str, Any]) -> str:
    lines = [
        "",
        f"### {finding['finding_id']} · {_CATEGORY_LABELS[finding['category']]} · {finding['status']}",
        f"- Austausch: {html.escape(finding['turn_id'])}",
        f"- Fehlerquelle: {html.escape(finding.get('source', 'unbekannt'))}",
        f"- Feststellung: {html.escape(finding['summary'])}",
    ]
    if finding.get("related_finding_id"):
        lines.append(f"- Bezieht sich auf: {html.escape(finding['related_finding_id'])}")
    # Belegstellen bleiben intern für Prüfung und Deduplizierung; sie werden nicht ausgegeben.
    if finding.get("detector"):
        lines.append(f"- Ergänzende Mustererkennung: {html.escape(finding['detector'])}")
    lines.append(f"<!-- error-register-finding:{_finding_marker(finding)} -->")
    return "\n".join(lines) + "\n"


def _strip_visible_evidence(markdown: str) -> str:
    return re.sub(r"(?m)^- Belegstellen:\n(?:  - .*\n)*", "", markdown)


def _consume_gate(session_id: str, gate_token: str, current_input_hash: str) -> dict[str, Any]:
    with _PENDING_GATES_LOCK:
        gate = _PENDING_GATES.get(session_id)
        if not gate:
            raise ErrorRegisterError(
                "Kein offenes Antwort-Gate. Vor dem Entwurf zuerst error_register_start_hook aufrufen."
            )
        age = time.monotonic() - float(gate.get("created_monotonic", 0))
        if age > GATE_TTL_SECONDS:
            _PENDING_GATES.pop(session_id, None)
            raise ErrorRegisterError("Das Antwort-Gate ist abgelaufen; Start-Hook erneut aufrufen.")
        if not secrets.compare_digest(str(gate.get("token") or ""), str(gate_token or "")):
            raise ErrorRegisterError("gate_token stimmt nicht mit dem offenen Antwort-Gate überein.")
        if not secrets.compare_digest(
            str(gate.get("current_user_input_sha256") or ""), current_input_hash
        ):
            raise ErrorRegisterError(
                "Die aktuelle Nutzereingabe im Prüffenster stimmt nicht mit dem Start-Gate überein."
            )
        _PENDING_GATES.pop(session_id, None)
        return dict(gate)


def stop_check(
    session_id: str,
    gate_token: str,
    conversation_window: Any,
    findings: Any = None,
    *,
    window_coverage: Any = None,
    reviewed_categories: Any = None,
    source_surface: str | None = None,
    root: Path | None = None,
    include_markdown: bool = False,
) -> dict[str, Any]:
    sid = _validate_session_id(session_id)
    window = _normalise_window(conversation_window)
    coverage = _validate_window_coverage(window_coverage, window)
    reviewed = _validate_reviewed_categories(reviewed_categories)
    latest_input_hash = hashlib.sha256(window[-1]["user_input"].encode("utf-8")).hexdigest()
    latest_draft = window[-1]["assistant_output"]
    proposed = _validate_findings(findings, window)
    auto_findings = _auto_findings(window)
    for automatic in auto_findings:
        auto_quote = _normalise_summary(automatic["evidence"][0]["excerpt"])
        already_covered = any(
            item["category"] == "error"
            and item.get("source") == "von ChatGPT"
            and any(
                auto_quote in _normalise_summary(evidence["excerpt"])
                or _normalise_summary(evidence["excerpt"]) in auto_quote
                for evidence in item["evidence"]
                if evidence["turn_id"] == automatic["turn_id"]
                and evidence["speaker"] == "assistant"
            )
            for item in proposed
        )
        if not already_covered:
            proposed.append(automatic)

    path, lock_path = _paths(sid, root)
    existing_markdown = path.read_text(encoding="utf-8") if path.is_file() else ""
    known = _known_findings(existing_markdown)
    known_by_id = {item["finding_id"]: item for item in known}
    valid_ids = set(known_by_id)
    known_evidence = {
        (item["category"], item.get("source", "unbekannt"), signature)
        for item in known
        for signature in item.get("evidence_signatures", [])
    }

    prepared: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_evidence: set[tuple[str, str, str]] = set()
    for finding in proposed:
        already_logged_id = finding.get("already_logged_id")
        if already_logged_id:
            if already_logged_id not in valid_ids:
                raise ErrorRegisterError(
                    "already_logged_id muss auf einen im Start-Gate zurückgegebenen Registereintrag zeigen."
                )
            finding["duplicate_of"] = already_logged_id
            continue
        related = finding.get("related_finding_id")
        if related and related not in valid_ids and related not in seen_ids:
            raise ErrorRegisterError(
                "related_finding_id muss auf eine vorhandene oder vorher im selben Aufruf erzeugte Feststellung zeigen."
            )
        finding_id = _finding_id(
            finding["category"], finding["source"], finding["summary"], related
        )
        finding["finding_id"] = finding_id
        signatures = _evidence_signatures(finding["evidence"])
        finding["evidence_signatures"] = signatures
        duplicate_evidence = any(
            (finding["category"], finding["source"], signature) in known_evidence
            or (finding["category"], finding["source"], signature) in seen_evidence
            for signature in signatures
        )
        if finding_id in valid_ids or finding_id in seen_ids or duplicate_evidence:
            finding["duplicate_of"] = finding_id
            continue
        finding["source_surface"] = _safe_label(source_surface, "MCP Stop-Hook")
        prepared.append(finding)
        seen_ids.add(finding_id)
        valid_ids.add(finding_id)
        seen_evidence.update(
            (finding["category"], finding["source"], signature) for signature in signatures
        )

    gate = _consume_gate(sid, gate_token, latest_input_hash)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    checked_at = _utc_now()
    serialized_window = json.dumps(window, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    window_sha256 = hashlib.sha256(serialized_window.encode("utf-8")).hexdigest()
    draft_sha256 = hashlib.sha256(latest_draft.encode("utf-8")).hexdigest()

    lock = _session_lock(lock_path)
    try:
        before_write = path.read_text(encoding="utf-8") if path.is_file() else None
        register_created = before_write is None
        if not path.exists():
            with path.open("x", encoding="utf-8") as handle:
                os.chmod(path, 0o600)
                handle.write(
                    _header(
                        sid,
                        checked_at,
                        _safe_label(source_surface, gate.get("source_surface", "MCP Stop-Hook")),
                    )
                )
                handle.flush()
                os.fsync(handle.fileno())
        current = path.read_text(encoding="utf-8")
        sanitized_current = _strip_visible_evidence(current)
        if sanitized_current != current:
            with path.open("w", encoding="utf-8") as handle:
                handle.write(sanitized_current)
                handle.flush()
                os.fsync(handle.fileno())
            current = sanitized_current
        if "## Feststellungen" not in current:
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n\n## Feststellungen\n")
                handle.flush()
                os.fsync(handle.fileno())
        for finding in prepared:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(_render_finding(finding))
                handle.flush()
                os.fsync(handle.fileno())
        updated = path.read_text(encoding="utf-8")
        register_changed = before_write != updated

        result: dict[str, Any] = {
            "session_id": sid,
            "register_path": str(path),
            "register_created": register_created,
            "register_changed": register_changed,
            "published_files": (
                [{"path": str(path), "mime_type": "text/markdown"}]
                if register_changed
                else []
            ),
            "gate_consumed": True,
            "current_input_matched_gate": True,
            "window_turn_count": len(window),
            "window_limit": MAX_WINDOW_TURNS,
            "window_coverage": coverage,
            "window_sha256": window_sha256,
            "draft_sha256": draft_sha256,
            "checked_at_utc": checked_at,
            "reviewed_categories": reviewed,
            "findings_seen": len(proposed),
            "new_findings_written": len(prepared),
            "duplicates_or_already_logged": len(proposed) - len(prepared),
            "new_findings": [
                {
                    "finding_id": item["finding_id"],
                    "category": item["category"],
                    "source": item["source"],
                    "summary": item["summary"],
                    "status": item["status"],
                }
                for item in prepared
            ],
            "conversation_text_stored": False,
            "draft_must_match_sha256": draft_sha256,
        }
        if include_markdown:
            result["register_markdown"] = updated
        return result
    finally:
        _release_lock(lock)
