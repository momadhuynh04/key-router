"""One-time config migrations for providers promoted to first-class built-ins.

Command Code used to be added by hand as a custom provider (`config.json::custom_providers`
+ `secrets.json::custom_keys`). The built-in provider owns the key slot
`secrets.json::keys.commandcode` and the default base URL, so an existing matching custom
provider is folded into it on server startup: the key is copied, routes are repointed and
the duplicate custom entry is removed.
"""

import json
import os
import tempfile

from config import custom_providers, secrets
from config.logging import logger

COMMANDCODE_ID = "commandcode"
COMMANDCODE_BASE_URL = "https://api.commandcode.ai/provider/v1"


def _normalize_url(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def _write_config_atomic(path: str, data: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def migrate_commandcode_custom_provider() -> bool:
    """Fold an existing Command Code custom provider into the built-in provider."""
    path = custom_providers._get_config_path()
    data = custom_providers._read_config()
    providers = data.get("custom_providers")
    if not isinstance(providers, dict) or not providers:
        return False
    matching = [
        pid
        for pid, spec in providers.items()
        if isinstance(spec, dict)
        and _normalize_url(spec.get("base_url", "")) == _normalize_url(COMMANDCODE_BASE_URL)
    ]
    if not matching:
        return False

    builtin_key = secrets.get_builtin_key(COMMANDCODE_ID)
    mappings = data.get("model_mappings")
    cm = data.get("client_models")
    for pid in matching:
        custom_key = secrets.get_custom_key(pid)
        if not builtin_key and custom_key:
            secrets.set_builtin_key(COMMANDCODE_ID, custom_key)
            builtin_key = custom_key
        if custom_key:
            secrets.delete_custom_key(pid)
        prefix = f"{pid}/"
        if isinstance(mappings, dict):
            for source, target in list(mappings.items()):
                if isinstance(target, str) and target.startswith(prefix):
                    rest = target[len(prefix):]
                    mappings[source] = (
                        target if pid == COMMANDCODE_ID else f"{COMMANDCODE_ID}/{rest}"
                    )
        if isinstance(cm, dict) and pid != COMMANDCODE_ID:
            dm = cm.get("default_model")
            if isinstance(dm, str) and dm.startswith(prefix):
                cm["default_model"] = f"{COMMANDCODE_ID}/{dm[len(prefix):]}"
            if isinstance(cm.get("selected"), list):
                cm["selected"] = [
                    f"{COMMANDCODE_ID}/{m[len(prefix):]}" if isinstance(m, str) and m.startswith(prefix) else m
                    for m in cm["selected"]
                ]
        del providers[pid]

    if isinstance(mappings, dict):
        data["model_mappings"] = mappings
    if providers:
        data["custom_providers"] = providers
    else:
        data.pop("custom_providers", None)
    _write_config_atomic(path, data)
    custom_providers.invalidate_custom_providers_cache()
    try:
        from config.model_map import model_mapper

        if os.path.abspath(model_mapper.config_path) == os.path.abspath(path):
            model_mapper.load_mappings()
    except Exception:
        pass
    logger.info(
        f"[⚡] Migrated custom provider(s) {matching} → built-in '{COMMANDCODE_ID}'"
    )
    return True
