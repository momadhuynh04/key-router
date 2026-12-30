import datetime
import json
import os
import platform
import shutil
import subprocess

from config.codex_models import route_display_name

PROXY_URL = "http://127.0.0.1:8082"
CLAUDE_MANAGED_ROUTE_PREFIX = "key-router model '"
CLAUDE_MANAGED_ROUTE_PREFIXES = ("key-router route '", CLAUDE_MANAGED_ROUTE_PREFIX)


def _is_managed_claude_row(row) -> bool:
    return (
        isinstance(row, dict)
        and any(
            str(row.get("description", "")).startswith(prefix)
            for prefix in CLAUDE_MANAGED_ROUTE_PREFIXES
        )
    )

IDE_DEFINITIONS = [
    {"id": "vscode", "name": "VS Code", "binary": "code", "config_dir": "Code", "supports_claude_extension": True, "supports_codex_extension": True},
    {"id": "vscodium", "name": "VSCodium", "binary": "codium", "config_dir": "VSCodium", "supports_claude_extension": True, "supports_codex_extension": True},
    {"id": "cursor", "name": "Cursor", "binary": "cursor", "config_dir": "Cursor", "supports_claude_extension": True, "supports_codex_extension": True},
]

CLIENT_DEFINITIONS = [
    {"id": "claude", "name": "Claude Code", "binary": "claude"},
    {"id": "codex", "name": "Codex CLI", "binary": "codex"},
]


def _get_config_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json")


def _probe_binary_version(binary_path: str, timeout: int = 5) -> str:
    try:
        result = subprocess.run([binary_path, "--version"], capture_output=True, text=True, timeout=timeout)
        return result.stdout.strip().split("\n")[0] if result.returncode == 0 else ""
    except Exception:
        return ""


def _find_client_binary(client_id: str, binary_name: str) -> str:
    found = shutil.which(binary_name)
    if found:
        return found
    if client_id == "claude" and os.name != "nt":
        home = os.path.expanduser("~")
        for candidate in (
            os.path.join(home, ".local", "bin", "claude"),
            os.path.join(home, ".claude", "local", "claude"),
        ):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return ""


def _detect_client(client_id: str) -> dict:
    spec = next((c for c in CLIENT_DEFINITIONS if c["id"] == client_id), None)
    if not spec:
        return {}
    binary_path = _find_client_binary(spec["id"], spec["binary"])
    if not binary_path:
        return {}
    return {
        "binary": binary_path,
        "version": _probe_binary_version(binary_path, timeout=5),
        "name": spec["name"],
        "last_detected": datetime.datetime.now().isoformat(),
    }


def client_installed(client_id: str) -> bool:
    """True when Claude Code / Codex appears to be installed on this machine.

    CLI binaries are authoritative. Extension-only installs often have no CLI on
    PATH, so fall back to client state directories (ignoring key-router-only files).
    """
    spec = next((c for c in CLIENT_DEFINITIONS if c["id"] == client_id), None)
    if not spec:
        return False
    if _find_client_binary(spec["id"], spec["binary"]):
        return True
    home = os.path.expanduser("~")
    if client_id == "claude":
        return os.path.isdir(os.path.join(home, ".claude"))
    if client_id == "codex":
        root = os.path.join(home, ".codex")
        if not os.path.isdir(root):
            return False
        markers = ("auth.json", "models_cache.json", "sessions", "state_5.sqlite", "thread_history_1.sqlite")
        return any(os.path.exists(os.path.join(root, marker)) for marker in markers)
    return False


def _detect_clients() -> dict:
    detected = {}
    for spec in CLIENT_DEFINITIONS:
        info = _detect_client(spec["id"])
        if info:
            detected[spec["id"]] = info
    return detected


def _detect_ides():
    detected = {}
    for ide in IDE_DEFINITIONS:
        binary_path = shutil.which(ide["binary"])
        if binary_path:
            detected[ide["id"]] = {
                "binary": binary_path,
                "version": _probe_binary_version(binary_path, timeout=5),
                "name": ide["name"],
                "config_dir": ide["config_dir"],
                "supports_claude_extension": ide["supports_claude_extension"],
                "supports_codex_extension": ide["supports_codex_extension"],
                "last_detected": datetime.datetime.now().isoformat(),
            }
    return detected


def _update_detected_section(*, clients=None, client_update=None, ides=None):
    from config.store import read_config, write_config

    path = _get_config_path()
    data = read_config(path)
    section = data.get("detected")
    section = dict(section) if isinstance(section, dict) else {}
    existing_clients = dict(section.get("clients")) if isinstance(section.get("clients"), dict) else {}
    existing_ides = dict(section.get("ides")) if isinstance(section.get("ides"), dict) else {}

    legacy_codex = data.pop("codex_cli_detected", None)
    if isinstance(legacy_codex, dict) and legacy_codex.get("binary") and "codex" not in existing_clients:
        existing_clients["codex"] = legacy_codex
    legacy_ides = data.pop("ide_detected", None)
    if isinstance(legacy_ides, dict):
        for k, v in legacy_ides.items():
            if isinstance(k, str) and isinstance(v, dict) and k not in existing_ides:
                existing_ides[k] = v

    if clients is not None:
        existing_clients = dict(clients)
    if client_update is not None:
        cid, info = client_update
        if info:
            existing_clients[cid] = info
        else:
            existing_clients.pop(cid, None)
    if ides is not None:
        existing_ides = dict(ides)

    data["detected"] = {
        "clients": existing_clients,
        "ides": existing_ides,
    }
    write_config(data, path)


