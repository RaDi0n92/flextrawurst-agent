from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any


class SkillScriptRunnerError(ValueError):
    pass


# Scripts are trusted server-side Python modules, loaded from this fixed directory.
# Callers can select a registered ID; they cannot pass a path, source string, or command.
_SCRIPT_ROOT = Path(__file__).resolve().parent
_SCRIPT_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_MAX_ARGUMENT_BYTES = 1_500_000
_MAX_RESULT_BYTES = 1_500_000

_SCRIPT_REGISTRY: dict[str, dict[str, Any]] = {
    "error_register_start": {
        "filename": "skill_script_error_register_start.py",
        "required": frozenset({"session_id", "current_user_input"}),
        "optional": frozenset({"source_surface"}),
    },
    "error_register_stop": {
        "filename": "skill_script_error_register_stop.py",
        "required": frozenset({
            "session_id",
            "gate_token",
            "conversation_window",
            "findings",
            "window_coverage",
            "reviewed_categories",
        }),
        "optional": frozenset({"source_surface", "include_markdown"}),
    },
    "trace_register_start": {
        "filename": "skill_script_trace_register_start.py",
        "required": frozenset({"session_id", "current_input_sha256"}),
        "optional": frozenset(),
    },
    "trace_register_stop": {
        "filename": "skill_script_trace_register_stop.py",
        "required": frozenset({
            "session_id",
            "gate_token",
            "current_input_sha256",
            "reviewed_turns",
            "trace_items",
            "window_coverage",
            "draft",
        }),
        "optional": frozenset({"include_markdown"}),
    },
}

PUBLIC_SCRIPT_IDS = ("trace_register_start", "trace_register_stop")
if not set(PUBLIC_SCRIPT_IDS).issubset(_SCRIPT_REGISTRY):
    raise RuntimeError("The public skill-script allowlist must be present in the trusted registry.")

_SCRIPT_MODULES: dict[str, ModuleType] = {}


def registered_script_ids() -> tuple[str, ...]:
    return tuple(sorted(_SCRIPT_REGISTRY))


def _load_registered_script(script_id: str) -> ModuleType:
    spec = _SCRIPT_REGISTRY[script_id]
    filename = str(spec["filename"])
    if Path(filename).name != filename or not filename.endswith(".py"):
        raise SkillScriptRunnerError("Ungültiger registrierter Skriptpfad.")

    script_path = _SCRIPT_ROOT / filename
    if script_path.is_symlink():
        raise SkillScriptRunnerError("Registrierte Skripte dürfen keine Symlinks sein.")
    try:
        resolved_root = _SCRIPT_ROOT.resolve(strict=True)
        resolved_script = script_path.resolve(strict=True)
    except OSError as exc:
        raise SkillScriptRunnerError(f"Registriertes Skript fehlt: {script_id}") from exc
    if resolved_script.parent != resolved_root or not resolved_script.is_file():
        raise SkillScriptRunnerError("Registriertes Skript liegt außerhalb des Runner-Verzeichnisses.")

    cached = _SCRIPT_MODULES.get(script_id)
    if cached is not None:
        return cached

    module_name = f"_trusted_skill_script_{script_id}"
    module_spec = importlib.util.spec_from_file_location(module_name, resolved_script)
    if module_spec is None or module_spec.loader is None:
        raise SkillScriptRunnerError(f"Skript konnte nicht geladen werden: {script_id}")

    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise

    if not callable(getattr(module, "run", None)):
        sys.modules.pop(module_name, None)
        raise SkillScriptRunnerError(f"Registriertes Skript {script_id} hat keinen run(arguments)-Einstieg.")

    _SCRIPT_MODULES[script_id] = module
    return module


def run_registered_script(script_id: str, arguments: Any) -> dict[str, Any]:
    if not isinstance(script_id, str) or not _SCRIPT_ID_RE.fullmatch(script_id):
        raise SkillScriptRunnerError("script_id muss eine registrierte Kennung sein.")
    if script_id not in _SCRIPT_REGISTRY:
        raise SkillScriptRunnerError(
            f"Unbekanntes Skript {script_id!r}. Registriert: {', '.join(registered_script_ids())}"
        )
    if not isinstance(arguments, dict):
        raise SkillScriptRunnerError("arguments muss ein JSON-Objekt sein.")

    spec = _SCRIPT_REGISTRY[script_id]
    keys = set(arguments)
    missing = set(spec["required"]) - keys
    unknown = keys - set(spec["required"]) - set(spec["optional"])
    if missing:
        raise SkillScriptRunnerError(f"Für {script_id} fehlen Argumente: {', '.join(sorted(missing))}.")
    if unknown:
        raise SkillScriptRunnerError(f"Für {script_id} sind diese Argumente nicht freigegeben: {', '.join(sorted(unknown))}.")

    try:
        encoded_arguments = json.dumps(
            arguments, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SkillScriptRunnerError("arguments muss vollständig JSON-serialisierbar sein.") from exc
    if len(encoded_arguments) > _MAX_ARGUMENT_BYTES:
        raise SkillScriptRunnerError("arguments überschreitet das zulässige Größenlimit.")

    module = _load_registered_script(script_id)
    result = module.run(dict(arguments))
    if not isinstance(result, dict):
        raise SkillScriptRunnerError("Ein registriertes Skript muss ein JSON-Objekt zurückgeben.")
    try:
        encoded_result = json.dumps(
            result, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SkillScriptRunnerError("Das Skriptergebnis ist nicht JSON-serialisierbar.") from exc
    if len(encoded_result) > _MAX_RESULT_BYTES:
        raise SkillScriptRunnerError("Das Skriptergebnis überschreitet das zulässige Größenlimit.")

    return {
        "script_id": script_id,
        "execution": "trusted_in_process",
        "result": result,
    }
