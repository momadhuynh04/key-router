"""Shared atomic reader/writer and schema normalizer for `config.json`.

Canonical `config.json` layout:
  - `client_models`: single source of truth for `default_model` + `selected` direct models
  - `custom_providers`: user-defined OpenAI/Anthropic-compatible providers
  - `runtime`: stream_mode, rate limit, codex_context_window
  - `image_limits`: enable, max_images, keep_recent, placeholder, max_bytes, routes
  - `notifications`: enabled, sound
  - `allowed_roots`: workspace safety fence for skills/Test lab/tools
  - `detected`: unified `clients` (`claude`, `codex`) + `ides` detection cache
  - `recent_dirs`: last launch folders

Legacy keys (`model_mappings` mirroring default_model, `ide_detected`,
`codex_cli_detected`) are folded into the canonical structure on migration
while explicit non-default `model_mappings` overrides are preserved.
"""

import json
import os
import tempfile
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CANONICAL_KEY_ORDER = (
    "client_models",
    "custom_providers",
    "runtime",
    "image_limits",
    "notifications",
    "allowed_roots",
    "detected",
    "recent_dirs",
    "model_mappings",
)

LEGACY_FAMILY_KEYS = ("claude", "codex", "sonnet", "opus", "haiku", "fable")


def get_config_path() -> str:
    return os.path.join(BASE_DIR, "config.json")


def read_config(path: Optional[str] = None) -> Dict[str, Any]:
    target = path or get_config_path()
    if not os.path.exists(target):
        return {}
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _order_config(data: Dict[str, Any]) -> Dict[str, Any]:
    ordered: Dict[str, Any] = {}
    for key in CANONICAL_KEY_ORDER:
        if key in data:
            ordered[key] = data[key]
    for key, value in data.items():
        if key not in ordered:
            ordered[key] = value
    return ordered


def write_config(data: Dict[str, Any], path: Optional[str] = None) -> None:
    target = path or get_config_path()
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    ordered = _order_config(data)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ordered, f, indent=2)
            f.write("\n")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _clean_str_list(values: Any) -> List[str]:
    out: List[str] = []
    if not isinstance(values, list):
        return out
    for value in values:
        if not isinstance(value, str):
            continue
        item = value.strip()
        if item and item not in out:
            out.append(item)
    return out


def normalize_config(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Return `(normalized_dict, changed)` without touching disk."""
    from config import image_limits, notifications, runtime_settings

    data: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}

    # 1. Consolidate `client_models` + legacy `model_mappings`
    cm_raw = data.get("client_models") if isinstance(data.get("client_models"), dict) else {}
    mm_raw = data.get("model_mappings") if isinstance(data.get("model_mappings"), dict) else {}

    default_model = str(cm_raw.get("default_model") or "").strip()
    selected = _clean_str_list(cm_raw.get("selected"))
    if not default_model and not selected:
        for client_key in ("claude", "codex"):
            entry = cm_raw.get(client_key)
            if isinstance(entry, dict):
                if not default_model:
                    default_model = str(entry.get("default_model") or "").strip()
                for model in _clean_str_list(entry.get("selected")):
                    if model not in selected:
                        selected.append(model)
    if not default_model:
        for key in ("claude", "codex", "sonnet", "opus", "haiku", "fable"):
            val = str(mm_raw.get(key) or "").strip()
            if val:
                default_model = val
                break
    if default_model:
        selected = [default_model] + [m for m in selected if m != default_model]
    elif selected:
        default_model = selected[0]

    data["client_models"] = {
        "default_model": default_model,
        "selected": selected,
    }

    # Drop redundant family entries from `model_mappings`; keep explicit overrides only.
    if mm_raw:
        remaining_mappings: Dict[str, str] = {}
        for k, v in mm_raw.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            ks, vs = k.strip(), v.strip()
            if not ks or not vs:
                continue
            if ks in LEGACY_FAMILY_KEYS and default_model and vs == default_model:
                continue
            remaining_mappings[ks] = vs
        if remaining_mappings:
            data["model_mappings"] = remaining_mappings
        else:
            data.pop("model_mappings", None)
    else:
        data.pop("model_mappings", None)

    # 2. Unify `ide_detected` + `codex_cli_detected` into `detected.{clients, ides}`
    detected_raw = data.get("detected") if isinstance(data.get("detected"), dict) else {}
    clients_raw = detected_raw.get("clients") if isinstance(detected_raw.get("clients"), dict) else {}
    ides_raw = detected_raw.get("ides") if isinstance(detected_raw.get("ides"), dict) else {}

    clients: Dict[str, Any] = {
        k: dict(v) for k, v in clients_raw.items() if isinstance(k, str) and isinstance(v, dict)
    }
    legacy_codex = data.pop("codex_cli_detected", None)
    if isinstance(legacy_codex, dict) and legacy_codex.get("binary") and "codex" not in clients:
        clients["codex"] = dict(legacy_codex)

    ides: Dict[str, Any] = {
        k: dict(v) for k, v in ides_raw.items() if isinstance(k, str) and isinstance(v, dict)
    }
    legacy_ides = data.pop("ide_detected", None)
    if isinstance(legacy_ides, dict):
        for ide_id, info in legacy_ides.items():
            if isinstance(ide_id, str) and isinstance(info, dict) and ide_id not in ides:
                ides[ide_id] = dict(info)

    for ide_id, info in ides.items():
        if "supports_claude_extension" not in info:
            info["supports_claude_extension"] = True
        if "supports_codex_extension" not in info:
            info["supports_codex_extension"] = bool(info.get("supports_claude_extension", True))

    data["detected"] = {
        "clients": clients,
        "ides": ides,
    }

    # 3. Ensure canonical defaults for core sections
    if not isinstance(data.get("custom_providers"), dict):
        data["custom_providers"] = {}
    data["runtime"] = runtime_settings._coerce(data.get("runtime"))
    data["image_limits"] = image_limits._coerce(data.get("image_limits"))
    data["notifications"] = notifications._coerce(data.get("notifications"))
    if "allowed_roots" in data:
        data["allowed_roots"] = _clean_str_list(data.get("allowed_roots"))
    data["recent_dirs"] = _clean_str_list(data.get("recent_dirs"))

    ordered = _order_config(data)
    changed = (ordered != raw) or (list(ordered.keys()) != list(raw.keys()) if isinstance(raw, dict) else True)
    return ordered, changed


def migrate_config_file(path: Optional[str] = None) -> bool:
    """Normalize an existing `config.json` in place (atomic write). Returns True if modified."""
    target = path or get_config_path()
    if not os.path.exists(target):
        return False
    raw = read_config(target)
    if not raw:
        return False
    normalized, changed = normalize_config(raw)
    if changed:
        write_config(normalized, target)
    return changed