def _save_ide_detection(detected):
    _update_detected_section(ides=detected)


def _save_client_detection(client_id: str, info: dict):
    _update_detected_section(client_update=(client_id, info))


def _save_all_detection(clients: dict, ides: dict):
    _update_detected_section(clients=clients, ides=ides)

def _get_ide_settings_path(config_dir):
    system = platform.system()
    home = os.path.expanduser("~")
    if system == "Linux":
        return os.path.join(home, ".config", config_dir, "User", "settings.json")
    elif system == "Windows":
        return os.path.join(os.environ.get("APPDATA", ""), config_dir, "User", "settings.json")
    else:
        return os.path.join(home, "Library", "Application Support", config_dir, "User", "settings.json")

def _safe_merge_json(filepath, updates):
    data = {}
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                pass
    changed = False
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            for sub_key, sub_value in value.items():
                if data[key].get(sub_key) != sub_value:
                    data[key][sub_key] = sub_value
                    changed = True
        else:
            if data.get(key) != value:
                data[key] = value
                changed = True
    if changed:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    return changed

def _claude_behaves_as(current_model):
    model = str(current_model or "").lower()
    if "opus" in model:
        return "claude-opus-4-8"
    if "sonnet" in model:
        return "claude-sonnet-4-6"
    if "haiku" in model:
        return "claude-haiku-4-5"
    if "fable" in model:
        return "claude-fable-5-1"
    return "claude-sonnet-4-6"


def _claude_behaves_as_for_target(target, fallback_model=None):
    lower = str(target or "").lower()
    if "opus" in lower:
        return "claude-opus-4-8"
    if "sonnet" in lower:
        return "claude-sonnet-4-6"
    if "haiku" in lower:
        return "claude-haiku-4-5"
    if "fable" in lower:
        return "claude-fable-5-1"
    return _claude_behaves_as(fallback_model)


def _apply_claude_model_display(data, force_default=False):
    try:
        from config import client_models

        conf = client_models.get_client_config("claude")
    except Exception:
        return False
    default = conf["default_model"]
    exposed = list(conf["selected"])
    if not exposed and default:
        exposed = [default]
    if not exposed:
        return False

    changed = False
    env = data.get("env")
    if isinstance(env, dict):
        env_model = env.get("ANTHROPIC_MODEL")
        if isinstance(env_model, str) and (
            env_model.startswith("kr-") or env_model in exposed
        ):
            env.pop("ANTHROPIC_MODEL", None)
            changed = True

    current = str(data.get("model") or "").strip()
    legacy_alias = current.lower() in {"claude", "codex", "opus", "sonnet", "haiku", "fable"}
    should_replace = (
        force_default
        or not current
        or legacy_alias
        or (current not in exposed and "/" in current)
    )
    if default and should_replace:
        if data.get("model") != default:
            data["model"] = default
            changed = True

    rows = [
        {
            "model": target,
            "label": route_display_name(target),
            "description": f"{CLAUDE_MANAGED_ROUTE_PREFIX}{target}'",
            "behavesAs": _claude_behaves_as_for_target(target),
        }
        for target in exposed
    ]
    picker = data.get("modelPicker")
    if isinstance(picker, dict) and isinstance(picker.get("options"), list):
        kept = [
            row for row in picker["options"]
            if not _is_managed_claude_row(row)
        ]
        new_picker = dict(picker)
        new_picker["options"] = kept + rows
    else:
        new_picker = {"options": rows, "replaceBuiltInOptions": True}
    if data.get("modelPicker") != new_picker:
        data["modelPicker"] = new_picker
        changed = True
    return changed


def _claude_points_at_proxy(data):
    env = data.get("env")
    if not isinstance(env, dict):
        return False
    return str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/") == PROXY_URL


def _setup_claude_env(force_default=False):
    path = claude_settings_path()
    data = _read_json_file(path)
    changed = False
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
        data["env"] = env
        changed = True
    for key, value in {
        "ANTHROPIC_BASE_URL": PROXY_URL,
        "ANTHROPIC_API_KEY": "key-router",
    }.items():
        if env.get(key) != value:
            env[key] = value
            changed = True
    if _apply_claude_model_display(data, force_default=force_default):
        changed = True
    if changed:
        _write_json_file(path, data)
    return changed


