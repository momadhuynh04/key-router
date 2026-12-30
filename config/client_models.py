"""Shared model exposure settings (`config.json::client_models`).

One shared default model and one shared list of direct `provider/model` ids are
exposed to both Claude Code and Codex. Saving also keeps legacy `model_mappings`
family routes in sync so bridge agents and old aliases keep working.
"""

import json
import os
import tempfile
from typing import Any, Dict, List

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENTS = ("claude", "codex")


def _get_config_path() -> str:
    return os.path.join(BASE_DIR, "config.json")


def _read_config() -> Dict[str, Any]:
    path = _get_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data: Dict[str, Any]) -> None:
    from config.store import write_config

    write_config(data, _get_config_path())


def _clean_models(values: Any) -> List[str]:
    out: List[str] = []
    if not isinstance(values, list):
        return out
    for value in values:
        if not isinstance(value, str):
            continue
        model = value.strip()
        if model and model not in out:
            out.append(model)
    return out


def get_shared_config() -> Dict[str, Any]:
    data = _read_config()
    section = data.get("client_models")
    section = section if isinstance(section, dict) else {}
    mappings = data.get("model_mappings") if isinstance(data.get("model_mappings"), dict) else {}

    default = str(section.get("default_model") or "").strip()
    selected = _clean_models(section.get("selected"))
    if not default and not selected:
        legacy_clients = [
            section.get(client) for client in CLIENTS
            if isinstance(section.get(client), dict)
        ]
        for client in CLIENTS:
            entry = section.get(client)
            if isinstance(entry, dict):
                if not default:
                    default = str(entry.get("default_model") or "").strip()
                for model in _clean_models(entry.get("selected")):
                    if model not in selected:
                        selected.append(model)
        if not default and legacy_clients:
            default = str(legacy_clients[0].get("default_model") or "").strip()
    if not default:
        default = str(mappings.get("claude") or mappings.get("codex") or "").strip()
    if default:
        selected = [default] + [model for model in selected if model != default]
    if not default and selected:
        default = selected[0]
    return {"default_model": default, "selected": selected}


def get_client_config(client: str) -> Dict[str, Any]:
    if client not in CLIENTS:
        raise ValueError(f"Unknown client '{client}'")
    return get_shared_config()


def get_all_client_configs() -> Dict[str, Dict[str, Any]]:
    shared = get_shared_config()
    return {client: {"default_model": shared["default_model"], "selected": list(shared["selected"])} for client in CLIENTS}


def get_exposed_for_client(client: str) -> List[str]:
    return get_client_config(client)["selected"]


def save_shared_config(default_model: str, selected: List[str]) -> Dict[str, Any]:
    default = (default_model or "").strip()
    models = _clean_models(selected)
    if default:
        models = [default] + [model for model in models if model != default]
    if not default and models:
        default = models[0]
    if not models and default:
        models = [default]
    data = _read_config()
    data["client_models"] = {"default_model": default, "selected": models}
    # Prune legacy family duplicates (`claude`, `codex`) from `model_mappings`;
    # ModelMapper derives them directly from `client_models.default_model`.
    mappings = data.get("model_mappings")
    if isinstance(mappings, dict):
        for client in CLIENTS:
            mappings.pop(client, None)
        if not mappings:
            data.pop("model_mappings", None)
    _write_config(data)
    try:
        from config.model_map import model_mapper

        if os.path.abspath(model_mapper.config_path) == os.path.abspath(_get_config_path()):
            model_mapper.load_mappings()
    except Exception:
        pass
    return {"default_model": default, "selected": models}


def save_client_config(
    client: str,
    default_model: str,
    selected: List[str],
) -> Dict[str, Any]:
    if client not in CLIENTS:
        raise ValueError(f"Unknown client '{client}'")
    return save_shared_config(default_model, selected)
