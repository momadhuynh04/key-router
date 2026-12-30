"""
Codex configuration — writes ~/.codex/config.toml so both Codex CLI and the
Codex VS Code extension route their traffic through the key-router proxy.

Codex (>= 0.149) only supports wire_api = "responses" and REQUIRES env_key on
custom providers — without it the CLI silently exits before sending anything.
The proxy performs no auth, so we pair env_key with a constant dummy value and
persist it into the user session (environment.d / launchctl / setx) so the
Codex extension works even in IDEs that were not launched by key-router.
"""

import datetime
import json
import os
import platform
import re
import subprocess
import tempfile
import tomllib
from typing import Any, Dict, List, Optional

from config.codex_models import (
    build_model_catalog,
    get_codex_cache_path,
    get_codex_catalog_path,
    write_model_catalog,
)

KEY_ROUTER_PROVIDER_ID = "key-router"
API_KEY_ENV = "KEY_ROUTER_API_KEY"
API_KEY_VALUE = "key-router"  # proxy performs no auth — value is a placeholder
DEFAULT_BASE_URL = "http://127.0.0.1:8082/v1"

PROVIDER_DEFAULTS = {
    "name": "key-router",
    "base_url": DEFAULT_BASE_URL,
    "env_key": API_KEY_ENV,
    # Codex >= 0.149 removed wire_api = "chat"; the proxy implements /v1/responses.
    "wire_api": "responses",
}

LEGACY_MODEL_ALIASES = {"claude", "codex", "opus", "sonnet", "haiku", "fable"}


def _should_replace_model(
    current: str,
    force_default: bool = False,
    exposed: Optional[List[str]] = None,
) -> bool:
    model = str(current or "").strip()
    if force_default or not model or model.lower() in LEGACY_MODEL_ALIASES:
        return True
    return bool(exposed and "/" in model and model not in exposed)

# Backwards-compat aliases
FREECLAUDE_PROVIDER_ID = KEY_ROUTER_PROVIDER_ID
FREECLAUDE_API_KEY_ENV = API_KEY_ENV
FREECLAUDE_API_KEY = API_KEY_ENV


def get_codex_config_path(home: Optional[str] = None) -> str:
    home = home or os.path.expanduser("~")
    return os.path.join(home, ".codex", "config.toml")


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, str):
        # TOML basic strings share JSON escaping for our use cases
        return json.dumps(value)
    if isinstance(value, dict):
        inner = ", ".join(
            f"{_format_toml_key(k)} = {_format_toml_value(v)}"
            for k, v in value.items()
        )
        return "{ " + inner + " }" if inner else "{}"
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_value(v) for v in value) + "]"
    raise TypeError(f"Unsupported TOML value type: {type(value)!r}")


_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _format_toml_key(key: Any) -> str:
    text = str(key)
    if _BARE_TOML_KEY_RE.match(text):
        return text
    return json.dumps(text)