def setup_claude_code(force_default=False):
    return _setup_claude_env(force_default=force_default)


def sync_claude_model_display(settings_path=None, force_default=False):
    """Refresh the exposed model picker in a configured Claude Code settings file."""
    path = settings_path or claude_settings_path()
    data = _read_json_file(path)
    if not _claude_points_at_proxy(data):
        return False
    if not _apply_claude_model_display(data, force_default=force_default):
        return False
    _write_json_file(path, data)
    return True


def claude_settings_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".claude", "settings.json")


def _read_json_file(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json_file(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def claude_code_configured() -> bool:
    """True when Claude Code's settings still point at this proxy."""
    return _claude_points_at_proxy(_read_json_file(claude_settings_path()))


def _remove_ide_login_override():
    """Drop `claudeCode.disableLoginPrompt` from all IDEs (legacy helper)."""
    removed = []
    for ide in IDE_DEFINITIONS:
        path = _get_ide_settings_path(ide["config_dir"])
        try:
            if uninstall_ide_settings(ide["config_dir"]):
                removed.append(path)
        except OSError:
            continue
    return removed


def uninstall_claude_code(settings_path=None):
    """Remove the env entries key-router added to Claude Code's settings.

    Only values that still point at this proxy are touched, so a user's own
    ANTHROPIC_BASE_URL/ANTHROPIC_API_KEY survive untouched.
    """
    path = settings_path or claude_settings_path()
    data = _read_json_file(path)
    env = data.get("env")
    removed = []
    if isinstance(env, dict):
        if str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/") == PROXY_URL:
            env.pop("ANTHROPIC_BASE_URL", None)
            removed.append("ANTHROPIC_BASE_URL")
        if env.get("ANTHROPIC_API_KEY") == "key-router":
            env.pop("ANTHROPIC_API_KEY", None)
            removed.append("ANTHROPIC_API_KEY")
        picker = data.get("modelPicker")
        managed_options = []
        if isinstance(picker, dict) and isinstance(picker.get("options"), list):
            managed_options = [
                row for row in picker["options"]
                if _is_managed_claude_row(row)
            ]
        managed_models = {row.get("model") for row in managed_options if row.get("model")}
        env_model = env.get("ANTHROPIC_MODEL")
        if env_model in managed_models or env_model in {"kr-claude", "kr-opus", "kr-sonnet", "kr-haiku", "kr-fable"}:
            env.pop("ANTHROPIC_MODEL", None)
            removed.append("ANTHROPIC_MODEL")
        if not env:
            data.pop("env", None)
        if data.get("model") in managed_models:
            data.pop("model", None)
            removed.append("model")
    if isinstance(data.get("modelPicker"), dict):
        picker = data["modelPicker"]
        options = picker.get("options")
        if isinstance(options, list):
            kept = [
                row for row in options
                if not _is_managed_claude_row(row)
            ]
            if len(kept) != len(options):
                removed.append("modelPicker")
                if kept:
                    new_picker = dict(picker)
                    new_picker["options"] = kept
                    data["modelPicker"] = new_picker
                else:
                    data.pop("modelPicker", None)
    if removed:
        _write_json_file(path, data)
    return {
        "changed": bool(removed),
        "settings_path": path,
        "removed": removed,
    }

def _setup_ide_settings(config_dir):
    settings_path = _get_ide_settings_path(config_dir)
    return _safe_merge_json(settings_path, {
        "claudeCode.disableLoginPrompt": True
    })


def _ide_config_root(config_dir: str) -> str:
    return os.path.dirname(os.path.dirname(_get_ide_settings_path(config_dir)))


def ide_installed(ide: dict) -> bool:
    """True when the IDE binary or its user config/extensions folder exists."""
    binary = str(ide.get("binary") or "")
    if binary and shutil.which(binary):
        return True
    home = os.path.expanduser("~")
    extensions_dirs = {
        "vscode": (".vscode",),
        "vscodium": (".vscode-oss",),
        "cursor": (".cursor",),
    }
    for rel in extensions_dirs.get(str(ide.get("id") or ""), ()):
        if os.path.isdir(os.path.join(home, rel)):
            return True
    config_dir = str(ide.get("config_dir") or "")
    return bool(config_dir) and os.path.isdir(_ide_config_root(config_dir))


def ide_configured(config_dir: str) -> bool:
    data = _read_json_file(_get_ide_settings_path(config_dir))
    return data.get("claudeCode.disableLoginPrompt") is True


def sync_ide_settings(config_dir: str) -> bool:
    if not ide_configured(config_dir):
        return False
    return _setup_ide_settings(config_dir)


def uninstall_ide_settings(config_dir: str) -> bool:
    path = _get_ide_settings_path(config_dir)
    data = _read_json_file(path)
    if data.get("claudeCode.disableLoginPrompt") is not True:
        return False
    data.pop("claudeCode.disableLoginPrompt", None)
    _write_json_file(path, data)
    return True

def init_routers_file():
    pass