def _is_array_of_tables(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _dump_toml(data: Dict[str, Any], prefix: str = "") -> str:
    """TOML serializer: scalar keys first, then nested tables and arrays of tables."""
    lines = []
    for key, value in data.items():
        if not isinstance(value, dict) and not _is_array_of_tables(value):
            lines.append(f"{_format_toml_key(key)} = {_format_toml_value(value)}")

    for key, value in data.items():
        encoded_key = _format_toml_key(key)
        full_name = f"{prefix}.{encoded_key}" if prefix else encoded_key
        if isinstance(value, dict):
            if lines:
                lines.append("")
            lines.append(f"[{full_name}]")
            table_body = _dump_toml(value, full_name)
            if table_body:
                lines.append(table_body)
        elif _is_array_of_tables(value):
            for entry in value:
                if lines:
                    lines.append("")
                lines.append(f"[[{full_name}]]")
                entry_body = _dump_toml(entry, full_name)
                if entry_body:
                    lines.append(entry_body)

    return "\n".join(lines)


def _migrate_legacy_provider(data: Dict[str, Any]) -> bool:
    """Migrate old freeclaude entries to key-router (one-time, backwards-compat)."""
    migrated = False
    if data.get("model_provider") == "freeclaude":
        data["model_provider"] = KEY_ROUTER_PROVIDER_ID
        migrated = True
    providers = data.get("model_providers")
    if isinstance(providers, dict) and "freeclaude" in providers and KEY_ROUTER_PROVIDER_ID not in providers:
        providers[KEY_ROUTER_PROVIDER_ID] = providers.pop("freeclaude")
        migrated = True
    elif isinstance(providers, dict) and "freeclaude" in providers:
        providers.pop("freeclaude", None)
        migrated = True
    return migrated


def _write_toml(path: str, data: Dict[str, Any]) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    content = _dump_toml(data)
    text = content + "\n" if content else ""
    fd, tmp_path = tempfile.mkstemp(prefix=".codex-toml-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _current_mappings() -> Dict[str, str]:
    try:
        from config.model_map import model_mapper

        return dict(model_mapper.get_all())
    except Exception:
        return {}


def _current_client_config() -> Dict[str, Any]:
    try:
        from config.client_models import get_client_config

        return get_client_config("codex")
    except Exception:
        return {"default_model": "", "selected": []}


def _runtime_context_window() -> int:
    try:
        from config.runtime_settings import get_runtime

        return int(get_runtime().get("codex_context_window") or 0)
    except Exception:
        return 0


def _sync_catalog_file(
    config_path: str,
    model_slug: Optional[str],
    context_window: Optional[int],
    mappings: Optional[Dict[str, str]] = None,
    exposed_models: Optional[List[str]] = None,
) -> bool:
    window = (
        _runtime_context_window()
        if context_window is None
        else int(context_window or 0)
    )
    catalog = build_model_catalog(
        mappings if mappings is not None else _current_mappings(),
        model_slug=model_slug,
        context_window=window,
        cache_path=get_codex_cache_path(config_path),
        exposed_models=exposed_models,
    )
    return write_model_catalog(get_codex_catalog_path(config_path), catalog)


def _read_toml_strict(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, "rb") as f:
        try:
            return tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                f"Cannot parse existing Codex config at {path}: {exc}. "
                "Refusing to overwrite it."
            ) from exc


def _is_key_router_model_slug(model: str, selected: List[str]) -> bool:
    slug = str(model or "").strip()
    if not slug:
        return False
    if slug in set(selected):
        return True
    if "/" not in slug:
        return False
    prefix = slug.split("/", 1)[0]
    if prefix in {"openrouter", "deepseekplatform", "googleaistudio", "commandcode"}:
        return True
    try:
        from config.custom_providers import load_custom_providers

        return prefix in load_custom_providers()
    except Exception:
        return False


def sync_codex_model_catalog(
    config_path: Optional[str] = None,
    mappings: Optional[Dict[str, str]] = None,
    context_window: Optional[int] = None,
    force_default: bool = False,
    exposed_models: Optional[List[str]] = None,
) -> bool:
    """Refresh the generated model catalog and point config.toml at it."""
    path = config_path or get_codex_config_path()
    data = _read_toml_strict(path)
    config_changed = False
    if exposed_models is None:
        conf = _current_client_config()
        exposed_models = conf.get("selected") or None
        default_model = conf.get("default_model") or ""
    else:
        default_model = exposed_models[0] if exposed_models else ""
    if exposed_models:
        current = str(data.get("model") or "").strip()
        if default_model and _should_replace_model(current, force_default, exposed_models):
            if data.get("model") != default_model:
                data["model"] = default_model
                config_changed = True
    catalog_changed = _sync_catalog_file(
        path, data.get("model"), context_window, mappings, exposed_models
    )
    catalog_path = get_codex_catalog_path(path)
    if data.get("model_catalog_json") != catalog_path:
        data["model_catalog_json"] = catalog_path
        config_changed = True
    if config_changed:
        _write_toml(path, data)
    return config_changed or catalog_changed


def setup_codex_config(
    config_path: Optional[str] = None,
    base_url: str = DEFAULT_BASE_URL,
    context_window: Optional[int] = None,
) -> bool:
    """
    Merge key-router's provider entry into ~/.codex/config.toml.

    Existing user settings are preserved — only `model_provider`, our
    [model_providers.key-router] table, `model_catalog_json` and (when configured)
    `model_context_window` are touched. Codex decides auto-compaction from its own
    config, so a mismatched window for the routed backend keeps it from compacting
    in time. The generated catalog makes the routed model show up in Codex's picker.

    Returns True if a managed file was written/updated, False when already up to date.
    """
    path = config_path or get_codex_config_path()
    data = _read_toml_strict(path)

    changed = _migrate_legacy_provider(data)

    if data.get("model_provider") != KEY_ROUTER_PROVIDER_ID:
        data["model_provider"] = KEY_ROUTER_PROVIDER_ID
        changed = True

    providers = data.setdefault("model_providers", {})
    managed = dict(providers.get(KEY_ROUTER_PROVIDER_ID) or {})

    defaults = dict(PROVIDER_DEFAULTS)
    defaults["base_url"] = base_url

    for key, value in defaults.items():
        if managed.get(key) != value:
            managed[key] = value
            changed = True

    providers[KEY_ROUTER_PROVIDER_ID] = managed

    resolved_window = (
        _runtime_context_window()
        if context_window is None
        else int(context_window or 0)
    )
    if resolved_window > 0:
        if data.get("model_context_window") != resolved_window:
            data["model_context_window"] = resolved_window
            changed = True

    client_conf = _current_client_config()
    exposed = client_conf.get("selected") or None
    default_model = client_conf.get("default_model") or ""
    if exposed:
        current_model = str(data.get("model") or "").strip()
        if default_model and _should_replace_model(current_model, exposed=exposed):
            if data.get("model") != default_model:
                data["model"] = default_model
                changed = True

    catalog_changed = _sync_catalog_file(
        path, data.get("model"), resolved_window, exposed_models=exposed
    )
    catalog_path = get_codex_catalog_path(path)
    if data.get("model_catalog_json") != catalog_path:
        data["model_catalog_json"] = catalog_path
        changed = True

    if changed:
        _write_toml(path, data)

    return changed or catalog_changed


def sync_codex_context_window(
    context_window: Optional[int],
    config_path: Optional[str] = None,
    clear: bool = False,
) -> bool:
    """Update only `model_context_window` in an existing Codex config."""
    path = config_path or get_codex_config_path()
    data = _read_toml_strict(path)
    changed = False
    if context_window is not None and int(context_window) > 0:
        if data.get("model_context_window") != int(context_window):
            data["model_context_window"] = int(context_window)
            changed = True
    elif clear and "model_context_window" in data:
        data.pop("model_context_window", None)
        changed = True
    if changed:
        _write_toml(path, data)
    if data.get("model_catalog_json") == get_codex_catalog_path(path):
        if context_window is not None or clear:
            client_conf = _current_client_config()
            _sync_catalog_file(
                path,
                data.get("model"),
                context_window if context_window is not None else 0,
                exposed_models=client_conf.get("selected") or None,
            )
    return changed


def _read_toml(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def codex_configured(config_path: Optional[str] = None) -> bool:
    """True while Codex's config still routes through this proxy."""
    data = _read_toml(config_path or get_codex_config_path())
    if data.get("model_provider") == KEY_ROUTER_PROVIDER_ID:
        return True
    providers = data.get("model_providers")
    return isinstance(providers, dict) and KEY_ROUTER_PROVIDER_ID in providers


def uninstall_codex_config(config_path: Optional[str] = None) -> bool:
    """Drop key-router's provider entry and restore Codex's own default provider.

    Everything else in config.toml is preserved.
    """
    path = config_path or get_codex_config_path()
    data = _read_toml_strict(path)
    changed = False
    providers = data.get("model_providers")
    if isinstance(providers, dict) and KEY_ROUTER_PROVIDER_ID in providers:
        providers.pop(KEY_ROUTER_PROVIDER_ID, None)
        if not providers:
            data.pop("model_providers", None)
        changed = True
    if data.get("model_provider") == KEY_ROUTER_PROVIDER_ID:
        data.pop("model_provider", None)
        changed = True
    client_conf = _current_client_config()
    if _is_key_router_model_slug(
        str(data.get("model") or ""), list(client_conf.get("selected") or [])
    ):
        data.pop("model", None)
        changed = True
    try:
        from config.runtime_settings import get_runtime

        managed_window = int(get_runtime().get("codex_context_window") or 0)
    except Exception:
        managed_window = 0
    if managed_window > 0 and data.get("model_context_window") == managed_window:
        data.pop("model_context_window", None)
        changed = True
    catalog_path = get_codex_catalog_path(path)
    managed_catalog = data.get("model_catalog_json")
    remove_catalog = False
    if (
        isinstance(managed_catalog, str)
        and os.path.normcase(os.path.abspath(managed_catalog))
        == os.path.normcase(os.path.abspath(catalog_path))
    ):
        data.pop("model_catalog_json", None)
        remove_catalog = True
        changed = True
    if changed:
        _write_toml(path, data)
    if remove_catalog:
        try:
            os.remove(catalog_path)
        except OSError:
            pass
    return changed


def remove_codex_env_var(home: Optional[str] = None) -> List[str]:
    """Undo `persist_codex_env_var` so the placeholder key stops being exported."""
    applied: List[str] = []
    home = home or os.path.expanduser("~")
    system = platform.system()

    if system == "Linux":
        conf_path = os.path.join(home, ".config", "environment.d", "key-router.conf")
        try:
            if os.path.exists(conf_path):
                with open(conf_path, "r", encoding="utf-8") as f:
                    existing = f.read()
                if existing.strip() == f"{API_KEY_ENV}={API_KEY_VALUE}":
                    os.remove(conf_path)
                    applied.append(conf_path)
        except OSError:
            pass
        try:
            subprocess.run(
                ["systemctl", "--user", "unset-environment", API_KEY_ENV],
                capture_output=True, timeout=10,
            )
        except Exception:
            pass
    elif system == "Windows":
        try:
            subprocess.run(["reg", "delete", r"HKCU\Environment", "/v", API_KEY_ENV, "/f"],
                           capture_output=True, timeout=15)
            applied.append("reg")
        except Exception:
            pass
        os.environ.pop(API_KEY_ENV, None)
    else:  # macOS
        try:
            subprocess.run(["launchctl", "unsetenv", API_KEY_ENV],
                           capture_output=True, timeout=10)
            applied.append("launchctl")
        except Exception:
            pass

    return applied


def persist_codex_env_var(home: Optional[str] = None) -> List[str]:
    """
    Make API_KEY_ENV visible to GUI apps so the Codex VS Code extension works
    even in IDEs that were NOT launched by key-router. Best-effort per platform:

      - Linux:   ~/.config/environment.d/key-router.conf (systemd user session)
                 + `systemctl --user set-environment` for immediate effect
      - Windows: `setx` (applies to newly launched processes)
      - macOS:   `launchctl setenv` (applies to newly launched GUI apps)

    Returns a list describing what was applied (empty when nothing worked).
    """
    applied: List[str] = []
    home = home or os.path.expanduser("~")
    system = platform.system()

    if system == "Linux":
        try:
            env_dir = os.path.join(home, ".config", "environment.d")
            os.makedirs(env_dir, exist_ok=True)
            conf_path = os.path.join(env_dir, "key-router.conf")
            content = f"{API_KEY_ENV}={API_KEY_VALUE}\n"
            existing = ""
            if os.path.exists(conf_path):
                with open(conf_path, "r", encoding="utf-8") as f:
                    existing = f.read()
            if existing != content:
                with open(conf_path, "w", encoding="utf-8") as f:
                    f.write(content)
            applied.append(conf_path)
        except OSError:
            pass
        try:
            subprocess.run(
                ["systemctl", "--user", "set-environment", f"{API_KEY_ENV}={API_KEY_VALUE}"],
                capture_output=True, timeout=10,
            )
        except Exception:
            pass
    elif system == "Windows":
        try:
            subprocess.run(["setx", API_KEY_ENV, API_KEY_VALUE],
                           capture_output=True, timeout=15)
            applied.append("setx")
        except Exception:
            pass
    else:  # macOS
        try:
            subprocess.run(["launchctl", "setenv", API_KEY_ENV, API_KEY_VALUE],
                           capture_output=True, timeout=10)
            applied.append("launchctl")
        except Exception:
            pass

    return applied
